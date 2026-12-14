/**
 * Transactional AI spend ledger and pre-request budget reservation gate.
 *
 * Paid calls (reserveUsd > 0) are unconditionally rejected when daily or
 * monthly limits are 0 or would be exceeded. Unknown/timed-out outcomes keep
 * their conservative reservation counted against both limits.
 */

import { ensureMonitorSchema } from "./schema.js";
import type { ProviderName } from "./types.js";

export interface UsageSummary {
  dayKey: string;
  monthKey: string;
  dailyUsd: number;
  monthlyUsd: number;
  dailyInputTokens: number;
  dailyOutputTokens: number;
  monthlyInputTokens: number;
  monthlyOutputTokens: number;
  callsToday: number;
}

export class BudgetExceededError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "BudgetExceededError";
  }
}

export class BudgetLedger {
  private readonly sql: SqlStorage;
  private readonly runTx: <T>(fn: () => T) => T;

  constructor(storage: DurableObjectStorage) {
    this.sql = storage.sql;
    this.runTx = <T>(fn: () => T) => storage.transactionSync(fn);
    ensureMonitorSchema(this.sql);
  }

  reserve(params: {
    monitorId: string;
    provider: ProviderName;
    model: string;
    dayKey: string;
    monthKey: string;
    reserveUsd: number;
    dailyLimitUsd: number;
    monthlyLimitUsd: number;
    nowMs: number;
  }): number {
    return this.runTx(() => {
      if (params.reserveUsd > 0) {
        if (params.dailyLimitUsd <= 0 || params.monthlyLimitUsd <= 0) {
          throw new BudgetExceededError(
            `Paid provider '${params.provider}' is blocked while budget is 0.`,
          );
        }
        const dailyUsed = this.sumSpend(params.monitorId, "day_key", params.dayKey);
        const monthlyUsed = this.sumSpend(params.monitorId, "month_key", params.monthKey);
        if (dailyUsed + params.reserveUsd > params.dailyLimitUsd + 1e-9) {
          throw new BudgetExceededError(
            `Daily budget exceeded (${dailyUsed.toFixed(4)} + ${params.reserveUsd.toFixed(4)} > ${params.dailyLimitUsd.toFixed(4)} USD).`,
          );
        }
        if (monthlyUsed + params.reserveUsd > params.monthlyLimitUsd + 1e-9) {
          throw new BudgetExceededError(
            `Monthly budget exceeded (${monthlyUsed.toFixed(4)} + ${params.reserveUsd.toFixed(4)} > ${params.monthlyLimitUsd.toFixed(4)} USD).`,
          );
        }
      }

      this.sql.exec(
        `INSERT INTO usage (monitor_id, provider, model, day_key, month_key, reserved_usd, actual_usd, status, created_at_ms)
         VALUES (?, ?, ?, ?, ?, ?, 0, 'reserved', ?)`,
        params.monitorId,
        params.provider,
        params.model,
        params.dayKey,
        params.monthKey,
        params.reserveUsd,
        params.nowMs,
      );
      const idRow = this.sql
        .exec<{ id: number }>("SELECT last_insert_rowid() AS id")
        .toArray()[0];
      return idRow!.id;
    });
  }

  settle(
    reservationId: number,
    inputTokens: number,
    outputTokens: number,
    actualUsd: number,
  ): void {
    this.sql.exec(
      "UPDATE usage SET input_tokens = ?, output_tokens = ?, actual_usd = ?, status = 'settled' WHERE id = ?",
      inputTokens,
      outputTokens,
      actualUsd,
      reservationId,
    );
  }

  markUnknown(reservationId: number): void {
    this.sql.exec("UPDATE usage SET status = 'unknown' WHERE id = ?", reservationId);
  }

  getSummary(monitorId: string, dayKey: string, monthKey: string): UsageSummary {
    const dayRow = this.sql
      .exec<{ usd: number | null; inp: number | null; out: number | null; cnt: number }>(
        `SELECT SUM(CASE WHEN status = 'settled' THEN actual_usd ELSE reserved_usd END) AS usd,
                SUM(input_tokens) AS inp,
                SUM(output_tokens) AS out,
                COUNT(*) AS cnt
         FROM usage WHERE monitor_id = ? AND day_key = ?`,
        monitorId,
        dayKey,
      )
      .toArray()[0];
    const monthRow = this.sql
      .exec<{ usd: number | null; inp: number | null; out: number | null }>(
        `SELECT SUM(CASE WHEN status = 'settled' THEN actual_usd ELSE reserved_usd END) AS usd,
                SUM(input_tokens) AS inp,
                SUM(output_tokens) AS out
         FROM usage WHERE monitor_id = ? AND month_key = ?`,
        monitorId,
        monthKey,
      )
      .toArray()[0];
    return {
      dayKey,
      monthKey,
      dailyUsd: dayRow?.usd ?? 0,
      monthlyUsd: monthRow?.usd ?? 0,
      dailyInputTokens: dayRow?.inp ?? 0,
      dailyOutputTokens: dayRow?.out ?? 0,
      monthlyInputTokens: monthRow?.inp ?? 0,
      monthlyOutputTokens: monthRow?.out ?? 0,
      callsToday: dayRow?.cnt ?? 0,
    };
  }

  private sumSpend(
    monitorId: string,
    column: "day_key" | "month_key",
    key: string,
  ): number {
    const row = this.sql
      .exec<{ total: number | null }>(
        `SELECT SUM(CASE WHEN status = 'settled' THEN actual_usd ELSE reserved_usd END) AS total
         FROM usage WHERE monitor_id = ? AND ${column} = ?`,
        monitorId,
        key,
      )
      .toArray()[0];
    return row?.total ?? 0;
  }
}
