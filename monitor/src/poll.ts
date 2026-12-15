/**
 * Single poll cycle orchestration: read incremental changes across configured
 * sources, enforce active-hours pause policy, analyze, commit atomically, and
 * flush live channel outbox.
 */

import { analyzeMessages } from "./analysis.js";
import { flushOutbox, type BotApiClient, type FlushOutboxResult } from "./delivery.js";
import { renderDigestHtml } from "./formatter.js";
import type { LlmClient } from "./providers.js";
import { currentWindowBounds, isWithinWindow } from "./schedule.js";
import {
  normalizeWireMessage,
  SourceVersionMismatchError,
} from "./sources/telegram.js";
import type { MonitorStore, UpsertEventInput } from "./state.js";
import type {
  MessageRef,
  MonitorMode,
  MonitorProfile,
  SourceMessage,
  SourceReader,
} from "./types.js";

export interface PollOutcome {
  status: "disabled" | "outside_window" | "initialized" | "noop" | "notified" | "preview" | "error";
  fetchedCount: number;
  analyzedCount: number;
  skippedOffHours: number;
  eventsCount: number;
  tipsCount: number;
  previewHtml: string | null;
  delivery?: FlushOutboxResult;
  error?: string;
}

function shortHash(input: string): string {
  let h = 0x811c9dc5;
  for (let i = 0; i < input.length; i++) {
    h ^= input.charCodeAt(i);
    h = Math.imul(h, 0x01000193);
  }
  return (h >>> 0).toString(16).padStart(8, "0");
}

function refKey(ref: MessageRef): string {
  return `${ref.source}:${ref.messageId}`;
}

