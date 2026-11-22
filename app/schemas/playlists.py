from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, StringConstraints, field_validator


class PlaylistIn(BaseModel):
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]

    @field_validator("title")
    @classmethod
    def no_nul(cls, value: str) -> str:
        # PostgreSQL не хранит NUL в тексте: без проверки клиент получил бы 500.
        if "\x00" in value:
            raise ValueError("NUL character is not allowed")
        return value


class PlaylistOut(BaseModel):
    id: int
    title: str
    owner_username: str
    video_count: int
    created_at: datetime


class ChannelPlaylistOut(BaseModel):
    id: int
    title: str
    video_count: int
    thumbnail_url: str | None
    created_at: datetime


class MinePlaylistOut(BaseModel):
    id: int
    title: str
    contains: bool
