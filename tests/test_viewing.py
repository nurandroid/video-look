import contextlib
import io
import re
import uuid
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any

import pytest
from botocore.exceptions import ClientError
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.api.deps import get_current_user_optional
from app.db.session import SessionLocal, engine
from app.main import CSP, app
from app.services import storage
from app.services.auth import create_token
from app.services.videos import RangeNotSatisfiable, parse_range

pytestmark = pytest.mark.usefixtures("migrated_db", "clean_users")

PASSWORD = "correct-horse"
DATA = bytes(range(256)) * 4  # 1024 байта
SIZE = len(DATA)
NOT_FOUND = {"detail": "Video not found"}


class FakeBody:
    def __init__(self, data: bytes) -> None:
        self._buf = io.BytesIO(data)
        self.closed = False
        self.reads: list[int] = []
        self.pool_in_use: list[int] = []

    def read(self, n: int) -> bytes:
        # Сколько соединений БД занято, пока клиенту отдаётся тело ответа.
        self.pool_in_use.append(engine.pool.checkedout())  # type: ignore[attr-defined]
        chunk = self._buf.read(n)
        self.reads.append(len(chunk))
        return chunk

    def close(self) -> None:
        self.closed = True


class FakeS3Client:
    """Подмена boto3-клиента на границе storage.py: видно, какой Range ушёл в S3."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.ranges: list[str | None] = []
        self.bodies: list[FakeBody] = []

    def head_object(self, Bucket: str, Key: str) -> dict[str, Any]:  # noqa: N803
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "404"}}, "HeadObject")
        return {"ContentLength": len(self.objects[Key])}

    def get_object(self, Bucket: str, Key: str, Range: str | None = None) -> dict[str, Any]:  # noqa: N803
        self.ranges.append(Range)
        data = self.objects[Key]
        if Range:
            match = re.fullmatch(r"bytes=(\d+)-(\d+)", Range)
            assert match, Range
            data = data[int(match[1]) : int(match[2]) + 1]
        body = FakeBody(data)
        self.bodies.append(body)
        return {"Body": body}


@pytest.fixture
def s3(monkeypatch: pytest.MonkeyPatch) -> FakeS3Client:
    fake = FakeS3Client()
    monkeypatch.setattr(storage, "_client", lambda: fake)
    return fake


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


async def _login(client: AsyncClient, username: str, role: str = "user") -> int:
    client.cookies.clear()
    resp = await client.post(
        "/api/auth/register", json={"username": username, "password": PASSWORD}
    )
    user_id: int = resp.json()["id"]
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE users SET role = :r WHERE id = :i"), {"r": role, "i": user_id}
        )
    return user_id


async def _video(
    s3: FakeS3Client,
    owner_id: int,
    *,
    status: str = "ready",
    visibility: str = "public",
    thumbnail: bool = True,
    created_at: str = "2026-01-01T00:00:00Z",
    title: str = "t",
) -> int:
    prefix = f"videos/{uuid.uuid4()}"
    s3.objects[f"{prefix}/video.mp4"] = DATA
    s3.objects[f"{prefix}/thumb.jpg"] = b"\xff\xd8jpeg"
    async with engine.begin() as conn:
        return (  # type: ignore[no-any-return]
            await conn.execute(
                text(
                    "INSERT INTO videos (owner_id, title, visibility, status, storage_key, "
                    "thumbnail_key, duration_s, size_bytes, created_at) VALUES "
                    "(:o, :t, :v, :s, :k, :th, 61.5, 1, :c) RETURNING id"
                ),
                {
                    "o": owner_id,
                    "t": title,
                    "v": visibility,
                    "s": status,
                    "k": f"{prefix}/video.mp4",
                    "th": f"{prefix}/thumb.jpg" if thumbnail else None,
                    "c": datetime.fromisoformat(created_at),
                },
            )
        ).scalar_one()


# --- кто что видит ---

STATUSES = ["ready", "uploaded", "processing", "failed", "hidden"]
VISIBILITIES = ["public", "private"]


def _expected(
    viewer: str, visibility: str, status: str, endpoint: str, reported: bool = False
) -> int:
    owner = viewer == "owner"
    # Выданный доступ открывает только готовое видео; метаданные в любом статусе -- владельцу.
    if status == "ready" and (visibility == "public" or viewer in ("owner", "granted")):
        return 200
    if owner and endpoint == "":
        return 200  # метаданные владельцу в любом статусе
    # Модерация (задача 7): скрытое или готовое с открытой жалобой.
    if viewer in ("moderator", "admin") and (
        status == "hidden" or (status == "ready" and reported)
    ):
        return 200
    return 404


async def _report_all(client: AsyncClient) -> None:
    """Открытая жалоба постороннего пользователя на каждое видео."""
    carol = await _login(client, "carol")
    client.cookies.clear()
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO reports (video_id, reporter_id, reason) "
                "SELECT id, :u, 'spam' FROM videos"
            ),
            {"u": carol},
        )


@pytest.mark.parametrize("reported", [False, True])
@pytest.mark.parametrize("viewer", ["anon", "user", "moderator", "admin", "granted", "owner"])
async def test_access_table(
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
        await client.post("/api/auth/login", json={"username": "alice", "password": PASSWORD})
    if viewer == "anon":
        client.cookies.clear()
    elif viewer == "granted":
        bob = await _login(client, "bob")
        async with engine.begin() as conn:
            await conn.execute(
                text("INSERT INTO video_access (video_id, user_id) SELECT id, :u FROM videos"),
                {"u": bob},
            )
        feed = {v["id"] for v in (await client.get("/api/videos")).json()}
        assert feed == {videos["public", "ready"]}  # приватного в ленте нет и с доступом
    elif viewer != "owner":
        await _login(client, "bob", viewer)
    missing = await client.get("/api/videos/999999")
    assert (missing.status_code, missing.json()) == (404, NOT_FOUND)

    for (vis, st), video_id in videos.items():
        for endpoint in ("", "/stream", "/thumbnail"):
            resp = await client.get(f"/api/videos/{video_id}{endpoint}")
            expected = _expected(viewer, vis, st, endpoint, reported)
            assert resp.status_code == expected, (vis, st, endpoint)
            if expected == 404:
                assert resp.json() == NOT_FOUND


async def test_thumbnail_missing_is_404(client: AsyncClient, s3: FakeS3Client) -> None:
    owner_id = await _login(client, "alice")
    video_id = await _video(s3, owner_id, thumbnail=False)
    resp = await client.get(f"/api/videos/{video_id}/thumbnail")
    assert (resp.status_code, resp.json()) == (404, NOT_FOUND)
    assert (await client.get(f"/api/videos/{video_id}")).json()["thumbnail_url"] is None


async def test_thumbnail_ok(client: AsyncClient, s3: FakeS3Client) -> None:
    owner_id = await _login(client, "alice")
    video_id = await _video(s3, owner_id)
    client.cookies.clear()
    resp = await client.get(f"/api/videos/{video_id}/thumbnail")
    assert resp.status_code == 200
    assert resp.content == b"\xff\xd8jpeg"
    assert resp.headers["content-type"] == "image/jpeg"
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["cache-control"] == "private"


# --- поля ответа ---

FIELDS = {
    "id",
    "owner_id",
    "owner_username",
    "title",
    "description",
    "visibility",
    "status",
    "size_bytes",
    "duration_s",
    "created_at",
    "stream_url",
    "thumbnail_url",
}


async def test_response_fields_without_s3_keys(client: AsyncClient, s3: FakeS3Client) -> None:
    owner_id = await _login(client, "alice")
    video_id = await _video(s3, owner_id)
    single = await client.get(f"/api/videos/{video_id}")
    feed = await client.get("/api/videos")
    assert set(single.json()) == FIELDS
    assert [set(v) for v in feed.json()] == [FIELDS]
    body = single.json()
    assert body["owner_username"] == "alice"
    assert body["duration_s"] == 61.5
    assert body["stream_url"] == f"/api/videos/{video_id}/stream"
    assert body["thumbnail_url"] == f"/api/videos/{video_id}/thumbnail"
    for key in s3.objects:
        prefix = key.split("/")[1]  # uuid из ключа S3
        assert prefix not in single.text
        assert prefix not in feed.text


# --- лента ---


async def test_feed_filters_and_orders(client: AsyncClient, s3: FakeS3Client) -> None:
    alice = await _login(client, "alice")
    bob = await _login(client, "bob")
    old = await _video(s3, alice, created_at="2026-01-01T00:00:00Z")
    tie_a = await _video(s3, bob, created_at="2026-02-01T00:00:00Z")
    tie_b = await _video(s3, alice, created_at="2026-02-01T00:00:00Z")
    new = await _video(s3, bob, created_at="2026-03-01T00:00:00Z")
    for st in ("processing", "failed", "hidden", "uploaded"):
        await _video(s3, bob, status=st)
    await _video(s3, bob, visibility="private")  # своё приватное в ленте тоже не видно
    resp = await client.get("/api/videos")
    assert [v["id"] for v in resp.json()] == [new, tie_b, tie_a, old]
    page = await client.get("/api/videos", params={"limit": 2, "offset": 1})
    assert [v["id"] for v in page.json()] == [tie_b, tie_a]


async def test_feed_default_and_max_limit(client: AsyncClient, s3: FakeS3Client) -> None:
    owner_id = await _login(client, "alice")
    for _ in range(51):
        await _video(s3, owner_id)
    assert len((await client.get("/api/videos")).json()) == 24
    assert len((await client.get("/api/videos?limit=50")).json()) == 50


@pytest.mark.parametrize(
    "query", ["limit=0", "limit=51", "limit=-1", "offset=-1", "offset=1000001", "limit=x"]
)
async def test_feed_validation(client: AsyncClient, query: str) -> None:
    assert (await client.get(f"/api/videos?{query}")).status_code == 422


# --- раздача файла ---


@pytest.mark.parametrize(
    ("header", "status", "start", "end"),
    [
        ("bytes=0-99", 206, 0, 99),
        ("bytes=100-", 206, 100, SIZE - 1),
        ("bytes=-500", 206, SIZE - 500, SIZE - 1),
        ("bytes=1000-5000", 206, 1000, SIZE - 1),
        ("bytes=-5000", 206, 0, SIZE - 1),
        ("bytes=0-1,5-6", 200, 0, SIZE - 1),
        ("bytes=abc", 200, 0, SIZE - 1),
        ("items=0-5", 200, 0, SIZE - 1),
        (None, 200, 0, SIZE - 1),
    ],
)
async def test_stream_ranges(
    client: AsyncClient,
    s3: FakeS3Client,
    header: str | None,
    status: int,
    start: int,
    end: int,
) -> None:
    owner_id = await _login(client, "alice")
    video_id = await _video(s3, owner_id)
    client.cookies.clear()
    headers = {"Range": header} if header else {}
    resp = await client.get(f"/api/videos/{video_id}/stream", headers=headers)
    assert resp.status_code == status
    assert resp.content == DATA[start : end + 1]
    assert resp.headers["content-length"] == str(end - start + 1)
    assert resp.headers["accept-ranges"] == "bytes"
    assert resp.headers["content-type"] == "video/mp4"
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["cache-control"] == "private"
    if status == 206:
        assert resp.headers["content-range"] == f"bytes {start}-{end}/{SIZE}"
        assert s3.ranges == [f"bytes={start}-{end}"]
    else:
        assert "content-range" not in resp.headers
        assert s3.ranges == [None]
    assert all(body.closed for body in s3.bodies)


async def test_security_headers(client: AsyncClient, s3: FakeS3Client) -> None:
    owner_id = await _login(client, "alice")
    video_id = await _video(s3, owner_id)
    stream = f"/api/videos/{video_id}/stream"
    responses = [
        await client.get("/"),
        await client.get("/api/videos"),
        await client.get(stream),
        await client.get(stream, headers={"Range": "bytes=0-9"}),
    ]
    assert [r.status_code for r in responses] == [200, 200, 200, 206]
    for resp in responses:
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.headers["x-frame-options"] == "DENY"
        assert resp.headers["referrer-policy"] == "same-origin"
        assert resp.headers["content-security-policy"] == CSP
    docs = await client.get("/docs")
    assert docs.status_code == 200
    assert "content-security-policy" not in docs.headers
    assert docs.headers["x-frame-options"] == "DENY"


@pytest.mark.parametrize("header", ["bytes=1024-", "bytes=5000-6000", "bytes=5-3", "bytes=-0"])
async def test_stream_unsatisfiable(client: AsyncClient, s3: FakeS3Client, header: str) -> None:
    owner_id = await _login(client, "alice")
    video_id = await _video(s3, owner_id)
    resp = await client.get(f"/api/videos/{video_id}/stream", headers={"Range": header})
    assert resp.status_code == 416
    assert resp.headers["content-range"] == f"bytes */{SIZE}"
    assert resp.headers["accept-ranges"] == "bytes"
    assert s3.ranges == []  # в S3 за телом не ходили


async def test_stream_reads_in_chunks(s3: FakeS3Client, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(storage, "CHUNK_SIZE", 100)
    s3.objects["k"] = DATA
    chunks = [c async for c in storage.stream_object("k", (0, 349))]
    assert [len(c) for c in chunks] == [100, 100, 100, 50]
    assert s3.bodies[0].reads == [100, 100, 100, 50, 0]
    assert s3.bodies[0].closed


@pytest.mark.parametrize("endpoint", ["/stream", "/thumbnail"])
async def test_s3_body_closed_when_client_disconnects(
    client: AsyncClient, s3: FakeS3Client, monkeypatch: pytest.MonkeyPatch, endpoint: str
) -> None:
    owner_id = await _login(client, "alice")
    video_id = await _video(s3, owner_id)
    monkeypatch.setattr(storage, "CHUNK_SIZE", 4)
    sent: list[bytes] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.body" and message.get("body"):
            if sent:
                raise OSError("client disconnected")  # так сервер сообщает об обрыве
            sent.append(message["body"])

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": f"/api/videos/{video_id}{endpoint}",
        "raw_path": f"/api/videos/{video_id}{endpoint}".encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [(b"host", b"test")],
        "client": ("127.0.0.1", 1),
        "server": ("test", 80),
    }
    with contextlib.suppress(Exception):
        await app(scope, receive, send)
    assert len(sent) == 1
    assert s3.bodies[0].closed  # сразу после обрыва, без сборки мусора


@pytest.mark.parametrize(
    ("header", "size", "expected"),
    [
        (None, 10, None),
        ("", 10, None),
        ("bytes=0-0", 10, (0, 0)),
        ("bytes=3-", 10, (3, 9)),
        ("bytes=-3", 10, (7, 9)),
        ("bytes=-30", 10, (0, 9)),
        ("bytes=2-30", 10, (2, 9)),
        ("bytes=9-9", 10, (9, 9)),
        ("bytes=-", 10, None),
        ("bytes=1-2,4-5", 10, None),
        ("bytes=a-b", 10, None),
        ("bytes= 1-2", 10, None),
        ("bytes=" + "9" * 5000 + "-", 10, None),
    ],
)
def test_parse_range(header: str | None, size: int, expected: tuple[int, int] | None) -> None:
    assert parse_range(header, size) == expected


@pytest.mark.parametrize(
    ("header", "size"),
    [("bytes=10-", 10), ("bytes=10-20", 10), ("bytes=5-4", 10), ("bytes=-0", 10), ("bytes=-1", 0)],
)
def test_parse_range_unsatisfiable(header: str, size: int) -> None:
    with pytest.raises(RangeNotSatisfiable):
        parse_range(header, size)


# --- необязательный вход ---


@pytest.mark.parametrize("token", [None, "garbage", "deleted"])
async def test_optional_user_is_anonymous(token: str | None) -> None:
    if token == "deleted":
        token = create_token(999999)
    async with SessionLocal() as session:
        assert await get_current_user_optional(session, token) is None


async def test_bad_cookie_still_sees_public(client: AsyncClient, s3: FakeS3Client) -> None:
    owner_id = await _login(client, "alice")
    video_id = await _video(s3, owner_id)
    client.cookies.clear()
    client.cookies.set("access_token", "garbage")
    assert (await client.get(f"/api/videos/{video_id}")).status_code == 200
    assert (await client.get("/api/videos")).status_code == 200


@pytest.mark.parametrize("endpoint", ["/stream", "/thumbnail"])
@pytest.mark.parametrize("logged_in", [False, True])
async def test_db_connection_released_before_body(
    client: AsyncClient, s3: FakeS3Client, endpoint: str, logged_in: bool
) -> None:
    owner_id = await _login(client, "alice")
    # Вошедший владелец смотрит своё приватное: сессия проверки cookie точно работала.
    video_id = await _video(s3, owner_id, visibility="private" if logged_in else "public")
    if not logged_in:
        client.cookies.clear()
    resp = await client.get(f"/api/videos/{video_id}{endpoint}")
    assert resp.status_code == 200
    assert s3.bodies[0].pool_in_use and set(s3.bodies[0].pool_in_use) == {0}


@pytest.mark.parametrize("endpoint", ["", "/stream", "/thumbnail"])
@pytest.mark.parametrize(
    ("video_id", "status"), [(0, 422), (-1, 422), (2**31, 422), (2**31 - 1, 404)]
)
async def test_video_id_range(
    client: AsyncClient, endpoint: str, video_id: int, status: int
) -> None:
    assert (await client.get(f"/api/videos/{video_id}{endpoint}")).status_code == status
