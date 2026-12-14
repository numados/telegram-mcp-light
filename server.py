"""
telegram-mcp-light: Read-only Telegram MCP server via MTProto.

Exposes 11 tools. Attachment transfers are available only over stdio.
See documentation/PRD.md for full specification.
"""

import asyncio
import csv
import json
import os
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Literal, Sequence

from dotenv import load_dotenv
from mcp.server.fastmcp import Context, FastMCP, Image
from telethon import TelegramClient

from attachments import DownloadResult, fetch_attachment
from client_manager import (
    TelethonClientManager,
    build_telegram_client,
    connect_and_authorize,
)
from config import HttpConfig, TransferLimits, load_server_config, load_telegram_credentials
from transfers import TransferGate
from http_server import run_http_server
from telethon.tl.functions.messages import (
    GetDialogFiltersRequest,
    GetForumTopicsByIDRequest,
    GetForumTopicsRequest,
    GetPeerDialogsRequest,
    ReadDiscussionRequest,
    SearchRequest,
)
from telethon.tl.types import DialogFilter, InputMessagesFilterEmpty

from helpers import (
    classify_chat,
    format_message,
    format_news_items,
    is_forum_group,
    is_muted,
    resolve_date,
)
from schema import (
    DigestEntry,
    DigestSource,
    ExportResult,
    FolderInfo,
    MessageInfo,
    NewsItem,
    ReadResult,
    TopicInfo,
    UnreadChat,
)
from tl_feed import GetForYouRequest

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_EXPORT_ROOT = Path.home() / "telegram-mcp-exports"
EXPORT_BASE_DIR = _EXPORT_ROOT.resolve()
ATTACHMENT_DIR = _EXPORT_ROOT / "attachments"


# ---------------------------------------------------------------------------
# Lifespan
# ---------------------------------------------------------------------------


@dataclass
class AppContext:
    client: TelegramClient | None = None
    manager: TelethonClientManager | None = None
    http_config: HttpConfig | None = None
    transfers: TransferGate | None = None


@dataclass
class _HttpRuntime:
    manager: TelethonClientManager
    config: HttpConfig


_http_runtime: _HttpRuntime | None = None


@asynccontextmanager
async def app_lifespan(server: FastMCP) -> AsyncIterator[AppContext]:
    """Initialize the process-wide HTTP lease or the stdio client."""
    if _http_runtime is not None:
        yield AppContext(manager=_http_runtime.manager, http_config=_http_runtime.config)
        return

    load_dotenv()
    creds = load_telegram_credentials(os.environ, require_explicit_session=False)
    transfers = TransferGate(TransferLimits.from_env(os.environ))
    client = build_telegram_client(creds)
    await connect_and_authorize(client)

    try:
        yield AppContext(client=client, transfers=transfers)
    finally:
        await client.disconnect()


mcp = FastMCP("telegram-mcp-light", lifespan=app_lifespan)


@asynccontextmanager
async def _acquire_client(ctx: Context) -> AsyncIterator[TelegramClient]:
    """Acquire either the HTTP manager lease or the stdio test/client context."""
    lifespan_context = ctx.request_context.lifespan_context
    manager = getattr(lifespan_context, "manager", None)
    if manager is not None:
        async with manager.lease() as client:
            yield client
    else:
        yield lifespan_context.client


def _get_http_config(ctx: Context) -> HttpConfig | None:
    return getattr(ctx.request_context.lifespan_context, "http_config", None)


def _estimate_mcp_response_chars(payload: object) -> int:
    """Estimate serialized MCP wire characters across content + structuredContent."""
    if isinstance(payload, list):
        text_chars = sum(len(json.dumps(item, ensure_ascii=False, indent=2)) for item in payload)
        structured_chars = len(json.dumps({"result": payload}, ensure_ascii=False))
        return text_chars + structured_chars
    text_chars = len(json.dumps(payload, ensure_ascii=False, indent=2))
    structured_chars = len(json.dumps(payload, ensure_ascii=False))
    return text_chars + structured_chars


def _check_response_size(payload: object, http_config: HttpConfig | None) -> None:
    if http_config is None or http_config.max_response_chars <= 0:
        return
    size = _estimate_mcp_response_chars(payload)
    if size > http_config.max_response_chars:
        raise ValueError(
            f"Response ({size} chars) exceeds MCP_MAX_RESPONSE_CHARS "
            f"({http_config.max_response_chars}). Narrow the query using limit, "
            "from_date/to_date, folder_id, or explicit sources."
        )