export async function runMonitorPoll(params: {
  store: MonitorStore;
  reader: SourceReader;
  bot?: BotApiClient | null;
  llmClient: LlmClient | null;
  profile: MonitorProfile;
  mode: MonitorMode;
  aiDataConsent: boolean;
  markRead?: boolean;
  allowSyntheticBypass?: boolean;
  nowMs: number;
  nowFn?: () => number;
  maxPagesPerSource?: number;
  pageLimit?: number;
}): Promise<PollOutcome> {
  const {
    store,
    reader,
    bot,
    llmClient,
    profile,
    mode,
    aiDataConsent,
    markRead = false,
    allowSyntheticBypass = false,
    nowMs,
  } = params;
  const nowFn = params.nowFn ?? (() => nowMs);
  const maxPages = params.maxPagesPerSource ?? 5;
  const pageLimit = params.pageLimit ?? 50;

  if (mode === "live") {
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
  }

  const bounds = mode === "live" ? currentWindowBounds(profile.schedule, nowMs) : null;
  const newCursors: Array<{
    alias: string;
    sourceVersion: string;
    lastMessageId: number;
    prevMessageId: number;
  }> = [];
  const allFetched: SourceMessage[] = [];
  const sourceErrors: string[] = [];
  let initializedOnly = true;
  const resumeCutoffMs =
    profile.resumeCutoffIso && !Number.isNaN(Date.parse(profile.resumeCutoffIso))
      ? Date.parse(profile.resumeCutoffIso)
      : null;
  const maxSkipPages = 20;

  try {
    for (const alias of profile.sourceAliases) {
      if (bounds && nowFn() >= bounds.endMs) {
        break;
      }
      try {
        const existing = store.getCursor(profile.id, mode, alias);
        if (!existing) {
          const head = await reader.readHead(alias);
          newCursors.push({
            alias,
            sourceVersion: head.source_version,
            lastMessageId: head.scanned_through,
            prevMessageId: head.scanned_through,
          });
          continue;
        }

        initializedOnly = false;
        let afterId = existing.lastMessageId;
        let sourceVersion = existing.sourceVersion;

        let contentPages = 0;
        let skipPages = 0;
        while (contentPages < maxPages && skipPages < maxSkipPages) {
          if (bounds && nowFn() >= bounds.endMs) {
            break;
          }
          try {
            const page = await reader.readChanges({
              alias,
              afterId,
              limit: pageLimit,
              expectedSourceVersion: sourceVersion,
              sinceIso: profile.resumeCutoffIso ?? undefined,
            });
            for (const wire of page.items) {
              allFetched.push(normalizeWireMessage(alias, wire));
            }
            afterId = Math.max(afterId, page.scanned_through);
            sourceVersion = page.source_version;
            if (page.items.length === 0 && page.skipped_count > 0) {
              skipPages += 1;
            } else {
              contentPages += 1;
            }
            if (!page.has_more) break;
          } catch (err) {
            if (err instanceof SourceVersionMismatchError) {
              // Fail closed: do NOT silently skip messages by resetting cursor to head.
              throw new Error(
                `Source '${alias}' version changed to '${err.currentSourceVersion}'. Verify binding and run /reset_source ${alias} to re-initialize cursor.`,
              );
            }
            throw err;
          }
        }

        newCursors.push({
          alias,
          sourceVersion,
          lastMessageId: afterId,
          prevMessageId: existing.lastMessageId,
        });
      } catch (sourceErr) {
        const detail = sourceErr instanceof Error ? sourceErr.message : String(sourceErr);
        sourceErrors.push(`${alias}: ${detail}`);
      }
    }

    if (newCursors.length === 0 && sourceErrors.length > 0) {
      throw new Error(sourceErrors.join("; "));
    }

    if (initializedOnly && allFetched.length === 0) {
      store.commitPollBatch({
        monitorId: profile.id,
        mode,
        expectedProfileVersion: profile.version,
        cursors: newCursors,
        events: [],
        messagesProcessedDelta: 0,
        nowMs,
      });
      if (mode === "live" && sourceErrors.length > 0) {
        store.recordRunError(profile.id, sourceErrors.join("; "), nowMs);
      }
      return {
        status: "initialized",
        fetchedCount: 0,
        analyzedCount: 0,
        skippedOffHours: 0,
        eventsCount: 0,
        tipsCount: 0,
        previewHtml: null,
        error: sourceErrors.length > 0 ? sourceErrors.join("; ") : undefined,
      };
    }

    // Apply resume cutoff (current local day only after /resume) and pausePolicy.
    // Under "skip", drop messages outside working hours while preserving
    // late-window messages (e.g. 21:55 inside [07:00, 22:00)) during uninterrupted runs.
    let eligibleMessages: SourceMessage[] = [];
    let skippedOffHours = 0;
    for (const m of allFetched) {
      const parsedMs = m.dateIso ? Date.parse(m.dateIso) : Number.NaN;
      if (!Number.isNaN(parsedMs)) {
        if (resumeCutoffMs !== null && parsedMs < resumeCutoffMs) {
          skippedOffHours += 1;
          continue;
        }
        if (
          profile.schedule.pausePolicy === "skip" &&
          !isWithinWindow(profile.schedule, parsedMs)
        ) {
          skippedOffHours += 1;
          continue;
        }
      }
      eligibleMessages.push(m);
    }

    // Re-check active window right before starting external AI analysis
    const beforeAiNow = nowFn();
    if (bounds && beforeAiNow >= bounds.endMs) {
      return {
        status: "outside_window",
        fetchedCount: allFetched.length,
        analyzedCount: 0,
        skippedOffHours,
        eventsCount: 0,
        tipsCount: 0,
        previewHtml: null,
      };
    }

    const activeEvents = store.listActiveEvents(profile.id, mode, beforeAiNow);
    const analysis = await analyzeMessages({
      profile,
      messages: eligibleMessages,
      activeEvents,
      ledger: store.budget,
      llmClient,
      aiDataConsent,
      allowSyntheticBypass,
      nowMs: beforeAiNow,
    });

    const digestHtml = renderDigestHtml({
      profile,
      analysis,
      messages: eligibleMessages,
      nowMs,
      isPreview: mode === "dry_run",
    });

    const byRef = new Map<string, SourceMessage>();
    for (const m of eligibleMessages) {
      byRef.set(refKey({ source: m.source, messageId: m.messageId }), m);
    }

    const eventInputs: UpsertEventInput[] = analysis.events.map((ev) => {
      const refs = ev.messageRefs
        .map((r) => byRef.get(refKey(r)))
        .filter((m): m is SourceMessage => Boolean(m));
      const timestamps = refs
        .map((m) => m.dateIso)
        .filter((d): d is string => Boolean(d))
        .sort();
      const locMsg = ev.locationRef ? byRef.get(refKey(ev.locationRef)) : undefined;
      const firstIso = timestamps[0] ?? new Date(nowMs).toISOString();
      const lastIso = timestamps[timestamps.length - 1] ?? firstIso;
      return {
        eventKey: ev.eventKey,
        status:
          ev.action === "resolve_event"
            ? "resolved"
            : ev.action === "update_event"
              ? "updated"
              : "active",
        area: ev.area,
        summary: ev.summary,
        firstSeenIso: firstIso,
        lastSeenIso: lastIso,
        latitude: locMsg?.location?.latitude ?? null,
        longitude: locMsg?.location?.longitude ?? null,
        sourceLink: refs[0]?.link ?? null,
        sourceRefsJson: JSON.stringify(ev.messageRefs),
      };
    });

    const cursorDigest = newCursors
      .map((c) => `${c.alias}=${c.lastMessageId}`)
      .sort()
      .join(",");
    const outboxPayload =
      mode === "live" && digestHtml
        ? {
            idempotencyKey: `${profile.id}:${mode}:v${profile.version}:${shortHash(cursorDigest)}`,
            destinationChatId: profile.destinationChatId,
            payloadText: digestHtml,
          }
        : undefined;

    store.commitPollBatch({
      monitorId: profile.id,
      mode,
      expectedProfileVersion: profile.version,
      cursors: newCursors,
      events: eventInputs,
      outbox: outboxPayload,
      messagesProcessedDelta: eligibleMessages.length,
      nowMs,
    });

    let delivery: FlushOutboxResult | undefined;
    if (mode === "live" && bot) {
      delivery = await flushOutbox({
        store,
        bot,
        profile,
        mode,
        nowMs: nowFn(),
        nowFn,
      });
      if (delivery.failed > 0 || delivery.uncertain > 0 || delivery.blockedByUncertain) {
        const deliveryErr = delivery.lastError ?? "Channel delivery failed";
        store.recordRunError(profile.id, deliveryErr, nowFn());
        return {
          status: "error",
          fetchedCount: allFetched.length,
          analyzedCount: eligibleMessages.length,
          skippedOffHours,
          eventsCount: analysis.events.length,
          tipsCount: analysis.tips.length,
          previewHtml: digestHtml,
          delivery,
          error: deliveryErr,
        };
      }
    }

    // Mark sources as read ONLY in live mode AFTER commit & successful delivery
    if (mode === "live" && markRead && reader.ackRead) {
      for (const cur of newCursors) {
        if (cur.lastMessageId > cur.prevMessageId && cur.lastMessageId > 0) {
          await reader
            .ackRead({
              alias: cur.alias,
              maxId: cur.lastMessageId,
              expectedSourceVersion: cur.sourceVersion,
            })
            .catch((ackErr) => {
              console.error(
                `ackRead failed for ${cur.alias}:`,
                ackErr instanceof Error ? ackErr.message : String(ackErr),
              );
            });
        }
      }
    }

    if (mode === "live" && sourceErrors.length > 0) {
      store.recordRunError(profile.id, sourceErrors.join("; "), nowMs);
    }

    return {
      status: mode === "dry_run" ? "preview" : digestHtml ? "notified" : "noop",
      fetchedCount: allFetched.length,
      analyzedCount: eligibleMessages.length,
      skippedOffHours,
      eventsCount: analysis.events.length,
      tipsCount: analysis.tips.length,
      previewHtml: digestHtml,
      delivery,
      error: sourceErrors.length > 0 ? sourceErrors.join("; ") : undefined,
    };
  } catch (err) {
    const message = err instanceof Error ? err.message : String(err);
    if (mode === "live") {
      store.recordRunError(profile.id, message, nowMs);
    }
    return {
      status: "error",
      fetchedCount: allFetched.length,
      analyzedCount: 0,
      skippedOffHours: 0,
      eventsCount: 0,
      tipsCount: 0,
      previewHtml: null,
      error: message,
    };
  }
}
