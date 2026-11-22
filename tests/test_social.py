import asyncio
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text

from app.db.models import Video
from app.db.session import engine
from tests.test_access import _as, _users
from tests.test_viewing import (
    NOT_FOUND,
    STATUSES,
    VISIBILITIES,
    FakeS3Client,
    _expected,
    _login,
    _report_all,
    _video,
    client,
    s3,
)

pytestmark = pytest.mark.usefixtures("migrated_db", "clean_users")
__all__ = ["client", "s3"]  # фикстуры из test_viewing

# (метод, путь, тело, нужен ли вход)
ENDPOINTS: list[tuple[str, str, dict[str, Any] | None, bool]] = [
    ("GET", "/likes", None, False),
    ("PUT", "/like", None, True),
    ("DELETE", "/like", None, True),
    ("GET", "/comments", None, False),
    ("POST", "/comments", {"text": "hi"}, True),
]


async def _rows(table: str) -> int:
    async with engine.connect() as conn:
        return (await conn.execute(text(f"SELECT count(*) FROM {table}"))).scalar_one()


# --- доступ: тот же расклад, что у /stream в таблицах 4a и 4b ---


@pytest.mark.parametrize("reported", [False, True])
@pytest.mark.parametrize("viewer", ["anon", "user", "moderator", "admin", "granted", "owner"])
async def test_social_access_table(
    client: AsyncClient, s3: FakeS3Client, viewer: str, reported: bool
) -> None:
    owner_id = await _login(client, "alice")
    videos = {
        (vis, st): await _video(s3, owner_id, status=st, visibility=vis)
        for vis in VISIBILITIES
        for st in STATUSES
    }
    if reported:
        await _report_all(client)
    viewer_id: int | None = {"anon": None, "owner": owner_id}.get(viewer)
    if viewer not in ("anon", "owner"):
        viewer_id = await _login(client, "bob", "user" if viewer == "granted" else viewer)
    if viewer == "granted":
        async with engine.begin() as conn:
            await conn.execute(
                text("INSERT INTO video_access (video_id, user_id) SELECT id, :u FROM videos"),
                {"u": viewer_id},
            )
    client.cookies.clear()

    for (vis, st), video_id in videos.items():
        can_watch = _expected(viewer, vis, st, "/stream", reported) == 200
        for method, path, body, needs_login in ENDPOINTS:
            resp = await client.request(
                method, f"/api/videos/{video_id}{path}", json=body, headers=_as(viewer_id)
            )
            where = (vis, st, method, path)
            if needs_login and viewer == "anon":
                assert resp.status_code == 401, where
            elif can_watch:
                assert resp.status_code in (200, 201), where
            else:
                assert (resp.status_code, resp.json()) == (404, NOT_FOUND), where

    # Несуществующее видео: как невидимое; изменяющие запросы анонима -- 401 до проверки видео.
    for method, path, body, needs_login in ENDPOINTS:
        resp = await client.request(
            method, f"/api/videos/999999{path}", json=body, headers=_as(viewer_id)
        )
        if needs_login and viewer == "anon":
            assert resp.status_code == 401, (method, path)
        else:
            assert (resp.status_code, resp.json()) == (404, NOT_FOUND), (method, path)


async def test_revoked_access_closes_likes_and_comments(
    client: AsyncClient, s3: FakeS3Client
) -> None:
    ids = await _users(client)
    owner, anna = _as(ids["owner"]), _as(ids["anna"])
    video_id = await _video(s3, ids["owner"], visibility="private")
    await client.post(f"/api/videos/{video_id}/access", json={"username": "anna"}, headers=owner)
    assert (await client.put(f"/api/videos/{video_id}/like", headers=anna)).status_code == 200
    await client.delete(f"/api/videos/{video_id}/access/anna", headers=owner)
    for method, path, body, _ in ENDPOINTS:
        resp = await client.request(
            method, f"/api/videos/{video_id}{path}", json=body, headers=anna
        )
        assert (resp.status_code, resp.json()) == (404, NOT_FOUND), (method, path)


# --- лайки ---


async def test_likes_are_idempotent_and_summed(client: AsyncClient, s3: FakeS3Client) -> None:
    ids = await _users(client)
    owner, anna = _as(ids["owner"]), _as(ids["anna"])
    video_id = await _video(s3, ids["owner"])
    url = f"/api/videos/{video_id}"

    assert (await client.get(f"{url}/likes")).json() == {"count": 0, "liked": False}
    # Снятие несуществующего лайка -- не ошибка.
    resp = await client.delete(f"{url}/like", headers=anna)
    assert (resp.status_code, resp.json()) == (200, {"count": 0, "liked": False})
    for _ in range(2):
        resp = await client.put(f"{url}/like", headers=anna)
        assert (resp.status_code, resp.json()) == (200, {"count": 1, "liked": True})
    resp = await client.put(f"{url}/like", headers=owner)
    assert resp.json() == {"count": 2, "liked": True}

    assert (await client.get(f"{url}/likes", headers=anna)).json() == {"count": 2, "liked": True}
    assert (await client.get(f"{url}/likes")).json() == {"count": 2, "liked": False}
    resp = await client.delete(f"{url}/like", headers=anna)
    assert resp.json() == {"count": 1, "liked": False}
    assert (await client.get(f"{url}/likes", headers=owner)).json() == {
        "count": 1,
        "liked": True,
    }


