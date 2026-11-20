from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError

from app.services import storage


def _error(code: str) -> ClientError:
    return ClientError({"Error": {"Code": code}}, "HeadBucket")


def _patch_client(monkeypatch: pytest.MonkeyPatch, head_error: Exception | None) -> MagicMock:
    client = MagicMock()
    client.head_bucket.side_effect = head_error
    monkeypatch.setattr(storage, "_client", lambda: client)
    return client


def test_bucket_exists_is_not_created(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _patch_client(monkeypatch, None)
    storage._ensure_bucket()
    client.create_bucket.assert_not_called()


def test_missing_bucket_is_created(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _patch_client(monkeypatch, _error("404"))
    storage._ensure_bucket()
    client.create_bucket.assert_called_once()


def test_access_denied_is_not_masked(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _patch_client(monkeypatch, _error("403"))
    with pytest.raises(ClientError):
        storage._ensure_bucket()
    client.create_bucket.assert_not_called()
