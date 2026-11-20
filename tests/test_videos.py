import re
from collections.abc import AsyncIterator
from typing import BinaryIO

import pytest
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import text

from app.config import settings
from app.db.session import engine
from app.main import app
from app.services import storage

PASSWORD = "correct-horse"
CONTENT = b"x" * 5000

pytestmark = pytest.mark.usefixtures("migrated_db", "clean_users")


class FakeS3:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.fail_upload = False

    async def upload(self, fileobj: BinaryIO, key: str) -> None:
        if self.fail_upload:
            raise RuntimeError("s3 down")
        self.objects[key] = fileobj.read()

    async def delete(self, key: str) -> None:
        self.objects.pop(key, None)


@pytest.fixture
def s3(monkeypatch: pytest.MonkeyPatch) -> FakeS3:
    fake = FakeS3()
    monkeypatch.setattr(storage, "upload_object", fake.upload)
    monkeypatch.setattr(storage, "delete_object", fake.delete)
    return fake


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


async def _login(client: AsyncClient, username: str, role: str = "user") -> int:
    resp = await client.post(
        "/api/auth/register", json={"username": username, "password": PASSWORD}
    )
    user_id: int = resp.json()["id"]
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE users SET role = :r WHERE id = :i"), {"r": role, "i": user_id}
        )
    return user_id


async def _upload(
    client: AsyncClient,
    filename: str = "clip.mp4",
    title: str = "My video",
    **extra: str,
) -> Response:
    return await client.post(
        "/api/videos",
        data={"title": title, **extra},
        files={"file": (filename, CONTENT, "video/mp4")},
    )


async def _count_videos() -> int:
    async with engine.connect() as conn:
        return (await conn.execute(text("SELECT count(*) FROM videos"))).scalar_one()


# --- загрузка ---


async def test_upload_requires_login(client: AsyncClient, s3: FakeS3) -> None:
    resp = await _upload(client)
    assert resp.status_code == 401
    assert not s3.objects


async def test_upload_ok_defaults_to_private(client: AsyncClient, s3: FakeS3) -> None:
    owner_id = await _login(client, "alice")
    resp = await _upload(client, filename="../../evil name.MP4")
    assert resp.status_code == 201
    body = resp.json()
    assert body["status"] == "uploaded"
    assert body["visibility"] == "private"
    assert body["size_bytes"] == len(CONTENT)
    assert body["owner_id"] == owner_id
    async with engine.connect() as conn:
        key = (await conn.execute(text("SELECT storage_key FROM videos"))).scalar_one()
    assert re.fullmatch(r"videos/[0-9a-f-]{36}/original\.mp4", key)
    assert "evil" not in key
    assert s3.objects[key] == CONTENT


async def test_upload_public(client: AsyncClient, s3: FakeS3) -> None:
    await _login(client, "alice")
    resp = await _upload(client, visibility="public", description="d")
    assert resp.status_code == 201
    assert resp.json()["visibility"] == "public"


async def test_upload_without_content_length(client: AsyncClient, s3: FakeS3) -> None:
    await _login(client, "alice")

    async def body() -> AsyncIterator[bytes]:
        yield b"--b\r\n"

    resp = await client.post(
        "/api/videos", content=body(), headers={"Content-Type": "multipart/form-data; boundary=b"}
    )
    assert resp.status_code == 411


