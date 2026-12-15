/**
 * Singleton SQLite-backed Durable Object for the monitor owner.
 *
 * Drives dynamic scheduling via Alarms (no static cron redeploy needed),
 * processes owner bot commands, and keeps live runs strictly inside active hours.
 */

import { DurableObject } from "cloudflare:workers";
import { handleTelegramUpdate, type TelegramUpdate } from "./bot.js";
import { TelegramBotApi, type BotApiClient } from "./delivery.js";
import { renderDigestHtml } from "./formatter.js";
import { analyzeWithRules } from "./analysis.js";
import { runMonitorPoll, type PollOutcome } from "./poll.js";
import {
  DEFAULT_TARIFFS,
  OpenAiCompatibleClient,
  resolveModelTariff,
  type LlmClient,
  type ReasoningEffort,
} from "./providers.js";
import { isWithinWindow, nextScheduledRun } from "./schedule.js";
import { TelegramMonitorReader } from "./sources/telegram.js";
import { MonitorStore } from "./state.js";
import {
  createDefaultProfile,
  type MonitorEnv,
  type MonitorProfile,
  type SourceMessage,
  type SourceReader,
} from "./types.js";

const PREVIEW_SAMPLE_MESSAGES: SourceMessage[] = [
  {
    source: "source_a",
    messageId: 101,
    dateIso: "2026-06-15T09:00:00+00:00",
    text: "Северный мост: временное перекрытие полосы из-за ремонта",
    topicId: null,
    location: { latitude: 10.1234, longitude: 20.5678, venue_name: "Северный мост" },
    link: "https://t.me/c/1000001/101",
  },
  {
    source: "source_b",
    messageId: 102,
    dateIso: "2026-06-15T09:02:00+00:00",
    text: "Совет: объезд через верхний проезд открыли, утром там свободно",
    topicId: null,
    link: "https://t.me/c/1000002/102",
  },
];

function previousMonthKey(nowMs: number): [string, string] {
  const d = new Date(nowMs);
  const curr = d.toISOString().slice(0, 7);
  const prev = new Date(Date.UTC(d.getUTCFullYear(), d.getUTCMonth() - 1, 15))
    .toISOString()
    .slice(0, 7);
  return [curr, prev];
}

export class MonitorOwnerDO extends DurableObject<MonitorEnv> {
  private readonly store: MonitorStore;

  constructor(ctx: DurableObjectState, env: MonitorEnv) {
    super(ctx, env);
    this.store = new MonitorStore(ctx.storage);
  }

