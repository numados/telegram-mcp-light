/**
 * Transactional SQLite store backed by a Cloudflare SQLite Durable Object.
 *
 * Isolates live vs dry_run cursors/events/outbox, enforces atomic poll commits,
 * deduplicates bot updates/drafts, and preserves uncertain deliveries.
 */

import { BudgetLedger } from "./budget.js";
import { DeliveryStore } from "./delivery-store.js";
import { ensureMonitorSchema } from "./schema.js";
import type {
  EventRecord,
  EventStatus,
  MonitorMode,
  MonitorProfile,
  RunStatusSnapshot,
} from "./types.js";

export { BudgetExceededError, BudgetLedger, type UsageSummary } from "./budget.js";
export { DeliveryStore } from "./delivery-store.js";

export interface CursorRecord {
  monitorId: string;
  mode: MonitorMode;
  alias: string;
  sourceVersion: string;
  lastMessageId: number;
  lastPolledAtMs: number;
}

export interface UpsertEventInput {
  eventKey: string;
  status: EventStatus;
  area: string;
  summary: string;
  firstSeenIso: string;
  lastSeenIso: string;
  latitude: number | null;
  longitude: number | null;
  sourceLink: string | null;
  sourceRefsJson: string;
}

export interface CommitPollBatchInput {
  monitorId: string;
  mode: MonitorMode;
  expectedProfileVersion: number;
  cursors: Array<{ alias: string; sourceVersion: string; lastMessageId: number }>;
  events: UpsertEventInput[];
  outbox?: {
    idempotencyKey: string;
    destinationChatId: number;
    payloadText: string;
  };
  messagesProcessedDelta: number;
  nowMs: number;
}

export class StaleProfileVersionError extends Error {
  constructor(expected: number, actual: number) {
    super(`Profile version changed mid-run (expected ${expected}, actual ${actual}).`);
    this.name = "StaleProfileVersionError";
  }
}

const RETENTION_EVENTS_MS = 24 * 60 * 60 * 1000;
const RETENTION_SENT_OUTBOX_MS = 7 * 24 * 60 * 60 * 1000;
const RETENTION_UPDATES_MS = 7 * 24 * 60 * 60 * 1000;

export class MonitorStore {
  readonly budget: BudgetLedger;
  readonly delivery: DeliveryStore;
  private readonly sql: SqlStorage;
  private readonly runTx: <T>(fn: () => T) => T;

  constructor(storage: DurableObjectStorage) {
    this.sql = storage.sql;
    this.runTx = <T>(fn: () => T) => storage.transactionSync(fn);
    ensureMonitorSchema(this.sql);
    this.budget = new BudgetLedger(storage);
    this.delivery = new DeliveryStore(storage);
  }

  getProfile(monitorId: string): MonitorProfile | null {
    const row = this.sql
      .exec<{ json: string }>("SELECT json FROM profiles WHERE id = ?", monitorId)
      .toArray()[0];
    return row ? (JSON.parse(row.json) as MonitorProfile) : null;
  }

  getOrCreateProfile(defaultProfile: MonitorProfile): MonitorProfile {
    return this.runTx(() => {
      const existing = this.getProfile(defaultProfile.id);
      if (existing) return existing;
      const serialized = JSON.stringify(defaultProfile);
      this.sql.exec(
        "INSERT INTO profiles (id, current_version, json, updated_at) VALUES (?, ?, ?, ?)",
        defaultProfile.id,
        defaultProfile.version,
        serialized,
        defaultProfile.updatedAt,
      );
      this.sql.exec(
        "INSERT INTO profile_versions (monitor_id, version, json, change_summary, created_at) VALUES (?, ?, ?, ?, ?)",
        defaultProfile.id,
        defaultProfile.version,
        serialized,
        "Initial configuration",
        defaultProfile.updatedAt,
      );
      this.sql.exec(
        "INSERT OR IGNORE INTO monitor_status (monitor_id) VALUES (?)",
        defaultProfile.id,
      );
      return defaultProfile;
    });
  }