def _validate_message_limit(limit: int, http_config: HttpConfig | None) -> None:
    if limit < 1:
        raise ValueError("limit must be at least 1")
    if http_config is not None and limit > http_config.max_messages_limit:
        raise ValueError(
            f"limit must be at most {http_config.max_messages_limit} in remote HTTP mode"
        )


def _validate_date_range(from_date: date, to_date: date) -> None:
    if from_date > to_date:
        raise ValueError("from_date must be on or before to_date")


def _validate_digest_max_per_source(
    max_per_source: int, http_config: HttpConfig | None
) -> None:
    if max_per_source < 1:
        raise ValueError("max_per_source must be at least 1")
    if http_config is not None and max_per_source > http_config.max_messages_limit:
        raise ValueError(
            f"max_per_source must be at most {http_config.max_messages_limit} in remote HTTP mode"
        )


def _validate_digest_source_count(
    sources: list[DigestSource] | None,
    http_config: HttpConfig | None,
    *,
    auto_discovered: bool = False,
) -> None:
    if sources is not None and http_config is not None and len(sources) > http_config.max_digest_sources:
        if auto_discovered:
            raise ValueError(
                f"Unread chats ({len(sources)}) exceed MCP_MAX_DIGEST_SOURCES "
                f"({http_config.max_digest_sources}) in remote HTTP mode. "
                "Pass explicit sources, specify folder_id, or raise MCP_MAX_DIGEST_SOURCES."
            )
        raise ValueError(
            f"sources must contain at most {http_config.max_digest_sources} entries in remote HTTP mode"
        )


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


@mcp.tool()
async def get_unread_chats(
    ctx: Context,
    chat_type: Literal["group", "channel", "all"] = "all",
    include_muted: bool = False,
    folder_id: int | None = None,
) -> list[UnreadChat]:
    """List all chats with unread messages — includes groups, channels, and DMs.
    Set chat_type to filter (default 'all' returns everything). Muted chats are
    excluded by default; set include_muted=True to include them."""
    http_config = _get_http_config(ctx)
    async with _acquire_client(ctx) as client:

        kwargs = {"limit": None}
        if folder_id is not None:
            kwargs["folder"] = folder_id

        dialogs = await client.get_dialogs(**kwargs)

        results: list[UnreadChat] = []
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

        _check_response_size(results, http_config)
        return results


@mcp.tool()
async def list_folders(
    ctx: Context,
    include_unread_count: bool = True,
) -> list[FolderInfo]:
    """List all Telegram folders (dialog filters) with their chats.
    Useful for scoping get_digest or get_messages to a specific folder like 'Work'."""
    http_config = _get_http_config(ctx)
    async with _acquire_client(ctx) as client:
        resp = await client(GetDialogFiltersRequest())

        # resp is a DialogFilters object; access .filters for the list
        filters_list = getattr(resp, "filters", resp)
        folders = [f for f in filters_list if isinstance(f, DialogFilter)]

        # Build dialog lookup — iter_dialogs(folder=id) only works for 0/1 (non-archived/archived),
        # not custom folder IDs. Resolve folder contents via include_peers + pinned_peers instead.
        all_dialogs = await client.get_dialogs(limit=None)
        dialog_by_id = {d.entity.id: d for d in all_dialogs}

        results: list[FolderInfo] = []

        for folder in folders:
            all_peers = list(folder.pinned_peers) + list(folder.include_peers)
            chats = []
            for peer in all_peers:
                peer_id = (
                    getattr(peer, "channel_id", None)
                    or getattr(peer, "chat_id", None)
                    or getattr(peer, "user_id", None)
                )
                dialog = dialog_by_id.get(peer_id)
                if not dialog:
                    continue
                chat_entry = {
                    "chat_id": dialog.id,
                    "title": dialog.title,
                    "type": classify_chat(dialog),
                }
                if include_unread_count:
                    chat_entry["unread_count"] = dialog.unread_count
                chats.append(chat_entry)

            results.append({
                "folder_id": folder.id,
                "title": folder.title.text if hasattr(folder.title, "text") else folder.title,
                "emoticon": getattr(folder, "emoticon", None),
                "chats": chats,
            })

        _check_response_size(results, http_config)
        return results


