# PRD: Personal Telegram MCP (Read-Only)

**Version:** 0.1  
**Status:** Draft  
**Scope:** Personal use — lightweight alternative to existing telegram-mcp

---

## 1. Problem Statement

The existing telegram-mcp fails at key scenarios:
- Cannot read messages inside a specific forum group topic
- No aggregated digest of unread messages
- Slow performance due to unnecessary round-trips
- No history export for a given time period

---

## 2. Goals

- Operate under the user's own account (user account, not a bot)
- Read-only + mark-as-read (no sending messages)
- Minimal footprint — only the tools actually needed
- Fast response — one request = one result, no extra steps

---

## 3. Non-Goals

- Sending, editing, or deleting messages
- Automatic bulk downloads, external URL downloads, and video analysis
- Managing groups, channels, or contacts
- Real-time push notifications

---

## 4. Tech Stack

| Component | Choice |
|---|---|
| Protocol | MTProto (not Bot API) |
| Library | Telethon 1.46.0 (Python), API layer 233. The news-feed constructors (layer 236) are hand-written in `tl_feed.py` until Telethon ships them |
| MCP SDK | `mcp` Python SDK (fastmcp or official) |
| Transport | stdio (for Claude Desktop) |
| Auth | Session file (`.session`) |

---

## 5. Tools (MCP Interface)

### 5.1 `get_unread_chats`
Returns a list of chats/channels/groups with unread messages.

```
Input:
  chat_type?: "group" | "channel" | "all"  // default: all
  include_muted?: bool                      // default: false
  folder_id?: int                           // scope to a specific folder

Output:
  [{chat_id, title, type, unread_count, last_message_date}]
```

---

### 5.2 `list_folders`
Returns all Telegram folders (dialog filters) with their contents and unread counts.

```
Input:
  include_unread_count?: bool   // default: true

Output:
  [{folder_id, title, emoticon?, chats: [{chat_id, title, type, unread_count}]}]
```

Useful for scoping `get_digest` or `get_messages` to a specific folder (e.g. "Work", "Notifications").

---

### 5.3 `list_topics`
Returns topics inside a forum group, with unread counts per topic.

```
Input:
  chat_id: int
  unread_only?: bool   // default: false
  search?: string

Output:
  [{topic_id, title, unread_count, last_message_date}]
```

---

### 5.4 `get_messages`
Read messages from a chat **or a specific topic**.

```
Input:
  chat_id: int
  topic_id?: int       // if provided — scoped to this topic only
  limit?: int          // default: 50
  from_date?: date
  to_date?: date
  unread_only?: bool   // default: false

Output:
  [{message_id, sender, text, date, topic_id?}]
```

---

### 5.5 `mark_as_read`
Mark an entire chat or a specific topic as read.

```
Input:
  chat_id: int
  topic_id?: int   // if omitted — marks entire chat as read

Output:
  {success: bool}
```

---

### 5.6 `search_history`
Full-text search over message history in a chat or topic.

```
Input:
  chat_id: int
  query: string
  topic_id?: int
  from_date?: date
  to_date?: date
  limit?: int      // default: 100

Output:
  [{message_id, sender, text, date, topic_id?}]
```

---

### 5.7 `get_digest`
Unread digest scoped to specified chats, groups, or topics.

```
Input:
  sources?: [{chat_id: int, topic_id?: int}]   // filter to specific sources
  folder_id?: int                               // alternatively, scope by folder
  max_per_source?: int                          // default: 10

Output:
  [{source: {chat_id, title, topic_id?, topic_title?}, messages: [...]}]
```

If `sources` is omitted — digest covers all chats with unread messages.

---

### 5.8 `export_messages`
Export message history for a given period to a file.

```
Input:
  chat_id: int
  topic_id?: int
  from_date: date
  to_date: date
  format: "json" | "csv" | "txt"
  output_path?: string   // default: ./export_{chat_id}_{date}.{format}

Output:
  {file_path: string, message_count: int}
```

---

### 5.9 `get_news_feed`
Read the latest recommendations from Telegram's personalized News feed ("For You").