  saveProfileVersion(
    profile: MonitorProfile,
    expectedVersion: number,
    changeSummary: string,
    nowIso: string,
  ): MonitorProfile {
    return this.runTx(() => {
      const current = this.getProfile(profile.id);
      if (!current) throw new Error(`Monitor profile not found: ${profile.id}`);
      if (current.version !== expectedVersion) {
        throw new StaleProfileVersionError(expectedVersion, current.version);
      }
      const next: MonitorProfile = {
        ...profile,
        version: current.version + 1,
        updatedAt: nowIso,
      };
      const serialized = JSON.stringify(next);
      this.sql.exec(
        "UPDATE profiles SET current_version = ?, json = ?, updated_at = ? WHERE id = ?",
        next.version,
        serialized,
        nowIso,
        next.id,
      );
      this.sql.exec(
        "INSERT INTO profile_versions (monitor_id, version, json, change_summary, created_at) VALUES (?, ?, ?, ?, ?)",
        next.id,
        next.version,
        serialized,
        changeSummary,
        nowIso,
      );
      return next;
    });
  }

  listProfileVersions(
    monitorId: string,
    limit: number = 10,
  ): Array<{ version: number; changeSummary: string; createdAt: string }> {
    return this.sql
      .exec<{ version: number; change_summary: string; created_at: string }>(
        "SELECT version, change_summary, created_at FROM profile_versions WHERE monitor_id = ? ORDER BY version DESC LIMIT ?",
        monitorId,
        limit,
      )
      .toArray()
      .map((r) => ({
        version: r.version,
        changeSummary: r.change_summary,
        createdAt: r.created_at,
      }));
  }

  restorePreviousVersion(monitorId: string, nowIso: string): MonitorProfile | null {
    return this.runTx(() => {
      const current = this.getProfile(monitorId);
      if (!current || current.version <= 1) return null;
      const prevRow = this.sql
        .exec<{ json: string }>(
          "SELECT json FROM profile_versions WHERE monitor_id = ? AND version = ?",
          monitorId,
          current.version - 1,
        )
        .toArray()[0];
      if (!prevRow) return null;
      const previous = JSON.parse(prevRow.json) as MonitorProfile;
      const restored: MonitorProfile = {
        ...previous,
        version: current.version + 1,
        updatedAt: nowIso,
      };
      const serialized = JSON.stringify(restored);
      this.sql.exec(
        "UPDATE profiles SET current_version = ?, json = ?, updated_at = ? WHERE id = ?",
        restored.version,
        serialized,
        nowIso,
        monitorId,
      );
      this.sql.exec(
        "INSERT INTO profile_versions (monitor_id, version, json, change_summary, created_at) VALUES (?, ?, ?, ?, ?)",
        monitorId,
        restored.version,
        serialized,
        `Undo to v${previous.version}`,
        nowIso,
      );
      return restored;
    });
  }

  getCursor(monitorId: string, mode: MonitorMode, alias: string): CursorRecord | null {
    const row = this.sql
      .exec<{
        monitor_id: string;
        mode: MonitorMode;
        alias: string;
        source_version: string;
        last_message_id: number;
        last_polled_at_ms: number;
      }>(
        "SELECT monitor_id, mode, alias, source_version, last_message_id, last_polled_at_ms FROM source_cursors WHERE monitor_id = ? AND mode = ? AND alias = ?",
        monitorId,
        mode,
        alias,
      )
      .toArray()[0];
    if (!row) return null;
    return {
      monitorId: row.monitor_id,
      mode: row.mode,
      alias: row.alias,
      sourceVersion: row.source_version,
      lastMessageId: row.last_message_id,
      lastPolledAtMs: row.last_polled_at_ms,
    };
  }

  upsertCursor(cursor: CursorRecord): void {
    this.sql.exec(
      `INSERT INTO source_cursors (monitor_id, mode, alias, source_version, last_message_id, last_polled_at_ms)
       VALUES (?, ?, ?, ?, ?, ?)
       ON CONFLICT(monitor_id, mode, alias) DO UPDATE SET
         source_version = excluded.source_version,
         last_message_id = excluded.last_message_id,
         last_polled_at_ms = excluded.last_polled_at_ms`,
      cursor.monitorId,
      cursor.mode,
      cursor.alias,
      cursor.sourceVersion,
      cursor.lastMessageId,
      cursor.lastPolledAtMs,
    );
  }

