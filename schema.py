"""Shared TypedDict definitions for telegram-mcp-light.

Named 'schema.py' (not 'types.py') to avoid shadowing Python's stdlib types module.
"""

from typing import Literal, NotRequired, TypedDict


MediaKind = Literal[
    "photo",
    "video",
    "audio",
    "voice",
    "document",
    "sticker",
    "animation",
    "custom_emoji",
    "contact",
    "poll",
    "dice",
    "game",
    "invoice",
    "geo",
    "venue",
    "live_location",
    "preview",
    "service",
    "unknown",
]


class MediaInfo(TypedDict):
    kind: MediaKind
    filename: NotRequired[str]
    mime_type: NotRequired[str]
    size: NotRequired[int]
    width: NotRequired[int]
    height: NotRequired[int]
    duration_seconds: NotRequired[int | float]
    grouped_id: NotRequired[str]


class LocationInfo(TypedDict):
    latitude: float
    longitude: float
    venue_name: NotRequired[str]
    venue_address: NotRequired[str]
    live_period: NotRequired[int]
    live_expiry: NotRequired[str | None]


class MessageInfoSummary(TypedDict):
    message_id: int
    sender: str | None
    text: str
    date: str | None
    topic_id: int | None
    reply_to_message_id: NotRequired[int]
    media: NotRequired[MediaInfo]
    location: NotRequired[LocationInfo]


class MessageInfo(MessageInfoSummary):
    reply: NotRequired[MessageInfoSummary]


class UnreadChat(TypedDict):
    chat_id: int
    title: str
    type: Literal["group", "channel", "user"]
    unread_count: int
    last_message_date: str | None


class TopicInfo(TypedDict):
    topic_id: int
    title: str
    unread_count: int
    last_message_date: str | None


class FolderChat(TypedDict):
    chat_id: int
    title: str
    type: str
    unread_count: NotRequired[int]


class FolderInfo(TypedDict):
    folder_id: int
    title: str
    emoticon: str | None
    chats: list[FolderChat]


class DigestSource(TypedDict):
    chat_id: int
    topic_id: NotRequired[int]


class NewsItem(TypedDict):
    chat_id: int
    channel: str | None
    message_id: int
    text: str
    date: str | None
    link: str | None


class DigestEntry(TypedDict):
    source: dict
    messages: list[MessageInfo]


class ExportResult(TypedDict):
    file_path: str
    message_count: int


class ReadResult(TypedDict):
    success: bool
