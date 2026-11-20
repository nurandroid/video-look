from pydantic import Field
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    database_url: str
    s3_endpoint: str
    s3_access_key: str
    s3_secret_key: str
    s3_bucket: str = "videos"
    jwt_secret: str = Field(min_length=32)
    cookie_secure: bool = False
    max_upload_mb: int = Field(default=200, gt=0)


settings = Settings()  # type: ignore[call-arg]
