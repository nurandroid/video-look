from datetime import datetime

from pydantic import BaseModel

from app.db.models import ReportReason, Video, VideoStatus, Visibility
from app.schemas.videos import thumbnail_url


class ModerationReportOut(BaseModel):
    reporter_username: str
    reason: ReportReason
    details: str
    created_at: datetime


class ModerationVideoOut(BaseModel):
    id: int
    title: str
    owner_username: str
    status: VideoStatus
    visibility: Visibility
    # Модератор видит превью и скрытого видео (оно ему доступно по get_visible_video).
    thumbnail_url: str | None
    duration_s: float | None
    reports: list[ModerationReportOut] = []

    @classmethod
    def build(
        cls, video: Video, owner_username: str, reports: list[ModerationReportOut] | None = None
    ) -> "ModerationVideoOut":
        return cls(
            id=video.id,
            title=video.title,
            owner_username=owner_username,
            status=VideoStatus(video.status),
            visibility=Visibility(video.visibility),
            thumbnail_url=thumbnail_url(video, VideoStatus.ready, VideoStatus.hidden),
            duration_s=video.duration_s,
            reports=reports or [],
        )