  listActiveEvents(monitorId: string, mode: MonitorMode, nowMs: number): EventRecord[] {
    return this.sql
      .exec<{
        monitor_id: string;
        mode: MonitorMode;
        event_key: string;
        version: number;
        status: EventStatus;
        area: string;
        summary: string;
        first_seen_iso: string;
        last_seen_iso: string;
        latitude: number | null;
        longitude: number | null;
        source_link: string | null;
        source_refs_json: string;
      }>(
        `SELECT monitor_id, mode, event_key, version, status, area, summary,
                first_seen_iso, last_seen_iso, latitude, longitude, source_link, source_refs_json
         FROM events
         WHERE monitor_id = ? AND mode = ? AND updated_at_ms >= ?
         ORDER BY updated_at_ms DESC`,
        monitorId,
        mode,
        nowMs - RETENTION_EVENTS_MS,
      )
      .toArray()
      .map((r) => ({
        monitorId: r.monitor_id,
        mode: r.mode,
        eventKey: r.event_key,
        version: r.version,
        status: r.status,
        area: r.area,
        summary: r.summary,
        firstSeenIso: r.first_seen_iso,
        lastSeenIso: r.last_seen_iso,
        latitude: r.latitude,
        longitude: r.longitude,
        sourceLink: r.source_link,
        sourceRefsJson: r.source_refs_json,
      }));
  }

  commitPollBatch(input: CommitPollBatchInput): { outboxInserted: boolean } {
    return this.runTx(() => {
      const profile = this.getProfile(input.monitorId);
      if (!profile) throw new Error(`Monitor profile not found: ${input.monitorId}`);
      if (profile.version !== input.expectedProfileVersion) {
        throw new StaleProfileVersionError(input.expectedProfileVersion, profile.version);
      }

      for (const ev of input.events) {
        const existing = this.sql
          .exec<{ version: number; first_seen_iso: string }>(
            "SELECT version, first_seen_iso FROM events WHERE monitor_id = ? AND mode = ? AND event_key = ?",
            input.monitorId,
            input.mode,
            ev.eventKey,
          )
          .toArray()[0];

        this.sql.exec(
          `INSERT INTO events (
             monitor_id, mode, event_key, version, status, area, summary,
             first_seen_iso, last_seen_iso, latitude, longitude, source_link,
             source_refs_json, updated_at_ms
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(monitor_id, mode, event_key) DO UPDATE SET
             version = excluded.version,
             status = excluded.status,
             area = excluded.area,
             summary = excluded.summary,
             first_seen_iso = excluded.first_seen_iso,
             last_seen_iso = excluded.last_seen_iso,
             latitude = COALESCE(excluded.latitude, events.latitude),
             longitude = COALESCE(excluded.longitude, events.longitude),
             source_link = COALESCE(excluded.source_link, events.source_link),
             source_refs_json = excluded.source_refs_json,
             updated_at_ms = excluded.updated_at_ms`,
          input.monitorId,
          input.mode,
          ev.eventKey,
          existing ? existing.version + 1 : 1,
          ev.status,
          ev.area,
          ev.summary,
          existing ? existing.first_seen_iso : ev.firstSeenIso,
          ev.lastSeenIso,
          ev.latitude,
          ev.longitude,
          ev.sourceLink,
          ev.sourceRefsJson,
          input.nowMs,
        );
      }

      let outboxInserted = false;
      if (input.outbox) {
        const exists = this.sql
          .exec<{ idempotency_key: string }>(
            "SELECT idempotency_key FROM outbox WHERE idempotency_key = ?",
            input.outbox.idempotencyKey,
          )
          .toArray();
        if (exists.length === 0) {
          this.sql.exec(
            `INSERT INTO outbox (
               idempotency_key, monitor_id, mode, profile_version, destination_chat_id,
               payload_text, status, attempts, created_at_ms, updated_at_ms
             ) VALUES (?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?)`,
            input.outbox.idempotencyKey,
            input.monitorId,
            input.mode,
            input.expectedProfileVersion,
            input.outbox.destinationChatId,
            input.outbox.payloadText,
            input.nowMs,
            input.nowMs,
          );
          outboxInserted = true;
        }
      }

      for (const cur of input.cursors) {
        this.upsertCursor({
          monitorId: input.monitorId,
          mode: input.mode,
          alias: cur.alias,
          sourceVersion: cur.sourceVersion,
          lastMessageId: cur.lastMessageId,
          lastPolledAtMs: input.nowMs,
        });
      }

      if (input.mode === "live") {
        this.sql.exec(
          `INSERT INTO monitor_status (monitor_id, last_run_at_ms, last_success_at_ms, last_error, messages_processed, notifications_sent)
           VALUES (?, ?, ?, NULL, ?, 0)
           ON CONFLICT(monitor_id) DO UPDATE SET
             last_run_at_ms = excluded.last_run_at_ms,
             last_success_at_ms = excluded.last_success_at_ms,
             last_error = NULL,
             messages_processed = monitor_status.messages_processed + excluded.messages_processed`,
          input.monitorId,
          input.nowMs,
          input.nowMs,
          input.messagesProcessedDelta,
        );
      }

      return { outboxInserted };
    });
  }