async def test_upload_oversized_content_length_rejected(
    client: AsyncClient, s3: FakeS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _login(client, "alice")
    monkeypatch.setattr(settings, "max_upload_mb", 1)
    resp = await client.post(
        "/api/videos",
        content=b"not read",
        headers={
            "Content-Type": "multipart/form-data; boundary=b",
            "Content-Length": str(50 * 1024 * 1024),
        },
    )
    assert resp.status_code == 413
    assert not s3.objects


@pytest.mark.parametrize(("length", "status"), [("9" * 5000, 413), ("12abc", 400)])
async def test_upload_bad_content_length(
    client: AsyncClient, s3: FakeS3, length: str, status: int
) -> None:
    await _login(client, "alice")
    resp = await client.post(
        "/api/videos",
        content=b"x",
        headers={"Content-Type": "multipart/form-data; boundary=b", "Content-Length": length},
    )
    assert resp.status_code == status


async def test_upload_actual_size_rechecked(
    client: AsyncClient, s3: FakeS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _login(client, "alice")
    monkeypatch.setattr("app.api.videos.ENVELOPE_SLACK", 10_000_000)
    monkeypatch.setattr(settings, "max_upload_mb", 1)
    resp = await client.post(
        "/api/videos",
        data={"title": "t"},
        files={"file": ("a.mp4", b"x" * (1024 * 1024 + 1), "video/mp4")},
    )
    assert resp.status_code == 413
    assert not s3.objects
    assert await _count_videos() == 0


@pytest.mark.parametrize("filename", ["a.exe", "a.mp4.php", "noext", "a.", ".mp4x"])
async def test_upload_bad_extension(client: AsyncClient, s3: FakeS3, filename: str) -> None:
    await _login(client, "alice")
    resp = await _upload(client, filename=filename)
    assert resp.status_code == 415
    assert not s3.objects


@pytest.mark.parametrize(
    "extra",
    [
        {"title": ""},
        {"title": "a" * 101},
        {"description": "a" * 5001},
        {"visibility": "x"},
        {"title": "a\x00b"},
        {"description": "a\x00b"},
    ],
)
async def test_upload_validation(client: AsyncClient, s3: FakeS3, extra: dict[str, str]) -> None:
    await _login(client, "alice")
    fields = {"title": "ok", **extra}
    resp = await client.post(
        "/api/videos", data=fields, files={"file": ("a.mp4", CONTENT, "video/mp4")}
    )
    assert resp.status_code == 422
    assert not s3.objects


async def test_upload_missing_file(client: AsyncClient, s3: FakeS3) -> None:
    await _login(client, "alice")
    resp = await client.post("/api/videos", data={"title": "t"})
    assert resp.status_code == 422


async def test_s3_failure_leaves_no_row(client: AsyncClient, s3: FakeS3) -> None:
    await _login(client, "alice")
    s3.fail_upload = True
    with pytest.raises(RuntimeError):
        await _upload(client)
    assert await _count_videos() == 0


async def test_db_failure_removes_object(
    client: AsyncClient, s3: FakeS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _login(client, "alice")

    async def boom(self: object) -> None:
        raise RuntimeError("db down")

    monkeypatch.setattr("sqlalchemy.ext.asyncio.AsyncSession.commit", boom)
    with pytest.raises(RuntimeError):
        await _upload(client)
    assert not s3.objects
    assert await _count_videos() == 0


# --- GET ---


async def _make_video(client: AsyncClient) -> int:
    resp = await _upload(client)
    return resp.json()["id"]


async def test_get_requires_login(client: AsyncClient, s3: FakeS3) -> None:
    resp = await client.get("/api/videos/1")
    assert resp.status_code == 401


async def test_get_owner_ok(client: AsyncClient, s3: FakeS3) -> None:
    await _login(client, "alice")
    video_id = await _make_video(client)
    resp = await client.get(f"/api/videos/{video_id}")
    assert resp.status_code == 200
    assert resp.json()["status"] == "uploaded"
    assert "storage_key" not in resp.json()


async def test_get_missing_is_404(client: AsyncClient, s3: FakeS3) -> None:
    await _login(client, "alice")
    assert (await client.get("/api/videos/999")).status_code == 404


@pytest.mark.parametrize(("role", "expected"), [("user", 404), ("moderator", 200), ("admin", 200)])
async def test_get_other_user(client: AsyncClient, s3: FakeS3, role: str, expected: int) -> None:
    await _login(client, "alice")
    video_id = await _make_video(client)
    client.cookies.clear()
    await _login(client, "bob", role)
    assert (await client.get(f"/api/videos/{video_id}")).status_code == expected
