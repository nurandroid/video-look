import asyncio
from datetime import datetime
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.db.session import engine
from tests.conftest import ROOT, TEST_DATABASE_URL
from tests.test_access import _as
from tests.test_viewing import (
    NOT_FOUND as VIDEO_NOT_FOUND,
)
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

NOT_FOUND = {"detail": "Playlist not found"}


async def _people(client: AsyncClient) -> dict[str, int]:
    ids = {
        "anna": await _login(client, "anna"),
        "boris": await _login(client, "boris"),
        "mod": await _login(client, "mod", "moderator"),
        "admin": await _login(client, "root", "admin"),
    }
    client.cookies.clear()
    return ids


async def _create(client: AsyncClient, user_id: int, title: str = "Мой плейлист") -> int:
    resp = await client.post("/api/playlists", json={"title": title}, headers=_as(user_id))
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]  # type: ignore[no-any-return]


async def _put(client: AsyncClient, playlist: int, video: int, user_id: int | None) -> Any:
    return await client.put(f"/api/playlists/{playlist}/videos/{video}", headers=_as(user_id))


async def _insert(playlist: int, video: int, added_at: str) -> None:
    """Элемент плейлиста напрямую в БД: так добавляются и невидимые видео."""
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO playlist_videos (playlist_id, video_id, added_at) VALUES (:p, :v, :a)"
            ),
            {"p": playlist, "v": video, "a": datetime.fromisoformat(added_at)},
        )


async def _set_video(video: int, **values: str) -> None:
    async with engine.begin() as conn:
        for column, value in values.items():
            await conn.execute(
                text(f"UPDATE videos SET {column} = :x WHERE id = :i"), {"x": value, "i": video}
            )


async def _view(client: AsyncClient, playlist: int, user_id: int | None) -> dict[str, Any]:
    """Что видит пользователь: список, счётчик и обложка (из вкладки канала)."""
    headers = _as(user_id)
    meta = (await client.get(f"/api/playlists/{playlist}", headers=headers)).json()
    videos = (await client.get(f"/api/playlists/{playlist}/videos", headers=headers)).json()
    channel = await client.get(f"/api/channels/{meta['owner_username']}/playlists", headers=headers)
    card = next(p for p in channel.json() if p["id"] == playlist)
    assert card["video_count"] == meta["video_count"]
    return {
        "ids": [v["id"] for v in videos],
        "count": meta["video_count"],
        "cover": card["thumbnail_url"],
    }


async def _rows(table: str) -> int:
    async with engine.connect() as conn:
        return (await conn.execute(text(f"SELECT count(*) FROM {table}"))).scalar_one()


# --- видимость (решение 2) ---


@pytest.mark.parametrize("viewer", ["anon", "playlist_owner", "video_author", "moderator"])
async def test_only_public_ready_in_list_count_and_cover(
    client: AsyncClient, s3: FakeS3Client, viewer: str
) -> None:
    ids = await _people(client)
    playlist = await _create(client, ids["boris"])
    videos = {}
    for n, (vis, st) in enumerate((v, s) for v in VISIBILITIES for s in STATUSES):
        videos[vis, st] = await _video(s3, ids["anna"], status=st, visibility=vis)
        await _insert(playlist, videos[vis, st], f"2026-01-01T00:00:{n:02d}Z")
    viewer_id = {
        "anon": None,
        "playlist_owner": ids["boris"],
        "video_author": ids["anna"],
        "moderator": ids["mod"],
    }[viewer]
    public = videos["public", "ready"]
    assert await _view(client, playlist, viewer_id) == {
        "ids": [public],
        "count": 1,
        "cover": f"/api/videos/{public}/thumbnail",
    }


