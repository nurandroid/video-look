import asyncio
import os
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import asyncpg
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy.engine import make_url

TEST_DATABASE_URL = os.environ.setdefault(
    "TEST_DATABASE_URL", "postgresql+asyncpg://videolook:videolook@127.0.0.1:5433/videolook_test"
)
# Приложение и Alembic берут DATABASE_URL: в тестах это всегда тестовая БД.
os.environ["DATABASE_URL"] = TEST_DATABASE_URL
os.environ.setdefault("S3_ENDPOINT", "http://localhost:9000")
os.environ.setdefault("S3_ACCESS_KEY", "test")
os.environ.setdefault("S3_SECRET_KEY", "test")
os.environ.setdefault("JWT_SECRET", "test-secret-test-secret-test-secret-0123")

ROOT = Path(__file__).resolve().parent.parent


async def _recreate_database() -> None:
    url = make_url(TEST_DATABASE_URL)
    if not (url.database or "").endswith("_test"):
        raise RuntimeError(f"Refusing to drop non-test database: {url.database!r}")
    conn = await asyncpg.connect(
        host=url.host, port=url.port, user=url.username, password=url.password, database="postgres"
    )
    try:
        await conn.execute(f'DROP DATABASE IF EXISTS "{url.database}" WITH (FORCE)')
        await conn.execute(f'CREATE DATABASE "{url.database}"')
    finally:
        await conn.close()


@pytest.fixture(scope="session")
def migrated_db() -> Iterator[None]:
    """Чистая БД videolook_test со схемой, созданной миграциями."""
    asyncio.run(_recreate_database())
    command.upgrade(Config(str(ROOT / "alembic.ini")), "head")
    yield


@pytest.fixture(autouse=True)
def reset_login_limit() -> None:
    from app.services import auth

    auth._login_attempts.clear()


@pytest.fixture
async def clean_users(migrated_db: None) -> AsyncIterator[None]:
    from sqlalchemy import text

    from app.db.session import engine

    async with engine.begin() as conn:
        await conn.execute(text("TRUNCATE users RESTART IDENTITY CASCADE"))
    yield
