from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, Field, StringConstraints, field_validator

from app.db.models import ReportReason, Video, VideoStatus, Visibility


class VideoIn(BaseModel):
    title: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=5000)
    visibility: Visibility = Visibility.private

    @field_validator("title", "description")
    @classmethod
    def no_nul(cls, value: str) -> str:
        # PostgreSQL не хранит NUL в тексте: без проверки клиент получил бы 500.
        if "\x00" in value:
            raise ValueError("NUL character is not allowed")
        return value


class LikesOut(BaseModel):
    count: int
    liked: bool


class CommentIn(BaseModel):
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]

    @field_validator("text")
    @classmethod
    def no_nul(cls, value: str) -> str:
        # PostgreSQL не хранит NUL в тексте: без проверки клиент получил бы 500.
        if "\x00" in value:
            raise ValueError("NUL character is not allowed")
        return value


class ReportIn(BaseModel):
    reason: ReportReason
    details: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] = ""

    @field_validator("details")
    @classmethod
    def no_nul(cls, value: str) -> str:
        # PostgreSQL не хранит NUL в тексте: без проверки клиент получил бы 500.
        if "\x00" in value:
            raise ValueError("NUL character is not allowed")
        return value


class ReportOut(BaseModel):
    id: int
    reason: ReportReason
    status: str
    created_at: datetime


class CommentOut(BaseModel):
    id: int
    username: str
    text: str
    created_at: datetime


class VisibilityIn(BaseModel):
    visibility: Visibility


class AccessIn(BaseModel):
    username: str = Field(min_length=1, max_length=30)


class AccessOut(BaseModel):
    username: str
    created_at: datetime


class VideoOut(BaseModel):
    id: int
    owner_id: int
    owner_username: str
    title: str
    description: str
    visibility: Visibility
    status: VideoStatus
    size_bytes: int
    duration_s: float | None
    created_at: datetime
    stream_url: str
    thumbnail_url: str | None

    @classmethod
    def build(cls, video: Video, owner_username: str) -> "VideoOut":
        # Ключи S3 (storage_key, thumbnail_key) наружу не отдаются: только адреса API.
        return cls(
            id=video.id,
            owner_id=video.owner_id,
            owner_username=owner_username,
            title=video.title,
            description=video.description,
            visibility=Visibility(video.visibility),
            status=VideoStatus(video.status),
            size_bytes=video.size_bytes,
            duration_s=video.duration_s,
            created_at=video.created_at,
            stream_url=f"/api/videos/{video.id}/stream",
            # Превью отдаётся только у готового: у скрытого /thumbnail -> 404 (битая картинка).
            thumbnail_url=thumbnail_url(video, VideoStatus.ready),
        )


def thumbnail_url(video: Video, *statuses: VideoStatus) -> str | None:
    """Адрес превью, если оно есть и статус видео из statuses, иначе None."""
    if video.thumbnail_key and video.status in statuses:
        return f"/api/videos/{video.id}/thumbnail"
    return None