@mcp.tool()
async def list_topics(
    ctx: Context,
    chat_id: int,
    unread_only: bool = False,
    search: str | None = None,
) -> list[TopicInfo]:
    """List topics in a forum supergroup with unread counts. The search parameter
    filters by topic title, not message content. Raises ValueError if chat is not a forum."""
    http_config = _get_http_config(ctx)
    async with _acquire_client(ctx) as client:
        entity = await client.get_entity(chat_id)

        if not is_forum_group(entity):
            raise ValueError(f"Chat {chat_id} is not a forum group")

        results: list[TopicInfo] = []
        offset_date = 0
        offset_id = 0
        offset_topic = 0

        while True:
            resp = await client(GetForumTopicsRequest(
                peer=entity,
                offset_date=offset_date,
                offset_id=offset_id,
                offset_topic=offset_topic,
                limit=100,
                q=search or "",
            ))

            msg_lookup = {m.id: m for m in resp.messages}

            for topic in resp.topics:
                # Skip deleted topics — they lack most attributes
                if not hasattr(topic, "top_message"):
                    continue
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

        _check_response_size(results, http_config)
        return results


async def _add_replies(client, chat_id, rows, peer_ids, options):
    """Reuse the page and fetch at most one batch of missing parents per call."""
    parents = {row["message_id"]: row.copy() for row in rows}
    missing = dict.fromkeys(
        row["reply_to_message_id"] for row in rows
        if "reply_to_message_id" in row and row["reply_to_message_id"] not in parents
    )
    if missing:
        for msg in await client.get_messages(chat_id, ids=list(missing)[:100]):
            if msg is not None and msg.id in missing:
                parents[msg.id] = format_message(msg, **options)
                peer_ids[msg.id] = msg.chat_id

    for row in rows:
        parent = parents.get(row.get("reply_to_message_id"))
        if (parent and parent["topic_id"] == row["topic_id"]
                and peer_ids[parent["message_id"]] == peer_ids[row["message_id"]]):
            row["reply"] = parent


@mcp.tool()
async def get_messages(
    ctx: Context,
    chat_id: int,
    topic_id: int | None = None,
    limit: int = 50,
    from_date: date | None = None,
    to_date: date | None = None,
    unread_only: bool = False,
    include_media: bool = False,
    include_location: bool = False,
    include_replies: bool = False,
) -> list[MessageInfo]:
    """Read messages from a chat or specific forum topic. Dates are YYYY-MM-DD.
    Note: topic_id=1 (General) cannot be isolated and falls back to whole-chat scope.
    Set include_media for attachment and reply metadata, include_location for coordinates.
    Set include_replies for one level of context (up to 100 missing same-topic parents)."""
    options = dict(include_media=include_media, include_location=include_location)
    http_config = _get_http_config(ctx)
    _validate_message_limit(limit, http_config)
    async with _acquire_client(ctx) as client:

        kwargs: dict = {"limit": limit}
        if topic_id and topic_id != 1:
            kwargs["reply_to"] = topic_id
        if to_date:
            kwargs["offset_date"] = resolve_date(to_date + timedelta(days=1))

        # Determine read watermark for unread_only mode
        read_max_id = 0
        if unread_only:
            if topic_id and topic_id != 1:
                # Topic-level watermark
                topic_resp = await client(GetForumTopicsByIDRequest(
                    peer=chat_id, topics=[topic_id],
                ))
                if topic_resp.topics:
                    read_max_id = topic_resp.topics[0].read_inbox_max_id
            else:
                # Chat-level watermark
                peer_result = await client(GetPeerDialogsRequest(peers=[chat_id]))
                if peer_result.dialogs:
                    read_max_id = peer_result.dialogs[0].read_inbox_max_id

        from_dt = resolve_date(from_date) if from_date else None
        results: list[MessageInfo] = []
        peer_ids = {}
        async for msg in client.iter_messages(chat_id, **kwargs):
            if from_dt and msg.date and msg.date < from_dt:
                break
            if unread_only and msg.id <= read_max_id:
                break
            if include_replies:
                peer_ids[msg.id] = msg.chat_id
            results.append(format_message(msg, include_replies=include_replies, **options))

        if include_replies:
            await _add_replies(client, chat_id, results, peer_ids, options)
        _check_response_size(results, http_config)
        return results


async def _attachment(ctx: Context, chat_id: int, message_id: int, operation, request_approval: bool):
    state = ctx.request_context.lifespan_context
    if _get_http_config(ctx) is not None or getattr(state, "manager", None) is not None:
        raise ValueError("Attachment transfers are disabled over HTTP")
    async with _acquire_client(ctx) as client:
        try:
            return await fetch_attachment(
                client, state.transfers, chat_id, message_id, operation, request_approval, ATTACHMENT_DIR,
            )
        except TimeoutError as exc:
            raise ValueError("Attachment transfer timed out; no automatic restart") from exc


