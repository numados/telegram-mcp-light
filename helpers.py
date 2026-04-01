"""Shared utilities for telegram-mcp-light tools."""

from datetime import date, datetime, timezone
from typing import Literal

from telethon.tl.types import Channel

from schema import MessageInfo


def classify_chat(dialog) -> Literal["group", "channel", "user"]:
    """Classify a Telethon dialog by type."""
    if dialog.is_group:
        return "group"
    if dialog.is_channel:
        return "channel"
    return "user"


def is_muted(dialog) -> bool:
    """Check if a dialog is currently muted."""
    ns = dialog.dialog.notify_settings
    mute_until = getattr(ns, "mute_until", None)
    if not mute_until:
        return False
    return mute_until > datetime.now(timezone.utc)


def is_forum_group(entity) -> bool:
    """Check if an entity is a forum-enabled supergroup."""
    return (
        isinstance(entity, Channel)
        and entity.megagroup
        and getattr(entity, "forum", False)
    )


def resolve_date(d: date) -> datetime:
    """Convert a date to a timezone-aware UTC datetime at midnight."""
    return datetime(d.year, d.month, d.day, tzinfo=timezone.utc)


def format_message(msg) -> MessageInfo:
    """Extract a standardized dict from a Telethon Message."""
    sender = None
    if msg.sender:
        sender = getattr(msg.sender, "first_name", None) or getattr(
            msg.sender, "title", None
        )
    elif msg.sender_id:
        sender = str(msg.sender_id)

    topic_id = None
    if msg.reply_to and getattr(msg.reply_to, "forum_topic", False):
        topic_id = msg.reply_to.reply_to_msg_id

    return {
        "message_id": msg.id,
        "sender": sender,
        "text": msg.text or "",
        "date": msg.date.isoformat() if msg.date else None,
        "topic_id": topic_id,
    }
