"""Канал = пользователь: числа канала и подписка. Вход проверяет вызывающий."""

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Subscription, User, Video
from app.services.videos import PUBLIC_READY


class CannotSubscribeSelf(Exception):
    pass


async def subscription_state(
    session: AsyncSession, channel: User, viewer: User | None
) -> tuple[int, bool]:
    """(число подписчиков, подписан ли viewer). Только COUNT, без счётчика в users."""
    count = await session.scalar(select(func.count()).where(Subscription.channel_id == channel.id))
    subscribed = (
        viewer is not None and await session.get(Subscription, (viewer.id, channel.id)) is not None
    )
    return count or 0, subscribed


async def video_count(session: AsyncSession, channel: User) -> int:
    """Видео канала -- те же, что в его списке: только готовые публичные."""
    count = await session.scalar(
        select(func.count()).select_from(Video).where(Video.owner_id == channel.id, *PUBLIC_READY)
    )
    return count or 0


async def set_subscription(
    session: AsyncSession, channel: User, user: User, subscribed: bool
) -> None:
    """Идемпотентно: повторная подписка и отписка без подписки ничего не меняют."""
    if channel.id == user.id:
        raise CannotSubscribeSelf
    if subscribed:
        # ON CONFLICT: одновременные подписки одного пользователя не упираются в PK с 500.
        await session.execute(
            insert(Subscription)
            .values(subscriber_id=user.id, channel_id=channel.id)
            .on_conflict_do_nothing()
        )
    else:
        await session.execute(
            delete(Subscription).where(
                Subscription.subscriber_id == user.id, Subscription.channel_id == channel.id
            )
        )
    await session.commit()
