import asyncio
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text

from app.db.session import engine
from app.services.auth import create_token
from tests.test_viewing import FIELDS, NOT_FOUND, FakeS3Client, _login, _video, client, s3

pytestmark = pytest.mark.usefixtures("migrated_db", "clean_users")
__all__ = ["client", "s3"]  # фикстуры из test_viewing


def _as(user_id: int | None) -> dict[str, str]:
    return {"Cookie": f"access_token={create_token(user_id)}"} if user_id else {}


async def _users(client: AsyncClient) -> dict[str, int]:
    ids = {"owner": await _login(client, "alice"), "anna": await _login(client, "anna")}
    client.cookies.clear()
    return ids


async def _access_rows() -> int:
    async with engine.connect() as conn:
        return (await conn.execute(text("SELECT count(*) FROM video_access"))).scalar_one()


# --- управление: кто может ---

OPERATIONS: list[tuple[str, str, dict[str, Any] | None]] = [
    ("PATCH", "", {"visibility": "public"}),
    ("GET", "/access", None),
    ("POST", "/access", {"username": "carol"}),
    ("DELETE", "/access/carol", None),
]


@pytest.mark.parametrize("actor", ["anon", "user", "moderator", "admin", "granted", "owner"])
async def test_management_matrix(client: AsyncClient, s3: FakeS3Client, actor: str) -> None:
    ids = await _users(client)
    await _login(client, "carol")
    video_id = await _video(s3, ids["owner"], visibility="private")
    async with engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO video_access (video_id, user_id) VALUES (:v, :u)"),
            {"v": video_id, "u": ids["anna"]},
        )
    known = {"anon": None, "owner": ids["owner"], "granted": ids["anna"]}
    actor_id = known[actor] if actor in known else await _login(client, f"x{actor}", actor)
    client.cookies.clear()

    for method, suffix, body in OPERATIONS:
        resp = await client.request(
            method, f"/api/videos/{video_id}{suffix}", json=body, headers=_as(actor_id)
        )
        if actor == "anon":
            assert resp.status_code == 401, (method, suffix)
        elif actor == "owner":
            assert resp.status_code in (200, 201, 204), (method, suffix)
        else:
            assert (resp.status_code, resp.json()) == (404, NOT_FOUND), (method, suffix)


async def test_management_of_missing_video_is_same_404(client: AsyncClient) -> None:
    ids = await _users(client)
    for method, suffix, body in OPERATIONS:
        resp = await client.request(
            method, f"/api/videos/999999{suffix}", json=body, headers=_as(ids["owner"])
        )
        assert (resp.status_code, resp.json()) == (404, NOT_FOUND)


# --- выдача ---


async def test_grant_is_case_insensitive_and_opens_video(
    client: AsyncClient, s3: FakeS3Client
) -> None:
    ids = await _users(client)
    video_id = await _video(s3, ids["owner"], visibility="private")
    resp = await client.post(
        f"/api/videos/{video_id}/access", json={"username": "Anna"}, headers=_as(ids["owner"])
    )
    assert resp.status_code == 201
    assert resp.json()["username"] == "anna"
    for endpoint in ("", "/stream", "/thumbnail"):
        got = await client.get(f"/api/videos/{video_id}{endpoint}", headers=_as(ids["anna"]))
        assert got.status_code == 200, endpoint


@pytest.mark.parametrize(
    ("username", "status", "detail"),
    [
        ("nobody", 404, "User not found"),
        ("ALICE", 400, "Cannot grant access to yourself"),
        ("", 422, None),
        ("a" * 31, 422, None),
    ],
)
async def test_grant_errors(
    client: AsyncClient, s3: FakeS3Client, username: str, status: int, detail: str | None
) -> None:
    ids = await _users(client)
    video_id = await _video(s3, ids["owner"], visibility="private")
    resp = await client.post(
        f"/api/videos/{video_id}/access", json={"username": username}, headers=_as(ids["owner"])
    )
    assert resp.status_code == status
    if detail:
        assert resp.json() == {"detail": detail}
    assert await _access_rows() == 0


