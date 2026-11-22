import asyncio
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any, BinaryIO

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.db.session import SessionLocal, engine
from app.services import processing, storage
from app.services.processing import Job
from tests.conftest import ROOT, TEST_DATABASE_URL

pytestmark = pytest.mark.usefixtures("migrated_db", "clean_users")

KEY = "videos/abc/original.mp4"
PROBE_OK = json.dumps({"streams": [{"codec_type": "video"}], "format": {"duration": "12.5"}})


class FakeS3:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {KEY: b"original"}
        self.fail_upload = False

    async def download(self, key: str, path: Path) -> None:
        path.write_bytes(self.objects[key])

    async def upload(self, fileobj: BinaryIO, key: str) -> None:
        if self.fail_upload:
            raise RuntimeError("s3 down")
        self.objects[key] = fileobj.read()

    async def delete(self, key: str) -> None:
        self.objects.pop(key)


@pytest.fixture
def s3(monkeypatch: pytest.MonkeyPatch) -> FakeS3:
    fake = FakeS3()
    monkeypatch.setattr(storage, "download_object", fake.download)
    monkeypatch.setattr(storage, "upload_object", fake.upload)
    monkeypatch.setattr(storage, "delete_object", fake.delete)
    return fake


def fake_tools(probe_out: str = PROBE_OK, fail: str | None = None) -> Any:
    """Подмена _run: ffprobe отдаёт probe_out, ffmpeg пишет выходной файл."""
    calls: list[list[str]] = []

    def run(args: list[str], timeout: int) -> str:
        calls.append(args)
        if fail and fail in args:
            raise processing.ProcessingError("boom")
        if args[0] == "ffprobe":
            return probe_out
        Path(args[-1]).write_bytes(b"out:" + args[-1].encode())
        return ""

    run.calls = calls  # type: ignore[attr-defined]
    return run


async def _video(
    status: str = "uploaded", age_s: int | None = None, key: str = KEY, attempts: int = 0
) -> int:
    async with engine.begin() as conn:
        owner = (
            await conn.execute(
                text(
                    "INSERT INTO users (username, password_hash) VALUES "
                    "('u' || floor(random() * 1e9)::text, 'x') RETURNING id"
                )
            )
        ).scalar_one()
        return (  # type: ignore[no-any-return]
            await conn.execute(
                text(
                    "INSERT INTO videos (owner_id, title, visibility, status, storage_key, "
                    "size_bytes, processing_started_at, processing_attempts) VALUES "
                    "(:o, 't', 'private', :s, :k, 1, "
                    "now() - make_interval(secs => CAST(:a AS int)), :n) RETURNING id"
                ),
                {"o": owner, "s": status, "k": key, "a": age_s, "n": attempts},
            )
        ).scalar_one()


async def _row(video_id: int) -> Any:
    async with engine.connect() as conn:
        return (
            await conn.execute(text("SELECT * FROM videos WHERE id = :i"), {"i": video_id})
        ).one()


# --- таймауты ---


def test_timeouts_leave_margin_for_s3() -> None:
    total = processing.FFPROBE_TIMEOUT + processing.FFMPEG_TIMEOUT + processing.THUMB_TIMEOUT
    assert total + 10 * 60 <= processing.PROCESSING_TIMEOUT


@pytest.mark.parametrize(
    ("call", "timeout"),
    [
        (lambda p: processing.probe(p), processing.FFPROBE_TIMEOUT),
        (lambda p: processing.transcode(p, p), processing.FFMPEG_TIMEOUT),
        (lambda p: processing.thumbnail(p, p, 10.0), processing.THUMB_TIMEOUT),
    ],
)
def test_subprocess_args_are_safe(monkeypatch: pytest.MonkeyPatch, call: Any, timeout: int) -> None:
    seen: dict[str, Any] = {}

    def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen["args"], seen["kwargs"] = args, kwargs
        return subprocess.CompletedProcess(args, 0, PROBE_OK, "")

    monkeypatch.setattr(processing.subprocess, "run", run)
    call(Path("in.mp4"))
    args = seen["args"]
    assert isinstance(args, list)
    assert seen["kwargs"]["timeout"] == timeout
    assert "shell" not in seen["kwargs"]
    assert not {"DATABASE_URL", "S3_SECRET_KEY", "JWT_SECRET"} & set(seen["kwargs"]["env"])
    i = args.index("-protocol_whitelist")
    assert args[i + 1] == "file"
    j = args.index("-format_whitelist")
    assert args[j + 1] == "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm"
    if args[0] == "ffmpeg":
        assert "-nostdin" in args
        assert max(i, j) < args.index("-i")


