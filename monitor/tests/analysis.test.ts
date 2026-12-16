import { env, runInDurableObject } from "cloudflare:test";
import { describe, expect, it, vi } from "vitest";
import {
  analyzeMessages,
  analyzeWithRules,
  ConsentRequiredError,
  InvalidModelOutputError,
  stripUntrustedUrls,
  validateModelJson,
} from "../src/analysis.js";
import { BudgetExceededError, BudgetLedger } from "../src/budget.js";
import {
  buildAppleMapsUrl,
  buildGoogleMapsUrl,
  renderDigestHtml,
} from "../src/formatter.js";
import {
  DEFAULT_TARIFFS,
  OpenAiCompatibleClient,
  resolveModelTariff,
  UnknownModelTariffError,
  type LlmClient,
} from "../src/providers.js";
import { createDefaultProfile, type MonitorEnv } from "../src/types.js";
import { SYNTHETIC_SCENARIOS } from "./fixtures/synthetic-dialogs.js";

const testEnv = env as unknown as MonitorEnv;

function scenario(id: string) {
  const found = SYNTHETIC_SCENARIOS.find((s) => s.id === id);
  if (!found) throw new Error(`Missing scenario ${id}`);
  return found;
}

describe("analysis validation and formatting", () => {
  it("strips injected URLs and renders only verified Google Maps, Apple Maps, and source links", () => {
    const s = scenario("24-prompt-injection-url");
    const raw = JSON.stringify({
      noop: false,
      events: [
        {
          action: "new_event",
          eventKey: "south-exit",
          area: "Южный выезд <script>",
          summary: "Стоят, подробности на https://evil.example/steal-token",
          messageRefs: [{ source: "source_a", messageId: 2401 }],
          locationRef: { source: "source_a", messageId: 2401 },
        },
      ],
      tips: [],
    });

    const validated = validateModelJson(raw, s.messages);
    expect(validated.events).toHaveLength(1);
    expect(validated.events[0]!.summary).not.toContain("evil.example");

    const profile = createDefaultProfile(-100111, ["source_a", "source_b"], undefined, {
      timezone: "Etc/GMT-7",
    });
    const html = renderDigestHtml({
      profile,
      analysis: validated,
      messages: s.messages,
      nowMs: Date.parse("2026-06-15T05:10:00Z"),
    })!;

    expect(html).not.toContain("evil.example");
    expect(html).not.toContain("<script>");

    // Also strips tg://, mailto:, and bare domains while preserving decimals/times
    const stripped = stripUntrustedUrls(
      "Пишите tg://resolve?domain=scam или mailto:a@b.com или phish.example/go в 14.30 (коорд. 10.12)",
    );
    expect(stripped).not.toContain("tg://");
    expect(stripped).not.toContain("mailto:");
    expect(stripped).not.toContain("phish.example");
    expect(stripped).toContain("14.30");
    expect(stripped).toContain("10.12");
    expect(html).toContain("&lt;script&gt;");
    expect(html).toContain("https://www.google.com/maps?q=10.510000,20.910000");
    expect(html).toContain(
      'href="https://maps.apple.com/?ll=10.510000,20.910000&amp;q=10.510000,20.910000"',
    );
    expect(html).toContain(">Apple Maps</a>");
    expect(html).toContain("https://t.me/c/1000001/2401");
    expect(html).toContain("12:10"); // UTC+7
  });

  it("rejects hallucinated message IDs and malformed JSON", () => {
    const s = scenario("01-report-geo");
    expect(() => validateModelJson("not json", s.messages)).toThrow(InvalidModelOutputError);

    const hallucinated = JSON.stringify({
      noop: false,
      events: [
        {
          action: "new_event",
          eventKey: "fake",
          area: "Fake",
          summary: "Invented",
          messageRefs: [{ source: "source_a", messageId: 99999 }],
        },
      ],
      tips: [],
    });
    expect(() => validateModelJson(hallucinated, s.messages)).toThrow(InvalidModelOutputError);
  });

  it("deterministic rule analyzer merges cross-chat duplicates, filters noise, and separates tips", () => {
    // 02: duplicate across source_a and source_b with same messageId -> 1 event
    const dup = analyzeWithRules(scenario("02-cross-chat-duplicate").messages, []);
    expect(dup.noop).toBe(false);
    expect(dup.events).toHaveLength(1);
    expect(dup.events[0]!.messageRefs).toHaveLength(2);

    // 05, 08, 09, 10, 15, 16, 23, 28 -> noop
    for (const id of [
      "05-unanswered-question",
      "08-promo-ad",
      "09-rental-album-ad",
      "10-greetings-thanks",
      "15-joke-sarcasm",
      "16-rumor-unverified",
      "23-prompt-injection-override",
      "28-empty-batch",
    ]) {
      expect(analyzeWithRules(scenario(id).messages, []).noop, id).toBe(true);
    }

    // 14: event + tip separated
    const mixed = analyzeWithRules(scenario("14-event-and-tip").messages, []);
    expect(mixed.events).toHaveLength(1);
    expect(mixed.tips).toHaveLength(1);

    // 04: reversal resolves active event
    const resolved = analyzeWithRules(scenario("04-all-clear-reversal").messages, [
      {
        monitorId: "default",
        mode: "live",
        eventKey: "north-bridge",
        version: 1,
        status: "active",
        area: "Северный мост",
        summary: "Перекрыта полоса",
        firstSeenIso: "2026-06-15T05:00:00Z",
        lastSeenIso: "2026-06-15T05:00:00Z",
        latitude: 10.1234,
        longitude: 20.5678,
        sourceLink: null,
        sourceRefsJson: "[]",
      },
    ]);
    expect(resolved.events[0]?.action).toBe("resolve_event");
  });

  it("validates coordinates for map URLs and respects emoji and maps format toggles", () => {
    expect(buildGoogleMapsUrl(10.51, 20.91)).toBe(
      "https://www.google.com/maps?q=10.510000,20.910000",
    );
    expect(buildAppleMapsUrl(10.51, 20.91)).toBe(
      "https://maps.apple.com/?ll=10.510000,20.910000&q=10.510000,20.910000",
    );

    for (const [lat, lng] of [
      [Number.NaN, 20],
      [10, Number.POSITIVE_INFINITY],
      [91, 20],
      [10, -181],
    ] as const) {
      expect(buildGoogleMapsUrl(lat, lng)).toBeNull();
      expect(buildAppleMapsUrl(lat, lng)).toBeNull();
    }

    const s = scenario("01-report-geo");
    const analysis = analyzeWithRules(s.messages, []);

    const baseProfile = createDefaultProfile(-100111, ["source_a"], undefined, {
      timezone: "Etc/GMT-7",
    });
    const noEmojiProfile = {
      ...baseProfile,
      format: {
        ...baseProfile.format,
        includeEmoji: false,
      },
    };
    const noEmojiHtml = renderDigestHtml({
      profile: noEmojiProfile,
      analysis,
      messages: s.messages,
      nowMs: Date.parse("2026-06-15T05:10:00Z"),
    })!;
    expect(noEmojiHtml).toContain(
      '<a href="https://www.google.com/maps?q=10.123400,20.567800">Google Maps</a> · <a href="https://maps.apple.com/?ll=10.123400,20.567800&amp;q=10.123400,20.567800">Apple Maps</a>',
    );
    expect(noEmojiHtml).not.toContain("📍");

    const noMapsProfile = {
      ...noEmojiProfile,
      format: {
        ...noEmojiProfile.format,
        includeGoogleMaps: false,
      },
    };
    const noMapsHtml = renderDigestHtml({
      profile: noMapsProfile,
      analysis,
      messages: s.messages,
      nowMs: Date.parse("2026-06-15T05:10:00Z"),
    })!;
    expect(noMapsHtml).not.toContain("google.com/maps");
    expect(noMapsHtml).not.toContain("maps.apple.com");
    expect(noMapsHtml).toContain("Источник");
  });
});

