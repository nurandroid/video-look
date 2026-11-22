import asyncio
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.db.models import ReportReason, User
from app.db.session import SessionLocal, engine
from app.services import moderation
from tests.conftest import ROOT, TEST_DATABASE_URL
from tests.test_access import _as
from tests.test_viewing import NOT_FOUND, FakeS3Client, _login, _video, client, s3

pytestmark = pytest.mark.usefixtures("migrated_db", "clean_users")
__all__ = ["client", "s3"]  # фикстуры из test_viewing

ACTIONS = ("hide", "dismiss", "unhide")


async def _people(client: AsyncClient) -> dict[str, int]:
    ids = {
        "owner": await _login(client, "alice"),
        "vera": await _login(client, "vera"),
        "boris": await _login(client, "boris"),
        "mod": await _login(client, "mod", "moderator"),
        "admin": await _login(client, "root", "admin"),
    }
    client.cookies.clear()
    return ids


async def _report(client: AsyncClient, video_id: int, user_id: int | None, **body: Any) -> Any:
    return await client.post(
        f"/api/videos/{video_id}/reports",
        json={"reason": "spam", **body},
        headers=_as(user_id),
    )


async def _act(client: AsyncClient, action: str, video_id: int, user_id: int | None) -> Any:
    return await client.post(f"/api/moderation/videos/{video_id}/{action}", headers=_as(user_id))


async def _reports() -> list[dict[str, Any]]:
    async with engine.connect() as conn:
        rows = await conn.execute(text("SELECT * FROM reports ORDER BY id"))
        return [dict(row._mapping) for row in rows]


async def _status(video_id: int) -> str:
    async with engine.connect() as conn:
        return (  # type: ignore[no-any-return]
            await conn.execute(text("SELECT status FROM videos WHERE id = :i"), {"i": video_id})
        ).scalar_one()


async def _sees(client: AsyncClient, video_id: int, user_id: int | None) -> bool:
    codes = {
        (await client.get(f"/api/videos/{video_id}{e}", headers=_as(user_id))).status_code
        for e in ("", "/stream", "/thumbnail")
    }
    assert len(codes) == 1, codes  # страница, файл и превью -- всегда одинаково
    return codes == {200}


# --- жалоба ---


async def test_report_rules(client: AsyncClient, s3: FakeS3Client) -> None:
    ids = await _people(client)
    public = await _video(s3, ids["owner"])
    private = await _video(s3, ids["owner"], visibility="private")

    assert (await _report(client, public, None)).status_code == 401
    resp = await _report(client, private, ids["vera"])  # не видит -- как будто нет
    assert (resp.status_code, resp.json()) == (404, NOT_FOUND)
    assert (await _report(client, 999999, ids["vera"])).json() == NOT_FOUND
    assert (await _report(client, public, ids["owner"])).status_code == 400

    first = await _report(client, public, ids["vera"], details="  реклама  ")
    assert first.status_code == 201
    assert set(first.json()) == {"id", "reason", "status", "created_at"}
    again = await _report(client, public, ids["vera"], reason="other")
    assert (again.status_code, again.json()) == (200, first.json())
    rows = await _reports()
    assert len(rows) == 1
    assert (rows[0]["details"], rows[0]["status"]) == ("реклама", "open")

    await _act(client, "dismiss", public, ids["mod"])
    assert (await _report(client, public, ids["vera"])).status_code == 201
    assert [r["status"] for r in await _reports()] == ["resolved", "open"]


@pytest.mark.parametrize(
    "body",
    [
        {"reason": "boring"},
        {},
        {"reason": "spam", "details": "a" * 501},
        {"reason": "spam", "details": "a\u0000b"},
    ],
)
async def test_report_validation(
    client: AsyncClient, s3: FakeS3Client, body: dict[str, Any]
) -> None:
    ids = await _people(client)
    video_id = await _video(s3, ids["owner"])
    resp = await client.post(f"/api/videos/{video_id}/reports", json=body, headers=_as(ids["vera"]))
    assert resp.status_code == 422
    assert await _reports() == []


