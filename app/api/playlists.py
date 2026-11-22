from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.channels import ChannelName, _channel
from app.api.deps import get_current_user
from app.api.videos import NOT_FOUND as VIDEO_NOT_FOUND
from app.api.videos import VideoId
from app.db.models import Playlist, User, VideoStatus
from app.db.session import get_session
from app.schemas.playlists import ChannelPlaylistOut, MinePlaylistOut, PlaylistIn, PlaylistOut
from app.schemas.videos import VideoOut, thumbnail_url
from app.services import playlists

router = APIRouter(tags=["playlists"])

NOT_FOUND = "Playlist not found"
PlaylistId = Annotated[int, Path(ge=1, le=2**31 - 1)]
CurrentUser = Annotated[User, Depends(get_current_user)]
Session = Annotated[AsyncSession, Depends(get_session)]
Limit = Annotated[int, Query(ge=1, le=50)]
Offset = Annotated[int, Query(ge=0, le=1_000_000)]


async def _out(session: AsyncSession, playlist: Playlist, owner: str) -> PlaylistOut:
    count, _ = (await playlists.summaries(session, [playlist.id]))[playlist.id]
    return PlaylistOut(
        id=playlist.id,
        title=playlist.title,
        owner_username=owner,
        video_count=count,
        created_at=playlist.created_at,
    )


async def _own(session: AsyncSession, user: User, playlist_id: int) -> Playlist:
    # Чужой и несуществующий -- одинаковый 404: по ответу не узнать, чей плейлист.
    playlist = await playlists.get_own(session, user, playlist_id)
    if playlist is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    return playlist


@router.post("/api/playlists", status_code=201, response_model=PlaylistOut)
async def create_playlist(data: PlaylistIn, user: CurrentUser, session: Session) -> PlaylistOut:
    playlist = await playlists.create(session, user, data.title)
    return await _out(session, playlist, user.username)


@router.get("/api/channels/{username}/playlists", response_model=list[ChannelPlaylistOut])
async def channel_playlists(
    username: ChannelName, session: Session, limit: Limit = 24, offset: Offset = 0
) -> list[ChannelPlaylistOut]:
    channel = await _channel(session, username)
    found = await playlists.list_channel(session, channel, limit, offset)
    summary = await playlists.summaries(session, [p.id for p in found])
    return [
        ChannelPlaylistOut(
            id=p.id,
            title=p.title,
            video_count=summary[p.id][0],
            thumbnail_url=thumbnail_url(cover, VideoStatus.ready)
            if (cover := summary[p.id][1])
            else None,
            created_at=p.created_at,
        )
        for p in found
    ]


# Объявлен до /{playlist_id}: иначе "mine" попал бы в PlaylistId и дал 422.
@router.get("/api/playlists/mine", response_model=list[MinePlaylistOut])
async def my_playlists(
    video_id: Annotated[int, Query(ge=1, le=2**31 - 1)], user: CurrentUser, session: Session
) -> list[MinePlaylistOut]:
    rows = await playlists.list_mine(session, user, video_id)
    return [MinePlaylistOut(id=p.id, title=p.title, contains=has) for p, has in rows]


@router.get("/api/playlists/{playlist_id}", response_model=PlaylistOut)
async def get_playlist(playlist_id: PlaylistId, session: Session) -> PlaylistOut:
    found = await playlists.get(session, playlist_id)
    if found is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    return await _out(session, *found)


@router.get("/api/playlists/{playlist_id}/videos", response_model=list[VideoOut])
async def playlist_videos(
    playlist_id: PlaylistId, session: Session, limit: Limit = 24, offset: Offset = 0
) -> list[VideoOut]:
    if await session.get(Playlist, playlist_id) is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    rows = await playlists.list_videos(session, playlist_id, limit, offset)
    return [VideoOut.build(video, name) for video, name in rows]


@router.patch("/api/playlists/{playlist_id}", response_model=PlaylistOut)
async def rename_playlist(
    playlist_id: PlaylistId, data: PlaylistIn, user: CurrentUser, session: Session
) -> PlaylistOut:
    playlist = await _own(session, user, playlist_id)
    await playlists.rename(session, playlist, data.title)
    return await _out(session, playlist, user.username)


@router.delete("/api/playlists/{playlist_id}", status_code=204)
async def delete_playlist(playlist_id: PlaylistId, user: CurrentUser, session: Session) -> None:
    await playlists.remove(session, await _own(session, user, playlist_id))


@router.put("/api/playlists/{playlist_id}/videos/{video_id}", status_code=204)
async def add_video(
    playlist_id: PlaylistId, video_id: VideoId, user: CurrentUser, session: Session
) -> None:
    playlist = await _own(session, user, playlist_id)
    try:
        await playlists.add_video(session, playlist, video_id)
    except playlists.VideoNotAllowed:
        raise HTTPException(status_code=404, detail=VIDEO_NOT_FOUND) from None


@router.delete("/api/playlists/{playlist_id}/videos/{video_id}", status_code=204)
async def remove_video(
    playlist_id: PlaylistId, video_id: VideoId, user: CurrentUser, session: Session
) -> None:
    await playlists.remove_video(session, await _own(session, user, playlist_id), video_id)
