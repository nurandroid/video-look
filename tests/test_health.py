import pytest
from fastapi.testclient import TestClient

import app.main as main
from app.api import health


async def _ok() -> None:
    return None


async def _fail() -> None:
    raise RuntimeError("down")


def _get_health(
    monkeypatch: pytest.MonkeyPatch, db: object, storage: object
) -> tuple[int, dict[str, str]]:
    monkeypatch.setattr(main, "ensure_bucket", _ok)
    monkeypatch.setattr(health, "check_db", db)
    monkeypatch.setattr(health, "check_storage", storage)
    with TestClient(main.app) as client:  # with: запускает lifespan
        resp = client.get("/health")
    return resp.status_code, resp.json()


def test_health_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _get_health(monkeypatch, _ok, _ok) == (200, {"db": "ok", "minio": "ok"})


def test_health_db_down(monkeypatch: pytest.MonkeyPatch) -> None:
    code, body = _get_health(monkeypatch, _fail, _ok)
    assert code == 503
    assert body["db"].startswith("error")
    assert body["minio"] == "ok"


def test_health_storage_down(monkeypatch: pytest.MonkeyPatch) -> None:
    code, body = _get_health(monkeypatch, _ok, _fail)
    assert code == 503
    assert body["minio"].startswith("error")
