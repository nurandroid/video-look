import shutil
from typing import BinaryIO

import pytest
from sqlalchemy import func, select

from app import seed as seed_module
from app.db.models import (
    Comment,
    Like,
    Playlist,
    PlaylistVideo,
    Report,
    Subscription,
    User,
    Video,
)
from app.db.session import SessionLocal
from app.services import storage
from app.services.auth import authenticate, register_user
from app.services.videos import get_visible_video

pytestmark = pytest.mark.usefixtures("migrated_db", "clean_users")


@pytest.fixture
def s3(monkeypatch: pytest.MonkeyPatch) -> dict[str, bytes]:
    objects: dict[str, bytes] = {}

    async def upload(fileobj: BinaryIO, key: str) -> None:
        objects[key] = fileobj.read()

    monkeypatch.setattr(storage, "upload_object", upload)
    return objects


async def _counts() -> tuple[int, ...]:
    async with SessionLocal() as session:
        return tuple(
            [
                await session.scalar(select(func.count()).select_from(model)) or 0
                for model in (
                    User,
                    Video,
                    Comment,
                    Like,
                    Report,
                    Subscription,
                    Playlist,
                    PlaylistVideo,
                )
            ]
        )


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not in PATH")
async def test_seed_creates_demo_data_once(s3: dict[str, bytes]) -> None:
    async with SessionLocal() as session:
        assert await seed_module.seed(session, "admin-pass-1", "demo-pass-1", duration_s=1)

        users = {u.username: u for u in await session.scalars(select(User))}
        users_by_id = {u.id: name for name, u in users.items()}
        assert {name: u.role for name, u in users.items()} == {
            "admin": "admin",
            "moderator": "moderator",
            "anna": "user",
            "boris": "user",
            "vera": "user",
        }
        assert await authenticate(session, "admin", "admin-pass-1")
        assert await authenticate(session, "vera", "demo-pass-1")

        videos = list(await session.scalars(select(Video)))
        assert len(videos) == 6
        assert {v.status for v in videos} == {"uploaded"}
        assert all(v.storage_key.startswith("videos/") for v in videos)
        assert sorted(s3) == sorted(v.storage_key for v in videos)
        assert all(data[4:8] == b"ftyp" for data in s3.values())  # настоящие MP4

        private = [v for v in videos if v.visibility == "private"]
        assert len(private) == 1
        assert private[0].owner_id == users["anna"].id
        # Доступ проверяется для готового видео, как после обработки worker.
        private[0].status = "ready"
        await session.commit()
        assert await get_visible_video(session, users["boris"], private[0].id)
        assert await get_visible_video(session, users["vera"], private[0].id) is None

        for video in videos:
            comments = await session.scalar(
                select(func.count()).where(Comment.video_id == video.id)
            )
            likes = await session.scalar(select(func.count()).where(Like.video_id == video.id))
            if video.visibility == "public":
                assert 2 <= (comments or 0) <= 4
                assert (likes or 0) >= 1
            else:
                assert comments == 1

        reports = list(await session.scalars(select(Report)))
        assert len(reports) == 2
        assert {r.status for r in reports} == {"open"}
        assert len({r.video_id for r in reports}) == 1
        assert {users_by_id[r.reporter_id] for r in reports} == {"vera", "boris"}
        assert len({r.reason for r in reports}) == 2
        reported = next(v for v in videos if v.id == reports[0].video_id)
        assert reported.visibility == "public"

        subscriptions = {
            (users_by_id[s.subscriber_id], users_by_id[s.channel_id])
            for s in await session.scalars(select(Subscription))
        }
        assert subscriptions == {("boris", "anna"), ("vera", "anna"), ("anna", "vera")}

        owners = {v.id: users_by_id[v.owner_id] for v in videos}
        playlists = {
            (users_by_id[p.owner_id], p.title): p.id
            for p in await session.scalars(select(Playlist))
        }
        assert set(playlists) == {("anna", "Тестовые сигналы"), ("boris", "Клеточные автоматы")}
        items = list(await session.scalars(select(PlaylistVideo)))
        anna_items = [
            i.video_id for i in items if i.playlist_id == playlists["anna", "Тестовые сигналы"]
        ]
        boris_items = [
            i.video_id for i in items if i.playlist_id == playlists["boris", "Клеточные автоматы"]
        ]
        assert len(anna_items) == len(boris_items) == 2
        assert {owners[v] for v in anna_items} == {"anna"}
        assert len({owners[v] for v in boris_items}) == 2  # видео разных авторов
        assert private[0].id not in anna_items + boris_items  # только публичные

    before = await _counts()
    async with SessionLocal() as session:
        assert not await seed_module.seed(session, "admin-pass-1", "demo-pass-1", duration_s=1)
    assert await _counts() == before
    assert len(s3) == 6


async def test_seed_refuses_after_interrupted_run(s3: dict[str, bytes]) -> None:
    async with SessionLocal() as session:
        await register_user(session, "anna", "demo-pass-1")
        with pytest.raises(seed_module.IncompleteSeed, match="docker compose down -v"):
            await seed_module.seed(session, "admin-pass-1", "demo-pass-1", duration_s=1)
    assert await _counts() == (1, 0, 0, 0, 0, 0, 0, 0)
    assert s3 == {}


@pytest.mark.parametrize("missing", ["ADMIN_PASSWORD", "DEMO_PASSWORD"])
async def test_seed_requires_passwords(
    monkeypatch: pytest.MonkeyPatch, s3: dict[str, bytes], missing: str
) -> None:
    monkeypatch.setenv("ADMIN_PASSWORD", "admin-pass-1")
    monkeypatch.setenv("DEMO_PASSWORD", "demo-pass-1")
    monkeypatch.delenv(missing)
    with pytest.raises(SystemExit, match="ADMIN_PASSWORD и DEMO_PASSWORD"):
        seed_module.main()
    assert await _counts() == (0, 0, 0, 0, 0, 0, 0, 0)
    assert s3 == {}
