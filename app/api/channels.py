from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, get_current_user_optional
from app.db.models import User
from app.db.session import get_session
from app.schemas.channels import ChannelOut, SubscriptionOut
from app.schemas.videos import VideoOut
from app.services.auth import find_user_by_username
from app.services.channels import (
    CannotSubscribeSelf,
    set_subscription,
    subscription_state,
    video_count,
)
from app.services.videos import list_feed

router = APIRouter(tags=["channels"])

CHANNEL_NOT_FOUND = "Channel not found"
# Шире, чем при регистрации (3-30): короткое имя -- честный 404, а не 422.
ChannelName = Annotated[str, Path(pattern=r"^[A-Za-z0-9_]{1,30}$")]
Session = Annotated[AsyncSession, Depends(get_session)]
Limit = Annotated[int, Query(ge=1, le=50)]
Offset = Annotated[int, Query(ge=0, le=1_000_000)]


async def _channel(session: AsyncSession, username: str) -> User:
    channel = await find_user_by_username(session, username)
    if channel is None:
        raise HTTPException(status_code=404, detail=CHANNEL_NOT_FOUND)
    return channel


@router.get("/api/channels/{username}", response_model=ChannelOut)
async def get_channel(
    username: ChannelName,
    viewer: Annotated[User | None, Depends(get_current_user_optional)],
    session: Session,
) -> ChannelOut:
    channel = await _channel(session, username)
    count, subscribed = await subscription_state(session, channel, viewer)
    return ChannelOut(
        username=channel.username,
        created_at=channel.created_at,
        subscriber_count=count,
        subscribed=subscribed,
        video_count=await video_count(session, channel),
    )


@router.get("/api/channels/{username}/videos", response_model=list[VideoOut])
async def channel_videos(
    username: ChannelName, session: Session, limit: Limit = 24, offset: Offset = 0
) -> list[VideoOut]:
    channel = await _channel(session, username)
    rows = await list_feed(session, limit, offset, owner_id=channel.id)
    return [VideoOut.build(video, name) for video, name in rows]


@router.put("/api/channels/{username}/subscription", response_model=SubscriptionOut)
async def subscribe(
    username: ChannelName, user: Annotated[User, Depends(get_current_user)], session: Session
) -> SubscriptionOut:
    return await _set(session, username, user, subscribed=True)


@router.delete("/api/channels/{username}/subscription", response_model=SubscriptionOut)
async def unsubscribe(
    username: ChannelName, user: Annotated[User, Depends(get_current_user)], session: Session
) -> SubscriptionOut:
    return await _set(session, username, user, subscribed=False)


@router.get("/api/subscriptions/videos", response_model=list[VideoOut])
async def subscriptions_feed(
    user: Annotated[User, Depends(get_current_user)],
    session: Session,
    limit: Limit = 24,
    offset: Offset = 0,
) -> list[VideoOut]:
    rows = await list_feed(session, limit, offset, subscriber_id=user.id)
    return [VideoOut.build(video, name) for video, name in rows]


async def _set(
    session: AsyncSession, username: str, user: User, subscribed: bool
) -> SubscriptionOut:
    channel = await _channel(session, username)
    try:
        await set_subscription(session, channel, user, subscribed)
    except CannotSubscribeSelf:
        raise HTTPException(status_code=400, detail="Cannot subscribe to yourself") from None
    count, now = await subscription_state(session, channel, user)
    return SubscriptionOut(subscriber_count=count, subscribed=now)
