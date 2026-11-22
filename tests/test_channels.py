import asyncio
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.db.session import engine
from tests.conftest import ROOT, TEST_DATABASE_URL
from tests.test_access import _as
from tests.test_viewing import (
    STATUSES,
    VISIBILITIES,
    FakeS3Client,
    _login,
    _video,
    client,
    s3,
)

pytestmark = pytest.mark.usefixtures("migrated_db", "clean_users")
__all__ = ["client", "s3"]  # фикстуры из test_viewing

NOT_FOUND = {"detail": "Channel not found"}


async def _people(client: AsyncClient) -> dict[str, int]:
    ids = {
        "anna": await _login(client, "Anna"),
        "boris": await _login(client, "boris"),
        "vera": await _login(client, "vera"),
        "mod": await _login(client, "mod", "moderator"),
    }
    client.cookies.clear()
    return ids


async def _subscribe(
    client: AsyncClient, channel: str, user_id: int | None, on: bool = True
) -> Any:
    return await client.request(
        "PUT" if on else "DELETE", f"/api/channels/{channel}/subscription", headers=_as(user_id)
    )


async def _rows() -> int:
    async with engine.connect() as conn:
        return (await conn.execute(text("SELECT count(*) FROM subscriptions"))).scalar_one()


# --- канал и его видео ---


@pytest.mark.parametrize("viewer", ["anon", "user", "owner", "moderator"])
async def test_channel_shows_only_public_ready(
    client: AsyncClient, s3: FakeS3Client, viewer: str
) -> None:
    ids = await _people(client)
    videos = {
        (vis, st): await _video(s3, ids["anna"], status=st, visibility=vis)
        for vis in VISIBILITIES
        for st in STATUSES
    }
    await _video(s3, ids["boris"])  # чужое видео не попадает
    viewer_id = {"anon": None, "user": ids["vera"], "owner": ids["anna"], "moderator": ids["mod"]}[
        viewer
    ]
    async with engine.begin() as conn:  # открытая жалоба не меняет витрину канала
        await conn.execute(
            text(
                "INSERT INTO reports (video_id, reporter_id, reason) SELECT id, :u, 'spam' "
                "FROM videos"
            ),
            {"u": ids["vera"]},
        )
    listed = await client.get("/api/channels/anna/videos", headers=_as(viewer_id))
    assert [v["id"] for v in listed.json()] == [videos["public", "ready"]]
    channel = (await client.get("/api/channels/anna", headers=_as(viewer_id))).json()
    assert channel["video_count"] == 1


async def test_channel_order_and_paging(client: AsyncClient, s3: FakeS3Client) -> None:
    ids = await _people(client)
    old = await _video(s3, ids["anna"], created_at="2026-01-01T00:00:00Z")
    tie_a = await _video(s3, ids["anna"], created_at="2026-02-01T00:00:00Z")
    tie_b = await _video(s3, ids["anna"], created_at="2026-02-01T00:00:00Z")
    new = await _video(s3, ids["anna"], created_at="2026-03-01T00:00:00Z")
    resp = await client.get("/api/channels/anna/videos")
    assert [v["id"] for v in resp.json()] == [new, tie_b, tie_a, old]
    page = await client.get("/api/channels/anna/videos", params={"limit": 2, "offset": 1})
    assert [v["id"] for v in page.json()] == [tie_b, tie_a]
    assert all(v["owner_username"] == "Anna" for v in resp.json())


@pytest.mark.parametrize("query", ["limit=0", "limit=51", "offset=-1", "offset=1000001"])
async def test_channel_videos_validation(client: AsyncClient, query: str) -> None:
    await _people(client)
    assert (await client.get(f"/api/channels/anna/videos?{query}")).status_code == 422


async def test_channel_lookup(client: AsyncClient, s3: FakeS3Client) -> None:
    ids = await _people(client)
    resp = await client.get("/api/channels/ANNA")
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) == {"username", "created_at", "subscriber_count", "video_count", "subscribed"}
    assert (body["username"], body["subscriber_count"], body["subscribed"]) == ("Anna", 0, False)
    for path in ("", "/videos"):
        missing = await client.get(f"/api/channels/nobody{path}")
        assert (missing.status_code, missing.json()) == (404, NOT_FOUND)
    await _subscribe(client, "anna", ids["boris"])
    seen_by = {
        who: (await client.get("/api/channels/anna", headers=_as(uid))).json()["subscribed"]
        for who, uid in (("boris", ids["boris"]), ("vera", ids["vera"]), ("anon", None))
    }
    assert seen_by == {"boris": True, "vera": False, "anon": False}


@pytest.mark.parametrize("name", ["a-b", "a" * 31, "a%00b", "анна"])
@pytest.mark.parametrize("method", ["GET", "PUT"])
async def test_channel_name_validation(client: AsyncClient, name: str, method: str) -> None:
    ids = await _people(client)
    path = f"/api/channels/{name}" + ("/subscription" if method == "PUT" else "")
    resp = await client.request(method, path, headers=_as(ids["boris"]))
    assert resp.status_code == 422


# --- подписка ---


