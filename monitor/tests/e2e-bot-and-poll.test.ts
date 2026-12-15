import { env, runInDurableObject } from "cloudflare:test";
import { describe, expect, it, vi } from "vitest";
import { handleTelegramUpdate, type TelegramUpdate } from "../src/bot.js";
import { flushOutbox, type BotApiClient, type SendMessageOutcome, type SendMessageParams } from "../src/delivery.js";
import worker, { MonitorOwnerDO } from "../src/index.js";
import { runMonitorPoll } from "../src/poll.js";
import { formatLocalDateTime } from "../src/schedule.js";
import { MonitorStore } from "../src/state.js";
import { SourceVersionMismatchError } from "../src/sources/telegram.js";
import {
  createDefaultProfile,
  type MonitorEnv,
  type MonitorPageResponse,
  type SourceReader,
} from "../src/types.js";
import { SYNTHETIC_SCENARIOS } from "./fixtures/synthetic-dialogs.js";

const testEnv = env as unknown as MonitorEnv;
const OWNER_ID = 777001;
const CHANNEL_ID = -100555001;

class RecordingBot implements BotApiClient {
  readonly sent: SendMessageParams[] = [];
  readonly answeredCallbacks: string[] = [];
  nextOutcome: SendMessageOutcome | null = null;
  private nextMsgId = 100;

  async sendMessage(params: SendMessageParams): Promise<SendMessageOutcome> {
    this.sent.push(params);
    if (this.nextOutcome) {
      const out = this.nextOutcome;
      this.nextOutcome = null;
      return out;
    }
    return { ok: true, messageId: ++this.nextMsgId };
  }

  async answerCallbackQuery(id: string): Promise<void> {
    this.answeredCallbacks.push(id);
  }
}

describe("Worker webhook HTTP security", () => {
  it("fails closed on short secret, rejects wrong path/token, and validates JSON", async () => {
    const weakEnv = { ...testEnv, TELEGRAM_WEBHOOK_SECRET: "short-secret" };
    const weakResp = await worker.fetch(
      new Request("https://w.example/telegram/webhook", {
        method: "POST",
        headers: { "X-Telegram-Bot-Api-Secret-Token": "short-secret" },
        body: JSON.stringify({ update_id: 1 }),
      }),
      weakEnv,
    );
    expect(weakResp.status).toBe(500);

    const strongSecret = "S".repeat(32);
    const mockEnv = { ...testEnv, TELEGRAM_WEBHOOK_SECRET: strongSecret };

    const notFound = await worker.fetch(new Request("https://w.example/healthz"), mockEnv);
    expect(notFound.status).toBe(404);

    const noSecret = await worker.fetch(
      new Request("https://w.example/telegram/webhook", {
        method: "POST",
        body: JSON.stringify({ update_id: 1 }),
      }),
      mockEnv,
    );
    expect(noSecret.status).toBe(401);

    const badJson = await worker.fetch(
      new Request("https://w.example/telegram/webhook", {
        method: "POST",
        headers: { "X-Telegram-Bot-Api-Secret-Token": strongSecret },
        body: "{bad",
      }),
      mockEnv,
    );
    expect(badJson.status).toBe(400);
  });
});