```
Input:
  limit?: int        // default: 20, range 1-200
  query?: string     // only posts relevant to a topic
  refresh?: bool     // default: false; true starts over from the top of the feed

Output:
  [{chat_id, channel, message_id, text, date, link}]
```

Calls are not stable: in testing, repeated calls returned different recommendations (there is no cursor to re-fetch a batch).
An album is one item. Requires Telegram Premium.

---

### 5.10 Message metadata and local attachments

History, search, digests, and JSON exports can include media metadata and location details independently. Message history can include one level of replies. These options do not download attachments.

- `get_message_photo` returns a static preview or full photo as an MCP image.
- `download_attachment` saves one native file and returns the local path. Videos are files only.

Both tools require stdio. They share a byte budget and reject transfers above the automatic limits without local user confirmation. The [attachment policy](../README.md#local-attachments) defines limits and supported content.

## 6. Implementation Notes

### Folders (Dialog Filters)
Telethon exposes folders via `GetDialogFiltersRequest`. Each filter has an `id`, `title`, `emoticon`, and lists of included/excluded peers:
```python
from telethon.tl.functions.messages import GetDialogFiltersRequest

result = await client(GetDialogFiltersRequest())
# result.filters — list of DialogFilter objects
# Each has: id, title, include_peers, exclude_peers, flags (contacts, groups, etc.)
```
To get chats inside a folder, resolve `include_peers` against `get_dialogs()`. Unread count per folder chat comes from the dialog object.

---

### Topics (Forum Groups)
Telethon reads topics via `reply_to` — messages in a topic have `reply_to.forum_topic = True` and `reply_to.reply_to_msg_id = topic_id`. Filter:
```python
async for msg in client.iter_messages(chat, reply_to=topic_id):
    ...
```

### News feed
The news feed API (`feed.*`) first appeared in MTProto layer 236, while Telethon 1.46.0 speaks layer 233.
`tl_feed.py` transcribes `feed.getForYou` and its result types from the published schema, and registers
them in Telethon's constructor table. Replace it with `telethon.tl.functions.feed` once Telethon ships
layer 236 or newer.
```python
from tl_feed import GetForYouRequest

feed = await client(GetForYouRequest(limit=20, query=None, refresh=False))
```

### Unread Counts
`get_dialogs()` returns `dialog.unread_count` and `dialog.unread_mentions_count` per chat.  
For topics — `GetForumTopicsRequest` returns `unread_count` per topic natively.

### Performance
- Use `iter_messages` instead of `get_messages` for large fetches
- Cache `chat_id` and `topic_id` resolutions within the session
- Avoid redundant `resolve_peer` calls

---

## 7. Auth Flow

Each MCP instance must have its own independently-created session. **Do NOT copy** an existing `.session` file — copying duplicates the cryptographic auth key, causing `AuthKeyDuplicatedError` when both sessions run concurrently.

**Setup:**
```bash
# 1. Set env vars (or create .env from .env.example)
# 2. Run the standalone auth script — completes phone/code login once
python auth.py
```

**Required env vars:**
```
API_ID=<from my.telegram.org>
API_HASH=<from my.telegram.org>
SESSION_FILE=telegram_mcp_light   # without .session extension
```

**Client init (in server.py):**
```python
from telethon import TelegramClient

client = TelegramClient(
    os.environ["SESSION_FILE"],
    api_id=int(os.environ["API_ID"]),
    api_hash=os.environ["API_HASH"]
)
```

Telegram allows multiple active sessions per account (same as phone + desktop running simultaneously), as long as each session has its own unique auth key created via independent login.

---

## 8. Out of Scope (v0.1)

- Reactions
- Forwarding / quoting messages
- Multi-account support
- News feed extras: post rating (like/dislike), the "Added" tab, read position, interest categories, sponsored posts

---

## 9. Success Criteria

| Metric | Target |
|---|---|
| List topics in a group | < 1s |
| Fetch 50 messages from a topic | < 2s |
| Digest across 5 sources | < 3s |
| Export 1,000 messages to JSON | < 10s |