@mcp.tool()
async def get_message_photo(
    ctx: Context,
    chat_id: int,
    message_id: int,
    quality: Literal["preview", "full"] = "preview",
    request_approval: bool = False,
) -> Image:
    """Show one still photo to the model (stdio only). Prefer preview over full size.
    If approval_required, ask the user first. Only then set request_approval to
    open the local confirmation dialog. Never retry automatically."""
    return await _attachment(ctx, chat_id, message_id, quality, request_approval)


@mcp.tool()
async def download_attachment(
    ctx: Context,
    chat_id: int,
    message_id: int,
    request_approval: bool = False,
) -> DownloadResult:
    """Save one native attachment to a private local file (stdio only). No video analysis.
    Check include_media metadata before downloads. For large batches, ask the user
    about the entire batch first. If approval_required, ask before setting
    request_approval to open the local confirmation dialog. Never retry automatically."""
    return await _attachment(ctx, chat_id, message_id, "download", request_approval)


@mcp.tool()
async def mark_as_read(
    ctx: Context,
    chat_id: int,
    topic_id: int | None = None,
) -> ReadResult:
    """Mark a chat or specific forum topic as read.
    Without topic_id, marks the entire chat. With topic_id, marks only that topic."""
    async with _acquire_client(ctx) as client:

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
    include_media: bool = False,
    include_location: bool = False,
) -> list[MessageInfo]:
    """Search messages by keyword in a chat or topic. Use this to find messages
    containing a specific word or phrase. Telegram matches whole words (not substrings).
    Works with any chat, group, channel, or forum topic.
    Set include_media for attachment and reply metadata, include_location for coordinates."""
    options = dict(include_media=include_media, include_location=include_location)
    if not query.strip():
        raise ValueError("Search query cannot be empty")
    http_config = _get_http_config(ctx)
    _validate_message_limit(limit, http_config)

    async with _acquire_client(ctx) as client:
        from_dt = resolve_date(from_date) if from_date else None

        # Chat-wide search: use iter_messages(search=...)
        if not topic_id:
            iter_kwargs: dict = {"search": query, "limit": limit}
            if to_date:
                iter_kwargs["offset_date"] = resolve_date(to_date + timedelta(days=1))

            results: list[MessageInfo] = []
            async for msg in client.iter_messages(chat_id, **iter_kwargs):
                if from_dt and msg.date and msg.date < from_dt:
                    break
                results.append(format_message(msg, **options))
            _check_response_size(results, http_config)
            return results

        # Topic-scoped search: raw SearchRequest (iter_messages ignores search when reply_to is set)
        input_entity = await client.get_input_entity(chat_id)
        min_date = int(from_dt.timestamp()) if from_dt else 0
        max_date = int(resolve_date(to_date + timedelta(days=1)).timestamp()) if to_date else 0

        results = []
        offset_id = 0

        while len(results) < limit:
            batch_limit = min(limit - len(results), 100)
            resp = await client(SearchRequest(
                peer=input_entity,
                q=query,
                filter=InputMessagesFilterEmpty(),
                top_msg_id=topic_id,
                min_date=min_date,
                max_date=max_date,
                offset_id=offset_id,
                add_offset=0,
                limit=batch_limit,
                max_id=0,
                min_id=0,
                hash=0,
            ))

            if not resp.messages:
                break

            for msg in resp.messages:
                results.append(format_message(msg, **options))

            offset_id = resp.messages[-1].id

            if len(resp.messages) < batch_limit:
                break

        _check_response_size(results, http_config)
        return results


