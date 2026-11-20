from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import COOKIE_NAME, get_current_user
from app.config import settings
from app.db.models import User
from app.db.session import get_session
from app.schemas.auth import Credentials, RegisterIn, UserOut
from app.services.auth import (
    TOKEN_TTL,
    UsernameTaken,
    authenticate,
    create_token,
    register_user,
)

router = APIRouter(prefix="/api/auth", tags=["auth"])


def _set_cookie(response: Response, user_id: int) -> None:
    response.set_cookie(
        COOKIE_NAME,
        create_token(user_id),
        max_age=int(TOKEN_TTL.total_seconds()),
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
    )


@router.post("/register", status_code=201, response_model=UserOut)
async def register(
    data: RegisterIn, response: Response, session: Annotated[AsyncSession, Depends(get_session)]
) -> User:
    try:
        user = await register_user(session, data.username, data.password)
    except UsernameTaken:
        raise HTTPException(status_code=409, detail="Username already taken") from None
    _set_cookie(response, user.id)
    return user


@router.post("/login", response_model=UserOut)
async def login(
    data: Credentials, response: Response, session: Annotated[AsyncSession, Depends(get_session)]
) -> User:
    user = await authenticate(session, data.username, data.password)
    if user is None:
        raise HTTPException(status_code=401, detail="Invalid username or password")
    _set_cookie(response, user.id)
    return user


@router.post("/logout", status_code=204)
async def logout(response: Response) -> None:
    response.delete_cookie(
        COOKIE_NAME, httponly=True, samesite="lax", secure=settings.cookie_secure
    )


@router.get("/me", response_model=UserOut)
async def me(user: Annotated[User, Depends(get_current_user)]) -> User:
    return user
