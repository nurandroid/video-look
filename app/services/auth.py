import asyncio
import math
import time
from datetime import UTC, datetime, timedelta

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db.models import Role, User

ALGORITHM = "HS256"
TOKEN_TTL = timedelta(days=7)


class UsernameTaken(Exception):
    pass


class UserNotFound(Exception):
    pass


class CannotDemoteSelf(Exception):
    pass


class TooManyLoginAttempts(Exception):
    def __init__(self, retry_after: int) -> None:
        self.retry_after = retry_after


LOGIN_MAX_FAILURES = 10
LOGIN_WINDOW_S = 15 * 60
_clock = time.monotonic
# IP -> время попыток входа за окно. В памяти процесса: при нескольких процессах лимит
# был бы на процесс (принятое ограничение, docs/architecture.md).
_login_attempts: dict[str, list[float]] = {}


def start_login_attempt(ip: str) -> float:
    """Засчитывает попытку заранее, до проверки пароля: иначе параллельные запросы
    успели бы пройти проверку лимита раньше, чем записалась хотя бы одна неудача.
    Возвращает время попытки, чтобы при успехе убрать именно её."""
    now = _clock()
    for key in list(_login_attempts):
        recent = [t for t in _login_attempts[key] if now - t < LOGIN_WINDOW_S]
        if recent:
            _login_attempts[key] = recent
        else:
            del _login_attempts[key]
    attempts = _login_attempts.setdefault(ip, [])
    if len(attempts) >= LOGIN_MAX_FAILURES:
        raise TooManyLoginAttempts(max(1, math.ceil(attempts[0] + LOGIN_WINDOW_S - now)))
    attempts.append(now)
    return now


def forget_login_attempt(ip: str, at: float) -> None:
    """Успешный вход не засчитывается, но накопленные неудачи не сбрасывает: иначе вход
    в свою учётку обнулял бы счётчик подбора чужого пароля."""
    attempts = _login_attempts.get(ip, [])
    if at in attempts:
        attempts.remove(at)


_hasher = PasswordHasher()
# Для неизвестного пользователя проверяем пароль по этому хешу: время ответа не выдаёт,
# существует ли username.
_DUMMY_HASH = _hasher.hash("dummy-password")


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except (VerifyMismatchError, InvalidHashError):
        return False


def create_token(user_id: int) -> str:
    exp = datetime.now(UTC) + TOKEN_TTL
    return jwt.encode({"sub": str(user_id), "exp": exp}, settings.jwt_secret, algorithm=ALGORITHM)


def decode_token(token: str) -> int | None:
    try:
        payload = jwt.decode(
            token,
            settings.jwt_secret,
            algorithms=[ALGORITHM],
            options={"require": ["exp", "sub"]},
        )
        return int(payload["sub"])
    except (jwt.PyJWTError, ValueError):
        return None


async def find_user_by_username(session: AsyncSession, username: str) -> User | None:
    """Без учёта регистра, по индексу lower(username)."""
    if "\x00" in username:
        # PostgreSQL не принимает NUL в тексте (было бы 500), а такого имени быть не может.
        return None
    return await session.scalar(select(User).where(func.lower(User.username) == username.lower()))


async def authenticate(session: AsyncSession, username: str, password: str) -> User | None:
    user = await find_user_by_username(session, username)
    if user is None:
        await asyncio.to_thread(verify_password, password, _DUMMY_HASH)
        return None
    ok = await asyncio.to_thread(verify_password, password, user.password_hash)
    return user if ok else None


async def register_user(session: AsyncSession, username: str, password: str) -> User:
    user = User(username=username, password_hash=await asyncio.to_thread(hash_password, password))
    session.add(user)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise UsernameTaken from None
    return user


async def change_role(session: AsyncSession, actor: User, user_id: int, role: Role) -> User:
    if user_id == actor.id and role != Role.admin:
        raise CannotDemoteSelf
    user = await session.get(User, user_id)
    if user is None:
        raise UserNotFound
    user.role = role.value
    await session.commit()
    return user
