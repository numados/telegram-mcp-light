# telegram-mcp-light

Lightweight, read-only Telegram MCP server via MTProto. Designed for Claude Desktop.

A focused alternative to existing Telegram MCP servers — better forum topic support, unread digests, history export, and fast response times.

## Features

- **Read-only + mark-as-read** — no sending, editing, or deleting messages
- **News feed** — read the personalized "For You" feed, optionally filtered by topic
- **Forum topic support** — list topics, read messages per topic, topic-scoped search
- **Unread digest** — aggregated unread messages across chats, topics, and folders
- **History export** — export to JSON, CSV, or TXT for any date range
- **Attachments** — inspect metadata, show one photo, or save a file locally on request

## Tools

| Tool | Description |
|---|---|
| `get_unread_chats` | List chats with unread messages, filter by type/folder/muted |
| `list_folders` | List Telegram folders with their chats and unread counts |
| `list_topics` | List topics in a forum supergroup with unread counts |
| `get_messages` | Read messages from a chat or specific forum topic |
| `get_message_photo` | Return a preview or a full-size still image to the model (stdio only) |
| `download_attachment` | Save one attachment locally and return its path (stdio only) |
| `mark_as_read` | Mark a chat or topic as read |
| `search_history` | Full-text search in a chat or topic (supports topic-scoped search) |
| `get_digest` | Aggregated unread digest across multiple sources |
| `export_messages` | Export message history to JSON, CSV, or TXT |
| `get_news_feed` | Read the latest posts from Telegram's "For You" news feed, optionally filtered by topic |

### Message details

`get_messages`, `search_history`, `get_digest`, and JSON exports accept two optional flags:

- `include_media=true` adds attachment information, such as the type, size in bytes, filename, and album ID. It does not download files.
- `include_location=true` adds available coordinates, venue details, and live location timing. A location is a snapshot, not a subscription.

`get_messages` also accepts `include_replies=true`. It returns one level of replies in the same chat and topic. It uses messages in the page first, then requests up to 100 missing originals. Deleted or unavailable originals can have an ID without a `reply` object.

All flags default to `false`. CSV and TXT keep their original format. Search still matches message text, not the contents of attachments.

### Local attachments

Use `get_messages` with `include_media=true` to check file types and sizes before a transfer. Each album item has its own message ID.

- `get_message_photo(chat_id, message_id, quality="preview")` returns an MCP image block. The client can send this image to the model and keep a temporary copy. Use `"full"` for the largest available static photo within the limit. Telegram can compress photos. For an image sent as a document, the tool uses a thumbnail or a supported image file.
- `download_attachment(chat_id, message_id)` saves one native photo or document under `~/telegram-mcp-exports/attachments/`. The result includes `file_path`, `file_name`, `size_bytes`, and `mime_type`. The saved name can differ from the original. The server does not open, unpack, or analyze files. This includes videos, voice messages, and archives.

Both tools reject protected and expiring content. Neither tool follows external links. Both reject HTTP requests before they acquire a Telegram client. File storage requires POSIX support for directory descriptors and hard links.

#### Transfer limits and confirmation

The default automatic limits are 5 MiB per transfer and 10 MiB per stdio server process. Both tools share this budget. It counts received attachment bytes, including partial transfers, not protocol overhead. Restarting the server resets the budget.

If a size is unknown or exceeds the remaining automatic allowance, the tool returns `approval_required` before it downloads the attachment. For a batch, check the total size and ask the user first. Do not split a large transfer to avoid confirmation.

After the user agrees, repeat the call with `request_approval=true` to request a **one-time local macOS confirmation**. This option cannot grant permission. Without a positive response, including on systems without this dialog, the server refuses the transfer. The server checks the attachment again after confirmation.

The hard limits are 1 MiB for a preview, 8 MiB for a full photo, and 100 MiB for a file. Confirmation cannot override them. Only one transfer can run at a time. The default timeouts are 10 seconds without data and 45 seconds overall, including confirmation. The server does not restart a failed transfer. The Telegram library can retry a network request within these limits.

See [the example configuration](.env.example) for byte limits and timeouts. Set `MCP_AUTO_BYTES=0` to require confirmation for every transfer.

## Prerequisites

