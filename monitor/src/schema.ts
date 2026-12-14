/** Single owner of SQLite Durable Object DDL for the monitor store. */

export function ensureMonitorSchema(sql: SqlStorage): void {
  sql.exec(`
    CREATE TABLE IF NOT EXISTS profiles (
      id TEXT PRIMARY KEY,
      current_version INTEGER NOT NULL,
      json TEXT NOT NULL,
      updated_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS profile_versions (
      monitor_id TEXT NOT NULL,
      version INTEGER NOT NULL,
      json TEXT NOT NULL,
      change_summary TEXT NOT NULL,
      created_at TEXT NOT NULL,
      PRIMARY KEY (monitor_id, version)
    );

    CREATE TABLE IF NOT EXISTS source_cursors (
      monitor_id TEXT NOT NULL,
      mode TEXT NOT NULL,
      alias TEXT NOT NULL,
      source_version TEXT NOT NULL,
      last_message_id INTEGER NOT NULL,
      last_polled_at_ms INTEGER NOT NULL,
      PRIMARY KEY (monitor_id, mode, alias)
    );

    CREATE TABLE IF NOT EXISTS events (
      monitor_id TEXT NOT NULL,
      mode TEXT NOT NULL,
      event_key TEXT NOT NULL,
      version INTEGER NOT NULL,
      status TEXT NOT NULL,
      area TEXT NOT NULL,
      summary TEXT NOT NULL,
      first_seen_iso TEXT NOT NULL,
      last_seen_iso TEXT NOT NULL,
      latitude REAL,
      longitude REAL,
      source_link TEXT,
      source_refs_json TEXT NOT NULL,
      updated_at_ms INTEGER NOT NULL,
      PRIMARY KEY (monitor_id, mode, event_key)
    );

    CREATE TABLE IF NOT EXISTS outbox (
      idempotency_key TEXT PRIMARY KEY,
      monitor_id TEXT NOT NULL,
      mode TEXT NOT NULL,
      profile_version INTEGER NOT NULL,
      destination_chat_id INTEGER NOT NULL,
      payload_text TEXT NOT NULL,
      status TEXT NOT NULL,
      telegram_message_id INTEGER,
      retry_after_ms INTEGER,
      attempts INTEGER NOT NULL DEFAULT 0,
      last_error TEXT,
      created_at_ms INTEGER NOT NULL,
      updated_at_ms INTEGER NOT NULL
    );

    CREATE TABLE IF NOT EXISTS usage (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      monitor_id TEXT NOT NULL,
      provider TEXT NOT NULL,
      model TEXT NOT NULL,
      day_key TEXT NOT NULL,
      month_key TEXT NOT NULL,
      input_tokens INTEGER NOT NULL DEFAULT 0,
      output_tokens INTEGER NOT NULL DEFAULT 0,
      reserved_usd REAL NOT NULL DEFAULT 0,
      actual_usd REAL NOT NULL DEFAULT 0,
      status TEXT NOT NULL,
      created_at_ms INTEGER NOT NULL
    );

    CREATE TABLE IF NOT EXISTS bot_updates (
      update_id INTEGER PRIMARY KEY,
      processed_at_ms INTEGER NOT NULL
    );

    CREATE TABLE IF NOT EXISTS drafts (
      draft_id TEXT PRIMARY KEY,
      owner_id INTEGER NOT NULL,
      monitor_id TEXT NOT NULL,
      base_version INTEGER NOT NULL,
      summary TEXT NOT NULL,
      patch_json TEXT NOT NULL,
      expires_at_ms INTEGER NOT NULL,
      created_at_ms INTEGER NOT NULL
    );

    CREATE TABLE IF NOT EXISTS run_slots (
      monitor_id TEXT NOT NULL,
      schedule_version INTEGER NOT NULL,
      planned_at_ms INTEGER NOT NULL,
      status TEXT NOT NULL,
      started_at_ms INTEGER NOT NULL,
      finished_at_ms INTEGER,
      error TEXT,
      PRIMARY KEY (monitor_id, schedule_version, planned_at_ms)
    );

    CREATE TABLE IF NOT EXISTS monitor_status (
      monitor_id TEXT PRIMARY KEY,
      last_run_at_ms INTEGER,
      last_success_at_ms INTEGER,
      last_error TEXT,
      messages_processed INTEGER NOT NULL DEFAULT 0,
      notifications_sent INTEGER NOT NULL DEFAULT 0
    );
  `);
}
