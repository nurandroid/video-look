from collections.abc import Callable, Coroutine
from typing import Annotated, Any

from fastapi import Cookie, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Role, User
from app.db.session import get_session
from app.services.auth import decode_token

COOKIE_NAME = "access_token"


async def get_current_user_optional(
    session: Annotated[AsyncSession, Depends(get_session)],
    access_token: Annotated[str | None, Cookie()] = None,
) -> User | None:
    """Аноним (None) без cookie, с невалидным токеном или для удалённого пользователя."""
    user_id = decode_token(access_token) if access_token else None
    return await session.get(User, user_id) if user_id is not None else None


async def get_current_user(
    user: Annotated[User | None, Depends(get_current_user_optional)],
) -> User:
    if user is None:
        raise HTTPException(status_code=401, detail="Not authenticated")
    return user


def require_role(*roles: Role) -> Callable[..., Coroutine[Any, Any, User]]:
    async def checker(user: Annotated[User, Depends(get_current_user)]) -> User:
        if user.role not in roles:
            raise HTTPException(status_code=403, detail="Forbidden")
        return user

    return checker