  private parseAliases(): string[] {
    return (this.env.MONITOR_SOURCE_ALIASES ?? "source_a,source_b")
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean);
  }

  private getOwnerId(): number {
    const raw = Number(this.env.OWNER_TELEGRAM_ID ?? "0");
    if (!Number.isSafeInteger(raw) || raw <= 0) {
      throw new Error("OWNER_TELEGRAM_ID is not configured.");
    }
    return raw;
  }

  private getDestinationChannelId(): number {
    const raw = Number(this.env.DESTINATION_CHANNEL_ID ?? "0");
    if (!Number.isSafeInteger(raw) || raw === 0) {
      throw new Error("DESTINATION_CHANNEL_ID is not configured.");
    }
    return raw;
  }

  private parseNonNegativeUsd(raw: string | undefined): number {
    const val = Number((raw ?? "0").trim());
    return Number.isFinite(val) && val > 0 ? val : 0;
  }

  private loadProfile(nowMs: number): MonitorProfile {
    const dest = Number(this.env.DESTINATION_CHANNEL_ID ?? "0");
    const stored = this.store.getOrCreateProfile(
      createDefaultProfile(dest, this.parseAliases(), new Date(nowMs).toISOString(), {
        name: this.env.MONITOR_NAME?.trim() || "Monitor",
        timezone: this.env.MONITOR_TIMEZONE?.trim() || "UTC",
      }),
    );
    // Operator-controlled infrastructure bindings (sources, destination, budgets)
    // always reflect current Worker env so redeploying --var takes effect immediately.
    const envDaily = this.parseNonNegativeUsd(this.env.MONITOR_DAILY_BUDGET_USD);
    const envMonthly = this.parseNonNegativeUsd(this.env.MONITOR_MONTHLY_BUDGET_USD);
    const envAliases = this.parseAliases();
    return {
      ...stored,
      sourceAliases: envAliases.length > 0 ? envAliases : stored.sourceAliases,
      destinationChatId: dest !== 0 ? dest : stored.destinationChatId,
      budget: {
        dailyUsd: envDaily > 0 ? envDaily : stored.budget.dailyUsd,
        monthlyUsd: envMonthly > 0 ? envMonthly : stored.budget.monthlyUsd,
      },
    };
  }

  private buildLlmClient(profile: MonitorProfile): LlmClient | null {
    if (profile.provider === "rules") return null;
    if (profile.provider === "glm") {
      if (!this.env.GLM_API_KEY) return null;
      const model = this.env.GLM_MODEL || DEFAULT_TARIFFS.glm.model;
      return new OpenAiCompatibleClient({
        tariff: resolveModelTariff("glm", model),
        baseUrl: this.env.GLM_BASE_URL || "https://api.z.ai/api/paas/v4",
        apiKey: this.env.GLM_API_KEY,
      });
    }
    if (!this.env.DEEPSEEK_API_KEY) return null;
    const model = this.env.DEEPSEEK_MODEL || DEFAULT_TARIFFS.deepseek.model;
    const rawEffort = (this.env.DEEPSEEK_REASONING_EFFORT ?? "low").trim().toLowerCase();
    const effort: ReasoningEffort =
      rawEffort === "none" || rawEffort === "low" || rawEffort === "high" || rawEffort === "max"
        ? rawEffort
        : "low";
    return new OpenAiCompatibleClient({
      tariff: resolveModelTariff("deepseek", model),
      baseUrl: this.env.DEEPSEEK_BASE_URL || "https://api.deepseek.com",
      apiKey: this.env.DEEPSEEK_API_KEY,
      reasoningEffort: effort,
    });
  }

  private buildReader(): SourceReader {
    return new TelegramMonitorReader({
      renderBaseUrl: this.env.MONITOR_RENDER_URL.trim(),
      authToken: (this.env.MONITOR_READER_TOKEN ?? "").trim(),
    });
  }

  private buildBot(): BotApiClient {
    return new TelegramBotApi({ botToken: this.env.TELEGRAM_BOT_TOKEN ?? "" });
  }

  async syncAlarm(profile: MonitorProfile, nowMs: number = Date.now()): Promise<number | null> {
    if (!profile.enabled) {
      await this.ctx.storage.deleteAlarm();
      return null;
    }
    const next = nextScheduledRun(profile.schedule, nowMs);
    if (next === null) {
      await this.ctx.storage.deleteAlarm();
      return null;
    }
    await this.ctx.storage.setAlarm(next);
    return next;
  }

  /**
   * Execute one scheduled tick. Extracted for direct testing with injected
   * dependencies and deterministic clock while `alarm()` calls it in production.
   */
  async runScheduledTick(deps?: {
    reader?: SourceReader;
    bot?: BotApiClient;
    llmClient?: LlmClient | null;
    nowMs?: number;
    nowFn?: () => number;
  }): Promise<PollOutcome> {
    const nowFn = deps?.nowFn ?? (deps?.nowMs !== undefined ? () => deps.nowMs! : () => Date.now());
    const nowMs = nowFn();
    const profile = this.loadProfile(nowMs);

    try {
      if (!profile.enabled) {
        return {
          status: "disabled",
          fetchedCount: 0,
          analyzedCount: 0,
          skippedOffHours: 0,
          eventsCount: 0,
          tipsCount: 0,
          previewHtml: null,
        };
      }
      if (!isWithinWindow(profile.schedule, nowMs)) {
        return {
          status: "outside_window",
          fetchedCount: 0,
          analyzedCount: 0,
          skippedOffHours: 0,
          eventsCount: 0,
          tipsCount: 0,
          previewHtml: null,
        };
      }

      // Align slot to minute boundary so duplicate DO alarm deliveries are idempotent
      const slotMs = Math.floor(nowMs / 60_000) * 60_000;
      if (!this.store.claimRunSlot(profile.id, profile.version, slotMs, nowMs)) {
        return {
          status: "noop",
          fetchedCount: 0,
          analyzedCount: 0,
          skippedOffHours: 0,
          eventsCount: 0,
          tipsCount: 0,
          previewHtml: null,
        };
      }

      let outcome: PollOutcome;
      try {
        const reader = deps?.reader ?? this.buildReader();
        const bot = deps?.bot ?? this.buildBot();
        const llmClient =
          deps && "llmClient" in deps ? deps.llmClient ?? null : this.buildLlmClient(profile);
        const aiDataConsent = this.env.AI_DATA_CONSENT === "true";
        const markRead = this.env.MONITOR_MARK_READ === "true";

        outcome = await runMonitorPoll({
          store: this.store,
          reader,
          bot,
          llmClient,
          profile,
          mode: "live",
          aiDataConsent,
          markRead,
          nowMs,
          nowFn,
        });
      } catch (err) {
        const message = err instanceof Error ? err.message : String(err);
        this.store.recordRunError(profile.id, message, nowMs);
        outcome = {
          status: "error",
          fetchedCount: 0,
          analyzedCount: 0,
          skippedOffHours: 0,
          eventsCount: 0,
          tipsCount: 0,
          previewHtml: null,
          error: message,
        };
      }

      this.store.finishRunSlot(
        profile.id,
        profile.version,
        slotMs,
        outcome.status === "error" ? "failed" : "done",
        nowMs,
        outcome.error ?? null,
      );
      this.store.pruneRetention(nowMs, previousMonthKey(nowMs));
      return outcome;
    } finally {
      const latest = this.store.getProfile(profile.id) ?? profile;
      await this.syncAlarm(latest, nowMs);
    }
  }

  async alarm(): Promise<void> {
    await this.runScheduledTick();
  }

  async handleWebhook(
    update: TelegramUpdate,
    deps?: { bot?: BotApiClient; nowMs?: number },
  ): Promise<Response> {
    const nowMs = deps?.nowMs ?? Date.now();
    const ownerId = this.getOwnerId();
    this.getDestinationChannelId(); // validate destination configured
    const profile = this.loadProfile(nowMs);
    const bot = deps?.bot ?? this.buildBot();
    const nextAlarm = await this.ctx.storage.getAlarm();

    const result = await handleTelegramUpdate({
      store: this.store,
      bot,
      ownerId,
      profile,
      nextAlarmAtMs: nextAlarm,
      update,
      nowMs,
      onProfileSaved: async (updated) => this.syncAlarm(updated, nowMs),
      onResetSource: async (alias) => {
        const reader = this.buildReader();
        const head = await reader.readHead(alias);
        this.store.upsertCursor({
          monitorId: profile.id,
          mode: "live",
          alias,
          sourceVersion: head.source_version,
          lastMessageId: head.scanned_through,
          lastPolledAtMs: nowMs,
        });
        return { sourceVersion: head.source_version, scannedThrough: head.scanned_through };
      },
      onRunPreview: async (current) => {
        const sampleAnalysis = analyzeWithRules(PREVIEW_SAMPLE_MESSAGES, []);
        const html = renderDigestHtml({
          profile: current,
          analysis: sampleAnalysis,
          messages: PREVIEW_SAMPLE_MESSAGES,
          nowMs,
          isPreview: true,
        });
        return html ?? "Предпросмотр: нет значимых событий на тестовом наборе.";
      },
    });

    return Response.json(result, { status: 200 });
  }

  async fetch(request: Request): Promise<Response> {
    const url = new URL(request.url);
    if (request.method === "POST" && url.pathname === "/internal/webhook") {
      const update = (await request.json()) as TelegramUpdate;
      return this.handleWebhook(update);
    }
    return new Response("Not found", { status: 404 });
  }
}