@pytest.mark.parametrize("hidden_first", [{"status": "hidden"}, {"visibility": "private"}])
@pytest.mark.parametrize("viewer", ["anon", "playlist_owner", "video_author", "moderator"])
async def test_cover_skips_invisible_first_video(
    client: AsyncClient, s3: FakeS3Client, hidden_first: dict[str, str], viewer: str
) -> None:
    ids = await _people(client)
    playlist = await _create(client, ids["boris"])
    first = await _video(s3, ids["anna"], **hidden_first)
    second = await _video(s3, ids["anna"])
    await _insert(playlist, first, "2026-01-01T00:00:00Z")
    await _insert(playlist, second, "2026-01-02T00:00:00Z")
    viewer_id = {
        "anon": None,
        "playlist_owner": ids["boris"],
        "video_author": ids["anna"],
        "moderator": ids["mod"],
    }[viewer]
    view = await _view(client, playlist, viewer_id)
    assert view == {"ids": [second], "count": 1, "cover": f"/api/videos/{second}/thumbnail"}


async def test_video_disappears_and_returns(client: AsyncClient, s3: FakeS3Client) -> None:
    ids = await _people(client)
    playlist = await _create(client, ids["boris"])
    video = await _video(s3, ids["anna"])
    assert (await _put(client, playlist, video, ids["boris"])).status_code == 204
    for change, back in [
        ({"visibility": "private"}, {"visibility": "public"}),
        ({"status": "hidden"}, {"status": "ready"}),
    ]:
        await _set_video(video, **change)
        assert await _view(client, playlist, ids["boris"]) == {"ids": [], "count": 0, "cover": None}
        await _set_video(video, **back)
        assert (await _view(client, playlist, ids["boris"]))["ids"] == [video]


async def test_videos_ordered_by_added_at_and_paged(client: AsyncClient, s3: FakeS3Client) -> None:
    ids = await _people(client)
    playlist = await _create(client, ids["boris"])
    old_video = await _video(s3, ids["anna"], created_at="2026-01-01T00:00:00Z")
    new_video = await _video(s3, ids["anna"], created_at="2026-03-01T00:00:00Z")
    third = await _video(s3, ids["boris"], created_at="2026-02-01T00:00:00Z")
    await _insert(playlist, new_video, "2026-05-01T00:00:00Z")
    await _insert(playlist, old_video, "2026-05-02T00:00:00Z")
    await _insert(playlist, third, "2026-05-03T00:00:00Z")
    resp = await client.get(f"/api/playlists/{playlist}/videos")
    assert [v["id"] for v in resp.json()] == [new_video, old_video, third]
    page = await client.get(f"/api/playlists/{playlist}/videos", params={"limit": 1, "offset": 1})
    assert [v["id"] for v in page.json()] == [old_video]


# --- добавление ---


@pytest.mark.parametrize(
    "video",
    [
        {"visibility": "private"},
        {"status": "hidden"},
        {"status": "uploaded"},
        {"status": "processing"},
        {"status": "failed"},
        None,
    ],
)
async def test_put_invisible_video_is_404(
    client: AsyncClient, s3: FakeS3Client, video: dict[str, str] | None
) -> None:
    ids = await _people(client)
    playlist = await _create(client, ids["anna"])
    video_id = await _video(s3, ids["anna"], **video) if video else 999999  # своё видео тоже
    resp = await _put(client, playlist, video_id, ids["anna"])
    assert (resp.status_code, resp.json()) == (404, VIDEO_NOT_FOUND)
    assert await _rows("playlist_videos") == 0


async def test_put_is_idempotent_and_any_author(client: AsyncClient, s3: FakeS3Client) -> None:
    ids = await _people(client)
    playlist = await _create(client, ids["anna"])
    foreign = await _video(s3, ids["boris"])
    for _ in range(2):
        assert (await _put(client, playlist, foreign, ids["anna"])).status_code == 204
    assert await _rows("playlist_videos") == 1
    delete = f"/api/playlists/{playlist}/videos/{foreign}"
    for _ in range(2):
        assert (await client.delete(delete, headers=_as(ids["anna"]))).status_code == 204
    assert await _rows("playlist_videos") == 0