async def test_concurrent_likes_from_one_user(client: AsyncClient, s3: FakeS3Client) -> None:
    ids = await _users(client)
    video_id = await _video(s3, ids["owner"])
    responses = await asyncio.gather(
        *(client.put(f"/api/videos/{video_id}/like", headers=_as(ids["anna"])) for _ in range(10))
    )
    assert [r.status_code for r in responses] == [200] * 10
    assert (await client.get(f"/api/videos/{video_id}/likes")).json()["count"] == 1
    assert await _rows("likes") == 1


def test_no_like_counter_column() -> None:
    assert not [c for c in Video.__table__.columns if "like" in c.name]


# --- комментарии ---


@pytest.mark.parametrize("value", ["", "   \n ", "a" * 2001, "a\u0000b"])
async def test_comment_validation(client: AsyncClient, s3: FakeS3Client, value: str) -> None:
    ids = await _users(client)
    video_id = await _video(s3, ids["owner"])
    resp = await client.post(
        f"/api/videos/{video_id}/comments", json={"text": value}, headers=_as(ids["anna"])
    )
    assert resp.status_code == 422
    assert await _rows("comments") == 0


async def test_comment_created_stripped_and_listed_newest_first(
    client: AsyncClient, s3: FakeS3Client
) -> None:
    ids = await _users(client)
    video_id = await _video(s3, ids["owner"])
    url = f"/api/videos/{video_id}/comments"
    longest = await client.post(url, json={"text": "a" * 2000}, headers=_as(ids["owner"]))
    assert longest.status_code == 201
    created = await client.post(url, json={"text": "  hi\nthere  "}, headers=_as(ids["anna"]))
    assert created.status_code == 201
    body = created.json()
    assert set(body) == {"id", "username", "text", "created_at"}
    assert (body["username"], body["text"]) == ("anna", "hi\nthere")

    listed = (await client.get(url)).json()
    assert [c["id"] for c in listed] == [body["id"], longest.json()["id"]]
    page = (await client.get(url, params={"limit": 1, "offset": 1})).json()
    assert [c["id"] for c in page] == [longest.json()["id"]]


async def test_comments_page_size(client: AsyncClient, s3: FakeS3Client) -> None:
    ids = await _users(client)
    video_id = await _video(s3, ids["owner"])
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO comments (video_id, user_id, text) "
                "SELECT :v, :u, 'c' || g FROM generate_series(1, 51) g"
            ),
            {"v": video_id, "u": ids["anna"]},
        )
    url = f"/api/videos/{video_id}/comments"
    assert len((await client.get(url)).json()) == 20  # по умолчанию
    assert len((await client.get(f"{url}?limit=50")).json()) == 50  # допустимый максимум


@pytest.mark.parametrize("query", ["limit=0", "limit=51", "offset=-1", "offset=1000001"])
async def test_comments_paging_validation(
    client: AsyncClient, s3: FakeS3Client, query: str
) -> None:
    ids = await _users(client)
    video_id = await _video(s3, ids["owner"])
    assert (await client.get(f"/api/videos/{video_id}/comments?{query}")).status_code == 422


# --- поиск ---


async def _search(client: AsyncClient, q: str, **headers: str) -> list[str]:
    resp = await client.get("/api/videos", params={"q": q}, headers=headers)
    assert resp.status_code == 200
    return [v["title"] for v in resp.json()]


async def test_search_escapes_like_wildcards(client: AsyncClient, s3: FakeS3Client) -> None:
    ids = await _users(client)
    for title in ("100% real", "100 real", "a_b", "axb", "c\\d"):
        await _video(s3, ids["owner"], title=title)
    assert await _search(client, "%") == ["100% real"]
    assert await _search(client, "_") == ["a_b"]
    assert await _search(client, "\\") == ["c\\d"]
    assert sorted(await _search(client, "REAL")) == ["100 real", "100% real"]


async def test_search_only_public_ready(client: AsyncClient, s3: FakeS3Client) -> None:
    ids = await _users(client)
    await _video(s3, ids["owner"], title="Cats public")
    private_id = await _video(s3, ids["owner"], title="Cats private", visibility="private")
    await _video(s3, ids["owner"], title="Cats processing", status="processing")
    await client.post(
        f"/api/videos/{private_id}/access", json={"username": "anna"}, headers=_as(ids["owner"])
    )
    for headers in ({}, _as(ids["owner"]), _as(ids["anna"])):
        assert await _search(client, "  cats ", **headers) == ["Cats public"]


@pytest.mark.parametrize("q", ["", "   "])
async def test_empty_search_is_plain_feed(client: AsyncClient, s3: FakeS3Client, q: str) -> None:
    ids = await _users(client)
    for title in ("one", "two"):
        await _video(s3, ids["owner"], title=title)
    assert sorted(await _search(client, q)) == ["one", "two"]


@pytest.mark.parametrize("q", ["a" * 101, "a\u0000b"])
async def test_search_validation(client: AsyncClient, q: str) -> None:
    assert (await client.get("/api/videos", params={"q": q})).status_code == 422


# --- каскад ---


async def test_likes_and_comments_cascade(client: AsyncClient, s3: FakeS3Client) -> None:
    ids = await _users(client)
    first = await _video(s3, ids["owner"])
    second = await _video(s3, ids["owner"])
    for video_id in (first, second):
        await client.put(f"/api/videos/{video_id}/like", headers=_as(ids["anna"]))
        await client.post(
            f"/api/videos/{video_id}/comments", json={"text": "c"}, headers=_as(ids["anna"])
        )
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM videos WHERE id = :i"), {"i": first})
    assert (await _rows("likes"), await _rows("comments")) == (1, 1)
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM users WHERE id = :i"), {"i": ids["anna"]})
    assert (await _rows("likes"), await _rows("comments")) == (0, 0)
