"""Демо-данные: python -m app.seed (в контейнере app, где есть ffmpeg).

Пароли берутся из ADMIN_PASSWORD и DEMO_PASSWORD (их генерирует deploy.sh).
Видео загружаются тем же путём, что у пользователя (S3 + строка `uploaded`),
и проходят обычную обработку в worker.
"""

import asyncio
import os
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db.models import (
    Playlist,
    PlaylistVideo,
    Report,
    ReportReason,
    Role,
    User,
    Video,
    Visibility,
)
from app.db.session import SessionLocal, engine
from app.schemas.videos import VideoIn
from app.services.auth import find_user_by_username, register_user
from app.services.channels import set_subscription
from app.services.social import add_comment, set_like
from app.services.videos import create_video, grant_access

DEMO_USERS = ("anna", "boris", "vera")


class IncompleteSeed(Exception):
    pass


@dataclass
class DemoVideo:
    owner: str
    title: str
    description: str
    source: str  # видеоисточник lavfi, без длительности
    frequency: int  # частота синуса для звука, Гц
    duration_s: int
    visibility: Visibility = Visibility.public
    comments: tuple[tuple[str, str], ...] = ()
    likes: tuple[str, ...] = ()
    # Открытые жалобы (кто, причина, подробности): очередь модерации не пустая.
    reports: tuple[tuple[str, ReportReason, str], ...] = ()


VIDEOS = [
    DemoVideo(
        "anna",
        "Настройка телевизора: тестовая таблица",
        "Классическая таблица для проверки цветов и резкости.\nСохраните себе.",
        "smptehdbars=size=640x360:rate=25",
        440,
        15,
        comments=(
            ("boris", "Помню такую на экране по утрам"),
            ("vera", "Наконец-то откалибровала монитор, спасибо!"),
            ("moderator", "Полезно, оставляю в закладках."),
        ),
        likes=("boris", "vera", "moderator"),
        reports=(
            ("vera", ReportReason.spam, "В описании призыв подписаться на чужой канал"),
            ("boris", ReportReason.copyright, ""),
        ),
    ),
    DemoVideo(
        "boris",
        "Фрактал Мандельброта: погружение",
        "Медленное приближение к границе множества Мандельброта.",
        "mandelbrot=size=640x360:rate=25",
        330,
        12,
        comments=(
            ("anna", "Гипнотизирует"),
            ("vera", "А до какого увеличения можно дойти?\nИ сколько это считается?"),
        ),
        likes=("anna", "vera"),
    ),
    DemoVideo(
        "vera",
        "Игра «Жизнь» Конвея за 20 секунд",
        "Клеточный автомат: из случайного поля рождаются планеры и осцилляторы.",
        "life=size=640x360:rate=25:mold=10:ratio=0.2:life_color=#00ff88:death_color=#003322",
        523,
        20,
        comments=(
            ("anna", "Видно планер в правом углу!"),
            ("boris", "Люблю клеточные автоматы"),
            ("moderator", "Залипательно."),
            ("vera", "Спасибо всем, следующее будет про правило 110"),
        ),
        likes=("anna", "boris", "moderator"),
    ),
    DemoVideo(
        "anna",
        "Цветные полосы и звук 1 кГц",
        "Тестовый сигнал для проверки звука и изображения.",
        "testsrc2=size=640x360:rate=25",
        1000,
        25,
        comments=(("vera", "Громковато :)"), ("boris", "Звук идёт, всё работает")),
        likes=("vera",),
    ),
    DemoVideo(
        "boris",
        "Клеточный автомат: правило 110",
        "Одномерный автомат, который полон по Тьюрингу.",
        "cellauto=size=640x360:rate=25:rule=110",
        262,
        30,
        comments=(("anna", "Не думала, что это так красиво"), ("vera", "Обожаю эту тему")),
        likes=("anna", "vera", "moderator"),
    ),
    DemoVideo(
        "anna",
        "Семейное: черновик для своих",
        "Приватное видео: открыто только тем, кому выдан доступ.",
        "rgbtestsrc=size=640x360:rate=25",
        392,
        10,
        visibility=Visibility.private,
        comments=(("boris", "Спасибо, что поделилась!"),),
    ),
]
PRIVATE_ACCESS = "boris"
# (подписчик, канал): на каналах ненулевые числа, у boris непустые «Подписки».
SUBSCRIPTIONS = (("boris", "anna"), ("vera", "anna"), ("anna", "vera"))
# (владелец, название, видео по названиям): вкладка «Плейлисты» на каналах не пустая.
PLAYLISTS = (
    (
        "anna",
        "Тестовые сигналы",
        ("Настройка телевизора: тестовая таблица", "Цветные полосы и звук 1 кГц"),
    ),
    (
        "boris",
        "Клеточные автоматы",
        ("Игра «Жизнь» Конвея за 20 секунд", "Клеточный автомат: правило 110"),
    ),
)