  recordRunError(monitorId: string, errorMessage: string, nowMs: number): void {
    this.sql.exec(
      `INSERT INTO monitor_status (monitor_id, last_run_at_ms, last_error)
       VALUES (?, ?, ?)
       ON CONFLICT(monitor_id) DO UPDATE SET
         last_run_at_ms = excluded.last_run_at_ms,
         last_error = excluded.last_error`,
      monitorId,
      nowMs,
      errorMessage.slice(0, 400),
    );
  }

  getRunStatus(monitorId: string, nextAlarmAtMs: number | null): RunStatusSnapshot {
    const row = this.sql
      .exec<{
        last_run_at_ms: number | null;
        last_success_at_ms: number | null;
        last_error: string | null;
        messages_processed: number;
        notifications_sent: number;
      }>(
        "SELECT last_run_at_ms, last_success_at_ms, last_error, messages_processed, notifications_sent FROM monitor_status WHERE monitor_id = ?",
        monitorId,
      )
      .toArray()[0];
    return {
      monitorId,
      lastRunAtMs: row?.last_run_at_ms ?? null,
      lastSuccessAtMs: row?.last_success_at_ms ?? null,
      lastError: row?.last_error ?? null,
      nextAlarmAtMs,
      messagesProcessed: row?.messages_processed ?? 0,
      notificationsSent: row?.notifications_sent ?? 0,
    };
  }

  claimRunSlot(
    monitorId: string,
    scheduleVersion: number,
    plannedAtMs: number,
    nowMs: number,
  ): boolean {
    return this.runTx(() => {
      const exists = this.sql
        .exec<{ status: string }>(
          "SELECT status FROM run_slots WHERE monitor_id = ? AND schedule_version = ? AND planned_at_ms = ?",
          monitorId,
          scheduleVersion,
          plannedAtMs,
        )
        .toArray();
      if (exists.length > 0) return false;
      this.sql.exec(
        "INSERT INTO run_slots (monitor_id, schedule_version, planned_at_ms, status, started_at_ms) VALUES (?, ?, ?, 'running', ?)",
        monitorId,
        scheduleVersion,
        plannedAtMs,
        nowMs,
      );
      return true;
    });
  }

  finishRunSlot(
    monitorId: string,
    scheduleVersion: number,
    plannedAtMs: number,
    status: "done" | "skipped" | "failed",
    nowMs: number,
    error: string | null = null,
  ): void {
    this.sql.exec(
      "UPDATE run_slots SET status = ?, finished_at_ms = ?, error = ? WHERE monitor_id = ? AND schedule_version = ? AND planned_at_ms = ?",
      status,
      nowMs,
      error,
      monitorId,
      scheduleVersion,
      plannedAtMs,
    );
  }

  pruneRetention(nowMs: number, keepMonthKeys: [string, string]): void {
    this.runTx(() => {
      this.sql.exec("DELETE FROM events WHERE updated_at_ms < ?", nowMs - RETENTION_EVENTS_MS);
      this.sql.exec(
        "DELETE FROM outbox WHERE status = 'sent' AND updated_at_ms < ?",
        nowMs - RETENTION_SENT_OUTBOX_MS,
      );
      this.sql.exec("DELETE FROM drafts WHERE expires_at_ms < ?", nowMs);
      this.sql.exec("DELETE FROM bot_updates WHERE processed_at_ms < ?", nowMs - RETENTION_UPDATES_MS);
      this.sql.exec(
        "DELETE FROM usage WHERE month_key NOT IN (?, ?)",
        keepMonthKeys[0],
        keepMonthKeys[1],
      );
    });
  }
}
