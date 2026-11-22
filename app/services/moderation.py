"""Жалобы и решения модератора. Права (вход, роль, видимость видео) проверяет вызывающий."""

from collections import defaultdict

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Report, ReportReason, ReportStatus, User, Video, VideoStatus


class NotReady(Exception):
    """Видео не в нужном статусе (409)."""


class NoOpenReports(Exception):
    """У видео нет открытых жалоб (409)."""


class VideoMissing(Exception):
    """Видео нет (404)."""


async def report_video(
    session: AsyncSession, video_id: int, user: User, reason: ReportReason, details: str
) -> tuple[Report, bool]:
    """(жалоба, создана ли сейчас). Одна открытая жалоба на пару: повтор отдаёт её же.

    Пожаловаться можно только на готовое видео (скрытое видит лишь модератор).
    """
    # FOR SHARE: «Скрыть» и «Отклонить» ждут конца этой транзакции и закроют и эту жалобу,
    # а жалоба, начатая после них, увидит их результат. Иначе найденная после ON CONFLICT
    # открытая жалоба могла бы закрыться посередине, а на скрытом видео остаться открытая.
    status = await session.scalar(
        select(Video.status).where(Video.id == video_id).with_for_update(read=True)
    )
    if status != VideoStatus.ready:
        await session.rollback()
        raise NotReady
    # ON CONFLICT по частичному уникальному индексу: одновременные жалобы не дают 500.
    report = await session.scalar(
        insert(Report)
        .values(video_id=video_id, reporter_id=user.id, reason=reason.value, details=details)
        .on_conflict_do_nothing()
        .returning(Report)
    )
    created = report is not None
    if report is None:
        report = await session.scalar(
            select(Report).where(
                Report.video_id == video_id,
                Report.reporter_id == user.id,
                Report.status == ReportStatus.open,
            )
        )
    if report is None:
        # Недостижимо: «Скрыть» и «Отклонить» блокируют строку видео и ждут нашего FOR SHARE.
        await session.rollback()
        raise RuntimeError(f"open report of user {user.id} on video {video_id} vanished")
    await session.commit()
    return report, created


async def list_queue(
    session: AsyncSession, limit: int, offset: int
) -> list[tuple[Video, str, list[tuple[Report, str]]]]:
    """Видео с открытыми жалобами: больше жалоб -- выше, затем по самой ранней жалобе."""
    counts = (
        select(
            Report.video_id,
            func.count().label("open_count"),
            func.min(Report.created_at).label("first_at"),
        )
        .where(Report.status == ReportStatus.open)
        .group_by(Report.video_id)
        .subquery()
    )
    rows = (
        await session.execute(
            select(Video, User.username)
            .join(counts, counts.c.video_id == Video.id)
            .join(User, User.id == Video.owner_id)
            .order_by(counts.c.open_count.desc(), counts.c.first_at, Video.id)
            .limit(limit)
            .offset(offset)
        )
    ).all()
    reports: dict[int, list[tuple[Report, str]]] = defaultdict(list)
    if rows:
        found = await session.execute(
            select(Report, User.username)
            .join(User, User.id == Report.reporter_id)
            .where(
                Report.video_id.in_([video.id for video, _ in rows]),
                Report.status == ReportStatus.open,
            )
            .order_by(Report.created_at, Report.id)
        )
        for report, username in found:
            reports[report.video_id].append((report, username))
    return [(video, owner, reports[video.id]) for video, owner in rows]


async def list_hidden(session: AsyncSession, limit: int, offset: int) -> list[tuple[Video, str]]:
    rows = await session.execute(
        select(Video, User.username)
        .join(User, User.id == Video.owner_id)
        .where(Video.status == VideoStatus.hidden)
        .order_by(Video.created_at.desc(), Video.id.desc())
        .limit(limit)
        .offset(offset)
    )
    return [(video, username) for video, username in rows]


async def _resolve_open(session: AsyncSession, video_id: int, moderator: User) -> int:
    result = await session.execute(
        update(Report)
        .where(Report.video_id == video_id, Report.status == ReportStatus.open)
        .values(status=ReportStatus.resolved, resolved_at=func.now(), resolved_by_id=moderator.id)
        .returning(Report.id)
    )
    return len(result.all())


async def _fail(session: AsyncSession, video_id: int, wrong_status: bool) -> None:
    """Откат и исключение: 404, если видео нет, иначе 409 по причине."""
    await session.rollback()
    if await session.get(Video, video_id) is None:
        raise VideoMissing
    raise NotReady if wrong_status else NoOpenReports


async def hide(session: AsyncSession, video_id: int, moderator: User) -> None:
    """ready -> hidden и закрытие всех открытых жалоб, одной транзакцией."""
    # Условный UPDATE: второе одновременное «Скрыть» ждёт блокировку строки и не находит ready.
    hidden = await session.scalar(
        update(Video)
        .where(Video.id == video_id, Video.status == VideoStatus.ready)
        .values(status=VideoStatus.hidden)
        .returning(Video.id)
    )
    if hidden is None:
        await _fail(session, video_id, wrong_status=True)
    if await _resolve_open(session, video_id, moderator) == 0:
        await _fail(session, video_id, wrong_status=False)
    await session.commit()


async def dismiss(session: AsyncSession, video_id: int, moderator: User) -> None:
    # Блокировка строки видео: жалоба (FOR SHARE) и «Отклонить» идут строго по очереди.
    locked = await session.scalar(select(Video.id).where(Video.id == video_id).with_for_update())
    if locked is None:
        await session.rollback()
        raise VideoMissing
    if await _resolve_open(session, video_id, moderator) == 0:
        await _fail(session, video_id, wrong_status=False)
    await session.commit()


async def unhide(session: AsyncSession, video_id: int) -> None:
    shown = await session.scalar(
        update(Video)
        .where(Video.id == video_id, Video.status == VideoStatus.hidden)
        .values(status=VideoStatus.ready)
        .returning(Video.id)
    )
    if shown is None:
        await _fail(session, video_id, wrong_status=True)
    await session.commit()
