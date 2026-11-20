import asyncio
from functools import lru_cache
from pathlib import Path
from typing import Any, BinaryIO

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from app.config import settings


@lru_cache
def _client() -> Any:
    return boto3.client(
        "s3",
        endpoint_url=settings.s3_endpoint,
        aws_access_key_id=settings.s3_access_key,
        aws_secret_access_key=settings.s3_secret_key,
        region_name="us-east-1",
        config=Config(connect_timeout=3, read_timeout=3, retries={"max_attempts": 1}),
    )


def _ensure_bucket() -> None:
    try:
        _client().head_bucket(Bucket=settings.s3_bucket)
    except ClientError as exc:
        if exc.response["Error"]["Code"] not in {"404", "NoSuchBucket", "NotFound"}:
            raise
        _client().create_bucket(Bucket=settings.s3_bucket)


def _check() -> None:
    _client().head_bucket(Bucket=settings.s3_bucket)


async def ensure_bucket() -> None:
    await asyncio.to_thread(_ensure_bucket)


async def check_storage() -> None:
    await asyncio.to_thread(_check)


def _upload(fileobj: BinaryIO, key: str) -> None:
    # upload_fileobj читает файл кусками (multipart), в память целиком не грузит.
    _client().upload_fileobj(fileobj, settings.s3_bucket, key)


def _download(key: str, path: Path) -> None:
    _client().download_file(settings.s3_bucket, key, str(path))


def _delete(key: str) -> None:
    _client().delete_object(Bucket=settings.s3_bucket, Key=key)


async def upload_object(fileobj: BinaryIO, key: str) -> None:
    await asyncio.to_thread(_upload, fileobj, key)


async def download_object(key: str, path: Path) -> None:
    await asyncio.to_thread(_download, key, path)


async def delete_object(key: str) -> None:
    await asyncio.to_thread(_delete, key)
