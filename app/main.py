from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.api import auth, channels, health, moderation, playlists, users, videos
from app.services.storage import ensure_bucket

FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
}
CSP = (
    "default-src 'self'; img-src 'self' data:; media-src 'self'; object-src 'none'; "
    "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)
# Swagger UI грузит скрипты с CDN и inline: под CSP страница не откроется.
NO_CSP_PATHS = {"/docs", "/redoc", "/openapi.json"}


class SecurityHeadersMiddleware:
    """Чистый ASGI, а не BaseHTTPMiddleware: тот оборачивает потоковый ответ, и
    ClosingStreamingResponse мог бы не узнать об обрыве клиента и не закрыть поток S3."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        with_csp = scope["path"] not in NO_CSP_PATHS

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in SECURITY_HEADERS.items():
                    headers[name] = value
                if with_csp:
                    headers["Content-Security-Policy"] = CSP
            await send(message)

        await self.app(scope, receive, send_with_headers)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    await ensure_bucket()
    yield


app = FastAPI(title="video-look", lifespan=lifespan)
app.add_middleware(SecurityHeadersMiddleware)
app.include_router(health.router)
app.include_router(auth.router)
app.include_router(users.router)
app.include_router(videos.router)
app.include_router(moderation.router)
app.include_router(channels.router)
app.include_router(playlists.router)
# Монтируется последним: /api, /docs и /health имеют приоритет.
app.mount("/", StaticFiles(directory=FRONTEND_DIR, html=True), name="frontend")
