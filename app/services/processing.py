import asyncio
import json
import logging
import os
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import case, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Video, VideoStatus
from app.db.session import SessionLocal
from app.services import storage

log = logging.getLogger(__name__)

# Секунды. Правило: FFPROBE + FFMPEG + THUMB + 10 мин на скачивание и загрузку в S3
# <= PROCESSING_TIMEOUT. Иначе живую обработку вернут в очередь как зависшую и видео
# обработают дважды. Проверяется тестом.
FFPROBE_TIMEOUT = 30
FFMPEG_TIMEOUT = 15 * 60
THUMB_TIMEOUT = 60
PROCESSING_TIMEOUT = 30 * 60
MAX_PROCESSING_ATTEMPTS = 3

# Без этого файл, который на деле HLS-плейлист или concat, заставит ffmpeg читать
# локальные файлы (например, /proc/self/environ с секретами) или ходить в сеть.
SAFE_INPUT = [
    "-protocol_whitelist",
    "file",
    "-format_whitelist",
    "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm",
]
STDERR_LIMIT = 2000


class ProcessingError(Exception):
    pass


@dataclass
class Job:
    id: int
    storage_key: str
    claimed_at: datetime


def _run(args: list[str], timeout: int) -> str:
    try:
        result = subprocess.run(
            args,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            # Без секретов из окружения worker (DATABASE_URL, S3_SECRET_KEY, JWT_SECRET).
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise ProcessingError(f"{args[0]} timed out after {timeout}s") from None
    if result.returncode != 0:
        raise ProcessingError(
            f"{args[0]} exited with {result.returncode}: {result.stderr[-STDERR_LIMIT:]}"
        )
    return result.stdout


def probe(src: Path) -> float:
    """Длительность в секундах; ProcessingError, если это не видео."""
    out = _run(
        [
            "ffprobe",
            "-v",
            "error",
            *SAFE_INPUT,
            "-show_entries",
            "format=duration:stream=codec_type",
            "-of",
            "json",
            str(src),
        ],
        FFPROBE_TIMEOUT,
    )
    try:
        info: dict[str, Any] = json.loads(out)
        has_video = any(s.get("codec_type") == "video" for s in info.get("streams", []))
        duration = float(info["format"]["duration"])
    except (ValueError, KeyError, TypeError):
        raise ProcessingError("ffprobe: no duration") from None
    if not has_video or not duration > 0:
        raise ProcessingError("ffprobe: no video stream or zero duration")
    return duration


def transcode(src: Path, dst: Path) -> None:
    _run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-y",
            *SAFE_INPUT,
            "-i",
            str(src),
            "-map",
            "0:v:0",
            "-map",
            "0:a:0?",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "23",
            "-pix_fmt",
            "yuv420p",
            "-vf",
            "scale=-2:'min(720,trunc(ih/2)*2)'",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-movflags",
            "+faststart",
            str(dst),
        ],
        FFMPEG_TIMEOUT,
    )


def thumbnail(src: Path, dst: Path, duration: float) -> None:
    _run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-y",
            *SAFE_INPUT,
            "-ss",
            f"{min(1.0, duration / 2):.3f}",
            "-i",
            str(src),
            "-frames:v",
            "1",
            "-vf",
            "scale=480:-2",
            str(dst),
        ],
        THUMB_TIMEOUT,
    )


async def requeue_stale(session: AsyncSession) -> int:
    result = await session.execute(
        update(Video)
        .where(
            Video.status == VideoStatus.processing,
            Video.processing_started_at < func.now() - timedelta(seconds=PROCESSING_TIMEOUT),
        )
        .values(
            # Видео, на котором worker раз за разом падает (наш код, OOM), не крутится вечно.
            status=case(
                (Video.processing_attempts >= MAX_PROCESSING_ATTEMPTS, VideoStatus.failed),
                else_=VideoStatus.uploaded,
            ),
            processing_started_at=None,
        )
        .execution_options(synchronize_session=False)
    )
    await session.commit()
    count: int = result.rowcount  # type: ignore[attr-defined]
    if count:
        log.warning("requeued or failed %d stale videos", count)
    return count


async def claim_next(session: AsyncSession) -> Job | None:
    next_id = (
        select(Video.id)
        .where(Video.status == VideoStatus.uploaded)
        .order_by(Video.id)
        .limit(1)
        .with_for_update(skip_locked=True)
        .scalar_subquery()
    )
    result = await session.execute(
        update(Video)
        .where(Video.id == next_id)
        .values(
            status=VideoStatus.processing,
            processing_started_at=func.now(),
            processing_attempts=Video.processing_attempts + 1,
        )
        .returning(Video.id, Video.storage_key, Video.processing_started_at)
        .execution_options(synchronize_session=False)
    )
    row = result.one_or_none()
    await session.commit()
    if row is None:
        return None
    return Job(id=row.id, storage_key=row.storage_key, claimed_at=row.processing_started_at)


async def finish(job: Job, **values: Any) -> bool:
    """Условное завершение: видео могли удалить, скрыть или вернуть в очередь.

    Сравнение processing_started_at с claimed_at не даёт запоздавшему старому запуску
    завершить новую обработку того же видео после возврата в очередь.
    """
    async with SessionLocal() as session:
        result = await session.execute(
            update(Video)
            .where(
                Video.id == job.id,
                Video.status == VideoStatus.processing,
                Video.processing_started_at == job.claimed_at,
            )
            .values(processing_started_at=None, **values)
            .execution_options(synchronize_session=False)
        )
        await session.commit()
    if result.rowcount == 0:  # type: ignore[attr-defined]
        log.warning("video %d is no longer processed by this run, result dropped", job.id)
        return False
    return True


async def _upload_file(path: Path, key: str) -> None:
    with path.open("rb") as f:
        await storage.upload_object(f, key)


async def process(job: Job) -> None:
    prefix = job.storage_key.rsplit("/", 1)[0]
    video_key = f"{prefix}/video.mp4"
    thumb_key = f"{prefix}/thumb.jpg"
    try:
        with tempfile.TemporaryDirectory(prefix="videolook-") as tmp:
            src = Path(tmp) / job.storage_key.rsplit("/", 1)[-1]
            video = Path(tmp) / "video.mp4"
            thumb = Path(tmp) / "thumb.jpg"
            await storage.download_object(job.storage_key, src)
            duration = await asyncio.to_thread(probe, src)
            await asyncio.to_thread(transcode, src, video)
            await asyncio.to_thread(thumbnail, video, thumb, duration)
            await _upload_file(video, video_key)
            await _upload_file(thumb, thumb_key)
    except ProcessingError as exc:
        # Виноват файл -> failed. Остальные исключения (S3, БД, наш код) уходят в цикл
        # worker: видео остаётся processing и вернётся в очередь через requeue_stale.
        log.warning("video %d failed: %s", job.id, exc)
        await finish(job, status=VideoStatus.failed)
        return

    done = await finish(
        job,
        status=VideoStatus.ready,
        storage_key=video_key,
        thumbnail_key=thumb_key,
        duration_s=duration,
    )
    if not done:
        return
    log.info("video %d ready (%.1fs)", job.id, duration)
    try:
        await storage.delete_object(job.storage_key)
    except Exception:
        log.exception("failed to delete original %s", job.storage_key)


async def run_once() -> bool:
    """Один цикл: вернуть зависшие, обработать одно видео. True, если видео было."""
    async with SessionLocal() as session:
        await requeue_stale(session)
        job = await claim_next(session)
    if job is None:
        return False
    log.info("processing video %d", job.id)
    await process(job)
    return True
