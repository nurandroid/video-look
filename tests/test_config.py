import pytest

from app.config import Settings


def test_defaults() -> None:
    assert Settings().s3_bucket == "videos"


def test_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("S3_BUCKET", "other")
    assert Settings().s3_bucket == "other"
