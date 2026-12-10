"""Shared TypedDict definitions for telegram-mcp-light.

Named 'schema.py' (not 'types.py') to avoid shadowing Python's stdlib types module.
"""

from typing import Literal, NotRequired, TypedDict


class MessageInfo(TypedDict):
    message_id: int
    sender: str | None
    text: str
    date: str | None
    topic_id: int | None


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
