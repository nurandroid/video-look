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


settings = Settings()  # type: ignore[call-arg]
