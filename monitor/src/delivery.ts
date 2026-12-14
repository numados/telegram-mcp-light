/**
 * Telegram Bot API client and idempotent channel delivery worker.
 *
 * Records send intent before network I/O, respects 429 retry_after only within
 * active hours, marks timeouts as uncertain (no blind duplicates), and never
 * redirects channel posts to another chat.
 */

import { isWithinWindow } from "./schedule.js";
import type { MonitorStore } from "./state.js";
import type { MonitorMode, MonitorProfile, OutboxEntry } from "./types.js";

export interface InlineButton {
  text: string;
  callback_data: string;
}

export interface SendMessageParams {
  chatId: number;
  text: string;
  parseMode?: "HTML";
  disableWebPagePreview?: boolean;
  inlineKeyboard?: InlineButton[][];
}

export type SendMessageOutcome =
  | { ok: true; messageId: number }
  | { ok: false; kind: "rate_limit"; retryAfterSeconds: number; description: string }
  | { ok: false; kind: "permanent"; status: number; description: string }
  | { ok: false; kind: "uncertain"; description: string };

export interface BotApiClient {
  sendMessage(params: SendMessageParams): Promise<SendMessageOutcome>;
  answerCallbackQuery(callbackQueryId: string, text?: string): Promise<void>;
}

export class TelegramBotApi implements BotApiClient {
  private readonly baseUrl: string;
  private readonly fetchImpl: typeof fetch;
  private readonly timeoutMs: number;

  constructor(options: {
    botToken: string;
    fetchImpl?: typeof fetch;
    timeoutMs?: number;
  }) {
    const token = options.botToken.trim();
    if (!token) {
      throw new Error("TELEGRAM_BOT_TOKEN is required.");
    }
    this.baseUrl = `https://api.telegram.org/bot${token}`;
    this.fetchImpl = options.fetchImpl ?? ((input, init) => fetch(input, init));
    this.timeoutMs = options.timeoutMs ?? 15_000;
  }

  async sendMessage(params: SendMessageParams): Promise<SendMessageOutcome> {
    const body: Record<string, unknown> = {
      chat_id: params.chatId,
      text: params.text,
      disable_web_page_preview: params.disableWebPagePreview ?? true,
    };
    if (params.parseMode) {
      body.parse_mode = params.parseMode;
    }
    if (params.inlineKeyboard && params.inlineKeyboard.length > 0) {
      body.reply_markup = { inline_keyboard: params.inlineKeyboard };
    }

    let response: Response;
    try {
      response = await this.fetchImpl(`${this.baseUrl}/sendMessage`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
        signal: AbortSignal.timeout(this.timeoutMs),
      });
    } catch (err) {
      return {
        ok: false,
        kind: "uncertain",
        description: err instanceof Error ? err.message : "Network/timeout during sendMessage",
      };
    }

    const parsed = (await response.json().catch(() => null)) as {
      ok?: boolean;
      result?: { message_id?: number };
      error_code?: number;
      description?: string;
      parameters?: { retry_after?: number };
    } | null;

    if (response.ok && parsed?.ok && typeof parsed.result?.message_id === "number") {
      return { ok: true, messageId: parsed.result.message_id };
    }

    if (response.status === 429 || parsed?.error_code === 429) {
      const retryAfter = Math.max(1, Number(parsed?.parameters?.retry_after ?? 30));
      return {
        ok: false,
        kind: "rate_limit",
        retryAfterSeconds: retryAfter,
        description: parsed?.description ?? "Too Many Requests",
      };
    }

    if (response.status >= 400 && response.status < 500) {
      return {
        ok: false,
        kind: "permanent",
        status: response.status,
        description: parsed?.description ?? `HTTP ${response.status}`,
      };
    }

