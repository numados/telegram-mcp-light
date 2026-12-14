/**
 * Persistence for Telegram Bot webhook deduplication, single-use drafts,
 * and idempotent channel delivery outbox.
 */

import { ensureMonitorSchema } from "./schema.js";
import type {
  DraftChange,
  MonitorMode,
  OutboxEntry,
  OutboxStatus,
  ProfilePatch,
} from "./types.js";

export class DeliveryStore {
  private readonly sql: SqlStorage;
  private readonly runTx: <T>(fn: () => T) => T;

  constructor(storage: DurableObjectStorage) {
    this.sql = storage.sql;
    this.runTx = <T>(fn: () => T) => storage.transactionSync(fn);
    ensureMonitorSchema(this.sql);
  }

  claimBotUpdate(updateId: number, nowMs: number): boolean {
    return this.runTx(() => {
      const exists = this.sql
        .exec<{ update_id: number }>(
          "SELECT update_id FROM bot_updates WHERE update_id = ?",
          updateId,
        )
        .toArray();
      if (exists.length > 0) return false;
      this.sql.exec(
        "INSERT INTO bot_updates (update_id, processed_at_ms) VALUES (?, ?)",
        updateId,
        nowMs,
      );
      return true;
    });
  }

  createDraft(draft: DraftChange): void {
    this.sql.exec(
      `INSERT INTO drafts (draft_id, owner_id, monitor_id, base_version, summary, patch_json, expires_at_ms, created_at_ms)
       VALUES (?, ?, ?, ?, ?, ?, ?, ?)`,
      draft.draftId,
      draft.ownerId,
      draft.monitorId,
      draft.baseVersion,
      draft.summary,
      JSON.stringify(draft.patch),
      draft.expiresAtMs,
      draft.createdAtMs,
    );
  }

  consumeDraft(
    draftId: string,
    ownerId: number,
    currentVersion: number,
    nowMs: number,
  ): DraftChange | null {
    return this.runTx(() => {
      const row = this.sql
        .exec<{
          draft_id: string;
          owner_id: number;
          monitor_id: string;
          base_version: number;
          summary: string;
          patch_json: string;
          expires_at_ms: number;
          created_at_ms: number;
        }>("SELECT * FROM drafts WHERE draft_id = ?", draftId)
        .toArray()[0];
      if (!row || row.owner_id !== ownerId) return null;
      this.sql.exec("DELETE FROM drafts WHERE draft_id = ?", draftId);
      if (row.expires_at_ms < nowMs || row.base_version !== currentVersion) return null;
      return {
        draftId: row.draft_id,
        ownerId: row.owner_id,
        monitorId: row.monitor_id,
        baseVersion: row.base_version,
        summary: row.summary,
        patch: JSON.parse(row.patch_json) as ProfilePatch,
        expiresAtMs: row.expires_at_ms,
        createdAtMs: row.created_at_ms,
      };
    });
  }

  deleteDraft(draftId: string, ownerId: number): boolean {
    return this.runTx(() => {
      const exists = this.sql
        .exec<{ draft_id: string }>(
          "SELECT draft_id FROM drafts WHERE draft_id = ? AND owner_id = ?",
          draftId,
          ownerId,
        )
        .toArray();
      if (exists.length === 0) return false;
      this.sql.exec("DELETE FROM drafts WHERE draft_id = ?", draftId);
      return true;
    });
  }

  listOutbox(monitorId: string, mode: MonitorMode): OutboxEntry[] {
    return this.sql
      .exec<Record<string, SqlStorageValue>>(
        "SELECT * FROM outbox WHERE monitor_id = ? AND mode = ? ORDER BY created_at_ms ASC",
        monitorId,
        mode,
      )
      .toArray()
      .map(mapOutboxRow);
  }

  listDueOutbox(monitorId: string, mode: MonitorMode, nowMs: number): OutboxEntry[] {
    return this.sql
      .exec<Record<string, SqlStorageValue>>(
        `SELECT * FROM outbox
         WHERE monitor_id = ? AND mode = ?
           AND (status = 'pending' OR (status = 'retry' AND (retry_after_ms IS NULL OR retry_after_ms <= ?)))
         ORDER BY created_at_ms ASC`,
        monitorId,
        mode,
        nowMs,
      )
      .toArray()
      .map(mapOutboxRow);
  }

  listUncertainOrSendingOutbox(monitorId: string, mode: MonitorMode): OutboxEntry[] {
    return this.sql
      .exec<Record<string, SqlStorageValue>>(
        "SELECT * FROM outbox WHERE monitor_id = ? AND mode = ? AND status IN ('sending', 'uncertain') ORDER BY created_at_ms ASC",
        monitorId,
        mode,
      )
      .toArray()
      .map(mapOutboxRow);
  }

