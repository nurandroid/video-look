"""Плейлисты. Все публичные; управляет только владелец (проверяет вызывающий через get_own).

Видимость видео в плейлисте -- то же PUBLIC_READY, что у ленты и канала, для всех,
включая владельца: видео, ставшее приватным или скрытым, пропадает из списка,
счётчика и обложки, а не открывается через плейлист.
"""

from sqlalchemy import delete, exists, func, select
from sqlalchemy.dialects.postgresql import distinct_on, insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import ColumnElement

from app.db.models import Playlist, PlaylistVideo, User, Video
from app.services.videos import PUBLIC_READY


class VideoNotAllowed(Exception):
    """Видео нет или оно не готовое публичное (404 Video not found)."""


def _visible(*playlist_ids: int) -> tuple[ColumnElement[bool], ...]:
    """Условие «видимое видео плейлиста» для запросов от PlaylistVideo с JOIN videos."""
    return (PlaylistVideo.playlist_id.in_(playlist_ids), *PUBLIC_READY)


async def create(session: AsyncSession, owner: User, title: str) -> Playlist:
    playlist = Playlist(owner_id=owner.id, title=title)
    session.add(playlist)
    await session.commit()
    await session.refresh(playlist)  # created_at из БД
    return playlist


async def get(session: AsyncSession, playlist_id: int) -> tuple[Playlist, str] | None:
    row = (
        await session.execute(
            select(Playlist, User.username)
            .join(User, User.id == Playlist.owner_id)
            .where(Playlist.id == playlist_id)
        )
    ).one_or_none()
    return (row[0], row[1]) if row else None


async def get_own(session: AsyncSession, user: User, playlist_id: int) -> Playlist | None:
    """Плейлист для управления: только владельцу, иначе None (тот же 404, что у несуществующего)."""
    playlist = await session.get(Playlist, playlist_id)
    return playlist if playlist is not None and playlist.owner_id == user.id else None


async def summaries(
    session: AsyncSession, playlist_ids: list[int]
) -> dict[int, tuple[int, Video | None]]:
    """{плейлист: (число видимых видео, первое видимое видео для обложки)}."""
    if not playlist_ids:
        return {}
    counts = await session.execute(
        select(PlaylistVideo.playlist_id, func.count())
        .join(Video, Video.id == PlaylistVideo.video_id)
        .where(*_visible(*playlist_ids))
        .group_by(PlaylistVideo.playlist_id)
    )
    first = await session.execute(
        select(PlaylistVideo.playlist_id, Video)
        .join(Video, Video.id == PlaylistVideo.video_id)
        .where(*_visible(*playlist_ids))
        .order_by(PlaylistVideo.playlist_id, PlaylistVideo.added_at, PlaylistVideo.video_id)
        .ext(distinct_on(PlaylistVideo.playlist_id))
    )
    covers = {playlist_id: video for playlist_id, video in first}
    result: dict[int, tuple[int, Video | None]] = {pid: (0, None) for pid in playlist_ids}
    for playlist_id, count in counts:
        result[playlist_id] = (count, covers.get(playlist_id))
    return result


async def list_videos(
    session: AsyncSession, playlist_id: int, limit: int, offset: int
) -> list[tuple[Video, str]]:
    """Видимые видео плейлиста по времени добавления: сначала давно добавленные."""
    rows = await session.execute(
        select(Video, User.username)
        .join(PlaylistVideo, PlaylistVideo.video_id == Video.id)
        .join(User, User.id == Video.owner_id)
        .where(*_visible(playlist_id))
        .order_by(PlaylistVideo.added_at, PlaylistVideo.video_id)
        .limit(limit)
        .offset(offset)
    )
    return [(video, username) for video, username in rows]


async def list_channel(
    session: AsyncSession, owner: User, limit: int, offset: int
) -> list[Playlist]:
    rows = await session.scalars(
        select(Playlist)
        .where(Playlist.owner_id == owner.id)
        .order_by(Playlist.created_at.desc(), Playlist.id.desc())
        .limit(limit)
        .offset(offset)
    )
    return list(rows)


async def list_mine(
    session: AsyncSession, user: User, video_id: int
) -> list[tuple[Playlist, bool]]:
    """Свои плейлисты (новые сверху, до 50) и есть ли в каждом это видео."""
    contains = exists().where(
        PlaylistVideo.playlist_id == Playlist.id, PlaylistVideo.video_id == video_id
    )
    rows = await session.execute(
        select(Playlist, contains)
        .where(Playlist.owner_id == user.id)
        .order_by(Playlist.created_at.desc(), Playlist.id.desc())
        .limit(50)
    )
    return [(playlist, bool(has)) for playlist, has in rows]


async def rename(session: AsyncSession, playlist: Playlist, title: str) -> None:
    playlist.title = title
    await session.commit()


async def remove(session: AsyncSession, playlist: Playlist) -> None:
    await session.delete(playlist)
    await session.commit()


async def add_video(session: AsyncSession, playlist: Playlist, video_id: int) -> None:
    """Идемпотентно. Добавить можно только готовое публичное видео любого автора."""
    allowed = await session.scalar(select(Video.id).where(Video.id == video_id, *PUBLIC_READY))
    if allowed is None:
        raise VideoNotAllowed
    # ON CONFLICT: одновременные добавления одного видео не упираются в PK с 500.
    await session.execute(
        insert(PlaylistVideo)
        .values(playlist_id=playlist.id, video_id=video_id)
        .on_conflict_do_nothing()
    )
    await session.commit()


async def remove_video(session: AsyncSession, playlist: Playlist, video_id: int) -> None:
    """Идемпотентно: отсутствующее видео -- тоже успех."""
    await session.execute(
        delete(PlaylistVideo).where(
            PlaylistVideo.playlist_id == playlist.id, PlaylistVideo.video_id == video_id
        )
    )
    await session.commit()
