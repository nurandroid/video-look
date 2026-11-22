import asyncio
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import jwt
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.config import settings
from app.db.session import engine
from app.main import app
from app.services import auth as auth_service

PASSWORD = "correct-horse"

pytestmark = pytest.mark.usefixtures("migrated_db", "clean_users")


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


async def _register(client: AsyncClient, username: str = "alice") -> dict[str, object]:
    resp = await client.post(
        "/api/auth/register", json={"username": username, "password": PASSWORD}
    )
    assert resp.status_code == 201
    return resp.json()  # type: ignore[no-any-return]


async def _set_role(user_id: object, role: str) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE users SET role = :r WHERE id = :i"), {"r": role, "i": user_id}
        )


async def _login_as(client: AsyncClient, username: str, role: str) -> dict[str, object]:
    user = await _register(client, username)
    await _set_role(user["id"], role)
    return user


# --- регистрация ---


async def test_register_ok(client: AsyncClient) -> None:
    resp = await client.post("/api/auth/register", json={"username": "alice", "password": PASSWORD})
    assert resp.status_code == 201
    body = resp.json()
    assert body["username"] == "alice"
    assert body["role"] == "user"
    assert "password" not in body and "password_hash" not in body
    assert PASSWORD not in resp.text
    set_cookie = resp.headers["set-cookie"].lower()
    assert "httponly" in set_cookie and "samesite=lax" in set_cookie


async def test_register_stores_only_argon2_hash(client: AsyncClient) -> None:
    await _register(client)
    async with engine.connect() as conn:
        stored = (await conn.execute(text("SELECT password_hash FROM users"))).scalar_one()
    assert stored.startswith("$argon2")
    assert PASSWORD not in stored


@pytest.mark.parametrize("other", ["alice", "ALICE", "Alice"])
async def test_register_duplicate_is_case_insensitive(client: AsyncClient, other: str) -> None:
    await _register(client, "alice")
    resp = await client.post("/api/auth/register", json={"username": other, "password": PASSWORD})
    assert resp.status_code == 409


@pytest.mark.parametrize(
    "payload",
    [
        {"username": "ab", "password": PASSWORD},
        {"username": "a" * 31, "password": PASSWORD},
        {"username": "bad name!", "password": PASSWORD},
        {"username": "alice", "password": "short"},
        {"username": "alice"},
    ],
)
async def test_register_invalid_data(client: AsyncClient, payload: dict[str, str]) -> None:
    resp = await client.post("/api/auth/register", json=payload)
    assert resp.status_code == 422


async def test_register_cannot_set_role(client: AsyncClient) -> None:
    resp = await client.post(
        "/api/auth/register", json={"username": "mallory", "password": PASSWORD, "role": "admin"}
    )
    assert resp.status_code == 201
    assert resp.json()["role"] == "user"


@pytest.mark.parametrize("secure", [True, False])
async def test_cookie_secure_flag(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, secure: bool
) -> None:
    monkeypatch.setattr(settings, "cookie_secure", secure)
    resp = await client.post("/api/auth/register", json={"username": "alice", "password": PASSWORD})
    cookie_attrs = [part.strip().lower() for part in resp.headers["set-cookie"].split(";")]
    assert ("secure" in cookie_attrs) is secure


# --- вход ---


async def test_login_ok(client: AsyncClient) -> None:
    await _register(client)
    client.cookies.clear()
    resp = await client.post("/api/auth/login", json={"username": "ALICE", "password": PASSWORD})
    assert resp.status_code == 200
    assert "password_hash" not in resp.json()
    set_cookie = resp.headers["set-cookie"].lower()
    assert "httponly" in set_cookie and "samesite=lax" in set_cookie
    assert (await client.get("/api/auth/me")).status_code == 200


async def test_login_failures_are_indistinguishable(client: AsyncClient) -> None:
    await _register(client)
    client.cookies.clear()
    wrong = await client.post(
        "/api/auth/login", json={"username": "alice", "password": "nope-nope"}
    )
    unknown = await client.post(
        "/api/auth/login", json={"username": "ghost", "password": "nope-nope"}
    )
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json() == unknown.json()
    assert "set-cookie" not in wrong.headers and "set-cookie" not in unknown.headers


# --- лимит входа ---


async def _login(client: AsyncClient, username: str, password: str) -> int:
    resp = await client.post("/api/auth/login", json={"username": username, "password": password})
    return resp.status_code


