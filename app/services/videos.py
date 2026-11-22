import logging
import re
import uuid
from datetime import datetime
from typing import BinaryIO

from sqlalchemy import delete, exists, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    Report,
    ReportStatus,
    Role,
    Subscription,
    User,
    Video,
    VideoAccess,
    VideoStatus,
    Visibility,
)
from app.schemas.videos import VideoIn
from app.services import storage
from app.services.auth import UserNotFound, find_user_by_username

log = logging.getLogger(__name__)

ALLOWED_EXTENSIONS = frozenset({"mp4", "mov", "webm", "mkv"})


class UnsupportedType(Exception):
    pass


class TooLarge(Exception):
    pass


class CannotGrantSelf(Exception):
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

    Единое правило для метаданных, файла и превью. Готовое публичное — всем, готовое
    приватное — владельцу и тем, кому он выдал доступ. Исключения: владелец получает
    метаданные (metadata=True) в любом статусе, чтобы видеть ход обработки; модератор и
    админ видят скрытое видео и готовое с открытой жалобой. В остальном роль ничего
    не добавляет.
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
    # В video_access смотрим только для готового приватного и не-владельца.
    if ready and user is not None and not is_owner:
        if await session.get(VideoAccess, (video.id, user.id)) is not None:
            return video, username
    # Модерация: скрытое видео или готовое с открытой жалобой. Закрытые жалобы доступа
    # не дают -- после решения чужое приватное видео снова 404.
    if user is not None and user.role in (Role.moderator, Role.admin):
        if video.status == VideoStatus.hidden or (
            ready and await has_open_reports(session, video.id)
        ):
            return video, username
    return None


async def has_open_reports(session: AsyncSession, video_id: int) -> bool:
    return bool(
        await session.scalar(
            select(exists().where(Report.video_id == video_id, Report.status == ReportStatus.open))
        )
    )


def escape_like(text: str) -> str:
    """Экранирует \\, % и _ для ILIKE ... ESCAPE '\\': иначе «%» нашёл бы все видео."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


# Единственное условие «видно всем»: лента, поиск, канал, его счётчик и «Подписки».
PUBLIC_READY = (Video.status == VideoStatus.ready, Video.visibility == Visibility.public)


async def list_feed(
    session: AsyncSession,
    limit: int,
    offset: int,
    q: str = "",
    *,
    owner_id: int | None = None,
    subscriber_id: int | None = None,
) -> list[tuple[Video, str]]:
    """Готовые публичные видео; с q -- только те, в названии которых есть q.

    owner_id -- только видео этого автора (канал); subscriber_id -- только каналов,
    на которые подписан этот пользователь (лента «Подписки»).
    """
    query = select(Video, User.username).join(User, User.id == Video.owner_id).where(*PUBLIC_READY)
    if q := q.strip():
        query = query.where(Video.title.ilike(f"%{escape_like(q)}%", escape="\\"))
    if owner_id is not None:
        query = query.where(Video.owner_id == owner_id)
    if subscriber_id is not None:
        channels = select(Subscription.channel_id).where(
            Subscription.subscriber_id == subscriber_id
        )
        query = query.where(Video.owner_id.in_(channels))
    rows = await session.execute(
        query.order_by(Video.created_at.desc(), Video.id.desc()).limit(limit).offset(offset)
    )
    return [(video, username) for video, username in rows]


async def get_own_video(session: AsyncSession, user: User, video_id: int) -> Video | None:
    """Видео для управления: только владельцу, в любом статусе (иначе None -> 404)."""
    video = await session.get(Video, video_id)
    return video if video is not None and video.owner_id == user.id else None


async def list_mine(session: AsyncSession, user: User, limit: int, offset: int) -> list[Video]:
    rows = await session.scalars(
        select(Video)
        .where(Video.owner_id == user.id)
        .order_by(Video.created_at.desc(), Video.id.desc())
        .limit(limit)
        .offset(offset)
    )
    return list(rows)


async def set_visibility(session: AsyncSession, video: Video, visibility: Visibility) -> None:
    # Выданные доступы не трогаем: вернётся в private -- список снова действует.
    video.visibility = visibility.value
    await session.commit()


async def list_access(session: AsyncSession, video: Video) -> list[tuple[str, datetime]]:
    rows = await session.execute(
        select(User.username, VideoAccess.created_at)
        .join(User, User.id == VideoAccess.user_id)
        .where(VideoAccess.video_id == video.id)
        .order_by(func.lower(User.username))
    )
    return [(username, created_at) for username, created_at in rows]


async def grant_access(
    session: AsyncSession, video: Video, username: str
) -> tuple[str, datetime, bool]:
    """(имя, когда выдан, создан ли сейчас). Повторная выдача -- не ошибка."""
    target = await find_user_by_username(session, username)
    if target is None:
        raise UserNotFound
    if target.id == video.owner_id:
        raise CannotGrantSelf
    # ON CONFLICT: одновременные выдачи не упираются в первичный ключ с 500.
    created_at = await session.scalar(
        insert(VideoAccess)
        .values(video_id=video.id, user_id=target.id)
        .on_conflict_do_nothing()
        .returning(VideoAccess.created_at)
    )
    created = created_at is not None
    if created_at is None:
        created_at = await session.scalar(
            select(VideoAccess.created_at).where(
                VideoAccess.video_id == video.id, VideoAccess.user_id == target.id
            )
        )
    await session.commit()
    assert created_at is not None
    return target.username, created_at, created


async def revoke_access(session: AsyncSession, video: Video, username: str) -> None:
    """Идемпотентно: нет доступа или пользователя -- тоже успех."""
    target = await find_user_by_username(session, username)
    if target is not None:
        await session.execute(
            delete(VideoAccess).where(
                VideoAccess.video_id == video.id, VideoAccess.user_id == target.id
            )
        )
        await session.commit()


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