async def test_repeat_and_concurrent_grant_no_duplicates(
    client: AsyncClient, s3: FakeS3Client
) -> None:
    ids = await _users(client)
    video_id = await _video(s3, ids["owner"], visibility="private")
    url = f"/api/videos/{video_id}/access"
    first, second = await asyncio.gather(
        *(client.post(url, json={"username": "anna"}, headers=_as(ids["owner"])) for _ in "ab")
    )
    assert sorted([first.status_code, second.status_code]) == [200, 201]
    again = await client.post(url, json={"username": "anna"}, headers=_as(ids["owner"]))
    assert again.status_code == 200
    assert again.json() == first.json() == second.json()
    listed = await client.get(url, headers=_as(ids["owner"]))
    assert [a["username"] for a in listed.json()] == ["anna"]
    assert await _access_rows() == 1


async def test_access_list_sorted_by_name(client: AsyncClient, s3: FakeS3Client) -> None:
    ids = await _users(client)
    await _login(client, "Bob")
    client.cookies.clear()
    video_id = await _video(s3, ids["owner"], visibility="private")
    url = f"/api/videos/{video_id}/access"
    for name in ("anna", "bob"):
        await client.post(url, json={"username": name}, headers=_as(ids["owner"]))
    listed = (await client.get(url, headers=_as(ids["owner"]))).json()
    assert [a["username"] for a in listed] == ["anna", "Bob"]
    assert set(listed[0]) == {"username", "created_at"}


# --- отзыв и изоляция ---


async def test_revoke_is_immediate_and_idempotent(client: AsyncClient, s3: FakeS3Client) -> None:
    ids = await _users(client)
    video_id = await _video(s3, ids["owner"], visibility="private")
    other_id = await _video(s3, ids["owner"], visibility="private")
    owner, anna = _as(ids["owner"]), _as(ids["anna"])
    await client.post(f"/api/videos/{video_id}/access", json={"username": "anna"}, headers=owner)
    assert (await client.get(f"/api/videos/{video_id}", headers=anna)).status_code == 200
    # Доступ к одному видео ничего не даёт к другому видео того же владельца.
    assert (await client.get(f"/api/videos/{other_id}", headers=anna)).status_code == 404

    for _ in range(2):
        resp = await client.delete(f"/api/videos/{video_id}/access/ANNA", headers=owner)
        assert resp.status_code == 204
    assert (
        await client.delete(f"/api/videos/{video_id}/access/nobody", headers=owner)
    ).status_code == 204
    for endpoint in ("", "/stream", "/thumbnail"):
        resp = await client.get(f"/api/videos/{video_id}{endpoint}", headers=anna)
        assert (resp.status_code, resp.json()) == (404, NOT_FOUND), endpoint


# --- видимость ---


async def test_visibility_change_and_feed(client: AsyncClient, s3: FakeS3Client) -> None:
    ids = await _users(client)
    owner, anna = _as(ids["owner"]), _as(ids["anna"])
    video_id = await _video(s3, ids["owner"], visibility="private")
    await client.post(f"/api/videos/{video_id}/access", json={"username": "anna"}, headers=owner)

    async def feed_ids() -> list[int]:
        return [v["id"] for v in (await client.get("/api/videos")).json()]

    resp = await client.patch(
        f"/api/videos/{video_id}", json={"visibility": "public"}, headers=owner
    )
    assert resp.status_code == 200
    assert set(resp.json()) == FIELDS
    assert resp.json()["visibility"] == "public"
    assert await feed_ids() == [video_id]
    assert await _access_rows() == 1  # доступы при переходе в public не удаляются

    resp = await client.patch(
        f"/api/videos/{video_id}", json={"visibility": "private"}, headers=owner
    )
    assert resp.json()["visibility"] == "private"
    assert await feed_ids() == []
    assert (await client.get(f"/api/videos/{video_id}/stream", headers=anna)).status_code == 200
    assert (await client.get(f"/api/videos/{video_id}")).status_code == 404