async def test_subscription_rules(client: AsyncClient) -> None:
    ids = await _people(client)
    for on in (True, False):
        assert (await _subscribe(client, "anna", None, on)).status_code == 401
        assert (await _subscribe(client, "nobody", None, on)).status_code == 401  # до канала
        missing = await _subscribe(client, "nobody", ids["boris"], on)
        assert (missing.status_code, missing.json()) == (404, NOT_FOUND)
        assert (await _subscribe(client, "ANNA", ids["anna"], on)).status_code == 400

    first = await _subscribe(client, "anna", ids["boris"])
    assert first.json() == {"subscriber_count": 1, "subscribed": True}
    again = await _subscribe(client, "anna", ids["boris"])
    assert again.json() == {"subscriber_count": 1, "subscribed": True}
    await _subscribe(client, "anna", ids["vera"])
    off = await _subscribe(client, "anna", ids["boris"], on=False)
    assert (off.status_code, off.json()) == (200, {"subscriber_count": 1, "subscribed": False})
    off = await _subscribe(client, "anna", ids["boris"], on=False)
    assert (off.status_code, off.json()) == (200, {"subscriber_count": 1, "subscribed": False})
    assert await _rows() == 1


async def test_concurrent_subscribe_one_row(client: AsyncClient) -> None:
    ids = await _people(client)
    responses = await asyncio.gather(*(_subscribe(client, "anna", ids["boris"]) for _ in range(10)))
    assert [r.status_code for r in responses] == [200] * 10
    assert await _rows() == 1


async def test_self_subscription_rejected_by_db(client: AsyncClient) -> None:
    ids = await _people(client)
    with pytest.raises(IntegrityError, match="ck_subscriptions_not_self"):
        async with engine.begin() as conn:
            await conn.execute(
                text("INSERT INTO subscriptions (subscriber_id, channel_id) VALUES (:u, :u)"),
                {"u": ids["anna"]},
            )


# --- лента «Подписки» ---


async def test_subscriptions_feed(client: AsyncClient, s3: FakeS3Client) -> None:
    ids = await _people(client)
    assert (await client.get("/api/subscriptions/videos")).status_code == 401
    feed = await client.get("/api/subscriptions/videos", headers=_as(ids["boris"]))
    assert (feed.status_code, feed.json()) == (200, [])

    anna_old = await _video(s3, ids["anna"], created_at="2026-01-01T00:00:00Z")
    vera_new = await _video(s3, ids["vera"], created_at="2026-02-01T00:00:00Z")
    for vis in VISIBILITIES:
        for st in STATUSES:
            if (vis, st) != ("public", "ready"):
                await _video(s3, ids["anna"], status=st, visibility=vis)
    await _video(s3, ids["mod"])  # канал без подписки
    await _subscribe(client, "anna", ids["boris"])
    await _subscribe(client, "vera", ids["boris"])

    async def feed_ids(**params: int) -> list[int]:
        resp = await client.get(
            "/api/subscriptions/videos", params=params, headers=_as(ids["boris"])
        )
        return [v["id"] for v in resp.json()]

    assert await feed_ids() == [vera_new, anna_old]
    assert await feed_ids(limit=1, offset=1) == [anna_old]
    await _subscribe(client, "anna", ids["boris"], on=False)
    assert await feed_ids() == [vera_new]


async def test_feed_and_search_unchanged(client: AsyncClient, s3: FakeS3Client) -> None:
    ids = await _people(client)
    mine = await _video(s3, ids["anna"], title="Котик")
    other = await _video(s3, ids["vera"], title="Пёс")
    await _subscribe(client, "anna", ids["boris"])
    feed = await client.get("/api/videos", headers=_as(ids["boris"]))
    assert {v["id"] for v in feed.json()} == {mine, other}  # подписки ленту не фильтруют
    found = await client.get("/api/videos", params={"q": "пёс"}, headers=_as(ids["boris"]))
    assert [v["id"] for v in found.json()] == [other]


# --- БД ---


async def test_user_delete_cascades_subscriptions(client: AsyncClient) -> None:
    ids = await _people(client)
    await _subscribe(client, "anna", ids["boris"])
    await _subscribe(client, "boris", ids["anna"])
    await _subscribe(client, "vera", ids["mod"])
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM users WHERE id = :i"), {"i": ids["anna"]})
    assert await _rows() == 1


def test_migration_0007_down_and_up() -> None:
    """Откат и повторное применение на БД с данными задач 1-7."""

    async def run(sql: str) -> Any:
        temp = create_async_engine(TEST_DATABASE_URL, poolclass=NullPool)
        try:
            async with temp.begin() as conn:
                result = await conn.execute(text(sql))
                return result.scalar() if result.returns_rows else None
        finally:
            await temp.dispose()

    asyncio.run(
        run(
            "WITH a AS (INSERT INTO users (username, password_hash) VALUES ('s1', 'x') "
            "RETURNING id), b AS (INSERT INTO users (username, password_hash) VALUES ('s2', 'x') "
            "RETURNING id) INSERT INTO subscriptions (subscriber_id, channel_id) "
            "SELECT a.id, b.id FROM a, b"
        )
    )
    config = Config(str(ROOT / "alembic.ini"))
    command.downgrade(config, "0006")
    assert asyncio.run(run("SELECT to_regclass('subscriptions') IS NULL"))
    assert asyncio.run(run("SELECT count(*) FROM users")) == 2
    command.upgrade(config, "head")
    assert asyncio.run(run("SELECT count(*) FROM subscriptions")) == 0
    asyncio.run(run("TRUNCATE users RESTART IDENTITY CASCADE"))
