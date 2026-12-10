"""Shared utilities for telegram-mcp-light tools."""

from datetime import date, datetime, timezone
from typing import Literal

from telethon import utils
from telethon.tl.types import Channel

from schema import MessageInfo, NewsItem
from tl_feed import FeedItemMessage, FeedItemMessageGroup, ForYouFeed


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


def _card_messages(card) -> list:
    """Posts behind one feed card; the \"choose your interests\" card has none."""
    if isinstance(card, FeedItemMessage):
        return [card.message]
    if isinstance(card, FeedItemMessageGroup):
        return card.messages
    return []


def format_news_items(feed: ForYouFeed) -> list[NewsItem]:
    """Turn a \"For You\" feed result into one dict per feed card.

    An album is one card: its caption becomes the text and its lowest message id
    stands for the card, matching the post link Telegram uses for albums.
    """
    chats = {chat.id: chat for chat in feed.chats}
    items: list[NewsItem] = []
    for card in feed.items:
        messages = _card_messages(card)
        if not messages:
            continue
        first = min(messages, key=lambda m: m.id)
        chat_id = utils.get_peer_id(first.peer_id)
        channel_id, _ = utils.resolve_id(chat_id)
        chat = chats.get(channel_id)
        username = getattr(chat, "username", None) or next(
            (
                u.username
                for u in (getattr(chat, "usernames", None) or [])
                if getattr(u, "active", True)
            ),
            None,
        )
        items.append({
            "chat_id": chat_id,
            "channel": getattr(chat, "title", None),
            "message_id": first.id,
            "text": next((m.message for m in messages if getattr(m, "message", None)), ""),
            "date": first.date.isoformat() if getattr(first, "date", None) else None,
            "link": (
                f"https://t.me/{username}/{first.id}" if username
                else f"https://t.me/c/{channel_id}/{first.id}"
            ),
        })
    return items
