from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid")
    profile_id: str
    mode: Literal["user", "bot"]


class Chat(Record):
    chat_id: str
    title: str
    type: str
    unread_count: int = 0


class Message(Record):
    chat_id: str
    message_id: str
    text: str = ""
    timestamp: str | None = None
    sender_id: str | None = None
    content_type: str = "text"
    reply_to_message_id: str | None = None
    outgoing: bool = False
    sent_by_mcp: bool = False
    delivery: str = "received"
    permalink: str | None = None
    attachments: list[dict] = Field(default_factory=list)


class Page(BaseModel):
    items: list[dict]
    next_cursor: str | None = None
    warnings: list[str] = Field(default_factory=list)
    incomplete: bool = False