async def test_concurrent_put_one_row(client: AsyncClient, s3: FakeS3Client) -> None:
    ids = await _people(client)
    playlist = await _create(client, ids["anna"])
    video = await _video(s3, ids["boris"])
    responses = await asyncio.gather(
        *(_put(client, playlist, video, ids["anna"]) for _ in range(10))
    )
    assert [r.status_code for r in responses] == [204] * 10
    assert await _rows("playlist_videos") == 1


# --- управление (решение 4) ---


@pytest.mark.parametrize("actor", ["anon", "user", "moderator", "admin", "owner"])
async def test_management_only_owner(client: AsyncClient, s3: FakeS3Client, actor: str) -> None:
    ids = await _people(client)
    playlist = await _create(client, ids["anna"], "Старое")
    video = await _video(s3, ids["boris"])
    kept = await _video(s3, ids["boris"])
    await _put(client, playlist, kept, ids["anna"])
    actor_id = {
        "anon": None,
        "user": ids["boris"],
        "moderator": ids["mod"],
        "admin": ids["admin"],
        "owner": ids["anna"],
    }[actor]
    operations = [
        ("PATCH", "", {"title": "Новое"}),
        ("PUT", f"/videos/{video}", None),
        ("DELETE", f"/videos/{kept}", None),
        ("DELETE", "", None),
    ]
    for method, path, body in operations:
        for target in (playlist, 999999):
            resp = await client.request(
                method, f"/api/playlists/{target}{path}", json=body, headers=_as(actor_id)
            )
            where = (method, path, target)
            if actor == "anon":
                assert resp.status_code == 401, where  # и на несуществующий -- до проверки
            elif actor == "owner" and target == playlist:
                assert resp.status_code in (200, 204), where
            else:
                assert (resp.status_code, resp.json()) == (404, NOT_FOUND), where
    if actor == "owner":
        assert await _rows("playlists") == 0
    else:
        meta = (await client.get(f"/api/playlists/{playlist}")).json()
        assert (meta["title"], meta["video_count"]) == ("Старое", 1)


@pytest.mark.parametrize("title", ["", "   ", "a" * 101, "a\u0000b"])
async def test_title_validation(client: AsyncClient, title: str) -> None:
    ids = await _people(client)
    playlist = await _create(client, ids["anna"])
    create = await client.post("/api/playlists", json={"title": title}, headers=_as(ids["anna"]))
    rename = await client.patch(
        f"/api/playlists/{playlist}", json={"title": title}, headers=_as(ids["anna"])
    )
    assert (create.status_code, rename.status_code) == (422, 422)
    assert await _rows("playlists") == 1


async def test_title_trimmed_and_max_length(client: AsyncClient) -> None:
    ids = await _people(client)
    created = await client.post(
        "/api/playlists", json={"title": "  " + "я" * 100 + "  "}, headers=_as(ids["anna"])
    )
    assert created.status_code == 201
    body = created.json()
    assert set(body) == {"id", "title", "owner_username", "video_count", "created_at"}
    assert (body["title"], body["owner_username"], body["video_count"]) == ("я" * 100, "anna", 0)
    assert (await client.post("/api/playlists", json={"title": "x"})).status_code == 401
    renamed = await client.patch(
        f"/api/playlists/{body['id']}", json={"title": "  Новое  "}, headers=_as(ids["anna"])
    )
    assert renamed.json()["title"] == "Новое"


# --- списки ---