async def test_report_details_limit_after_strip(client: AsyncClient, s3: FakeS3Client) -> None:
    ids = await _people(client)
    video_id = await _video(s3, ids["owner"])
    resp = await _report(client, video_id, ids["vera"], details=" " + "a" * 500 + " ")
    assert resp.status_code == 201


async def test_concurrent_reports_one_open(client: AsyncClient, s3: FakeS3Client) -> None:
    ids = await _people(client)
    video_id = await _video(s3, ids["owner"])
    responses = await asyncio.gather(*(_report(client, video_id, ids["vera"]) for _ in range(10)))
    codes = sorted(r.status_code for r in responses)
    assert codes == [200] * 9 + [201], codes
    assert len({r.json()["id"] for r in responses}) == 1
    assert len(await _reports()) == 1


async def test_report_on_hidden_video_is_404(client: AsyncClient, s3: FakeS3Client) -> None:
    ids = await _people(client)
    video_id = await _video(s3, ids["owner"], status="hidden")
    resp = await _report(
        client, video_id, ids["mod"]
    )  # модератор видит, но жалоба -- как у зрителя
    assert (resp.status_code, resp.json()) == (404, NOT_FOUND)
    assert await _reports() == []


async def test_repeat_report_races_dismiss(client: AsyncClient, s3: FakeS3Client) -> None:
    ids = await _people(client)
    video_id = await _video(s3, ids["owner"])
    for _ in range(10):
        assert (await _report(client, video_id, ids["vera"])).status_code in (200, 201)
        report, dismiss = await asyncio.gather(
            _report(client, video_id, ids["vera"]), _act(client, "dismiss", video_id, ids["mod"])
        )
        assert report.status_code in (200, 201), report.text
        assert dismiss.status_code == 204, dismiss.text
        # Жалоба до «Отклонить» закрыта им; после -- ровно одна новая открытая.
        open_rows = [r for r in await _reports() if r["status"] == "open"]
        assert len(open_rows) == (1 if report.status_code == 201 else 0)
        if open_rows:
            await _act(client, "dismiss", video_id, ids["mod"])


async def test_dismiss_waits_for_report_in_progress(client: AsyncClient, s3: FakeS3Client) -> None:
    """Детерминированно: «Отклонить» приходит между ON CONFLICT и поиском открытой жалобы."""
    ids = await _people(client)
    video_id = await _video(s3, ids["owner"])
    await _report(client, video_id, ids["vera"])
    paused, resume = asyncio.Event(), asyncio.Event()
    async with SessionLocal() as reporter_session, SessionLocal() as mod_session:
        original = reporter_session.scalar
        calls = 0

        async def scalar(*args: Any, **kwargs: Any) -> Any:
            nonlocal calls
            result = await original(*args, **kwargs)
            calls += 1
            if calls == 2:  # 1 -- FOR SHARE, 2 -- INSERT ... ON CONFLICT DO NOTHING
                paused.set()
                await resume.wait()
            return result

        reporter_session.scalar = scalar  # type: ignore[method-assign]
        vera = await reporter_session.get(User, ids["vera"])
        mod = await mod_session.get(User, ids["mod"])
        assert vera is not None and mod is not None
        reporting = asyncio.create_task(
            moderation.report_video(reporter_session, video_id, vera, ReportReason.spam, "")
        )
        await paused.wait()
        dismissing = asyncio.create_task(moderation.dismiss(mod_session, video_id, mod))
        await asyncio.sleep(0.3)
        assert not dismissing.done()  # ждёт FOR SHARE жалобы
        resume.set()
        report, created = await reporting
        await dismissing
    assert not created
    assert [r["status"] for r in await _reports()] == ["resolved"]


# --- роли ---


