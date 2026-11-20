from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from app.db.models import Role


class Credentials(BaseModel):
    username: str = Field(max_length=128)
    password: str = Field(max_length=128)


class RegisterIn(BaseModel):
    username: str = Field(pattern=r"^[A-Za-z0-9_]{3,30}$")
    password: str = Field(min_length=8, max_length=128)


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    username: str
    role: Role
    created_at: datetime


class RoleIn(BaseModel):
    role: Role
