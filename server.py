"""
telegram-mcp-light: Read-only Telegram MCP server via MTProto.

Exposes 8 tools over stdio transport for Claude Desktop integration.
See documentation/PRD.md for full specification.
"""

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Literal, NotRequired, TypedDict

from dotenv import load_dotenv
from mcp.server.fastmcp import Context, FastMCP
from telethon import TelegramClient

from helpers import classify_chat, format_message, is_forum_group, is_muted, resolve_date


class DigestSource(TypedDict):
    chat_id: int
    topic_id: NotRequired[int]


@dataclass
class AppContext:
    client: TelegramClient


@asynccontextmanager
async def app_lifespan(server: FastMCP) -> AsyncIterator[AppContext]:
    """Initialize and clean up the Telethon client."""
    load_dotenv()

    api_id = int(os.environ["API_ID"])
    api_hash = os.environ["API_HASH"]
    session_file = os.environ.get("SESSION_FILE", "telegram_mcp_light")

    client = TelegramClient(session_file, api_id, api_hash)
    await client.connect()

    if not await client.is_user_authorized():
        await client.disconnect()
        raise RuntimeError(
            "Session not authorized. Run 'python auth.py' first to create a session."
        )

    try:
        yield AppContext(client=client)
    finally:
        await client.disconnect()


mcp = FastMCP("telegram-mcp-light", lifespan=app_lifespan)


def _get_client(ctx: Context) -> TelegramClient:
    """Extract the Telethon client from the MCP context."""
    return ctx.request_context.lifespan_context.client


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


@mcp.tool()
async def get_unread_chats(
    ctx: Context,
    chat_type: Literal["group", "channel", "all"] = "all",
    include_muted: bool = False,
    folder_id: int | None = None,
) -> list[dict]:
    """Return chats/channels/groups with unread messages."""
    client = _get_client(ctx)

    kwargs = {"limit": None}
    if folder_id is not None:
        kwargs["folder"] = folder_id

    dialogs = await client.get_dialogs(**kwargs)

    results = []
    for dialog in dialogs:
        if dialog.unread_count <= 0:
            continue
        dtype = classify_chat(dialog)
        if chat_type != "all" and dtype != chat_type:
            continue
        if not include_muted and is_muted(dialog):
            continue
        results.append({
            "chat_id": dialog.id,
            "title": dialog.title,
            "type": dtype,
            "unread_count": dialog.unread_count,
            "last_message_date": dialog.date.isoformat() if dialog.date else None,
        })

    return results


@mcp.tool()
async def list_folders(
    ctx: Context,
    include_unread_count: bool = True,
) -> list[dict]:
    """Return all Telegram folders (dialog filters) with contents and unread counts."""
    raise NotImplementedError("TODO: implement list_folders")


@mcp.tool()
async def list_topics(
    ctx: Context,
    chat_id: int,
    unread_only: bool = False,
    search: str | None = None,
) -> list[dict]:
    """Return topics inside a forum group with unread counts per topic."""
    from telethon.tl.functions.channels import GetForumTopicsRequest

    client = _get_client(ctx)
    entity = await client.get_entity(chat_id)

    if not is_forum_group(entity):
        raise ValueError(f"Chat {chat_id} is not a forum group")

    results = []
    offset_date = 0
    offset_id = 0
    offset_topic = 0

    while True:
        resp = await client(GetForumTopicsRequest(
            channel=entity,
            offset_date=offset_date,
            offset_id=offset_id,
            offset_topic=offset_topic,
            limit=100,
            q=search or "",
        ))

        msg_lookup = {m.id: m for m in resp.messages}

        for topic in resp.topics:
            if unread_only and topic.unread_count <= 0:
                continue
            top_msg = msg_lookup.get(topic.top_message)
            results.append({
                "topic_id": topic.id,
                "title": topic.title,
                "unread_count": topic.unread_count,
                "last_message_date": top_msg.date.isoformat() if top_msg and top_msg.date else None,
            })

        if len(resp.topics) < 100:
            break

        last = resp.topics[-1]
        last_msg = msg_lookup.get(last.top_message)
        offset_topic = last.id
        offset_id = last.top_message
        offset_date = int(last_msg.date.timestamp()) if last_msg and last_msg.date else 0

    return results


@mcp.tool()
async def get_messages(
    ctx: Context,
    chat_id: int,
    topic_id: int | None = None,
    limit: int = 50,
    from_date: date | None = None,
    to_date: date | None = None,
    unread_only: bool = False,
) -> list[dict]:
    """Read messages from a chat or a specific topic."""
    client = _get_client(ctx)

    kwargs: dict = {"limit": limit}
    if topic_id and topic_id != 1:
        kwargs["reply_to"] = topic_id
    if to_date:
        kwargs["offset_date"] = resolve_date(to_date + timedelta(days=1))

    # Determine read watermark for unread_only mode
    read_max_id = 0
    if unread_only:
        from telethon.tl.functions.messages import GetPeerDialogsRequest

        peer_result = await client(GetPeerDialogsRequest(peers=[chat_id]))
        if peer_result.dialogs:
            read_max_id = peer_result.dialogs[0].read_inbox_max_id

    from_dt = resolve_date(from_date) if from_date else None
    results = []
    async for msg in client.iter_messages(chat_id, **kwargs):
        if from_dt and msg.date and msg.date < from_dt:
            break
        if unread_only and msg.id <= read_max_id:
            break
        results.append(format_message(msg))

    return results


@mcp.tool()
async def mark_as_read(
    ctx: Context,
    chat_id: int,
    topic_id: int | None = None,
) -> dict:
    """Mark an entire chat or a specific topic as read."""
    from telethon.tl.functions.messages import ReadDiscussionRequest

    client = _get_client(ctx)

    if not topic_id:
        await client.send_read_acknowledge(chat_id)
        return {"success": True}

    # Topic-level: get latest message ID, then mark via ReadDiscussionRequest
    msgs = await client.get_messages(chat_id, reply_to=topic_id, limit=1)
    if not msgs:
        return {"success": True}

    await client(ReadDiscussionRequest(
        peer=chat_id,
        msg_id=topic_id,
        read_max_id=msgs[0].id,
    ))
    return {"success": True}


@mcp.tool()
async def search_history(
    ctx: Context,
    chat_id: int,
    query: str,
    topic_id: int | None = None,
    from_date: date | None = None,
    to_date: date | None = None,
    limit: int = 100,
) -> list[dict]:
    """Full-text search over message history in a chat or topic."""
    raise NotImplementedError("TODO: implement search_history")


@mcp.tool()
async def get_digest(
    ctx: Context,
    sources: list[DigestSource] | None = None,
    folder_id: int | None = None,
    max_per_source: int = 10,
) -> list[dict]:
    """Unread digest scoped to specified chats, groups, or topics."""
    raise NotImplementedError("TODO: implement get_digest")


@mcp.tool()
async def export_messages(
    ctx: Context,
    chat_id: int,
    from_date: date,
    to_date: date,
    format: Literal["json", "csv", "txt"] = "json",
    topic_id: int | None = None,
    output_path: str | None = None,
) -> dict:
    """Export message history for a given period to a file."""
    raise NotImplementedError("TODO: implement export_messages")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main():
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