@pytest.mark.parametrize("actor", ["anon", "user", "owner", "moderator", "admin"])
async def test_moderation_roles(client: AsyncClient, s3: FakeS3Client, actor: str) -> None:
    ids = await _people(client)
    actor_id = {
        "anon": None,
        "user": ids["vera"],
        "owner": ids["owner"],
        "moderator": ids["mod"],
        "admin": ids["admin"],
    }[actor]
    video_id = await _video(s3, ids["owner"])
    await _report(client, video_id, ids["vera"])
    for path in ("/api/moderation/queue", "/api/moderation/hidden"):
        resp = await client.get(path, headers=_as(actor_id))
        expected = {"anon": 401, "user": 403, "owner": 403}.get(actor, 200)
        assert resp.status_code == expected, path
    for action in ACTIONS:
        resp = await _act(client, action, video_id, actor_id)
        if actor in ("anon", "user", "owner"):
            assert resp.status_code == (401 if actor == "anon" else 403), action
    # Роль проверяется раньше видео: о несуществующем видео 401/403 ничего не говорят.
    resp = await _act(client, "hide", 999999, actor_id)
    if actor in ("moderator", "admin"):
        assert (resp.status_code, resp.json()) == (404, NOT_FOUND)
    else:
        assert resp.status_code == (401 if actor == "anon" else 403)
    if actor in ("anon", "user", "owner"):
        assert await _status(video_id) == "ready"
        assert [r["status"] for r in await _reports()] == ["open"]


# --- действия ---


async def test_hide_resolves_reports_and_conflicts(client: AsyncClient, s3: FakeS3Client) -> None:
    ids = await _people(client)
    video_id = await _video(s3, ids["owner"])
    quiet = await _video(s3, ids["owner"])
    await _report(client, video_id, ids["vera"])
    await _report(client, video_id, ids["boris"], reason="violence")

    assert (await _act(client, "hide", quiet, ids["mod"])).status_code == 409  # нет жалоб
    assert (await _act(client, "hide", video_id, ids["mod"])).status_code == 204
    assert await _status(video_id) == "hidden"
    rows = await _reports()
    assert {(r["status"], r["resolved_by_id"]) for r in rows} == {("resolved", ids["mod"])}
    assert all(r["resolved_at"] is not None for r in rows)
    assert (await _act(client, "hide", video_id, ids["mod"])).status_code == 409
    assert (await _act(client, "dismiss", video_id, ids["mod"])).status_code == 409

    assert (await _act(client, "unhide", video_id, ids["admin"])).status_code == 204
    assert await _status(video_id) == "ready"
    assert (await _act(client, "unhide", video_id, ids["admin"])).status_code == 409


@pytest.mark.parametrize("status", ["uploaded", "processing", "failed"])
async def test_hide_not_ready_is_409(client: AsyncClient, s3: FakeS3Client, status: str) -> None:
    ids = await _people(client)
    video_id = await _video(s3, ids["owner"], status=status)
    async with engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO reports (video_id, reporter_id, reason) VALUES (:v, :u, 'spam')"),
            {"v": video_id, "u": ids["vera"]},
        )
    assert (await _act(client, "hide", video_id, ids["mod"])).status_code == 409
    assert await _status(video_id) == status
    assert [r["status"] for r in await _reports()] == ["open"]  # откат: жалоба не закрыта


async def test_concurrent_hide_one_wins(client: AsyncClient, s3: FakeS3Client) -> None:
    ids = await _people(client)
    video_id = await _video(s3, ids["owner"])
    await _report(client, video_id, ids["vera"])
    responses = await asyncio.gather(
        *(_act(client, "hide", video_id, ids[who]) for who in ("mod", "admin", "mod"))
    )
    assert sorted(r.status_code for r in responses) == [204, 409, 409]


async def test_dismiss_keeps_video(client: AsyncClient, s3: FakeS3Client) -> None:
    ids = await _people(client)
    video_id = await _video(s3, ids["owner"])
    await _report(client, video_id, ids["vera"])
    assert (await _act(client, "dismiss", video_id, ids["admin"])).status_code == 204
    assert await _status(video_id) == "ready"
    assert [(r["status"], r["resolved_by_id"]) for r in await _reports()] == [
        ("resolved", ids["admin"])
    ]
    assert (await _act(client, "dismiss", video_id, ids["admin"])).status_code == 409
    assert (await _act(client, "dismiss", 999999, ids["admin"])).status_code == 404


# --- доступ модератора (решение 2) ---


