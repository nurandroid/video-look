import pytest
from pydantic import ValidationError

from app.config import Settings


def test_defaults() -> None:
    assert Settings().s3_bucket == "videos"


def test_jwt_secret_required(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("JWT_SECRET")
    with pytest.raises(ValidationError):
        Settings()


def test_jwt_secret_too_short(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JWT_SECRET", "short")
    with pytest.raises(ValidationError):
        Settings()


def test_cookie_secure_default_off() -> None:
    assert Settings().cookie_secure is False


def test_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("S3_BUCKET", "other")
    assert Settings().s3_bucket == "other"