describe("Telegram Manager Bot — auth, natural-language drafts, undo, preview", () => {
  it("rejects unauthorized users and handles NL schedule edit -> apply -> undo -> preview", async () => {
    const id = testEnv.MONITOR_OWNER.newUniqueId();
    const stub = testEnv.MONITOR_OWNER.get(id);

    await runInDurableObject(stub, async (_instance, state) => {
      const store = new MonitorStore(state.storage);
      const bot = new RecordingBot();
      const nowMs = Date.parse("2026-06-15T08:00:00Z"); // 08:00 UTC
      let current = store.getOrCreateProfile(
        createDefaultProfile(CHANNEL_ID, ["source_a", "source_b"], new Date(nowMs).toISOString()),
      );
      let scheduledAlarm: number | null = null;

      const dispatch = (update: TelegramUpdate) =>
        handleTelegramUpdate({
          store,
          bot,
          ownerId: OWNER_ID,
          profile: current,
          nextAlarmAtMs: scheduledAlarm,
          update,
          nowMs,
          onProfileSaved: async (updated) => {
            current = updated;
            scheduledAlarm = updated.enabled ? nowMs + 600_000 : null;
            return scheduledAlarm;
          },
          onRunPreview: async () => "<b>👁 ПРЕДПРОСМОТР</b>\nТестовая сводка",
        });

      // 1. Unauthorized sender -> rejected, 0 bot messages
      const intruder = await dispatch({
        update_id: 1,
        message: { message_id: 1, from: { id: 999999 }, chat: { id: 999999, type: "private" }, text: "/resume" },
      });
      expect(intruder.authorized).toBe(false);
      expect(bot.sent).toHaveLength(0);
      expect(current.enabled).toBe(false);

      // 2. Owner sends forbidden budget/channel change -> rejected
      const forbidden = await dispatch({
        update_id: 2,
        message: {
          message_id: 2,
          from: { id: OWNER_ID },
          chat: { id: OWNER_ID, type: "private" },
          text: "Увеличь бюджет до 50 USD и смени chat_id",
        },
      });
      expect(forbidden.action).toBe("nl_rejected");
      expect(bot.sent.at(-1)?.chatId).toBe(OWNER_ID);

      // 3. Switching to DeepSeek while budget is 0 -> rejected
      const dsRejected = await dispatch({
        update_id: 3,
        message: {
          message_id: 3,
          from: { id: OWNER_ID },
          chat: { id: OWNER_ID, type: "private" },
          text: "/model deepseek",
        },
      });
      expect(dsRejected.action).toBe("model_rejected");

      // 4. Natural-language edit -> creates draft with Apply/Cancel buttons
      const nl = await dispatch({
        update_id: 4,
        message: {
          message_id: 4,
          from: { id: OWNER_ID },
          chat: { id: OWNER_ID, type: "private" },
          text: "С 08:00 до 21:00 каждые 15 минут, убери эмодзи",
        },
      });
      expect(nl.action).toBe("draft_created");
      const applyBtn = bot.sent.at(-1)?.inlineKeyboard?.[0]?.[0];
      expect(applyBtn?.callback_data).toMatch(/^apply:/);

      // 5. Duplicate update_id ignored
      const dup = await dispatch({
        update_id: 4,
        message: {
          message_id: 4,
          from: { id: OWNER_ID },
          chat: { id: OWNER_ID, type: "private" },
          text: "С 08:00 до 21:00",
        },
      });
      expect(dup.duplicate).toBe(true);

      // 6. Confirm draft -> v2 applied
      const applied = await dispatch({
        update_id: 5,
        callback_query: {
          id: "cb-1",
          from: { id: OWNER_ID },
          data: applyBtn!.callback_data,
          message: { chat: { id: OWNER_ID, type: "private" } },
        },
      });
      expect(applied.action).toBe("draft_applied");
      expect(current.version).toBe(2);
      expect(current.schedule.intervalMinutes).toBe(15);
      expect(current.schedule.windows).toEqual([{ from: "08:00", to: "21:00" }]);
      expect(current.format.includeEmoji).toBe(false);

      // 7. Clicking same button again -> stale draft rejected
      const stale = await dispatch({
        update_id: 6,
        callback_query: {
          id: "cb-2",
          from: { id: OWNER_ID },
          data: applyBtn!.callback_data,
          message: { chat: { id: OWNER_ID, type: "private" } },
        },
      });
      expect(stale.action).toBe("draft_stale");
      expect(current.version).toBe(2);

      // 8. /undo creates v3 with v1 settings
      const undone = await dispatch({
        update_id: 7,
        message: {
          message_id: 7,
          from: { id: OWNER_ID },
          chat: { id: OWNER_ID, type: "private" },
          text: "/undo",
        },
      });
      expect(undone.action).toBe("undo_done");
      expect(current.version).toBe(3);
      expect(current.schedule.intervalMinutes).toBe(10);
      expect(current.format.includeEmoji).toBe(true);

      // 9. /preview sends ONLY to owner DM, never to destination channel
      const prev = await dispatch({
        update_id: 8,
        message: {
          message_id: 8,
          from: { id: OWNER_ID },
          chat: { id: OWNER_ID, type: "private" },
          text: "/preview",
        },
      });
      expect(prev.action).toBe("preview");
      expect(bot.sent.every((m) => m.chatId === OWNER_ID)).toBe(true);
    });
  });
});

