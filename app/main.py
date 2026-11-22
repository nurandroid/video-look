from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app.api import auth, channels, health, moderation, playlists, users, videos
from app.services.storage import ensure_bucket

FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    await ensure_bucket()
    yield


app = FastAPI(title="video-look", lifespan=lifespan)
app.include_router(health.router)
app.include_router(auth.router)
app.include_router(users.router)
app.include_router(videos.router)
app.include_router(moderation.router)
app.include_router(channels.router)
app.include_router(playlists.router)
# Монтируется последним: /api, /docs и /health имеют приоритет.
app.mount("/", StaticFiles(directory=FRONTEND_DIR, html=True), name="frontend")