async def test_moderator_access_follows_open_reports(client: AsyncClient, s3: FakeS3Client) -> None:
    ids = await _people(client)
    video_id = await _video(s3, ids["owner"], visibility="private")
    async with engine.begin() as conn:  # жалуется пользователь с доступом
        await conn.execute(
            text("INSERT INTO video_access (video_id, user_id) VALUES (:v, :u)"),
            {"v": video_id, "u": ids["vera"]},
        )
    for who in ("mod", "admin"):
        assert not await _sees(client, video_id, ids[who])

    assert (await _report(client, video_id, ids["vera"])).status_code == 201
    assert await _sees(client, video_id, ids["mod"])
    assert await _sees(client, video_id, ids["admin"])
    assert not await _sees(client, video_id, ids["boris"])
    await _act(client, "dismiss", video_id, ids["mod"])
    assert not await _sees(client, video_id, ids["mod"])  # закрытая жалоба доступа не даёт

    await _report(client, video_id, ids["vera"])
    await _act(client, "hide", video_id, ids["mod"])
    for who in ("mod", "admin"):
        assert await _sees(client, video_id, ids[who])
    for who in (None, ids["vera"], ids["boris"]):
        assert not await _sees(client, video_id, who)
    for endpoint in ("/stream", "/thumbnail"):  # владельцу -- только метаданные, как в 4a
        resp = await client.get(f"/api/videos/{video_id}{endpoint}", headers=_as(ids["owner"]))
        assert resp.status_code == 404
    await _act(client, "unhide", video_id, ids["mod"])
    assert not await _sees(client, video_id, ids["mod"])
    assert await _sees(client, video_id, ids["vera"])  # выданный доступ вернулся


async def test_hidden_video_disappears_everywhere(client: AsyncClient, s3: FakeS3Client) -> None:
    ids = await _people(client)
    video_id = await _video(s3, ids["owner"], title="Котики")
    await _report(client, video_id, ids["vera"])

    async def visible_in_lists() -> tuple[bool, bool]:
        feed = (await client.get("/api/videos")).json()
        found = (await client.get("/api/videos", params={"q": "котик"})).json()
        return video_id in {v["id"] for v in feed}, video_id in {v["id"] for v in found}

    assert await visible_in_lists() == (True, True)
    await _act(client, "hide", video_id, ids["mod"])
    assert await visible_in_lists() == (False, False)
    for who in (None, ids["vera"], ids["owner"]):
        for method, path in [("GET", "/likes"), ("PUT", "/like"), ("GET", "/comments")]:
            resp = await client.request(method, f"/api/videos/{video_id}{path}", headers=_as(who))
            if who is None and method == "PUT":
                assert resp.status_code == 401
            else:
                assert (resp.status_code, resp.json()) == (404, NOT_FOUND), (who, path)
    meta = (await client.get(f"/api/videos/{video_id}", headers=_as(ids["owner"]))).json()
    assert (meta["status"], meta["thumbnail_url"]) == ("hidden", None)
    mine = (await client.get("/api/videos/mine", headers=_as(ids["owner"]))).json()
    assert (mine[0]["status"], mine[0]["thumbnail_url"]) == ("hidden", None)

    await _act(client, "unhide", video_id, ids["mod"])
    assert await visible_in_lists() == (True, True)
    meta = (await client.get(f"/api/videos/{video_id}", headers=_as(ids["owner"]))).json()
    assert meta["thumbnail_url"] == f"/api/videos/{video_id}/thumbnail"


@pytest.mark.parametrize("status", ["uploaded", "processing", "failed", "hidden"])
async def test_thumbnail_url_only_when_ready(
    client: AsyncClient, s3: FakeS3Client, status: str
) -> None:
    ids = await _people(client)
    video_id = await _video(s3, ids["owner"], status=status)  # thumbnail_key есть
    meta = (await client.get(f"/api/videos/{video_id}", headers=_as(ids["owner"]))).json()
    assert meta["thumbnail_url"] is None


# --- списки ---