async def test_channel_playlists_order_paging_and_404(client: AsyncClient) -> None:
    ids = await _people(client)
    first = await _create(client, ids["anna"], "Первый")
    second = await _create(client, ids["anna"], "Второй")
    await _create(client, ids["boris"], "Чужой")
    resp = await client.get("/api/channels/ANNA/playlists")
    assert [p["id"] for p in resp.json()] == [second, first]
    assert set(resp.json()[0]) == {"id", "title", "video_count", "thumbnail_url", "created_at"}
    page = await client.get("/api/channels/anna/playlists", params={"limit": 1, "offset": 1})
    assert [p["id"] for p in page.json()] == [first]
    missing = await client.get("/api/channels/nobody/playlists")
    assert (missing.status_code, missing.json()) == (404, {"detail": "Channel not found"})
    for query in ("limit=0", "limit=51", "offset=-1", "offset=1000001"):
        assert (await client.get(f"/api/channels/anna/playlists?{query}")).status_code == 422


async def test_get_missing_playlist(client: AsyncClient) -> None:
    for path in ("", "/videos"):
        resp = await client.get(f"/api/playlists/999999{path}")
        assert (resp.status_code, resp.json()) == (404, NOT_FOUND)
    assert (await client.get("/api/playlists/0")).status_code == 422


async def test_mine_contains_and_route(client: AsyncClient, s3: FakeS3Client) -> None:
    ids = await _people(client)
    video = await _video(s3, ids["boris"])
    with_video = await _create(client, ids["anna"], "С видео")
    without = await _create(client, ids["anna"], "Без")
    await _create(client, ids["boris"], "Чужой")
    await _put(client, with_video, video, ids["anna"])
    assert (await client.get(f"/api/playlists/mine?video_id={video}")).status_code == 401
    resp = await client.get(f"/api/playlists/mine?video_id={video}", headers=_as(ids["anna"]))
    assert resp.status_code == 200  # не перехвачен /{playlist_id}
    assert resp.json() == [
        {"id": without, "title": "Без", "contains": False},
        {"id": with_video, "title": "С видео", "contains": True},
    ]


# --- БД ---


async def test_cascades(client: AsyncClient, s3: FakeS3Client) -> None:
    ids = await _people(client)
    anna_list = await _create(client, ids["anna"])
    boris_list = await _create(client, ids["boris"])
    gone = await _video(s3, ids["mod"])
    kept = await _video(s3, ids["mod"])
    for playlist in (anna_list, boris_list):
        await _put(client, playlist, gone, ids["anna" if playlist == anna_list else "boris"])
        await _put(client, playlist, kept, ids["anna" if playlist == anna_list else "boris"])
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM videos WHERE id = :i"), {"i": gone})
    assert await _rows("playlist_videos") == 2  # удалённое видео ушло из обоих
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM users WHERE id = :i"), {"i": ids["anna"]})
    assert (await _rows("playlists"), await _rows("playlist_videos")) == (1, 1)
    await client.delete(f"/api/playlists/{boris_list}", headers=_as(ids["boris"]))
    assert (await _rows("playlists"), await _rows("playlist_videos")) == (0, 0)


def test_migration_0008_down_and_up() -> None:
    """Откат и повторное применение на БД с данными задач 1-8."""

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
            "WITH u AS (INSERT INTO users (username, password_hash) VALUES ('p1', 'x') "
            "RETURNING id), v AS (INSERT INTO videos (owner_id, title, visibility, storage_key, "
            "size_bytes) SELECT id, 't', 'public', 'k', 1 FROM u RETURNING id, owner_id), "
            "p AS (INSERT INTO playlists (owner_id, title) SELECT owner_id, 'l' FROM v "
            "RETURNING id) INSERT INTO playlist_videos (playlist_id, video_id) "
            "SELECT p.id, v.id FROM p, v"
        )
    )
    config = Config(str(ROOT / "alembic.ini"))
    command.downgrade(config, "0007")
    assert asyncio.run(run("SELECT to_regclass('playlists') IS NULL"))
    assert asyncio.run(run("SELECT count(*) FROM videos")) == 1
    command.upgrade(config, "head")
    assert asyncio.run(run("SELECT count(*) FROM playlists")) == 0
    asyncio.run(run("TRUNCATE users RESTART IDENTITY CASCADE"))