    return {
      ok: false,
      kind: "uncertain",
      description: parsed?.description ?? `Server error HTTP ${response.status}`,
    };
  }

  async answerCallbackQuery(callbackQueryId: string, text?: string): Promise<void> {
    const body: Record<string, unknown> = { callback_query_id: callbackQueryId };
    if (text) body.text = text.slice(0, 180);
    await this.fetchImpl(`${this.baseUrl}/answerCallbackQuery`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
      signal: AbortSignal.timeout(this.timeoutMs),
    }).catch(() => undefined);
  }
}

export interface FlushOutboxResult {
  sent: number;
  retried: number;
  failed: number;
  uncertain: number;
  blockedByUncertain: boolean;
  lastError?: string;
}

/**
 * Deliver due live outbox items to the approved destination channel only.
 * Checks current time via nowFn() before each external Telegram API call.
 */
export async function flushOutbox(params: {
  store: MonitorStore;
  bot: BotApiClient;
  profile: MonitorProfile;
  mode: MonitorMode;
  nowMs: number;
  nowFn?: () => number;
}): Promise<FlushOutboxResult> {
  const nowFn = params.nowFn ?? (() => params.nowMs);
  const result: FlushOutboxResult = {
    sent: 0,
    retried: 0,
    failed: 0,
    uncertain: 0,
    blockedByUncertain: false,
  };

  if (params.mode !== "live" || !params.profile.enabled) {
    return result;
  }
  const startNow = nowFn();
  if (!isWithinWindow(params.profile.schedule, startNow)) {
    return result;
  }
  if (params.store.delivery.hasUncertainOrSendingOutbox(params.profile.id, "live")) {
    result.blockedByUncertain = true;
    result.lastError = "Delivery paused: unresolved uncertain send requires owner check (/resolve)";
    return result;
  }

  const due: OutboxEntry[] = params.store.delivery.listDueOutbox(
    params.profile.id,
    "live",
    startNow,
  );

  for (const entry of due) {
    const attemptNow = nowFn();
    if (!isWithinWindow(params.profile.schedule, attemptNow)) {
      break;
    }
    if (
      entry.destinationChatId !== params.profile.destinationChatId ||
      entry.profileVersion !== params.profile.version
    ) {
      const reason = "Isolated: destination or profile version changed before delivery";
      params.store.delivery.updateOutboxStatus(entry.idempotencyKey, "failed", attemptNow, {
        lastError: reason,
      });
      result.failed += 1;
      result.lastError = reason;
      continue;
    }

    // Record transmit state BEFORE external HTTP call
    params.store.delivery.updateOutboxStatus(entry.idempotencyKey, "sending", attemptNow, {
      incrementAttempts: true,
    });

    const outcome = await params.bot.sendMessage({
      chatId: entry.destinationChatId,
      text: entry.payloadText,
      parseMode: "HTML",
      disableWebPagePreview: true,
    });

    const afterNow = nowFn();
    if (outcome.ok) {
      params.store.delivery.updateOutboxStatus(entry.idempotencyKey, "sent", afterNow, {
        telegramMessageId: outcome.messageId,
      });
      result.sent += 1;
    } else if (outcome.kind === "rate_limit") {
      params.store.delivery.updateOutboxStatus(entry.idempotencyKey, "retry", afterNow, {
        retryAfterMs: afterNow + outcome.retryAfterSeconds * 1000,
        lastError: outcome.description,
      });
      result.retried += 1;
      result.lastError = `429: ${outcome.description}`;
      break;
    } else if (outcome.kind === "permanent") {
      const reason = `${outcome.status}: ${outcome.description}`;
      params.store.delivery.updateOutboxStatus(entry.idempotencyKey, "failed", afterNow, {
        lastError: reason,
      });
      result.failed += 1;
      result.lastError = reason;
    } else {
      // Unknown transmit outcome — stop and require owner check instead of duplicating
      params.store.delivery.updateOutboxStatus(entry.idempotencyKey, "uncertain", afterNow, {
        lastError: outcome.description,
      });
      result.uncertain += 1;
      result.lastError = `uncertain: ${outcome.description}`;
      break;
    }
  }

  return result;
}
