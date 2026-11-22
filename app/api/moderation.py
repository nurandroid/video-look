from collections.abc import Coroutine
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_role
from app.api.videos import NOT_FOUND, VideoId
from app.db.models import ReportReason, Role, User
from app.db.session import get_session
from app.schemas.moderation import ModerationReportOut, ModerationVideoOut
from app.services import moderation

router = APIRouter(prefix="/api/moderation", tags=["moderation"])

# Роль проверяется зависимостью до любой работы с видео: 401/403 ничего о нём не говорят.
Moderator = Annotated[User, Depends(require_role(Role.moderator, Role.admin))]
Session = Annotated[AsyncSession, Depends(get_session)]
Limit = Annotated[int, Query(ge=1, le=50)]
Offset = Annotated[int, Query(ge=0, le=1_000_000)]


@router.get("/queue", response_model=list[ModerationVideoOut])
async def queue(
    _: Moderator, session: Session, limit: Limit = 20, offset: Offset = 0
) -> list[ModerationVideoOut]:
    return [
        ModerationVideoOut.build(
            video,
            owner,
            [
                ModerationReportOut(
                    reporter_username=name,
                    reason=ReportReason(report.reason),
                    details=report.details,
                    created_at=report.created_at,
                )
                for report, name in reports
            ],
        )
        for video, owner, reports in await moderation.list_queue(session, limit, offset)
    ]


@router.get("/hidden", response_model=list[ModerationVideoOut])
async def hidden(
    _: Moderator, session: Session, limit: Limit = 20, offset: Offset = 0
) -> list[ModerationVideoOut]:
    rows = await moderation.list_hidden(session, limit, offset)
    return [ModerationVideoOut.build(video, owner) for video, owner in rows]


@router.post("/videos/{video_id}/hide", status_code=204)
async def hide(video_id: VideoId, user: Moderator, session: Session) -> None:
    await _act(moderation.hide(session, video_id, user))


@router.post("/videos/{video_id}/dismiss", status_code=204)
async def dismiss(video_id: VideoId, user: Moderator, session: Session) -> None:
    await _act(moderation.dismiss(session, video_id, user))


@router.post("/videos/{video_id}/unhide", status_code=204)
async def unhide(video_id: VideoId, _: Moderator, session: Session) -> None:
    await _act(moderation.unhide(session, video_id))


async def _act(action: Coroutine[Any, Any, None]) -> None:
    try:
        await action
    except moderation.VideoMissing:
        raise HTTPException(status_code=404, detail=NOT_FOUND) from None
    except moderation.NotReady:
        raise HTTPException(status_code=409, detail="Wrong video status") from None
    except moderation.NoOpenReports:
        raise HTTPException(status_code=409, detail="No open reports") from None