@pytest.mark.parametrize("status", ["uploaded", "processing", "failed", "hidden"])
async def test_visibility_change_in_any_status(
    client: AsyncClient, s3: FakeS3Client, status: str
) -> None:
    ids = await _users(client)
    video_id = await _video(s3, ids["owner"], visibility="private", status=status)
    resp = await client.patch(
        f"/api/videos/{video_id}", json={"visibility": "public"}, headers=_as(ids["owner"])
    )
    assert (resp.status_code, resp.json()["visibility"]) == (200, "public")
    assert (await client.get("/api/videos")).json() == []


@pytest.mark.parametrize("body", [{"visibility": "secret"}, {}, {"visibility": None}])
async def test_visibility_validation(
    client: AsyncClient, s3: FakeS3Client, body: dict[str, Any]
) -> None:
    ids = await _users(client)
    video_id = await _video(s3, ids["owner"])
    resp = await client.patch(f"/api/videos/{video_id}", json=body, headers=_as(ids["owner"]))
    assert resp.status_code == 422


# --- мои видео ---


async def test_mine_lists_own_videos_in_any_status(client: AsyncClient, s3: FakeS3Client) -> None:
    ids = await _users(client)
    old = await _video(s3, ids["owner"], status="failed", created_at="2026-01-01T00:00:00Z")
    tie_a = await _video(s3, ids["owner"], status="uploaded", created_at="2026-02-01T00:00:00Z")
    tie_b = await _video(s3, ids["owner"], visibility="private", created_at="2026-02-01T00:00:00Z")
    new = await _video(s3, ids["owner"], status="hidden", created_at="2026-03-01T00:00:00Z")
    await _video(s3, ids["anna"])  # чужое не попадает
    owner = _as(ids["owner"])

    resp = await client.get("/api/videos/mine", headers=owner)
    assert resp.status_code == 200
    assert [v["id"] for v in resp.json()] == [new, tie_b, tie_a, old]
    assert all(set(v) == FIELDS for v in resp.json())
    assert all(key.split("/")[1] not in resp.text for key in s3.objects)
    page = await client.get("/api/videos/mine?limit=2&offset=1", headers=owner)
    assert [v["id"] for v in page.json()] == [tie_b, tie_a]


@pytest.mark.parametrize("query", ["limit=0", "limit=51", "offset=-1", "offset=1000001"])
async def test_mine_validation(client: AsyncClient, query: str) -> None:
    ids = await _users(client)
    resp = await client.get(f"/api/videos/mine?{query}", headers=_as(ids["owner"]))
    assert resp.status_code == 422


async def test_mine_requires_login(client: AsyncClient) -> None:
    assert (await client.get("/api/videos/mine")).status_code == 401


# --- каскад ---


async def test_access_rows_cascade(client: AsyncClient, s3: FakeS3Client) -> None:
    ids = await _users(client)
    owner = _as(ids["owner"])
    first = await _video(s3, ids["owner"], visibility="private")
    second = await _video(s3, ids["owner"], visibility="private")
    for video_id in (first, second):
        await client.post(
            f"/api/videos/{video_id}/access", json={"username": "anna"}, headers=owner
        )
    assert await _access_rows() == 2
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM videos WHERE id = :i"), {"i": first})
    assert await _access_rows() == 1
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM users WHERE id = :i"), {"i": ids["anna"]})
    assert await _access_rows() == 0


# --- NUL в имени ---


async def test_nul_in_username_is_not_500(client: AsyncClient, s3: FakeS3Client) -> None:
    ids = await _users(client)
    owner = _as(ids["owner"])
    video_id = await _video(s3, ids["owner"], visibility="private")
    login = await client.post(
        "/api/auth/login", json={"username": "a\x00b", "password": "correct-horse"}
    )
    assert login.status_code == 401
    grant = await client.post(
        f"/api/videos/{video_id}/access", json={"username": "a\x00b"}, headers=owner
    )
    assert (grant.status_code, grant.json()) == (404, {"detail": "User not found"})
    revoke = await client.delete(f"/api/videos/{video_id}/access/a%00b", headers=owner)
    assert revoke.status_code == 204
