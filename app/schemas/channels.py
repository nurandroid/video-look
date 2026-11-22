from datetime import datetime

from pydantic import BaseModel


class SubscriptionOut(BaseModel):
    subscriber_count: int
    subscribed: bool


class ChannelOut(SubscriptionOut):
    username: str
    created_at: datetime
    video_count: int
