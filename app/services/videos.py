import logging
import uuid
from typing import BinaryIO

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Role, User, Video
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


async def get_visible_video(session: AsyncSession, user: User, video_id: int) -> Video | None:
    """До задачи 4: только владелец, модератор и админ."""
    video = await session.get(Video, video_id)
    if video is None:
        return None
    if video.owner_id != user.id and user.role not in (Role.moderator, Role.admin):
        return None
    return video
