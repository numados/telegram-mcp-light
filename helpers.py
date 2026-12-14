"""Shared utilities for telegram-mcp-light tools."""

from datetime import date, datetime, timezone
from typing import Literal

from telethon import utils
from telethon.tl.types import Channel

from media import classify_message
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


def reply_to_id(msg) -> int | None:
    """Return a real same-chat reply target, excluding roots, peers, and stories."""
    reply_to = getattr(msg, "reply_to", None)
    if reply_to is None or not hasattr(reply_to, "reply_to_msg_id"):
        return None
    if getattr(reply_to, "story_id", None) is not None:
        return None

    target_id = getattr(reply_to, "reply_to_msg_id", None)
    if target_id is None:
        return None

    target_peer = getattr(reply_to, "reply_to_peer_id", None)
    if target_peer is not None:
        current_peer = getattr(msg, "peer_id", None)
        if current_peer is None:
            return None
        try:
            if utils.get_peer_id(target_peer) != utils.get_peer_id(current_peer):
                return None
        except (TypeError, ValueError):
            return None

    forum_topic = bool(getattr(reply_to, "forum_topic", False))
    top_id = getattr(reply_to, "reply_to_top_id", None)
    # A forum root reference is thread context, not a reply to another post.
    if forum_topic and (top_id is None or target_id == top_id):
        return None
    return target_id


def format_message(
    msg, *, include_media: bool = False, include_location: bool = False, include_replies: bool = False
) -> MessageInfo:
    """Extract a standardized message, with explicitly opted-in metadata."""
    sender = None
    message_sender = getattr(msg, "sender", None)
    if message_sender:
        sender = getattr(message_sender, "first_name", None) or getattr(
            message_sender, "title", None
        )
    elif getattr(msg, "sender_id", None):
        sender = str(msg.sender_id)

    reply_header = getattr(msg, "reply_to", None)
    topic_id = None
    if getattr(reply_header, "forum_topic", False):
        topic_id = getattr(reply_header, "reply_to_top_id", None) or reply_header.reply_to_msg_id

    text = getattr(msg, "text", None)
    if text is None:
        text = getattr(msg, "message", None)
    result: MessageInfo = {
        "message_id": msg.id,
        "sender": sender,
        "text": text or "",
        "date": msg.date.isoformat() if getattr(msg, "date", None) else None,
        "topic_id": topic_id,
    }

    if include_media or include_location:
        media_info, location_info = classify_message(msg)
        if include_media and media_info is not None:
            result["media"] = media_info
        if include_location and location_info is not None:
            result["location"] = location_info
    if include_media or include_replies:
        reply_id = reply_to_id(msg)
        if reply_id is not None:
            result["reply_to_message_id"] = reply_id

    return result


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
