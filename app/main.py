from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api import health
from app.services.storage import ensure_bucket


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    await ensure_bucket()
    yield


app = FastAPI(title="video-look", lifespan=lifespan)
app.include_router(health.router)
