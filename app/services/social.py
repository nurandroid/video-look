"""Лайки и комментарии. Права проверяет вызывающий через get_visible_video."""

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Comment, Like, User


async def like_state(session: AsyncSession, video_id: int, user: User | None) -> tuple[int, bool]:
    """(число лайков, лайкнул ли пользователь). Только COUNT, без счётчика в videos."""
    count = await session.scalar(select(func.count()).where(Like.video_id == video_id))
    liked = user is not None and (await session.get(Like, (video_id, user.id))) is not None
    return count or 0, liked


async def set_like(session: AsyncSession, video_id: int, user: User, liked: bool) -> None:
    """Идемпотентно: повторный лайк и снятие несуществующего ничего не меняют."""
    if liked:
        # ON CONFLICT: одновременные лайки одного пользователя не упираются в PK с 500.
        await session.execute(
            insert(Like).values(video_id=video_id, user_id=user.id).on_conflict_do_nothing()
        )
    else:
        await session.execute(
            delete(Like).where(Like.video_id == video_id, Like.user_id == user.id)
        )
    await session.commit()


async def list_comments(
    session: AsyncSession, video_id: int, limit: int, offset: int
) -> list[tuple[Comment, str]]:
    rows = await session.execute(
        select(Comment, User.username)
        .join(User, User.id == Comment.user_id)
        .where(Comment.video_id == video_id)
        .order_by(Comment.created_at.desc(), Comment.id.desc())
        .limit(limit)
        .offset(offset)
    )
    return [(comment, username) for comment, username in rows]


async def add_comment(session: AsyncSession, video_id: int, user: User, text: str) -> Comment:
    comment = Comment(video_id=video_id, user_id=user.id, text=text)
    session.add(comment)
    await session.commit()
    return comment
