import logging
import re
import uuid
from typing import BinaryIO

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import User, Video, VideoStatus, Visibility
from app.schemas.videos import VideoIn
from app.services import storage

log = logging.getLogger(__name__)

ALLOWED_EXTENSIONS = frozenset({"mp4", "mov", "webm", "mkv"})


class UnsupportedType(Exception):
    pass


class TooLarge(Exception):
    pass


def extension_of(filename: str | None) -> str:
    name = filename or ""
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if ext not in ALLOWED_EXTENSIONS:
        raise UnsupportedType
    return ext


async def create_video(
    session: AsyncSession,
    owner: User,
    data: VideoIn,
    fileobj: BinaryIO,
    filename: str | None,
    size: int,
    max_bytes: int,
) -> Video:
    ext = extension_of(filename)
    if size > max_bytes:
        raise TooLarge
    key = f"videos/{uuid.uuid4()}/original.{ext}"
    # Сбой S3: исключение уходит наверх, в БД ещё ничего нет.
    await storage.upload_object(fileobj, key)
    video = Video(
        owner_id=owner.id,
        title=data.title,
        description=data.description,
        visibility=data.visibility.value,
        storage_key=key,
        size_bytes=size,
    )
    try:
        session.add(video)
        await session.commit()
    except BaseException:
        await session.rollback()
        try:
            await storage.delete_object(key)
        except Exception:
            log.exception("Failed to remove orphan object %s", key)
        raise
    return video


async def get_visible_video(
    session: AsyncSession, user: User | None, video_id: int, *, metadata: bool = False
) -> tuple[Video, str] | None:
    """Видео и имя автора, если пользователю его можно показать, иначе None (-> 404).

    Готовое публичное — всем, готовое приватное — только владельцу. Роль модератора
    и админа ничего не добавляет. Единственное исключение: владелец получает
    метаданные (metadata=True) в любом статусе, чтобы видеть ход обработки.
    """
    row = (
        await session.execute(
            select(Video, User.username)
            .join(User, User.id == Video.owner_id)
            .where(Video.id == video_id)
        )
    ).one_or_none()
    if row is None:
        return None
    video, username = row
    is_owner = user is not None and user.id == video.owner_id
    ready = video.status == VideoStatus.ready
    if (ready and (video.visibility == Visibility.public or is_owner)) or (is_owner and metadata):
        return video, username
    return None


async def list_feed(session: AsyncSession, limit: int, offset: int) -> list[tuple[Video, str]]:
    rows = await session.execute(
        select(Video, User.username)
        .join(User, User.id == Video.owner_id)
        .where(Video.status == VideoStatus.ready, Video.visibility == Visibility.public)
        .order_by(Video.created_at.desc(), Video.id.desc())
        .limit(limit)
        .offset(offset)
    )
    return [(video, username) for video, username in rows]


class RangeNotSatisfiable(Exception):
    pass


# Длина числа ограничена: int() не принимает строки длиннее ~4300 цифр.
_RANGE_RE = re.compile(r"bytes=(\d{0,30})-(\d{0,30})")


def parse_range(header: str | None, size: int) -> tuple[int, int] | None:
    """Один диапазон из заголовка Range -> (начало, конец) включительно.

    None -- отдать весь файл: заголовка нет, несколько диапазонов или синтаксический
    мусор (RFC 9110 разрешает такой Range игнорировать). RangeNotSatisfiable -- 416.
    """
    match = _RANGE_RE.fullmatch(header.strip()) if header else None
    if match is None or match.group(1) == match.group(2) == "":
        return None
    first, last = match.groups()
    if first == "":
        suffix = int(last)
        if suffix == 0 or size == 0:
            raise RangeNotSatisfiable
        return max(0, size - suffix), size - 1
    start = int(first)
    end = int(last) if last else size - 1
    if start >= size or start > end:
        raise RangeNotSatisfiable
    return start, min(end, size - 1)
