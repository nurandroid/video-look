from typing import Annotated

from fastapi import APIRouter, Cookie, Depends, HTTPException, Path, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import StreamingResponse
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import UploadFile
from starlette.types import Receive, Scope, Send

from app.api.deps import get_current_user, get_current_user_optional
from app.config import settings
from app.db.models import Comment, ReportReason, User, Video
from app.db.session import SessionLocal, get_session
from app.schemas.videos import (
    AccessIn,
    AccessOut,
    CommentIn,
    CommentOut,
    LikesOut,
    ReportIn,
    ReportOut,
    VideoIn,
    VideoOut,
    VisibilityIn,
)
from app.services import moderation, social, storage
from app.services.auth import UserNotFound
from app.services.videos import (
    CannotGrantSelf,
    RangeNotSatisfiable,
    TooLarge,
    UnsupportedType,
    create_video,
    get_own_video,
    get_visible_video,
    grant_access,
    list_access,
    list_feed,
    list_mine,
    parse_range,
    revoke_access,
    set_visibility,
)

router = APIRouter(prefix="/api/videos", tags=["videos"])

# Content-Length включает не только файл, но и multipart-обвязку: границы, заголовки частей и
# текстовые поля (title + description до ~20 КиБ в UTF-8). Без запаса файл ровно в лимит
# отклонялся бы.
ENVELOPE_SLACK = 64 * 1024

# Любое «нет» -- одинаковый 404: по ответу нельзя узнать, существует ли видео.
NOT_FOUND = "Video not found"
FILE_HEADERS = {"X-Content-Type-Options": "nosniff", "Cache-Control": "private"}
# Столбец id -- int4: за пределами диапазона видео быть не может, а asyncpg упал бы с 500.
VideoId = Annotated[int, Path(ge=1, le=2**31 - 1)]


class ClosingStreamingResponse(StreamingResponse):
    """Закрывает итератор тела и при обрыве клиента.

    Starlette в этом случае aclose() не вызывает: поток S3 остался бы открытым
    до сборки мусора.
    """

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            aclose = getattr(self.body_iterator, "aclose", None)
            if aclose is not None:
                await aclose()