@mcp.tool()
async def get_digest(
    ctx: Context,
    sources: list[DigestSource] | None = None,
    folder_id: int | None = None,
    max_per_source: int = 10,
    include_media: bool = False,
    include_location: bool = False,
) -> list[DigestEntry]:
    """Aggregated unread digest across chats and topics. Provide explicit sources,
    a folder_id, or omit both to digest all unread chats. Forum groups are automatically
    expanded into their unread topics.
    Set include_media for attachment and reply metadata, include_location for coordinates."""
    options = dict(include_media=include_media, include_location=include_location)
    http_config = _get_http_config(ctx)
    _validate_digest_max_per_source(max_per_source, http_config)
    _validate_digest_source_count(sources, http_config)
    async with _acquire_client(ctx) as client:

        # --- Resolve sources ---
        sources_auto_discovered = sources is None
        if sources is None:
            sources = []
            if folder_id is not None:
                async for d in client.iter_dialogs(folder=folder_id):
                    if d.unread_count > 0:
                        sources.append({"chat_id": d.id})
            else:
                for d in await client.get_dialogs(limit=None):
                    if d.unread_count > 0:
                        sources.append({"chat_id": d.id})

        _validate_digest_source_count(sources, http_config, auto_discovered=sources_auto_discovered)
        results: list[DigestEntry] = []
        effective_sources = 0

        for idx, src in enumerate(sources):
            cid = src["chat_id"]
            topic_id_src = src.get("topic_id")

            entity = await client.get_entity(cid)
            title = getattr(entity, "title", None) or getattr(entity, "first_name", str(cid))

            # If forum group with no specific topic: expand into unread topics
            if not topic_id_src and is_forum_group(entity):
                resp = await client(GetForumTopicsRequest(
                    peer=entity, offset_date=0, offset_id=0, offset_topic=0, limit=100, q="",
                ))
                for topic in resp.topics:
                    if not hasattr(topic, "top_message"):
                        continue
                    if topic.unread_count <= 0:
                        continue
                    effective_sources += 1
                    if http_config is not None and effective_sources > http_config.max_digest_sources:
                        raise ValueError(
                            f"Digest sources (including expanded forum topics) exceed "
                            f"MCP_MAX_DIGEST_SOURCES ({http_config.max_digest_sources}). "
                            "Pass explicit chat/topic sources or raise MCP_MAX_DIGEST_SOURCES."
                        )
                    topic_read_max = getattr(topic, "read_inbox_max_id", 0)
                    msgs: list[MessageInfo] = []
                    async for msg in client.iter_messages(entity, reply_to=topic.id, limit=max_per_source):
                        if msg.id <= topic_read_max:
                            break
                        msgs.append(format_message(msg, **options))
                    if msgs:
                        results.append({
                            "source": {
                                "chat_id": cid,
                                "title": title,
                                "topic_id": topic.id,
                                "topic_title": topic.title,
                            },
                            "messages": msgs,
                        })
            else:
                effective_sources += 1
                if http_config is not None and effective_sources > http_config.max_digest_sources:
                    raise ValueError(
                        f"Digest sources exceed MCP_MAX_DIGEST_SOURCES "
                        f"({http_config.max_digest_sources}). Pass explicit sources or "
                        "raise MCP_MAX_DIGEST_SOURCES."
                    )
                # Fetch unread messages for chat or specific topic
                iter_kwargs: dict = {"limit": max_per_source}
                if topic_id_src and topic_id_src != 1:
                    iter_kwargs["reply_to"] = topic_id_src

                # Get read watermark to filter to unread only
                peer_result = await client(GetPeerDialogsRequest(peers=[cid]))
                read_max_id = 0
                if peer_result.dialogs:
                    read_max_id = peer_result.dialogs[0].read_inbox_max_id

                msgs = []
                async for msg in client.iter_messages(entity, **iter_kwargs):
                    if msg.id <= read_max_id:
                        break
                    msgs.append(format_message(msg, **options))

                if msgs:
                    source_info: dict = {"chat_id": cid, "title": title}
                    if topic_id_src:
                        source_info["topic_id"] = topic_id_src
                    results.append({"source": source_info, "messages": msgs})

            # Small delay between sources to reduce flood risk
            if idx < len(sources) - 1 and len(sources) > 5:
                await asyncio.sleep(0.3)

        _check_response_size(results, http_config)
        return results


