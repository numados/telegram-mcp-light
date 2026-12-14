import { env, runInDurableObject } from "cloudflare:test";
import { describe, expect, it, vi } from "vitest";
import {
  BudgetExceededError,
  MonitorStore,
  StaleProfileVersionError,
} from "../src/state.js";
import {
  SourceFetchError,
  SourceVersionMismatchError,
  TelegramMonitorReader,
} from "../src/sources/telegram.js";
import { createDefaultProfile } from "../src/types.js";
import type { MonitorEnv } from "../src/types.js";

const testEnv = env as unknown as MonitorEnv;

describe("MonitorStore in SQLite Durable Object", () => {
  it("versions profiles, rejects stale updates, and supports undo as a new version", async () => {
    const id = testEnv.MONITOR_OWNER.newUniqueId();
    const stub = testEnv.MONITOR_OWNER.get(id);

    await runInDurableObject(stub, async (_instance, state) => {
      const store = new MonitorStore(state.storage);
      const initial = store.getOrCreateProfile(
        createDefaultProfile(-100111, ["source_a", "source_b"], "2026-06-15T00:00:00Z"),
      );
      expect(initial.version).toBe(1);

      const v2 = store.saveProfileVersion(
        { ...initial, enabled: true },
        1,
        "Enable monitoring",
        "2026-06-15T01:00:00Z",
      );
      expect(v2.version).toBe(2);
      expect(v2.enabled).toBe(true);

      // Stale version fails closed
      expect(() =>
        store.saveProfileVersion({ ...initial, enabled: false }, 1, "Stale", "2026-06-15T02:00:00Z"),
      ).toThrow(StaleProfileVersionError);

      // Undo creates version 3 with v1 settings
      const v3 = store.restorePreviousVersion("default", "2026-06-15T03:00:00Z");
      expect(v3?.version).toBe(3);
      expect(v3?.enabled).toBe(false);

      const versions = store.listProfileVersions("default");
      expect(versions.map((v) => v.version)).toEqual([3, 2, 1]);
    });
  });

  it("commits cursors, events, and outbox atomically and isolates live vs dry_run", async () => {
    const id = testEnv.MONITOR_OWNER.newUniqueId();
    const stub = testEnv.MONITOR_OWNER.get(id);

    await runInDurableObject(stub, async (_instance, state) => {
      const store = new MonitorStore(state.storage);
      const profile = store.getOrCreateProfile(
        createDefaultProfile(-100111, ["source_a", "source_b"], "2026-06-15T00:00:00Z"),
      );
      const now = Date.parse("2026-06-15T05:00:00Z");

      const first = store.commitPollBatch({
        monitorId: profile.id,
        mode: "live",
        expectedProfileVersion: 1,
        cursors: [{ alias: "source_a", sourceVersion: "v1", lastMessageId: 101 }],
        events: [
          {
            eventKey: "north-entry",
            status: "active",
            area: "North Bridge",
            summary: "Maintenance active",
            firstSeenIso: "2026-06-15T05:00:00Z",
            lastSeenIso: "2026-06-15T05:00:00Z",
            latitude: 10.1234,
            longitude: 20.5678,
            sourceLink: "https://t.me/c/1000001/101",
            sourceRefsJson: '[{"source":"source_a","messageId":101}]',
          },
        ],
        outbox: {
          idempotencyKey: "default:live:v1:north-bridge:1",
          destinationChatId: -100111,
          payloadText: "Alert text",
        },
        messagesProcessedDelta: 5,
        nowMs: now,
      });
      expect(first.outboxInserted).toBe(true);
      expect(store.getCursor("default", "live", "source_a")?.lastMessageId).toBe(101);
      expect(store.getCursor("default", "dry_run", "source_a")).toBeNull();
      expect(store.listActiveEvents("default", "dry_run", now)).toHaveLength(0);

      // Dry-run commits independently without touching live cursors or live outbox
      store.commitPollBatch({
        monitorId: profile.id,
        mode: "dry_run",
        expectedProfileVersion: 1,
        cursors: [{ alias: "source_a", sourceVersion: "v1", lastMessageId: 500 }],
        events: [],
        messagesProcessedDelta: 2,
        nowMs: now + 1000,
      });
      expect(store.getCursor("default", "live", "source_a")?.lastMessageId).toBe(101);
      expect(store.getCursor("default", "dry_run", "source_a")?.lastMessageId).toBe(500);

      // Stale expectedProfileVersion rolls back everything
      expect(() =>
        store.commitPollBatch({
          monitorId: profile.id,
          mode: "live",
          expectedProfileVersion: 99,
          cursors: [{ alias: "source_a", sourceVersion: "v1", lastMessageId: 999 }],
          events: [],
          messagesProcessedDelta: 1,
          nowMs: now + 2000,
        }),
      ).toThrow(StaleProfileVersionError);
      expect(store.getCursor("default", "live", "source_a")?.lastMessageId).toBe(101);
    });
  });

  it("enforces zero budget on paid calls and preserves reserved spend on unknown outcomes", async () => {
    const id = testEnv.MONITOR_OWNER.newUniqueId();
    const stub = testEnv.MONITOR_OWNER.get(id);

    await runInDurableObject(stub, async (_instance, state) => {
      const store = new MonitorStore(state.storage);
      const now = Date.parse("2026-06-15T05:00:00Z");

      // Paid call blocked when budget is 0
      expect(() =>
        store.budget.reserve({
          monitorId: "default",
          provider: "deepseek",
          model: "deepseek-flash",
          dayKey: "2026-06-15",
          monthKey: "2026-06",
          reserveUsd: 0.01,
          dailyLimitUsd: 0,
          monthlyLimitUsd: 0,
          nowMs: now,
        }),
      ).toThrow(BudgetExceededError);

      // Free call (0 USD) allowed even with 0 budget
      const freeId = store.budget.reserve({
        monitorId: "default",
        provider: "glm",
        model: "glm-4.7-flash",
        dayKey: "2026-06-15",
        monthKey: "2026-06",
        reserveUsd: 0,
        dailyLimitUsd: 0,
        monthlyLimitUsd: 0,
        nowMs: now,
      });
      store.budget.settle(freeId, 1200, 200, 0);

      // Paid call allowed with explicit positive budget, then timeout keeps reserve counted
      const paid1 = store.budget.reserve({
        monitorId: "default",
        provider: "deepseek",
        model: "deepseek-flash",
        dayKey: "2026-06-15",
        monthKey: "2026-06",
        reserveUsd: 0.03,
        dailyLimitUsd: 0.05,
        monthlyLimitUsd: 0.5,
        nowMs: now,
      });
      store.budget.markUnknown(paid1);

      // Second paid call exceeding 0.05 daily limit is blocked because 0.03 stays reserved!
      expect(() =>
        store.budget.reserve({
          monitorId: "default",
          provider: "deepseek",
          model: "deepseek-flash",
          dayKey: "2026-06-15",
          monthKey: "2026-06",
          reserveUsd: 0.03,
          dailyLimitUsd: 0.05,
          monthlyLimitUsd: 0.5,
          nowMs: now,
        }),
      ).toThrow(BudgetExceededError);

      const usage = store.budget.getSummary("default", "2026-06-15", "2026-06");
      expect(usage.dailyUsd).toBeCloseTo(0.03, 5);
      expect(usage.callsToday).toBe(2);
    });
  });

  it("deduplicates bot updates, enforces single-use drafts, and protects uncertain outbox on prune", async () => {
    const id = testEnv.MONITOR_OWNER.newUniqueId();
    const stub = testEnv.MONITOR_OWNER.get(id);

    await runInDurableObject(stub, async (_instance, state) => {
      const store = new MonitorStore(state.storage);
      const profile = store.getOrCreateProfile(
        createDefaultProfile(-100111, ["source_a"], "2026-06-15T00:00:00Z"),
      );
      const t0 = Date.parse("2026-06-15T05:00:00Z");

      expect(store.delivery.claimBotUpdate(1001, t0)).toBe(true);
      expect(store.delivery.claimBotUpdate(1001, t0 + 10)).toBe(false);

      store.delivery.createDraft({
        draftId: "d1",
        ownerId: 42,
        monitorId: "default",
        baseVersion: 1,
        summary: "Pause",
        patch: { enabled: false },
        expiresAtMs: t0 + 60_000,
        createdAtMs: t0,
      });
      // Wrong owner cannot consume
      expect(store.delivery.consumeDraft("d1", 99, 1, t0 + 1000)).toBeNull();
      // Right owner consumes once
      const consumed = store.delivery.consumeDraft("d1", 42, 1, t0 + 1000);
      expect(consumed?.draftId).toBe("d1");
      // Second consume fails (single-use)
      expect(store.delivery.consumeDraft("d1", 42, 1, t0 + 2000)).toBeNull();

      // Outbox retention: sent older than 7d removed, uncertain preserved
      store.commitPollBatch({
        monitorId: profile.id,
        mode: "live",
        expectedProfileVersion: 1,
        cursors: [],
        events: [],
        outbox: { idempotencyKey: "old-sent", destinationChatId: -100111, payloadText: "A" },
        messagesProcessedDelta: 0,
        nowMs: t0,
      });
      store.delivery.updateOutboxStatus("old-sent", "sent", t0, { telegramMessageId: 7 });

      store.commitPollBatch({
        monitorId: profile.id,
        mode: "live",
        expectedProfileVersion: 1,
        cursors: [],
        events: [],
        outbox: { idempotencyKey: "old-uncertain", destinationChatId: -100111, payloadText: "B" },
        messagesProcessedDelta: 0,
        nowMs: t0,
      });
      store.delivery.updateOutboxStatus("old-uncertain", "uncertain", t0, { lastError: "timeout" });

      const tenDaysLater = t0 + 10 * 24 * 60 * 60 * 1000;
      store.pruneRetention(tenDaysLater, ["2026-06", "2026-05"]);
      const remaining = store.delivery.listOutbox("default", "live");
      expect(remaining.map((r) => r.idempotencyKey)).toEqual(["old-uncertain"]);
    });
  });
});