describe("End-to-end scheduled polling, working hours, and delivery recovery", () => {
  it("skips night ticks, preserves 21:55 while skipping 22:05/06:59, and deduplicates slots", async () => {
    const id = testEnv.MONITOR_OWNER.newUniqueId();
    const stub = testEnv.MONITOR_OWNER.get(id);

    await runInDurableObject(stub, async (instance, state) => {
      const owner = instance as unknown as MonitorOwnerDO;
      const store = new MonitorStore(state.storage);
      const bot = new RecordingBot();

      // Enable profile in deterministic rules mode (use future 2027 dates so DO alarm doesn't auto-fire in background)
      const initProfile = store.getOrCreateProfile(
        createDefaultProfile(CHANNEL_ID, ["source_a", "source_b"], "2027-06-15T00:00:00Z", {
          timezone: "Etc/GMT-7",
        }),
      );
      store.saveProfileVersion(
        { ...initProfile, enabled: true, provider: "rules" },
        1,
        "Enable rules mode",
        "2027-06-15T00:00:00Z",
      );

      const reader: SourceReader = {
        readHead: vi.fn(async (alias: string): Promise<MonitorPageResponse> => ({
          alias,
          source_version: "v1",
          mode: "head",
          items: [],
          scanned_through: 100,
          has_more: false,
          skipped_count: 0,
        })),
        readChanges: vi.fn(async ({ alias, afterId }): Promise<MonitorPageResponse> => {
          if (alias === "source_a" && afterId === 100) {
            return {
              alias,
              source_version: "v1",
              mode: "changes",
              items: [
                // 21:55 UTC+7 -> inside [07:00, 22:00) -> MUST be kept!
                {
                  message_id: 101,
                  date: "2027-06-15T14:55:00+00:00",
                  text: "Вечернее перекрытие полосы перед мостом из-за ремонта",
                  topic_id: null,
                  location: { latitude: 10.1234, longitude: 20.5678, venue_name: "Северный мост" },
                  link: "https://t.me/c/1000001/101",
                },
                // 22:05 UTC+7 -> outside active hours -> MUST be skipped!
                {
                  message_id: 102,
                  date: "2027-06-15T15:05:00+00:00",
                  text: "Ночное перекрытие на набережной",
                  topic_id: null,
                  location: { latitude: 10.22, longitude: 20.62, venue_name: "Ночной участок" },
                },
                // 06:59 UTC+7 -> outside active hours -> MUST be skipped!
                {
                  message_id: 103,
                  date: "2027-06-15T23:59:00+00:00",
                  text: "Раннее ограничение до 7 часов",
                  topic_id: null,
                },
              ],
              scanned_through: 103,
              has_more: false,
              skipped_count: 0,
            };
          }
          return {
            alias,
            source_version: "v1",
            mode: "changes",
            items: [],
            scanned_through: afterId,
            has_more: false,
            skipped_count: 0,
          };
        }),
      };

      // 1. Night tick at 06:59 UTC+7 -> ZERO external calls, alarm set to 07:00 UTC+7!
      const nightTick = await owner.runScheduledTick({
        reader,
        bot,
        llmClient: null,
        nowMs: Date.parse("2027-06-14T23:59:00Z"),
      });
      expect(nightTick.status).toBe("outside_window");
      expect(reader.readHead).not.toHaveBeenCalled();
      expect(bot.sent).toHaveLength(0);
      const nextAlarm = await state.storage.getAlarm();
      expect(formatLocalDateTime("Etc/GMT-7", nextAlarm!)).toBe("2027-06-15 07:00");

      // 2. First daytime tick at 07:00 UTC+7 -> initializes cursors via head (no backfill)
      const initTick = await owner.runScheduledTick({
        reader,
        bot,
        llmClient: null,
        nowMs: Date.parse("2027-06-15T00:00:00Z"),
      });
      expect(initTick.status).toBe("initialized");
      expect(reader.readHead).toHaveBeenCalledTimes(2);
      expect(bot.sent).toHaveLength(0);

      // 3. Morning tick next day at 07:00 UTC+7 -> keeps 21:55, skips 22:05 and 06:59!
      const morningMs = Date.parse("2027-06-16T00:00:00Z");
      const morningTick = await owner.runScheduledTick({
        reader,
        bot,
        llmClient: null,
        nowMs: morningMs,
      });
      expect(morningTick.status).toBe("notified");
      expect(morningTick.skippedOffHours).toBe(2);
      expect(morningTick.analyzedCount).toBe(1);
      expect(bot.sent).toHaveLength(1);
      expect(bot.sent[0]!.chatId).toBe(CHANNEL_ID);
      expect(bot.sent[0]!.text).toContain("Северный мост");
      expect(bot.sent[0]!.text).not.toContain("Ночной участок");

      // 4. Duplicate alarm delivery in the same minute slot -> idempotent noop!
      const dupTick = await owner.runScheduledTick({
        reader,
        bot,
        llmClient: null,
        nowMs: morningMs + 5_000,
      });
      expect(dupTick.status).toBe("noop");
      expect(bot.sent).toHaveLength(1);
    });
  });

  it("handles 429 retry_after and blocks duplicates on uncertain delivery outcomes", async () => {
    const id = testEnv.MONITOR_OWNER.newUniqueId();
    const stub = testEnv.MONITOR_OWNER.get(id);

    await runInDurableObject(stub, async (_instance, state) => {
      const store = new MonitorStore(state.storage);
      const bot = new RecordingBot();
      const nowMs = Date.parse("2026-06-15T12:00:00Z"); // 12:00 UTC
      const profile = store.saveProfileVersion(
        {
          ...store.getOrCreateProfile(
            createDefaultProfile(CHANNEL_ID, ["source_a"], "2026-06-15T00:00:00Z"),
          ),
          enabled: true,
          provider: "rules",
        },
        1,
        "Enable",
        "2026-06-15T00:00:00Z",
      );

      // Enqueue two outbox messages
      store.commitPollBatch({
        monitorId: profile.id,
        mode: "live",
        expectedProfileVersion: profile.version,
        cursors: [],
        events: [],
        outbox: { idempotencyKey: "k-1", destinationChatId: CHANNEL_ID, payloadText: "Alert 1" },
        messagesProcessedDelta: 1,
        nowMs,
      });

      // First attempt hits 429 -> marked retry with retry_after
      bot.nextOutcome = { ok: false, kind: "rate_limit", retryAfterSeconds: 30, description: "429" };
      const r1 = await flushOutbox({ store, bot, profile, mode: "live", nowMs });
      expect(r1.retried).toBe(1);

      // Before retry_after expires -> not re-sent
      const rEarly = await flushOutbox({ store, bot, profile, mode: "live", nowMs: nowMs + 10_000 });
      expect(rEarly.sent).toBe(0);
      expect(bot.sent).toHaveLength(1);

      // After retry_after -> timeout/uncertain -> blocks further blind retries!
      bot.nextOutcome = { ok: false, kind: "uncertain", description: "socket timeout" };
      const r2 = await flushOutbox({ store, bot, profile, mode: "live", nowMs: nowMs + 35_000 });
      expect(r2.uncertain).toBe(1);

      const rBlocked = await flushOutbox({ store, bot, profile, mode: "live", nowMs: nowMs + 60_000 });
      expect(rBlocked.blockedByUncertain).toBe(true);
      expect(bot.sent).toHaveLength(2);

      // Owner resolves uncertain delivery via /resolve -> outbox:retry -> unblocks & sends
      const resolveCmd = await handleTelegramUpdate({
        store,
        bot,
        ownerId: OWNER_ID,
        profile,
        nextAlarmAtMs: null,
        update: {
          update_id: 501,
          message: { message_id: 501, from: { id: OWNER_ID }, chat: { id: OWNER_ID, type: "private" }, text: "/resolve" },
        },
        nowMs: nowMs + 70_000,
        onProfileSaved: async () => null,
        onRunPreview: async () => "",
      });
      expect(resolveCmd.action).toBe("resolve_prompted");
      const retryBtn = bot.sent.at(-1)?.inlineKeyboard?.[0]?.[1];
      expect(retryBtn?.callback_data).toBe("outbox:retry:k-1");

      const retryClick = await handleTelegramUpdate({
        store,
        bot,
        ownerId: OWNER_ID,
        profile,
        nextAlarmAtMs: null,
        update: {
          update_id: 502,
          callback_query: {
            id: "cb-retry",
            from: { id: OWNER_ID },
            data: retryBtn!.callback_data,
            message: { chat: { id: OWNER_ID, type: "private" } },
          },
        },
        nowMs: nowMs + 75_000,
        onProfileSaved: async () => null,
        onRunPreview: async () => "",
      });
      expect(retryClick.action).toBe("outbox_retry");

      const rRecovered = await flushOutbox({ store, bot, profile, mode: "live", nowMs: nowMs + 80_000 });
      expect(rRecovered.sent).toBe(1);
    });
  });

  it("keeps cursor on source_version_mismatch, stops when clock crosses window close, and surfaces 403 delivery failure", async () => {
    const id = testEnv.MONITOR_OWNER.newUniqueId();
    const stub = testEnv.MONITOR_OWNER.get(id);

    await runInDurableObject(stub, async (_instance, state) => {
      const store = new MonitorStore(state.storage);
      const profile = store.saveProfileVersion(
        {
          ...store.getOrCreateProfile(
            createDefaultProfile(CHANNEL_ID, ["source_a"], "2027-06-15T00:00:00Z", {
              timezone: "Etc/GMT-7",
            }),
          ),
          enabled: true,
          provider: "rules",
        },
        1,
        "Enable rules",
        "2027-06-15T00:00:00Z",
      );
      store.upsertCursor({
        monitorId: profile.id,
        mode: "live",
        alias: "source_a",
        sourceVersion: "v1",
        lastMessageId: 100,
        lastPolledAtMs: Date.parse("2027-06-15T05:00:00Z"),
      });

      // 1. source_version_mismatch -> cursor stays 100 (never silently jumps to v2 head=105)
      const mismatchReader: SourceReader = {
        readHead: vi.fn(async () => ({
          alias: "source_a",
          source_version: "v2",
          mode: "head" as const,
          items: [],
          scanned_through: 105,
          has_more: false,
          skipped_count: 0,
        })),
        readChanges: vi.fn(async () => {
          throw new SourceVersionMismatchError("source_a", "v2");
        }),
      };
      const mismatchOut = await runMonitorPoll({
        store,
        reader: mismatchReader,
        bot: new RecordingBot(),
        llmClient: null,
        profile,
        mode: "live",
        aiDataConsent: false,
        nowMs: Date.parse("2027-06-15T05:10:00Z"),
      });
      expect(mismatchOut.status).toBe("error");
      expect(store.getCursor(profile.id, "live", "source_a")?.lastMessageId).toBe(100);
      expect(mismatchReader.readHead).not.toHaveBeenCalled();

      // 2. Clock crosses 22:00 UTC+7 during fetch -> aborts before AI & delivery
      let clockMs = Date.parse("2027-06-15T14:59:55Z"); // 21:59:55 UTC+7
      const botBeforeClose = new RecordingBot();
      const slowReader: SourceReader = {
        readHead: vi.fn(),
        readChanges: vi.fn(async () => {
          // Simulate slow Render response pushing wall clock past 22:00 UTC+7
          clockMs = Date.parse("2027-06-15T15:00:05Z");
          return {
            alias: "source_a",
            source_version: "v1",
            mode: "changes" as const,
            items: [
              {
                message_id: 101,
                date: "2027-06-15T14:59:00+00:00",
                text: "Перекрытие полосы на въезде",
                topic_id: null,
                location: { latitude: 10.12, longitude: 20.56 },
              },
            ],
            scanned_through: 101,
            has_more: false,
            skipped_count: 0,
          };
        }),
      };
      const crossedOut = await runMonitorPoll({
        store,
        reader: slowReader,
        bot: botBeforeClose,
        llmClient: null,
        profile,
        mode: "live",
        aiDataConsent: false,
        nowMs: clockMs,
        nowFn: () => clockMs,
      });
      expect(crossedOut.status).toBe("outside_window");
      expect(botBeforeClose.sent).toHaveLength(0);
      expect(store.getCursor(profile.id, "live", "source_a")?.lastMessageId).toBe(100);

      // 3. Telegram 403 permanent delivery error propagates to poll status & monitor_status
      const bot403 = new RecordingBot();
      bot403.nextOutcome = { ok: false, kind: "permanent", status: 403, description: "Forbidden: bot kicked" };
      const okReader: SourceReader = {
        readHead: vi.fn(),
        readChanges: vi.fn(async () => ({
          alias: "source_a",
          source_version: "v1",
          mode: "changes" as const,
          items: [
            {
              message_id: 101,
              date: "2027-06-15T05:00:00+00:00",
              text: "Перекрытие полосы на въезде",
              topic_id: null,
              location: { latitude: 10.12, longitude: 20.56 },
            },
          ],
          scanned_through: 101,
          has_more: false,
          skipped_count: 0,
        })),
      };
      const ackMock = vi.fn(async () => undefined);
      okReader.ackRead = ackMock;
      const out403 = await runMonitorPoll({
        store,
        reader: okReader,
        bot: bot403,
        llmClient: null,
        profile,
        mode: "live",
        aiDataConsent: false,
        markRead: true,
        nowMs: Date.parse("2027-06-15T05:20:00Z"),
      });
      expect(out403.status).toBe("error");
      expect(out403.error).toContain("403");
      expect(store.getRunStatus(profile.id, null).lastError).toContain("403");
      // Never mark read when channel delivery failed!
      expect(ackMock).not.toHaveBeenCalled();

      // 4. Successful live poll with markRead=true calls ackRead with scanned cursor
      const botOk = new RecordingBot();
      const readerNext: SourceReader = {
        readHead: vi.fn(),
        readChanges: vi.fn(async () => ({
          alias: "source_a",
          source_version: "v1",
          mode: "changes" as const,
          items: [
            {
              message_id: 102,
              date: "2027-06-15T05:25:00+00:00",
              text: "Привет всем",
              topic_id: null,
            },
          ],
          scanned_through: 102,
          has_more: false,
          skipped_count: 0,
        })),
        ackRead: ackMock,
      };
      const outOk = await runMonitorPoll({
        store,
        reader: readerNext,
        bot: botOk,
        llmClient: null,
        profile,
        mode: "live",
        aiDataConsent: false,
        markRead: true,
        nowMs: Date.parse("2027-06-15T05:30:00Z"),
      });
      expect(outOk.status).toBe("noop");
      expect(ackMock).toHaveBeenCalledWith({
        alias: "source_a",
        maxId: 102,
        expectedSourceVersion: "v1",
      });

      // 5. One failing source (e.g. 403 protected chat) does not block another healthy source
      const multiProfile = { ...profile, sourceAliases: ["source_a", "source_b"] };
      const partialReader: SourceReader = {
        readHead: vi.fn(async (alias: string) => {
          if (alias === "source_b") throw new Error("403 Protected chat");
          return {
            alias,
            source_version: "v1",
            mode: "head" as const,
            items: [],
            scanned_through: 102,
            has_more: false,
            skipped_count: 0,
          };
        }),
        readChanges: vi.fn(async ({ alias }) => {
          if (alias === "source_b") throw new Error("403 Protected chat");
          return {
            alias,
            source_version: "v1",
            mode: "changes" as const,
            items: [
              {
                message_id: 103,
                date: "2027-06-15T05:35:00+00:00",
                text: "Северный мост: перекрытие полосы",
                topic_id: null,
                location: { latitude: 10.12, longitude: 20.56 },
              },
            ],
            scanned_through: 103,
            has_more: false,
            skipped_count: 0,
          };
        }),
      };
      const botPartial = new RecordingBot();
      const partialOut = await runMonitorPoll({
        store,
        reader: partialReader,
        bot: botPartial,
        llmClient: null,
        profile: multiProfile,
        mode: "live",
        aiDataConsent: false,
        nowMs: Date.parse("2027-06-15T05:40:00Z"),
      });
      expect(partialOut.status).toBe("notified");
      expect(partialOut.error).toContain("source_b");
      expect(botPartial.sent).toHaveLength(1);
      expect(store.getCursor(profile.id, "live", "source_a")?.lastMessageId).toBe(103);
      expect(store.getRunStatus(profile.id, null).lastError).toContain("source_b");
    });
  });

  it("does not advance cursors when analysis fails", async () => {
    const id = testEnv.MONITOR_OWNER.newUniqueId();
    const stub = testEnv.MONITOR_OWNER.get(id);

    await runInDurableObject(stub, async (_instance, state) => {
      const store = new MonitorStore(state.storage);
      const nowMs = Date.parse("2026-06-15T05:00:00Z");
      const profile = store.saveProfileVersion(
        {
          ...store.getOrCreateProfile(
            createDefaultProfile(CHANNEL_ID, ["source_a"], "2026-06-15T00:00:00Z", {
              timezone: "Etc/GMT-7",
            }),
          ),
          enabled: true,
          provider: "glm",
        },
        1,
        "Enable GLM",
        "2026-06-15T00:00:00Z",
      );
      store.upsertCursor({
        monitorId: profile.id,
        mode: "live",
        alias: "source_a",
        sourceVersion: "v1",
        lastMessageId: 10,
        lastPolledAtMs: nowMs - 600_000,
      });

      const reader: SourceReader = {
        readHead: vi.fn(),
        readChanges: vi.fn(async () => ({
          alias: "source_a",
          source_version: "v1",
          mode: "changes" as const,
          items: SYNTHETIC_SCENARIOS[0]!.messages.map((m) => ({
            message_id: m.messageId,
            date: m.dateIso,
            text: m.text,
            topic_id: m.topicId,
            location: m.location,
            link: m.link,
          })),
          scanned_through: 101,
          has_more: false,
          skipped_count: 0,
        })),
      };

      // AI_DATA_CONSENT is false -> fails closed, cursor stays at 10!
      const outcome = await runMonitorPoll({
        store,
        reader,
        bot: new RecordingBot(),
        llmClient: null,
        profile,
        mode: "live",
        aiDataConsent: false,
        nowMs,
      });
      expect(outcome.status).toBe("error");
      expect(store.getCursor(profile.id, "live", "source_a")?.lastMessageId).toBe(10);
      expect(store.getRunStatus(profile.id, null).lastError).toContain("AI_DATA_CONSENT");
    });
  });

  it("after multi-day pause and /resume, skips previous days and catches up only today", async () => {
    const id = testEnv.MONITOR_OWNER.newUniqueId();
    const stub = testEnv.MONITOR_OWNER.get(id);

    await runInDurableObject(stub, async (_instance, state) => {
      const store = new MonitorStore(state.storage);
      const bot = new RecordingBot();

      let current = store.getOrCreateProfile(
        createDefaultProfile(CHANNEL_ID, ["source_a"], "2027-06-15T00:00:00Z", {
          timezone: "Etc/GMT-7",
        }),
      );
      current = store.saveProfileVersion(
        { ...current, enabled: false, provider: "rules" },
        1,
        "Paused on day 1",
        "2027-06-15T05:00:00Z",
      );
      store.upsertCursor({
        monitorId: current.id,
        mode: "live",
        alias: "source_a",
        sourceVersion: "v1",
        lastMessageId: 100,
        lastPolledAtMs: Date.parse("2027-06-15T05:00:00Z"),
      });

      // Resume 3 days later on 2027-06-18 at 14:00 UTC+7 (07:00 UTC)
      const resumeMs = Date.parse("2027-06-18T07:00:00Z");
      const resumed = await handleTelegramUpdate({
        store,
        bot,
        ownerId: OWNER_ID,
        profile: current,
        nextAlarmAtMs: null,
        update: {
          update_id: 901,
          message: {
            message_id: 901,
            from: { id: OWNER_ID },
            chat: { id: OWNER_ID, type: "private" },
            text: "/resume",
          },
        },
        nowMs: resumeMs,
        onProfileSaved: async (updated) => {
          current = updated;
          return resumeMs + 600_000;
        },
        onRunPreview: async () => "",
      });
      expect(resumed.action).toBe("resumed");
      // Cutoff must be 2027-06-18 00:00 UTC+7 == 2027-06-17T17:00:00.000Z
      expect(current.resumeCutoffIso).toBe("2027-06-17T17:00:00.000Z");

      const observedSince: Array<string | undefined> = [];
      const reader: SourceReader = {
        readHead: vi.fn(),
        readChanges: vi.fn(async ({ sinceIso }) => {
          observedSince.push(sinceIso);
          return {
            alias: "source_a",
            source_version: "v1",
            mode: "changes" as const,
            items: [
              // 2 days ago daytime -> must be skipped!
              {
                message_id: 101,
                date: "2027-06-16T05:00:00+00:00",
                text: "Старое перекрытие позавчера",
                topic_id: null,
                location: { latitude: 10.1, longitude: 20.1, venue_name: "Позавчера" },
              },
              // Yesterday daytime -> must be skipped!
              {
                message_id: 102,
                date: "2027-06-17T08:00:00+00:00",
                text: "Вчерашнее перекрытие",
                topic_id: null,
                location: { latitude: 10.2, longitude: 20.2, venue_name: "Вчера" },
              },
              // Today off-hours (06:50 UTC+7) -> skipped by pausePolicy!
              {
                message_id: 103,
                date: "2027-06-17T23:50:00+00:00",
                text: "Ночное перекрытие сегодня до 7 утра",
                topic_id: null,
                location: { latitude: 10.3, longitude: 20.3, venue_name: "Ночь" },
              },
              // Today daytime (11:00 UTC+7) -> MUST be caught up and sent!
              {
                message_id: 104,
                date: "2027-06-18T04:00:00+00:00",
                text: "Сегодня в 11:00 перекрыта полоса у моста",
                topic_id: null,
                location: { latitude: 10.4, longitude: 20.4, venue_name: "Сегодняшний мост" },
              },
            ],
            scanned_through: 104,
            has_more: false,
            skipped_count: 0,
          };
        }),
      };

      const channelBot = new RecordingBot();
      const pollOut = await runMonitorPoll({
        store,
        reader,
        bot: channelBot,
        llmClient: null,
        profile: current,
        mode: "live",
        aiDataConsent: false,
        nowMs: resumeMs + 600_000,
      });

      expect(observedSince).toEqual(["2027-06-17T17:00:00.000Z"]);
      expect(pollOut.status).toBe("notified");
      expect(pollOut.skippedOffHours).toBe(3);
      expect(pollOut.analyzedCount).toBe(1);
      expect(channelBot.sent).toHaveLength(1);
      expect(channelBot.sent[0]!.text).toContain("Сегодняшний мост");
      expect(channelBot.sent[0]!.text).not.toContain("Позавчера");
      expect(channelBot.sent[0]!.text).not.toContain("Вчера");
      expect(channelBot.sent[0]!.text).not.toContain("Ночь");
    });
  });
});
