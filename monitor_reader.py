"""Incremental, scoped read-only message fetcher for external cloud monitoring.

Reads strictly from explicitly configured chat/topic bindings in ascending ID
order without altering read state, exposing sender identities, or downloading
attachments.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Literal, NotRequired, TypedDict

from telethon import types, utils
from telethon.tl.functions.messages import ReadDiscussionRequest

from config import MonitorSourceBinding
from helpers import format_message
from schema import LocationInfo, MediaInfo


class MonitorReplySummary(TypedDict):
    message_id: int
    text: str
    date: str | None
    topic_id: int | None
    media: NotRequired[MediaInfo]
    location: NotRequired[LocationInfo]


class MonitorMessage(MonitorReplySummary):
    reply_to_message_id: NotRequired[int]
    reply: NotRequired[MonitorReplySummary]
    link: NotRequired[str]
    truncated: NotRequired[bool]


class MonitorPage(TypedDict):
    alias: str
    source_version: str
    mode: Literal["head", "changes"]
    items: list[MonitorMessage]
    scanned_through: int
    has_more: bool
    skipped_count: int


class MonitorAckResult(TypedDict):
    alias: str
    source_version: str
    acked_through: int
    success: bool


_ENVELOPE_OVERHEAD_BYTES = 256


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _is_restricted_message(msg: Any, *, allow_protected: bool = False) -> bool:
    # Expiring / self-destructing content is ALWAYS skipped regardless of settings.
    if getattr(msg, "ttl_period", None):
        return True
    media = getattr(msg, "media", None)
    if media is not None and getattr(media, "ttl_seconds", None) is not None:
        return True
    if not allow_protected and getattr(msg, "noforwards", False):
        return True
    return False


def _active_username(chat: Any) -> str | None:
    username = getattr(chat, "username", None)
    if username:
        return username
    for entry in getattr(chat, "usernames", None) or ():
        if getattr(entry, "active", True) and getattr(entry, "username", None):
            return entry.username
    return None


def _build_message_link(chat: Any, chat_peer_id: int, message_id: int) -> str | None:
    username = _active_username(chat)
    if username:
        return f"https://t.me/{username}/{message_id}"
    try:
        raw_id, peer_cls = utils.resolve_id(chat_peer_id)
    except (TypeError, ValueError):
        return None
    if peer_cls is types.PeerChannel:
        return f"https://t.me/c/{raw_id}/{message_id}"
    return None


def _strip_sender(raw: dict[str, Any]) -> dict[str, Any]:
    out = dict(raw)
    out.pop("sender", None)
    return out


def _json_bytes(payload: Any) -> int:
    return len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _truncate_text_to_fit(item: dict[str, Any], max_bytes: int) -> dict[str, Any]:
    shrunk = dict(item)
    shrunk["truncated"] = True
    text = shrunk.get("text", "")
    shrunk["text"] = ""
    overhead = _json_bytes(shrunk)
    remaining = max(0, max_bytes - overhead)
    if remaining <= 0 or not text:
        return shrunk
    encoded = text.encode("utf-8")
    if len(encoded) <= remaining:
        shrunk["text"] = text
        return shrunk
    shrunk["text"] = encoded[:remaining].decode("utf-8", errors="ignore")
    return shrunk


def _same_peer(msg: Any, expected_peer_id: int) -> bool:
    peer = getattr(msg, "peer_id", None)
    if peer is None:
        chat_id = getattr(msg, "chat_id", None)
        return chat_id == expected_peer_id
    try:
        return utils.get_peer_id(peer) == expected_peer_id
    except (TypeError, ValueError):
        return False


def _format_reply_summary(msg: Any, binding: MonitorSourceBinding) -> MonitorReplySummary:
    raw = format_message(
        msg,
        include_media=binding.include_media,
        include_location=binding.include_location,
        include_replies=False,
    )
    cleaned = _strip_sender(raw)
    cleaned.pop("reply_to_message_id", None)
    return cleaned  # type: ignore[return-value]


async def _attach_replies(
    client: Any,
    chat: Any,
    chat_peer_id: int,
    binding: MonitorSourceBinding,
    items: list[MonitorMessage],
    in_page_by_id: dict[int, Any],
    since_utc: datetime | None,
    max_response_bytes: int,
) -> None:
    parents: dict[int, MonitorReplySummary] = {}
    for msg_id, msg in in_page_by_id.items():
        parents[msg_id] = _format_reply_summary(msg, binding)

    missing = list(dict.fromkeys(
        row["reply_to_message_id"]
        for row in items
        if "reply_to_message_id" in row and row["reply_to_message_id"] not in parents
    ))[:100]

    if missing:
        fetched = await client.get_messages(chat, ids=missing)
        if not isinstance(fetched, list):
            fetched = [fetched]
        for msg in fetched:
            if msg is None or getattr(msg, "id", None) not in missing:
                continue
            if not _same_peer(msg, chat_peer_id):
                continue
            if _is_restricted_message(msg, allow_protected=binding.allow_protected):
                continue
            if since_utc is not None and getattr(msg, "date", None) is not None:
                if _ensure_utc(msg.date) < since_utc:
                    continue
            parents[msg.id] = _format_reply_summary(msg, binding)

    current_bytes = _json_bytes(items) + _ENVELOPE_OVERHEAD_BYTES
    for row in items:
        target_id = row.get("reply_to_message_id")
        if target_id is None:
            continue
        parent = parents.get(target_id)
        if parent is None:
            continue
        if parent["topic_id"] != row["topic_id"]:
            continue
        if binding.topic_id is not None and parent["topic_id"] != binding.topic_id:
            continue
        added_bytes = _json_bytes(parent) + 12
        if current_bytes + added_bytes <= max_response_bytes:
            row["reply"] = parent
            current_bytes += added_bytes
        else:
            room = max_response_bytes - current_bytes - 64
            if room > 64:
                trimmed = _truncate_text_to_fit(dict(parent), room)
                trimmed.pop("truncated", None)
                row["reply"] = trimmed  # type: ignore[assignment]
                current_bytes += _json_bytes(trimmed) + 12


async def read_monitor_changes(
    client: Any,
    binding: MonitorSourceBinding,
    *,
    mode: Literal["head", "changes"] = "changes",
    after_id: int = 0,
    limit: int = 50,
    max_response_bytes: int = 120_000,
    since: datetime | None = None,
) -> MonitorPage:
    """Read head cursor or incremental changes for one allowed binding."""
    if mode not in ("head", "changes"):
        raise ValueError("mode must be 'head' or 'changes'.")
    if after_id < 0:
        raise ValueError("after_id must be a non-negative integer.")
    if limit < 1:
        raise ValueError("limit must be at least 1.")

    chat = await client.get_entity(binding.chat_id)
    if not binding.allow_protected and getattr(chat, "noforwards", False):
        raise PermissionError("Protected chat cannot be monitored.")

    chat_peer_id = utils.get_peer_id(chat)
    topic_kw: dict[str, Any] = {}
    if binding.topic_id is not None:
        topic_kw["reply_to"] = binding.topic_id

    if mode == "head":
        latest_id = 0
        async for msg in client.iter_messages(chat, limit=1, **topic_kw):
            if _same_peer(msg, chat_peer_id):
                latest_id = max(latest_id, int(msg.id))
        return {
            "alias": binding.alias,
            "source_version": binding.source_version,
            "mode": "head",
            "items": [],
            "scanned_through": latest_id,
            "has_more": False,
            "skipped_count": 0,
        }

    since_utc = _ensure_utc(since) if since is not None else None
    items: list[MonitorMessage] = []
    in_page_by_id: dict[int, Any] = {}
    scanned_through = after_id
    skipped_count = 0
    raw_seen = 0
    has_more = False
    used_bytes = _ENVELOPE_OVERHEAD_BYTES

    async for msg in client.iter_messages(
        chat,
        min_id=after_id,
        reverse=True,
        limit=limit + 1,
        **topic_kw,
    ):
        msg_id = int(msg.id)
        if msg_id <= after_id:
            continue
        if not _same_peer(msg, chat_peer_id):
            continue

        if raw_seen >= limit:
            has_more = True
            break

        if _is_restricted_message(msg, allow_protected=binding.allow_protected):
            skipped_count += 1
            raw_seen += 1
            scanned_through = msg_id
            continue

        if since_utc is not None and getattr(msg, "date", None) is not None:
            if _ensure_utc(msg.date) < since_utc:
                skipped_count += 1
                raw_seen += 1
                scanned_through = msg_id
                continue

        formatted = _strip_sender(
            format_message(
                msg,
                include_media=binding.include_media,
                include_location=binding.include_location,
                include_replies=binding.include_replies,
            )
        )
        link = _build_message_link(chat, chat_peer_id, msg_id)
        if link is not None:
            formatted["link"] = link

        item_bytes = _json_bytes(formatted) + 2
        if used_bytes + item_bytes > max_response_bytes:
            if items:
                has_more = True
                break
            formatted = _truncate_text_to_fit(formatted, max(256, max_response_bytes - used_bytes))
            item_bytes = _json_bytes(formatted) + 2

        items.append(formatted)  # type: ignore[arg-type]
        in_page_by_id[msg_id] = msg
        used_bytes += item_bytes
        raw_seen += 1
        scanned_through = msg_id

    if binding.include_replies and items:
        await _attach_replies(
            client,
            chat,
            chat_peer_id,
            binding,
            items,
            in_page_by_id,
            since_utc,
            max_response_bytes,
        )

    return {
        "alias": binding.alias,
        "source_version": binding.source_version,
        "mode": "changes",
        "items": items,
        "scanned_through": scanned_through,
        "has_more": has_more,
        "skipped_count": skipped_count,
    }


async def ack_monitor_read(
    client: Any,
    binding: MonitorSourceBinding,
    *,
    max_id: int,
) -> MonitorAckResult:
    """Mark a configured source chat/topic as read up to max_id (opt-in only)."""
    if not binding.mark_read:
        raise PermissionError("mark_read is not enabled for this source.")
    if isinstance(max_id, bool) or not isinstance(max_id, int) or max_id < 1:
        raise ValueError("max_id must be a positive integer.")

    chat = await client.get_entity(binding.chat_id)
    if binding.topic_id is not None:
        await client(ReadDiscussionRequest(
            peer=chat,
            msg_id=binding.topic_id,
            read_max_id=max_id,
        ))
    else:
        await client.send_read_acknowledge(chat, max_id=max_id)

    return {
        "alias": binding.alias,
        "source_version": binding.source_version,
        "acked_through": max_id,
        "success": True,
    }
