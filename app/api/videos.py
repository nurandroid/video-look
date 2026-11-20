from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import UploadFile

from app.api.deps import get_current_user
from app.config import settings
from app.db.models import User, Video
from app.db.session import get_session
from app.schemas.videos import VideoIn, VideoOut
from app.services.videos import TooLarge, UnsupportedType, create_video, get_visible_video

router = APIRouter(prefix="/api/videos", tags=["videos"])

# Content-Length включает не только файл, но и multipart-обвязку: границы, заголовки частей и
# текстовые поля (title + description до ~20 КиБ в UTF-8). Без запаса файл ровно в лимит
# отклонялся бы.
ENVELOPE_SLACK = 64 * 1024


@router.post("", status_code=201, response_model=VideoOut)
async def upload_video(
    request: Request,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Video:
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
            return await create_video(
                session, user, data, file.file, file.filename, file.size, max_bytes
            )
        except UnsupportedType:
            raise HTTPException(status_code=415, detail="Unsupported file type") from None
        except TooLarge:
            raise HTTPException(status_code=413, detail="File too large") from None


@router.get("/{video_id}", response_model=VideoOut)
async def get_video(
    video_id: int,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Video:
    video = await get_visible_video(session, user, video_id)
    if video is None:
        raise HTTPException(status_code=404, detail="Video not found")
    return video