def make_clip(video: DemoVideo, path: Path, duration_s: int) -> None:
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-nostdin", "-y",
            "-f", "lavfi", "-i", video.source,
            "-f", "lavfi", "-i", f"sine=frequency={video.frequency}",
            "-t", str(duration_s), "-pix_fmt", "yuv420p", str(path),
        ],
        check=True,
        stdin=subprocess.DEVNULL,
    )  # fmt: skip


async def seed(
    session: AsyncSession, admin_password: str, demo_password: str, duration_s: int | None = None
) -> bool:
    """Создаёт демо-данные; False, если они уже есть. duration_s заменяет длину всех роликов.

    admin создаётся последним: его наличие значит, что seed дошёл до конца.
    """
    if await find_user_by_username(session, "admin") is not None:
        return False
    for name in (*DEMO_USERS, "moderator"):
        if await find_user_by_username(session, name) is not None:
            raise IncompleteSeed(
                "демо-данные загружены не полностью (прошлый запуск прервался): "
                "выполните docker compose down -v и запустите deploy.sh снова"
            )
    with tempfile.TemporaryDirectory() as tmp:
        # Сначала ролики: сбой ffmpeg случится до первой записи в БД.
        clips = []
        for i, demo in enumerate(VIDEOS):
            clip = Path(tmp) / f"{i}.mp4"
            await asyncio.to_thread(make_clip, demo, clip, duration_s or demo.duration_s)
            clips.append(clip)

        users: dict[str, User] = {}
        for name in (*DEMO_USERS, "moderator"):
            users[name] = await register_user(session, name, demo_password)
        users["moderator"].role = Role.moderator.value
        await session.commit()

        max_bytes = settings.max_upload_mb * 1024 * 1024
        by_title: dict[str, Video] = {}
        for demo, clip in zip(VIDEOS, clips, strict=True):
            data = VideoIn(
                title=demo.title, description=demo.description, visibility=demo.visibility
            )
            with clip.open("rb") as f:
                video: Video = await create_video(
                    session, users[demo.owner], data, f, clip.name, clip.stat().st_size, max_bytes
                )
            by_title[demo.title] = video
            if demo.visibility == Visibility.private:
                await grant_access(session, video, PRIVATE_ACCESS)
            for author, text in demo.comments:
                await add_comment(session, video.id, users[author], text)
            for name in demo.likes:
                await set_like(session, video.id, users[name], True)
            for author, reason, details in demo.reports:
                session.add(
                    Report(
                        video_id=video.id,
                        reporter_id=users[author].id,
                        reason=reason.value,
                        details=details,
                    )
                )
            await session.commit()

    for subscriber, channel in SUBSCRIPTIONS:
        await set_subscription(session, users[channel], users[subscriber], True)
    # Видео ещё uploaded: элементы пишем напрямую, в плейлисте они появятся после обработки.
    for owner, title, titles in PLAYLISTS:
        playlist = Playlist(owner_id=users[owner].id, title=title)
        session.add(playlist)
        await session.flush()
        session.add_all(
            PlaylistVideo(playlist_id=playlist.id, video_id=by_title[t].id) for t in titles
        )
    await session.commit()

    admin = await register_user(session, "admin", admin_password)
    admin.role = Role.admin.value
    await session.commit()
    return True


def passwords_from_env() -> tuple[str, str]:
    admin = os.environ.get("ADMIN_PASSWORD", "")
    demo = os.environ.get("DEMO_PASSWORD", "")
    if not admin or not demo:
        raise SystemExit(
            "Ошибка: не заданы ADMIN_PASSWORD и DEMO_PASSWORD (их создаёт deploy.sh в .env)"
        )
    return admin, demo


async def _main(admin_password: str, demo_password: str) -> None:
    try:
        async with SessionLocal() as session:
            created = await seed(session, admin_password, demo_password)
    except IncompleteSeed as exc:
        raise SystemExit(f"Ошибка: {exc}") from None
    finally:
        await engine.dispose()
    print("Демо-данные созданы" if created else "Демо-данные уже есть")


def main() -> None:
    asyncio.run(_main(*passwords_from_env()))


if __name__ == "__main__":
    main()