async def test_login_limit_blocks_even_correct_password(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _register(client)
    client.cookies.clear()
    for i in range(auth_service.LOGIN_MAX_FAILURES):
        # Неизвестный username считается неудачей так же, как неверный пароль.
        assert await _login(client, "ghost" if i % 2 else "alice", "nope-nope") == 401
    blocked = await client.post("/api/auth/login", json={"username": "alice", "password": PASSWORD})
    assert blocked.status_code == 429
    assert blocked.json() == {"detail": "Too many login attempts"}
    assert 0 < int(blocked.headers["retry-after"]) <= auth_service.LOGIN_WINDOW_S
    assert "set-cookie" not in blocked.headers

    other_ip = ASGITransport(app=app, client=("10.0.0.2", 1234))
    async with AsyncClient(transport=other_ip, base_url="http://test") as other:
        assert await _login(other, "alice", PASSWORD) == 200

    later = time.monotonic() + auth_service.LOGIN_WINDOW_S + 1
    monkeypatch.setattr(auth_service, "_clock", lambda: later)
    assert await _login(client, "alice", PASSWORD) == 200


async def test_login_success_does_not_reset_failures(client: AsyncClient) -> None:
    # Атакующий входит в свою учётку между попытками подобрать чужой пароль.
    await _register(client)
    client.cookies.clear()
    for _ in range(auth_service.LOGIN_MAX_FAILURES - 1):
        assert await _login(client, "alice", "nope-nope") == 401
    assert await _login(client, "alice", PASSWORD) == 200
    assert await _login(client, "alice", "nope-nope") == 401
    assert await _login(client, "alice", PASSWORD) == 429


async def test_login_successes_are_not_counted(client: AsyncClient) -> None:
    await _register(client)
    client.cookies.clear()
    for _ in range(15):
        assert await _login(client, "alice", PASSWORD) == 200


async def test_login_limit_holds_for_parallel_requests(client: AsyncClient) -> None:
    await _register(client)
    client.cookies.clear()
    codes = await asyncio.gather(*(_login(client, "alice", "nope-nope") for _ in range(20)))
    assert sorted(codes) == [401] * 10 + [429] * 10


# --- me ---


async def test_me_without_cookie(client: AsyncClient) -> None:
    assert (await client.get("/api/auth/me")).status_code == 401


async def test_me_ok_has_no_hash(client: AsyncClient) -> None:
    await _register(client)
    resp = await client.get("/api/auth/me")
    assert resp.status_code == 200
    assert resp.json()["username"] == "alice"
    assert "password_hash" not in resp.json()


def _token(secret: str, exp: datetime, algorithm: str = "HS256") -> str:
    return jwt.encode({"sub": "1", "exp": exp}, secret, algorithm=algorithm)


async def test_me_forged_token(client: AsyncClient) -> None:
    await _register(client)
    client.cookies.clear()
    exp = datetime.now(UTC) + timedelta(hours=1)
    client.cookies.set("access_token", _token("x" * 40, exp))
    assert (await client.get("/api/auth/me")).status_code == 401


async def test_me_expired_token(client: AsyncClient) -> None:
    await _register(client)
    client.cookies.clear()
    exp = datetime.now(UTC) - timedelta(seconds=10)
    client.cookies.set("access_token", _token(settings.jwt_secret, exp))
    assert (await client.get("/api/auth/me")).status_code == 401


async def test_me_unsigned_token(client: AsyncClient) -> None:
    await _register(client)
    client.cookies.clear()
    unsigned = jwt.encode({"sub": "1"}, key=None, algorithm="none")  # type: ignore[arg-type]
    client.cookies.set("access_token", unsigned)
    assert (await client.get("/api/auth/me")).status_code == 401


# --- logout ---


async def test_logout(client: AsyncClient) -> None:
    await _register(client)
    resp = await client.post("/api/auth/logout")
    assert resp.status_code == 204
    assert "access_token" in resp.headers["set-cookie"]
    assert (await client.get("/api/auth/me")).status_code == 401


async def test_logout_without_cookie_sets_no_cookie(client: AsyncClient) -> None:
    # Так приходит POST с чужого сайта: SameSite=Lax не отправляет cookie.
    resp = await client.post("/api/auth/logout")
    assert resp.status_code == 204
    assert "set-cookie" not in resp.headers


# --- роли ---


async def test_role_change_requires_login(client: AsyncClient) -> None:
    resp = await client.patch("/api/users/1/role", json={"role": "moderator"})
    assert resp.status_code == 401


@pytest.mark.parametrize("role", ["user", "moderator"])
async def test_role_change_forbidden(client: AsyncClient, role: str) -> None:
    target = await _register(client, "target")
    await _login_as(client, "actor", role)
    resp = await client.patch(f"/api/users/{target['id']}/role", json={"role": "admin"})
    assert resp.status_code == 403


async def test_role_change_by_admin(client: AsyncClient) -> None:
    target = await _register(client, "target")
    await _login_as(client, "boss", "admin")
    resp = await client.patch(f"/api/users/{target['id']}/role", json={"role": "moderator"})
    assert resp.status_code == 200
    assert resp.json()["role"] == "moderator"
    assert "password_hash" not in resp.json()


async def test_role_change_unknown_user_and_bad_role(client: AsyncClient) -> None:
    admin = await _login_as(client, "boss", "admin")
    assert (await client.patch("/api/users/9999/role", json={"role": "user"})).status_code == 404
    resp = await client.patch(f"/api/users/{admin['id']}/role", json={"role": "root"})
    assert resp.status_code == 422


async def test_admin_cannot_demote_self(client: AsyncClient) -> None:
    admin = await _login_as(client, "boss", "admin")
    resp = await client.patch(f"/api/users/{admin['id']}/role", json={"role": "user"})
    assert resp.status_code == 400
    assert (await client.get("/api/auth/me")).json()["role"] == "admin"


# --- прочее ---


async def test_static_pages_and_docs(client: AsyncClient) -> None:
    pages = ("/", "/watch.html", "/header.js", "/login.html", "/register.html", "/style.css")
    for path in (*pages, "/auth.js", "/docs"):
        assert (await client.get(path)).status_code == 200, path