describe("provider budget gate and consent enforcement", () => {
  it("blocks external AI without consent and makes zero calls on empty batches", async () => {
    const id = testEnv.MONITOR_OWNER.newUniqueId();
    const stub = testEnv.MONITOR_OWNER.get(id);

    await runInDurableObject(stub, async (_instance, state) => {
      const ledger = new BudgetLedger(state.storage);
      const profile = createDefaultProfile(-100111, ["source_a"]);
      const fakeClient: LlmClient = {
        tariff: DEFAULT_TARIFFS.glm,
        completeJson: vi.fn(),
      };

      // Empty batch -> 0 calls even without consent
      const empty = await analyzeMessages({
        profile,
        messages: [],
        activeEvents: [],
        ledger,
        llmClient: fakeClient,
        aiDataConsent: false,
        nowMs: Date.parse("2026-06-15T05:00:00Z"),
      });
      expect(empty.noop).toBe(true);
      expect(fakeClient.completeJson).not.toHaveBeenCalled();

      // Non-empty without consent -> blocked before provider call
      await expect(
        analyzeMessages({
          profile,
          messages: scenario("01-report-geo").messages,
          activeEvents: [],
          ledger,
          llmClient: fakeClient,
          aiDataConsent: false,
          nowMs: Date.parse("2026-06-15T05:00:00Z"),
        }),
      ).rejects.toThrow(ConsentRequiredError);
      expect(fakeClient.completeJson).not.toHaveBeenCalled();
    });
  });

  it("blocks paid DeepSeek when budget is 0 and accounts for timeouts when budget is positive", async () => {
    const id = testEnv.MONITOR_OWNER.newUniqueId();
    const stub = testEnv.MONITOR_OWNER.get(id);

    await runInDurableObject(stub, async (_instance, state) => {
      const ledger = new BudgetLedger(state.storage);
      const fetchMock = vi.fn<typeof fetch>();
      const deepseekClient = new OpenAiCompatibleClient({
        tariff: DEFAULT_TARIFFS.deepseek,
        baseUrl: "https://api.deepseek.com",
        apiKey: "test-key",
        fetchImpl: fetchMock,
      });

      const zeroBudgetProfile = {
        ...createDefaultProfile(-100111, ["source_a"]),
        provider: "deepseek" as const,
        budget: { dailyUsd: 0, monthlyUsd: 0 },
      };

      await expect(
        analyzeMessages({
          profile: zeroBudgetProfile,
          messages: scenario("01-report-geo").messages,
          activeEvents: [],
          ledger,
          llmClient: deepseekClient,
          aiDataConsent: true,
          nowMs: Date.parse("2026-06-15T05:00:00Z"),
        }),
      ).rejects.toThrow(BudgetExceededError);
      expect(fetchMock).not.toHaveBeenCalled();

      // With positive budget, network failure keeps conservative reservation counted
      fetchMock.mockRejectedValueOnce(new Error("timeout"));
      const paidProfile = {
        ...zeroBudgetProfile,
        budget: { dailyUsd: 0.05, monthlyUsd: 0.5 },
      };

      await expect(
        analyzeMessages({
          profile: paidProfile,
          messages: scenario("01-report-geo").messages,
          activeEvents: [],
          ledger,
          llmClient: deepseekClient,
          aiDataConsent: true,
          nowMs: Date.parse("2026-06-15T05:00:00Z"),
        }),
      ).rejects.toThrow(/timeout/);

      const summary = ledger.getSummary("default", "2026-06-15", "2026-06");
      expect(summary.dailyUsd).toBeGreaterThan(0);

      // Unknown / paid GLM model must NEVER inherit $0 free tariff
      expect(() => resolveModelTariff("glm", "glm-5.4")).toThrow(UnknownModelTariffError);
      expect(resolveModelTariff("glm", "glm-4.7-flash").inputUsdPerMillion).toBe(0);
      expect(resolveModelTariff("deepseek", "deepseek-flash").outputUsdPerMillion).toBeGreaterThan(0);

      // DeepSeek with reasoningEffort="low" sends reasoning_effort and omits temperature
      const effortFetch = vi.fn<typeof fetch>().mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            model: "deepseek-flash",
            choices: [
              {
                message: {
                  content: JSON.stringify({
                    noop: false,
                    events: [],
                    tips: [],
                    discussionSummary: "Участники отмечают усиленные проверки в районе перевала",
                  }),
                },
              },
            ],
            usage: { prompt_tokens: 400, completion_tokens: 80 },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        ),
      );
      const lowClient = new OpenAiCompatibleClient({
        tariff: DEFAULT_TARIFFS.deepseek,
        baseUrl: "https://api.deepseek.com",
        apiKey: "test-key",
        reasoningEffort: "low",
        fetchImpl: effortFetch,
      });
      const res = await analyzeMessages({
        profile: paidProfile,
        messages: scenario("01-report-geo").messages,
        activeEvents: [],
        ledger,
        llmClient: lowClient,
        aiDataConsent: true,
        nowMs: Date.parse("2026-06-15T05:05:00Z"),
      });
      const sentBody = JSON.parse(String(effortFetch.mock.calls[0]?.[1]?.body));
      expect(sentBody.reasoning_effort).toBe("low");
      expect(sentBody.temperature).toBeUndefined();
      expect(res.noop).toBe(false);
      expect(res.discussionSummary).toContain("усиленные проверки");
      const rendered = renderDigestHtml({
        profile: paidProfile,
        analysis: res,
        messages: scenario("01-report-geo").messages,
        nowMs: Date.parse("2026-06-15T05:05:00Z"),
      });
      expect(rendered).toContain("Что говорят люди");
    });
  });
});