@router.post("", status_code=201, response_model=VideoOut)
async def upload_video(
    request: Request,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> VideoOut:
    max_bytes = settings.max_upload_mb * 1024 * 1024
    # Лимит проверяется по заголовку до чтения тела. FastAPI с File()/Form() читает
    # тело раньше любых проверок, поэтому multipart разбирается здесь вручную.
    length = request.headers.get("content-length", "")
    if not length:
        raise HTTPException(status_code=411, detail="Content-Length required")
    if not (length.isascii() and length.isdigit()):
        raise HTTPException(status_code=400, detail="Invalid Content-Length")
    # Длина строки проверяется до int(): у int() есть лимит на число цифр.
    if len(length) > 15 or int(length) > max_bytes + ENVELOPE_SLACK:
        raise HTTPException(status_code=413, detail="File too large")

    async with request.form(max_files=1, max_fields=10) as form:
        file = form.get("file")
        if not isinstance(file, UploadFile):
            raise RequestValidationError(
                [{"loc": ("body", "file"), "msg": "Field required", "type": "missing"}]
            )
        fields = {k: v for k, v in form.items() if k in VideoIn.model_fields}
        try:
            data = VideoIn.model_validate(fields)
        except ValidationError as exc:
            raise RequestValidationError(
                exc.errors(include_url=False, include_context=False, include_input=False)
            ) from exc
        if file.size is None:
            raise HTTPException(status_code=400, detail="Cannot determine file size")
        try:
            video = await create_video(
                session, user, data, file.file, file.filename, file.size, max_bytes
            )
        except UnsupportedType:
            raise HTTPException(status_code=415, detail="Unsupported file type") from None
        except TooLarge:
            raise HTTPException(status_code=413, detail="File too large") from None
    return VideoOut.build(video, user.username)


@router.get("", response_model=list[VideoOut])
async def feed(
    session: Annotated[AsyncSession, Depends(get_session)],
    limit: Annotated[int, Query(ge=1, le=50)] = 24,
    offset: Annotated[int, Query(ge=0, le=1_000_000)] = 0,
    # Поиск по названию; NUL отклоняем: PostgreSQL его не принимает (было бы 500).
    q: Annotated[str, Query(max_length=100, pattern=r"^[^\x00]*$")] = "",
) -> list[VideoOut]:
    return [VideoOut.build(v, name) for v, name in await list_feed(session, limit, offset, q)]


# Объявлен до /{video_id}: иначе "mine" попал бы в VideoId и дал 422.
@router.get("/mine", response_model=list[VideoOut])
async def my_videos(
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    limit: Annotated[int, Query(ge=1, le=50)] = 24,
    offset: Annotated[int, Query(ge=0, le=1_000_000)] = 0,
) -> list[VideoOut]:
    videos = await list_mine(session, user, limit, offset)
    return [VideoOut.build(video, user.username) for video in videos]


@router.get("/{video_id}", response_model=VideoOut)
async def get_video(
    video_id: VideoId,
    user: Annotated[User | None, Depends(get_current_user_optional)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> VideoOut:
    found = await get_visible_video(session, user, video_id, metadata=True)
    if found is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    return VideoOut.build(*found)


@router.patch("/{video_id}", response_model=VideoOut)
async def change_visibility(
    video_id: VideoId,
    data: VisibilityIn,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> VideoOut:
    video = await _own(session, user, video_id)
    await set_visibility(session, video, data.visibility)
    return VideoOut.build(video, user.username)


@router.get("/{video_id}/access", response_model=list[AccessOut])
async def get_access(
    video_id: VideoId,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> list[AccessOut]:
    video = await _own(session, user, video_id)
    return [AccessOut(username=u, created_at=c) for u, c in await list_access(session, video)]


@router.post("/{video_id}/access", status_code=201, response_model=AccessOut)
async def add_access(
    video_id: VideoId,
    data: AccessIn,
    response: Response,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> AccessOut:
    video = await _own(session, user, video_id)
    try:
        username, created_at, created = await grant_access(session, video, data.username)
    except UserNotFound:
        raise HTTPException(status_code=404, detail="User not found") from None
    except CannotGrantSelf:
        raise HTTPException(status_code=400, detail="Cannot grant access to yourself") from None
    if not created:
        response.status_code = 200
    return AccessOut(username=username, created_at=created_at)


@router.delete("/{video_id}/access/{username}", status_code=204)
async def remove_access(
    video_id: VideoId,
    username: str,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> None:
    video = await _own(session, user, video_id)
    await revoke_access(session, video, username)


@router.get("/{video_id}/stream")
async def stream_video(
    video_id: VideoId,
    request: Request,
    access_token: Annotated[str | None, Cookie()] = None,
) -> StreamingResponse:
    video = await _playable(video_id, access_token)
    size = await storage.object_size(video.storage_key)
    headers = {"Accept-Ranges": "bytes", **FILE_HEADERS}
    try:
        byte_range = parse_range(request.headers.get("range"), size)
    except RangeNotSatisfiable:
        raise HTTPException(
            status_code=416,
            detail="Range not satisfiable",
            headers={"Content-Range": f"bytes */{size}", **headers},
        ) from None
    if byte_range is None:
        status, length = 200, size
    else:
        start, end = byte_range
        status, length = 206, end - start + 1
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    headers["Content-Length"] = str(length)
    return ClosingStreamingResponse(
        storage.stream_object(video.storage_key, byte_range),
        status_code=status,
        headers=headers,
        media_type="video/mp4",
    )


@router.get("/{video_id}/thumbnail")
async def thumbnail(
    video_id: VideoId,
    access_token: Annotated[str | None, Cookie()] = None,
) -> StreamingResponse:
    video = await _playable(video_id, access_token)
    if video.thumbnail_key is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    return ClosingStreamingResponse(
        storage.stream_object(video.thumbnail_key, None),
        headers=FILE_HEADERS,
        media_type="image/jpeg",
    )


@router.get("/{video_id}/likes", response_model=LikesOut)
async def get_likes(
    video_id: VideoId,
    user: Annotated[User | None, Depends(get_current_user_optional)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> LikesOut:
    await _watchable(session, user, video_id)
    return await _likes(session, video_id, user)


@router.put("/{video_id}/like", response_model=LikesOut)
async def like(
    video_id: VideoId,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> LikesOut:
    await _watchable(session, user, video_id)
    await social.set_like(session, video_id, user, liked=True)
    return await _likes(session, video_id, user)


@router.delete("/{video_id}/like", response_model=LikesOut)
async def unlike(
    video_id: VideoId,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> LikesOut:
    await _watchable(session, user, video_id)
    await social.set_like(session, video_id, user, liked=False)
    return await _likes(session, video_id, user)


@router.get("/{video_id}/comments", response_model=list[CommentOut])
async def get_comments(
    video_id: VideoId,
    user: Annotated[User | None, Depends(get_current_user_optional)],
    session: Annotated[AsyncSession, Depends(get_session)],
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    offset: Annotated[int, Query(ge=0, le=1_000_000)] = 0,
) -> list[CommentOut]:
    await _watchable(session, user, video_id)
    rows = await social.list_comments(session, video_id, limit, offset)
    return [_comment_out(comment, username) for comment, username in rows]


@router.post("/{video_id}/comments", status_code=201, response_model=CommentOut)
async def add_comment(
    video_id: VideoId,
    data: CommentIn,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> CommentOut:
    await _watchable(session, user, video_id)
    comment = await social.add_comment(session, video_id, user, data.text)
    return _comment_out(comment, user.username)


@router.post("/{video_id}/reports", status_code=201, response_model=ReportOut)
async def report(
    video_id: VideoId,
    data: ReportIn,
    response: Response,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> ReportOut:
    video = await _watchable(session, user, video_id)
    if video.owner_id == user.id:
        raise HTTPException(status_code=400, detail="Cannot report your own video")
    try:
        found, created = await moderation.report_video(
            session, video_id, user, data.reason, data.details
        )
    except moderation.NotReady:
        # Скрытое видит только модератор; для жалобы правило как у зрителя -- 404.
        raise HTTPException(status_code=404, detail=NOT_FOUND) from None
    if not created:
        response.status_code = 200
    return ReportOut(
        id=found.id,
        reason=ReportReason(found.reason),
        status=found.status,
        created_at=found.created_at,
    )


async def _likes(session: AsyncSession, video_id: int, user: User | None) -> LikesOut:
    count, liked = await social.like_state(session, video_id, user)
    return LikesOut(count=count, liked=liked)


def _comment_out(comment: Comment, username: str) -> CommentOut:
    return CommentOut(
        id=comment.id, username=username, text=comment.text, created_at=comment.created_at
    )


async def _own(session: AsyncSession, user: User, video_id: int) -> Video:
    video = await get_own_video(session, user, video_id)
    if video is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    return video


async def _playable(video_id: int, access_token: str | None) -> Video:
    # Своя сессия вместо Depends(get_session): зависимость (и сессия внутри
    # get_current_user_optional) закрылась бы только после отдачи всего файла и
    # держала бы соединение из пула весь просмотр.
    async with SessionLocal() as session:
        user = await get_current_user_optional(session, access_token)
        return await _watchable(session, user, video_id)


async def _watchable(session: AsyncSession, user: User | None, video_id: int) -> Video:
    """Общее правило просмотра (без исключения «метаданные владельцу»), иначе 404.

    Через него идут файл, превью, лайки и комментарии: кто не может смотреть,
    тот не видит и не меняет ничего из этого.
    """
    found = await get_visible_video(session, user, video_id)
    if found is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    return found[0]
