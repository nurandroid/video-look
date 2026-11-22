from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import COOKIE_NAME, get_current_user
from app.config import settings
from app.db.models import User
from app.db.session import get_session
from app.schemas.auth import Credentials, RegisterIn, UserOut
from app.services.auth import (
    TOKEN_TTL,
    TooManyLoginAttempts,
    UsernameTaken,
    authenticate,
    create_token,
    forget_login_attempt,
    register_user,
    start_login_attempt,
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
    data: Credentials,
    request: Request,
    response: Response,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> User:
    # X-Forwarded-For не читаем: прокси перед приложением нет, заголовок подделывается.
    ip = request.client.host if request.client else ""
    try:
        attempt = start_login_attempt(ip)
    except TooManyLoginAttempts as exc:
        raise HTTPException(
            status_code=429,
            detail="Too many login attempts",
            headers={"Retry-After": str(exc.retry_after)},
        ) from None
    user = await authenticate(session, data.username, data.password)
    if user is None:
        raise HTTPException(status_code=401, detail="Invalid username or password")
    forget_login_attempt(ip, attempt)
    _set_cookie(response, user.id)
    return user


@router.post("/logout", status_code=204)
async def logout(request: Request, response: Response) -> None:
    # Cookie SameSite=Lax не уходит в POST с чужого сайта: без этой проверки чужая форма
    # стирала бы сессию ответом с Set-Cookie.
    if COOKIE_NAME in request.cookies:
        response.delete_cookie(
            COOKIE_NAME, httponly=True, samesite="lax", secure=settings.cookie_secure
        )


@router.get("/me", response_model=UserOut)
async def me(user: Annotated[User, Depends(get_current_user)]) -> User:
    return user