- Python 3.10+
- Telegram API credentials (`API_ID` and `API_HASH` from [my.telegram.org](https://my.telegram.org))
- Telegram Premium, for `get_news_feed`

## Installation

**From PyPI:**
```bash
pip install telegram-mcp-light
```

**Via uvx (no install):**
```bash
uvx telegram-mcp-light
```

**From source:**
```bash
git clone https://github.com/numados/telegram-mcp-light.git
cd telegram-mcp-light
pip install .
```

## Setup

### 1. Get Telegram API Credentials

1. Go to [my.telegram.org/apps](https://my.telegram.org/apps)
2. Log in with your phone number (international format, e.g. `+1234567890`)
3. Under **API development tools**, create a new application:
   - **App title** and **Short name** — anything you like, these don't matter
   - **Platform** — can be left as default
4. After creation, copy your **api_id** (a number) and **api_hash** (a hex string)

### 2. Generate a Session

The server needs a Telethon session to authenticate with Telegram. Two options are available:

#### Option A: Session String (recommended)

A session string is a single base64-encoded token you can pass via environment variable — no files needed.

```bash
export API_ID=your_api_id
export API_HASH=your_api_hash
python auth.py
```

The script will:
1. Ask for your **phone number** (international format, e.g. `+1234567890`)
2. Send a **verification code** to your Telegram app
3. Ask you to enter the code
4. Print `SESSION_STRING=...` — **copy and save it securely**

Set the string in your environment:
```bash
export SESSION_STRING=your_session_string_here
```

#### Option B: File-based Session

```bash
export API_ID=your_api_id
export API_HASH=your_api_hash
python auth.py --file
```

This saves the session to `~/.config/telegram-mcp-light/session.session`. You can override the path with the `SESSION_FILE` environment variable.

> **Do NOT copy** an existing `.session` file from another Telegram client. Copying duplicates the auth key and causes `AuthKeyDuplicatedError` when both clients run concurrently. Always generate a fresh session.

## Claude Desktop Configuration

Add to your Claude Desktop config (`~/Library/Application Support/Claude/claude_desktop_config.json` on macOS):

```json
{
  "mcpServers": {
    "telegram": {
      "command": "uvx",
      "args": ["telegram-mcp-light"],
      "env": {
        "API_ID": "your_api_id",
        "API_HASH": "your_api_hash",
        "SESSION_STRING": "your_session_string"
      }
    }
  }
}
```

Or if installed from source:

```json
{
  "mcpServers": {
    "telegram": {
      "command": "python",
      "args": ["/path/to/telegram-mcp-light/server.py"],
      "env": {
        "API_ID": "your_api_id",
        "API_HASH": "your_api_hash",
        "SESSION_STRING": "your_session_string"
      }
    }
  }
}
```

## Remote HTTP Mode (iOS / Cloud Connectors)

Streamable HTTP is optional. Keep using `python server.py` or `uvx telegram-mcp-light` for the stdio setup above. For a cloud deployment, generate a **dedicated second `SESSION_STRING`**; do not reuse the session used by a local Telegram client. Reusing an authorization key can cause `AuthKeyDuplicatedError`. Run strictly **one instance and one worker** per session.

### Environment variables

The following settings are the single source of truth for remote HTTP configuration:

| Variable | Default | Description |
|---|---:|---|
| `MCP_TRANSPORT` | `stdio` | Set to `streamable-http` to enable HTTP. |
| `MCP_AUTH_TOKEN` | — | Required ASCII Bearer token (at least 32 characters) in HTTP mode. Generate with `python -c "import secrets; print(secrets.token_urlsafe(32))"`. |
| `HOST` | `0.0.0.0` | HTTP bind address; `--host` overrides it. |
| `PORT` | `8000` | Port from 1–65535; `--port` overrides it. |
| `MCP_ALLOWED_HOSTS` | platform/local hosts | Comma-separated host names (including IPv6 brackets such as `[::1]`). Bare `*` is not accepted. `RENDER_EXTERNAL_HOSTNAME`, `RAILWAY_PUBLIC_DOMAIN`, and `FLY_APP_NAME` (`<app>.fly.dev`) are detected automatically. |
| `MCP_ALLOWED_ORIGINS` | empty | Optional comma-separated `Origin` allowlist for server-side rejection only. The server does not emit CORS headers, so direct browser clients are not supported. |
| `MCP_IDLE_TIMEOUT` | `180` | Seconds before an idle Telegram connection is disconnected; `0` disables it. |
| `MCP_MAX_CONCURRENCY` | `4` | Maximum concurrent Telegram tool calls. |
| `MCP_ALLOW_EXPORT` | `0` | Set to `1`, `true`, or `yes` to enable exports remotely. |
| `MCP_MAX_DIGEST_SOURCES` | `50` | Maximum digest sources (including auto-discovered unread chats and expanded forum topics). If exceeded, pass explicit `sources` or `folder_id`, or raise this cap. |
| `MCP_MAX_MESSAGES_LIMIT` | `200` | Maximum `get_messages`/`search_history` limit and digest page size. |
| `MCP_MAX_RESPONSE_CHARS` | `140000` | Estimated MCP wire response character cap (accounting for `content` + `structuredContent`); `0` disables the cap. |
| `API_ID` | — | Required Telegram API ID. |
| `API_HASH` | — | Required Telegram API hash. |
| `SESSION_STRING` | — | Recommended explicit session for containers. |
| `SESSION_FILE` | — | Explicit session path on persistent storage, as an alternative to `SESSION_STRING`. |

CLI options `--transport`, `--host`, and `--port` override their corresponding environment settings. HTTP mode also exposes unauthenticated `GET`/`HEAD /healthz` for platform health checks. All `/mcp` requests require `Authorization: Bearer <MCP_AUTH_TOKEN>`.

To allow an external cloud monitor to read incremental message pages from an explicit chat allowlist without exposing `/mcp`, set both `MCP_MONITOR_AUTH_TOKEN` (must differ from `MCP_AUTH_TOKEN`) and `MCP_MONITOR_SOURCES`. When both are configured, HTTP mode mounts `POST /monitor/changes`, returning sender-redacted messages after `after_id` without changing read status. See [the example configuration](.env.example).

### Docker and Render Free

Generate a dedicated cloud session and Bearer token locally, place them in a local gitignored env file (such as `.env.docker`), and run the single-worker container:

```bash
docker build -t telegram-mcp-light .
docker run --rm -p 8000:8000 --env-file .env.docker telegram-mcp-light
```

Using `--env-file` avoids leaking secrets into shell history.

For Render Free, create a web service from this repository, use the Docker runtime, and set the Telegram credentials plus the HTTP variables above. Set the health check path to `/healthz`. `RENDER_EXTERNAL_HOSTNAME` is automatically added to the allowed host list. Keep the service at one instance and one worker.

### Custom connectors

For Claude, Grok, or another custom connector, use the HTTPS URL `https://example.onrender.com/mcp` and add this header:

```text
Authorization: Bearer your_ascii_bearer_token_here
```

Never place a real token or session string in source control or a public configuration example.

## Known Limitations

- **General topic (id=1):** The General topic in forum groups cannot be isolated via `topic_id=1`. It falls back to whole-chat scope.
- **Word-based search:** Telegram's server-side search matches whole words, not substrings. Searching "error" won't match "ValueError".
- **Attachments:** Only the local stdio tools can return photos or save files. The news feed does not include attachments.
- **Export directory:** Exports are restricted to `~/telegram-mcp-exports/` for security.
- **News feed needs Premium:** the News feed is rolling out to Premium users first. `get_news_feed` needs the News tab to be available for the account.
- **News feed is not paged:** repeated `get_news_feed` calls returned different recommendations in testing, and there is no cursor to re-fetch a batch. Pass `refresh=True` to start over from the top.
- **Albums are one item:** an album is returned as a single item with its caption and a link to its first post.
- **No feed ads:** sponsored posts from the news feed are not fetched.

## Troubleshooting

**`AuthKeyDuplicatedError`**
You copied a `.session` file instead of creating a fresh one. Delete the copied file and run `python auth.py` again.

**`Session not authorized`**
The session file doesn't exist or expired. Run `python auth.py` to create/refresh it.

**`ValueError: API_ID is required and must be a positive integer.`**
Set `API_ID` and `API_HASH` environment variables, or create a `.env` file (copy from `.env.example`).

**Rate limiting (`FloodWaitError`)**
Telegram rate-limits API calls. The server handles short waits automatically. For long waits (>60s), the tool returns an error — wait and retry.

**`Chat is not a forum group`**
`list_topics` only works on supergroups with forum mode enabled. Use `get_messages` for regular groups.

**`get_news_feed` fails with a Telegram error**
The News feed is rolling out to Premium users country by country. The tool needs the News tab to be present in your Telegram apps; until then expect the request to fail.

## Development

The tests require the project dependencies (`Telethon`, `mcp`, `python-dotenv`) and need no live Telegram connection:

```bash
python -m unittest discover -s tests -t .
```

## License

MIT — see [LICENSE](LICENSE).