async def test_queue_order_fields_and_paging(client: AsyncClient, s3: FakeS3Client) -> None:
    ids = await _people(client)
    one = await _video(s3, ids["owner"], title="<img src=x onerror=alert(1)>")
    two = await _video(s3, ids["owner"])
    early = await _video(s3, ids["owner"])
    resolved = await _video(s3, ids["owner"])
    await _report(client, early, ids["vera"])
    await _report(client, one, ids["boris"], details="<img src=x onerror=alert(1)>")
    await _report(client, two, ids["vera"], reason="copyright")
    await _report(client, two, ids["boris"], reason="other", details="подробно")
    await _report(client, resolved, ids["vera"])
    await _act(client, "dismiss", resolved, ids["mod"])

    resp = await client.get("/api/moderation/queue", headers=_as(ids["mod"]))
    queue = resp.json()
    assert [v["id"] for v in queue] == [two, early, one]  # больше жалоб, затем старше
    assert set(queue[0]) == {
        "id", "title", "owner_username", "status", "visibility", "thumbnail_url", "duration_s",
        "reports",
    }  # fmt: skip
    assert queue[0]["thumbnail_url"] == f"/api/videos/{two}/thumbnail"
    assert [(r["reporter_username"], r["reason"], r["details"]) for r in queue[0]["reports"]] == [
        ("vera", "copyright", ""),
        ("boris", "other", "подробно"),
    ]
    assert set(queue[0]["reports"][0]) == {"reporter_username", "reason", "details", "created_at"}
    page = await client.get(
        "/api/moderation/queue", params={"limit": 1, "offset": 1}, headers=_as(ids["mod"])
    )
    assert [v["id"] for v in page.json()] == [early]


async def test_hidden_list(client: AsyncClient, s3: FakeS3Client) -> None:
    ids = await _people(client)
    old = await _video(s3, ids["owner"], status="hidden", created_at="2026-01-01T00:00:00Z")
    new = await _video(s3, ids["owner"], status="hidden", created_at="2026-02-01T00:00:00Z")
    await _video(s3, ids["owner"])
    resp = await client.get("/api/moderation/hidden", headers=_as(ids["admin"]))
    hidden = resp.json()
    assert [v["id"] for v in hidden] == [new, old]
    assert hidden[0]["thumbnail_url"] == f"/api/videos/{new}/thumbnail"
    assert hidden[0]["reports"] == []
    page = await client.get(
        "/api/moderation/hidden", params={"limit": 1, "offset": 1}, headers=_as(ids["admin"])
    )
    assert [v["id"] for v in page.json()] == [old]


@pytest.mark.parametrize("query", ["limit=0", "limit=51", "offset=-1", "offset=1000001"])
async def test_lists_validation(client: AsyncClient, query: str) -> None:
    ids = await _people(client)
    for path in ("queue", "hidden"):
        resp = await client.get(f"/api/moderation/{path}?{query}", headers=_as(ids["mod"]))
        assert resp.status_code == 422


# --- БД ---


async def test_reports_cascade_and_set_null(client: AsyncClient, s3: FakeS3Client) -> None:
    ids = await _people(client)
    kept = await _video(s3, ids["owner"])
    gone = await _video(s3, ids["owner"])
    await _report(client, kept, ids["vera"])
    await _report(client, gone, ids["vera"])
    await _act(client, "dismiss", kept, ids["mod"])
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM videos WHERE id = :i"), {"i": gone})
        await conn.execute(text("DELETE FROM users WHERE id = :i"), {"i": ids["mod"]})
    rows = await _reports()
    assert [(r["video_id"], r["status"], r["resolved_by_id"]) for r in rows] == [
        (kept, "resolved", None)
    ]


def test_migration_0006_down_and_up() -> None:
    """Откат и повторное применение на БД с данными задач 1-5."""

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
            "WITH u AS (INSERT INTO users (username, password_hash) VALUES ('m1', 'x') "
            "RETURNING id), v AS (INSERT INTO videos (owner_id, title, visibility, storage_key, "
            "size_bytes) SELECT id, 't', 'public', 'k', 1 FROM u RETURNING id, owner_id) "
            "INSERT INTO reports (video_id, reporter_id, reason) SELECT id, owner_id, 'spam' FROM v"
        )
    )
    config = Config(str(ROOT / "alembic.ini"))
    command.downgrade(config, "0005")
    assert asyncio.run(run("SELECT to_regclass('reports') IS NULL"))
    assert asyncio.run(run("SELECT count(*) FROM videos")) == 1
    command.upgrade(config, "head")
    assert asyncio.run(run("SELECT count(*) FROM reports")) == 0
    asyncio.run(run("TRUNCATE users RESTART IDENTITY CASCADE"))
