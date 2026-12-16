# Telegram Cloud Monitor (Cloudflare Worker)

Scheduled Telegram group monitor backed by a SQLite Cloudflare Durable Object with dynamic Alarms and an owner-only Telegram Manager Bot.

Reads incremental message pages from `telegram-mcp-light` (`POST /monitor/changes`) on Render, filters off-hours messages, deduplicates events, and posts verified summaries to a private Telegram channel.

## Local verification

```bash
cd monitor
npm install
npm run typecheck
npm test
npm run build:check
```

## Configuration

Non-secret defaults live in `wrangler.jsonc`. Secrets are set via `wrangler secret put` (see `.dev.vars.example` for local names):

| Variable | Purpose |
|---|---|
| `OWNER_TELEGRAM_ID` | Numeric Telegram user ID allowed to control the bot in DM |
| `DESTINATION_CHANNEL_ID` | Target private channel ID where the bot has `can_post_messages` |
| `TELEGRAM_BOT_TOKEN` | Token from `@BotFather` |
| `TELEGRAM_WEBHOOK_SECRET` | Random secret checked via `X-Telegram-Bot-Api-Secret-Token` |
| `MONITOR_READER_TOKEN` | Dedicated Bearer token matching `MCP_MONITOR_AUTH_TOKEN` on Render |
| `GLM_API_KEY` | Standard GLM API key (optional; not a Coding Plan key) |
| `DEEPSEEK_API_KEY` | Optional paid provider key (blocked while budget is `0`) |
| `AI_DATA_CONSENT` | Defaults to `"false"`; set `"true"` only after confirming data-processing consent |

## Safety defaults

- Monitoring starts **paused** (`enabled: false`) until resumed via the owner bot (`/resume`).
- Working hours default to `07:00–22:00` in `MONITOR_TIMEZONE` (`UTC` by default, configurable to any IANA zone), every 10 minutes, skipping off-hours messages (`pausePolicy: skip`).
- DeepSeek daily/monthly budgets default to `0` USD; no automatic fallback from free GLM to paid DeepSeek.
- Only code generates Google Maps and Apple Maps links (from verified coordinates) and Telegram message links.