  resolveUncertainOutbox(
    idempotencyKey: string,
    resolution: "sent" | "retry" | "cancel",
    nowMs: number,
  ): boolean {
    return this.runTx(() => {
      const row = this.sql
        .exec<{ status: string; monitor_id: string; mode: MonitorMode }>(
          "SELECT status, monitor_id, mode FROM outbox WHERE idempotency_key = ?",
          idempotencyKey,
        )
        .toArray()[0];
      if (!row || (row.status !== "uncertain" && row.status !== "sending")) {
        return false;
      }
      if (resolution === "sent") {
        this.sql.exec(
          "UPDATE outbox SET status = 'sent', last_error = 'Confirmed by owner', updated_at_ms = ? WHERE idempotency_key = ?",
          nowMs,
          idempotencyKey,
        );
        if (row.mode === "live") {
          this.sql.exec(
            `INSERT INTO monitor_status (monitor_id, notifications_sent) VALUES (?, 1)
             ON CONFLICT(monitor_id) DO UPDATE SET notifications_sent = monitor_status.notifications_sent + 1`,
            row.monitor_id,
          );
        }
      } else if (resolution === "retry") {
        this.sql.exec(
          "UPDATE outbox SET status = 'pending', retry_after_ms = NULL, last_error = 'Retry approved by owner', updated_at_ms = ? WHERE idempotency_key = ?",
          nowMs,
          idempotencyKey,
        );
      } else {
        this.sql.exec(
          "UPDATE outbox SET status = 'failed', last_error = 'Cancelled by owner', updated_at_ms = ? WHERE idempotency_key = ?",
          nowMs,
          idempotencyKey,
        );
      }
      return true;
    });
  }

  hasUncertainOrSendingOutbox(monitorId: string, mode: MonitorMode): boolean {
    const row = this.sql
      .exec<{ cnt: number }>(
        "SELECT COUNT(*) AS cnt FROM outbox WHERE monitor_id = ? AND mode = ? AND status IN ('sending', 'uncertain')",
        monitorId,
        mode,
      )
      .toArray()[0];
    return (row?.cnt ?? 0) > 0;
  }

  updateOutboxStatus(
    idempotencyKey: string,
    status: OutboxStatus,
    nowMs: number,
    extra?: {
      telegramMessageId?: number | null;
      retryAfterMs?: number | null;
      lastError?: string | null;
      incrementAttempts?: boolean;
    },
  ): void {
    this.runTx(() => {
      this.sql.exec(
        `UPDATE outbox
         SET status = ?,
             telegram_message_id = COALESCE(?, telegram_message_id),
             retry_after_ms = ?,
             last_error = ?,
             attempts = attempts + ?,
             updated_at_ms = ?
         WHERE idempotency_key = ?`,
        status,
        extra?.telegramMessageId ?? null,
        extra?.retryAfterMs ?? null,
        extra?.lastError ?? null,
        extra?.incrementAttempts ? 1 : 0,
        nowMs,
        idempotencyKey,
      );
      if (status === "sent") {
        const row = this.sql
          .exec<{ monitor_id: string; mode: MonitorMode }>(
            "SELECT monitor_id, mode FROM outbox WHERE idempotency_key = ?",
            idempotencyKey,
          )
          .toArray()[0];
        if (row && row.mode === "live") {
          this.sql.exec(
            `INSERT INTO monitor_status (monitor_id, notifications_sent) VALUES (?, 1)
             ON CONFLICT(monitor_id) DO UPDATE SET notifications_sent = monitor_status.notifications_sent + 1`,
            row.monitor_id,
          );
        }
      }
    });
  }
}

function mapOutboxRow(r: Record<string, SqlStorageValue>): OutboxEntry {
  return {
    idempotencyKey: String(r.idempotency_key),
    monitorId: String(r.monitor_id),
    mode: r.mode as MonitorMode,
    profileVersion: Number(r.profile_version),
    destinationChatId: Number(r.destination_chat_id),
    payloadText: String(r.payload_text),
    status: r.status as OutboxStatus,
    telegramMessageId: r.telegram_message_id === null ? null : Number(r.telegram_message_id),
    retryAfterMs: r.retry_after_ms === null ? null : Number(r.retry_after_ms),
    attempts: Number(r.attempts),
    lastError: r.last_error === null ? null : String(r.last_error),
    createdAtMs: Number(r.created_at_ms),
    updatedAtMs: Number(r.updated_at_ms),
  };
}