describe("TelegramMonitorReader HTTP adapter", () => {
  it("reads head and changes with Bearer auth and surfaces 409 version mismatch", async () => {
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            alias: "source_a",
            source_version: "v1",
            mode: "head",
            items: [],
            scanned_through: 55,
            has_more: false,
            skipped_count: 0,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        ),
      )
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({ error: "source_version_mismatch", current_source_version: "v2" }),
          { status: 409, headers: { "Content-Type": "application/json" } },
        ),
      )
      .mockResolvedValueOnce(new Response("Unauthorized", { status: 401 }));

    const reader = new TelegramMonitorReader({
      renderBaseUrl: "https://example.onrender.com/",
      authToken: "t".repeat(32),
      fetchImpl: fetchMock,
    });

    const head = await reader.readHead("source_a");
    expect(head.scanned_through).toBe(55);
    expect(fetchMock).toHaveBeenCalledWith(
      "https://example.onrender.com/monitor/changes",
      expect.objectContaining({
        method: "POST",
        headers: expect.objectContaining({ Authorization: `Bearer ${"t".repeat(32)}` }),
      }),
    );

    await expect(
      reader.readChanges({ alias: "source_a", afterId: 55, limit: 50, expectedSourceVersion: "v1" }),
    ).rejects.toThrow(SourceVersionMismatchError);

    await expect(reader.readHead("source_a")).rejects.toThrow(SourceFetchError);
  });
});