@mcp.tool()
async def export_messages(
    ctx: Context,
    chat_id: int,
    from_date: date,
    to_date: date,
    format: Literal["json", "csv", "txt"] = "json",
    topic_id: int | None = None,
    output_path: str | None = None,
    include_media: bool = False,
    include_location: bool = False,
) -> ExportResult:
    """Export chat/topic messages to a file (JSON, CSV, or TXT). Files are written
    to ~/telegram-mcp-exports/. Provide output_path to choose a filename within
    that directory. Dates are YYYY-MM-DD.
    Only JSON can include attachment metadata or explicit location details."""
    options = dict(include_media=include_media, include_location=include_location)
    http_config = _get_http_config(ctx)
    _validate_date_range(from_date, to_date)
    if http_config is not None and not http_config.allow_export:
        raise ValueError(
            "export_messages is disabled in remote HTTP mode. Set MCP_ALLOW_EXPORT=1 to enable."
        )
    async with _acquire_client(ctx) as client:

        # Resolve and validate output path — restricted to EXPORT_BASE_DIR
        EXPORT_BASE_DIR.mkdir(parents=True, exist_ok=True)

        if output_path:
            path = Path(output_path).expanduser().resolve()
            if not path.is_relative_to(EXPORT_BASE_DIR):
                raise ValueError(
                    f"Export path must be within {EXPORT_BASE_DIR}. "
                    f"Got: {path}"
                )
        else:
            path = EXPORT_BASE_DIR / f"export_{chat_id}_{from_date}_{to_date}.{format}"

        # Build iter_messages kwargs — reverse=True for chronological order
        iter_kwargs: dict = {"reverse": True}
        if topic_id and topic_id != 1:
            iter_kwargs["reply_to"] = topic_id

        from_dt = resolve_date(from_date)
        to_dt = resolve_date(to_date + timedelta(days=1))
        iter_kwargs["offset_date"] = from_dt

        count = 0
        tmp_path = None

        try:
            # Write to temp file, then atomic rename on success
            tmp_fd = tempfile.NamedTemporaryFile(
                dir=path.parent, delete=False, mode="w", encoding="utf-8",
                suffix=".tmp", newline="",
            )
            tmp_path = tmp_fd.name

            with tmp_fd as f:
                if format == "json":
                    f.write("[\n")

                csv_writer = None
                if format == "csv":
                    csv_writer = csv.DictWriter(
                        f, fieldnames=["message_id", "sender", "text", "date", "topic_id"],
                    )
                    csv_writer.writeheader()

                first = True
                async for msg in client.iter_messages(chat_id, **iter_kwargs):
                    if msg.date and msg.date >= to_dt:
                        break
                    if msg.date and msg.date < from_dt:
                        continue

                    row = format_message(msg, **options) if format == "json" else format_message(msg)
                    count += 1

                    if format == "json":
                        if not first:
                            f.write(",\n")
                        f.write(json.dumps(row, ensure_ascii=False))
                        first = False
                    elif format == "csv":
                        csv_writer.writerow(row)
                    else:  # txt
                        sender = row["sender"] or "Unknown"
                        f.write(f"[{row['date']}] {sender}: {row['text']}\n")

                if format == "json":
                    f.write("\n]")

            # Atomic rename
            os.replace(tmp_path, path)
            tmp_path = None  # success — don't clean up

        finally:
            if tmp_path and os.path.exists(tmp_path):
                os.unlink(tmp_path)

        return {"file_path": str(path), "message_count": count}


@mcp.tool()
async def get_news_feed(
    ctx: Context,
    limit: int = 20,
    query: str | None = None,
    refresh: bool = False,
) -> list[NewsItem]:
    """Read the latest recommendations from Telegram's personalized News feed
    ("For You"). Each call returns a new batch of up to `limit` posts (1-200);
    set refresh=True to start over from the top of the feed. Pass `query` to get
    only posts about a topic. Requires Telegram Premium."""
    if not 1 <= limit <= 200:
        raise ValueError("limit must be between 1 and 200")
    if query is not None and not query.strip():
        raise ValueError("query cannot be empty")

    async with _acquire_client(ctx) as client:
        feed = await client(GetForYouRequest(
            limit=limit,
            query=query.strip() if query else None,
            refresh=refresh,
        ))
        results = format_news_items(feed)
        _check_response_size(results, _get_http_config(ctx))
        return results


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None):
    global _http_runtime

    load_dotenv()
    cfg = load_server_config(argv=argv, env=os.environ)
    if cfg.transport == "stdio":
        mcp.run(transport="stdio")
        return

    # Validate credentials eagerly, but let the manager connect on the first tool call.
    creds = load_telegram_credentials(os.environ, require_explicit_session=True)
    assert cfg.http is not None
    manager = TelethonClientManager.from_credentials(
        creds,
        idle_timeout=cfg.http.idle_timeout,
        max_concurrency=cfg.http.max_concurrency,
    )
    _http_runtime = _HttpRuntime(manager=manager, config=cfg.http)
    try:
        run_http_server(mcp, cfg.http, manager)
    finally:
        _http_runtime = None


if __name__ == "__main__":
    main()