def test_nonzero_exit_and_timeout_raise(monkeypatch: pytest.MonkeyPatch) -> None:
    def nonzero(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 1, "", "e" * 5000)

    monkeypatch.setattr(processing.subprocess, "run", nonzero)
    with pytest.raises(processing.ProcessingError) as exc:
        processing.transcode(Path("a"), Path("b"))
    assert len(str(exc.value)) < processing.STDERR_LIMIT + 100

    def hang(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(args, kwargs["timeout"])

    monkeypatch.setattr(processing.subprocess, "run", hang)
    with pytest.raises(processing.ProcessingError):
        processing.probe(Path("a"))


@pytest.mark.parametrize(
    "probe_out",
    [
        "not json",
        json.dumps({"streams": [{"codec_type": "audio"}], "format": {"duration": "3"}}),
        json.dumps({"streams": [{"codec_type": "video"}], "format": {"duration": "0"}}),
        json.dumps({"streams": [{"codec_type": "video"}], "format": {"duration": "N/A"}}),
        json.dumps({"streams": [{"codec_type": "video"}], "format": {}}),
    ],
)
def test_probe_rejects_non_video(monkeypatch: pytest.MonkeyPatch, probe_out: str) -> None:
    monkeypatch.setattr(processing, "_run", fake_tools(probe_out))
    with pytest.raises(processing.ProcessingError):
        processing.probe(Path("a"))


# --- очередь ---


async def test_claim_takes_only_uploaded() -> None:
    for status in ("processing", "ready", "failed", "hidden"):
        await _video(status)
    target = await _video("uploaded")
    async with SessionLocal() as session:
        job = await processing.claim_next(session)
        assert job is not None and (job.id, job.storage_key) == (target, KEY)
        assert await processing.claim_next(session) is None
    row = await _row(target)
    assert row.status == "processing"
    assert row.processing_started_at == job.claimed_at
    assert row.processing_attempts == 1


async def test_concurrent_claims_skip_locked_row() -> None:
    first = await _video()
    second = await _video()
    async with SessionLocal() as holder, SessionLocal() as other:
        # Первая сессия держит блокировку строки, как будто её захват ещё не закоммичен.
        await holder.execute(text("SELECT id FROM videos WHERE id = :i FOR UPDATE"), {"i": first})
        job = await asyncio.wait_for(processing.claim_next(other), timeout=5)
        await holder.rollback()
    assert job is not None and job.id == second
    assert (await _row(first)).status == "uploaded"


async def test_requeue_only_stale_processing() -> None:
    timeout = processing.PROCESSING_TIMEOUT
    stale = await _video("processing", age_s=timeout + 60)
    fresh = await _video("processing", age_s=60)
    ready = await _video("ready", age_s=timeout + 60)
    failed = await _video("failed", age_s=timeout + 60)
    async with SessionLocal() as session:
        assert await processing.requeue_stale(session) == 1
    row = await _row(stale)
    assert (row.status, row.processing_started_at) == ("uploaded", None)
    assert (await _row(fresh)).status == "processing"
    assert (await _row(ready)).status == "ready"
    assert (await _row(failed)).status == "failed"


@pytest.mark.parametrize(("attempts", "status"), [(1, "uploaded"), (2, "uploaded"), (3, "failed")])
async def test_requeue_fails_after_max_attempts(attempts: int, status: str) -> None:
    video_id = await _video(
        "processing", age_s=processing.PROCESSING_TIMEOUT + 60, attempts=attempts
    )
    async with SessionLocal() as session:
        assert await processing.requeue_stale(session) == 1
    row = await _row(video_id)
    assert (row.status, row.processing_started_at) == (status, None)


async def test_late_run_cannot_finish_reclaimed_video() -> None:
    video_id = await _video()
    async with SessionLocal() as session:
        old = await processing.claim_next(session)
        assert old is not None
        # Старый запуск «завис»: его захват старше таймаута.
        await session.execute(
            text("UPDATE videos SET processing_started_at = now() - interval '1 day'")
        )
        await session.commit()
        old.claimed_at = (await _row(video_id)).processing_started_at
        assert await processing.requeue_stale(session) == 1
        new = await processing.claim_next(session)
    assert new is not None and new.id == video_id
    assert not await processing.finish(old, status="ready")
    row = await _row(video_id)
    assert (row.status, row.processing_started_at) == ("processing", new.claimed_at)


def test_migration_0009_down_and_up() -> None:
    """Откат и повторное применение на БД с видео задач 1-9: у старых видео 0 попыток."""

    async def run(sql: str) -> Any:
        temp = create_async_engine(TEST_DATABASE_URL, poolclass=NullPool)
        try:
            async with temp.begin() as conn:
                result = await conn.execute(text(sql))
                return result.scalar() if result.returns_rows else None
        finally:
            await temp.dispose()

    config = Config(str(ROOT / "alembic.ini"))
    command.downgrade(config, "0008")
    asyncio.run(
        run(
            "WITH u AS (INSERT INTO users (username, password_hash) VALUES ('m9', 'x') "
            "RETURNING id) INSERT INTO videos (owner_id, title, visibility, storage_key, "
            "size_bytes) SELECT id, 't', 'public', 'k', 1 FROM u"
        )
    )
    command.upgrade(config, "head")
    assert asyncio.run(run("SELECT processing_attempts FROM videos")) == 0
    command.downgrade(config, "0008")
    assert asyncio.run(run("SELECT count(*) FROM videos")) == 1
    command.upgrade(config, "head")
    asyncio.run(run("TRUNCATE users RESTART IDENTITY CASCADE"))


# --- обработка ---


async def _process(video_id: int) -> Any:
    claimed_at = (await _row(video_id)).processing_started_at
    await processing.process(Job(video_id, KEY, claimed_at))
    return await _row(video_id)


async def test_process_success(monkeypatch: pytest.MonkeyPatch, s3: FakeS3) -> None:
    monkeypatch.setattr(processing, "_run", fake_tools())
    video_id = await _video("processing", age_s=1)
    row = await _process(video_id)
    assert row.status == "ready"
    assert row.storage_key == "videos/abc/video.mp4"
    assert row.thumbnail_key == "videos/abc/thumb.jpg"
    assert row.duration_s == 12.5
    assert row.processing_started_at is None
    assert set(s3.objects) == {"videos/abc/video.mp4", "videos/abc/thumb.jpg"}


@pytest.mark.parametrize("fail", ["ffprobe", "libx264", "-frames:v"])
async def test_process_failure_marks_failed(
    monkeypatch: pytest.MonkeyPatch, s3: FakeS3, fail: str
) -> None:
    monkeypatch.setattr(processing, "_run", fake_tools(fail=fail))
    video_id = await _video("processing", age_s=1)
    row = await _process(video_id)
    assert row.status == "failed"
    assert row.storage_key == KEY
    assert row.processing_started_at is None
    assert KEY in s3.objects  # оригинал у failed не трогаем


async def test_s3_failure_keeps_processing(monkeypatch: pytest.MonkeyPatch, s3: FakeS3) -> None:
    monkeypatch.setattr(processing, "_run", fake_tools())
    s3.fail_upload = True
    video_id = await _video("processing", age_s=1)
    with pytest.raises(RuntimeError, match="s3 down"):
        await _process(video_id)
    row = await _row(video_id)
    assert (row.status, row.storage_key) == ("processing", KEY)
    assert row.processing_started_at is not None
    assert KEY in s3.objects


async def test_process_result_dropped_if_video_hidden(
    monkeypatch: pytest.MonkeyPatch, s3: FakeS3
) -> None:
    monkeypatch.setattr(processing, "_run", fake_tools())
    row = await _process(await _video("hidden"))
    assert (row.status, row.storage_key) == ("hidden", KEY)
    assert KEY in s3.objects


async def test_run_once_processes_queue(monkeypatch: pytest.MonkeyPatch, s3: FakeS3) -> None:
    monkeypatch.setattr(processing, "_run", fake_tools())
    video_id = await _video()
    assert await processing.run_once()
    row = await _row(video_id)
    assert (row.status, row.processing_attempts) == ("ready", 1)
    assert not await processing.run_once()


# --- настоящий ffmpeg ---


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not in PATH")
@pytest.mark.parametrize(
    ("size", "codec", "name", "height"),
    [
        ("1280x1080", "mpeg4", "clip.mp4", 720),
        # Нечётная высота (обрезка на телефоне): ffv1 в mkv её допускает, x264 — нет.
        ("640x481", "ffv1", "clip.mkv", 480),
    ],
)
async def test_real_ffmpeg(
    s3: FakeS3, tmp_path: Path, size: str, codec: str, name: str, height: int
) -> None:
    clip = tmp_path / name
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-nostdin",
            "-f", "lavfi", "-i", f"testsrc=duration=2:size={size}:rate=25",
            "-f", "lavfi", "-i", "sine=duration=2",
            "-c:v", codec, "-c:a", "mp2", str(clip),
        ],
        check=True,
    )  # fmt: skip
    s3.objects[KEY] = clip.read_bytes()
    row = await _process(await _video("processing", age_s=1))
    assert row.status == "ready"
    assert row.duration_s == pytest.approx(2, abs=0.2)
    out = tmp_path / "video.mp4"
    out.write_bytes(s3.objects["videos/abc/video.mp4"])
    info = json.loads(
        subprocess.run(
            ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(out)],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
    )
    codecs = {s["codec_type"]: s for s in info["streams"]}
    assert codecs["video"]["codec_name"] == "h264"
    assert codecs["video"]["height"] == height
    assert codecs["audio"]["codec_name"] == "aac"
    assert s3.objects["videos/abc/thumb.jpg"][:2] == b"\xff\xd8"
    assert KEY not in s3.objects
