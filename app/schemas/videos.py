from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.db.models import VideoStatus, Visibility


class VideoIn(BaseModel):
    title: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=5000)
    visibility: Visibility = Visibility.private

    @field_validator("title", "description")
    @classmethod
    def no_nul(cls, value: str) -> str:
        # PostgreSQL не хранит NUL в тексте: без проверки клиент получил бы 500.
        if "\x00" in value:
            raise ValueError("NUL character is not allowed")
        return value


class VideoOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    owner_id: int
    title: str
    description: str
    visibility: Visibility
    status: VideoStatus
    size_bytes: int
    created_at: datetime
