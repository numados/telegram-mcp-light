/**
 * Deterministic Telegram HTML formatter for validated analysis results.
 *
 * Only code builds Google Maps, Apple Maps, and Telegram message links from
 * verified source metadata; untrusted text is HTML-escaped.
 */

import { formatLocalTime } from "./schedule.js";
import type {
  AnalysisResult,
  MessageRef,
  MonitorProfile,
  SourceMessage,
} from "./types.js";

export function escapeHtml(text: string): string {
  return text
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function refKey(ref: MessageRef): string {
  return `${ref.source}:${ref.messageId}`;
}

function isValidCoordinates(lat: number, lng: number): boolean {
  return (
    Number.isFinite(lat) &&
    Number.isFinite(lng) &&
    lat >= -90 &&
    lat <= 90 &&
    lng >= -180 &&
    lng <= 180
  );
}

export function buildGoogleMapsUrl(lat: number, lng: number): string | null {
  if (!isValidCoordinates(lat, lng)) {
    return null;
  }
  return `https://www.google.com/maps?q=${lat.toFixed(6)},${lng.toFixed(6)}`;
}

export function buildAppleMapsUrl(lat: number, lng: number): string | null {
  if (!isValidCoordinates(lat, lng)) {
    return null;
  }
  const coords = `${lat.toFixed(6)},${lng.toFixed(6)}`;
  return `https://maps.apple.com/?ll=${coords}&q=${coords}`;
}

function isSafeTelegramLink(url: string | undefined): url is string {
  return typeof url === "string" && /^https:\/\/t\.me\/[A-Za-z0-9_/-]+$/.test(url);
}

export function renderDigestHtml(params: {
  profile: MonitorProfile;
  analysis: AnalysisResult;
  messages: SourceMessage[];
  nowMs: number;
  isPreview?: boolean;
}): string | null {
  const { profile, analysis, messages, nowMs, isPreview } = params;
  if (
    analysis.noop ||
    (analysis.events.length === 0 &&
      analysis.tips.length === 0 &&
      !analysis.discussionSummary)
  ) {
    return null;
  }

  const byRef = new Map<string, SourceMessage>();
  for (const m of messages) {
    byRef.set(refKey({ source: m.source, messageId: m.messageId }), m);
  }

  const emoji = profile.format.includeEmoji;
  const tz = profile.schedule.timezone;
  const headerTime = formatLocalTime(tz, nowMs);
  const lines: string[] = [];

  const titlePrefix = isPreview
    ? emoji
      ? "👁 ПРЕДПРОСМОТР · "
      : "ПРЕДПРОСМОТР · "
    : emoji
      ? "🔔 "
      : "";
  lines.push(
    `<b>${titlePrefix}${escapeHtml(profile.name)} · ${escapeHtml(headerTime)} (${escapeHtml(tz)})</b>`,
  );

  if (analysis.events.length > 0) {
    lines.push("");
    lines.push(emoji ? "<b>📍 События</b>" : "<b>События</b>");
    for (const ev of analysis.events) {
      const statusBadge =
        ev.action === "resolve_event"
          ? emoji
            ? "🟢 Снято: "
            : "[Снято] "
          : ev.action === "update_event"
            ? emoji
              ? "🔄 Обновление: "
              : "[Обновление] "
            : emoji
              ? "⚠️ "
              : "";

      const firstMsg = ev.messageRefs
        .map((r) => byRef.get(refKey(r)))
        .find((m): m is SourceMessage => Boolean(m));
      const timeTag =
        firstMsg?.dateIso && !Number.isNaN(Date.parse(firstMsg.dateIso))
          ? ` (${formatLocalTime(tz, Date.parse(firstMsg.dateIso))})`
          : "";

      lines.push(
        `• ${statusBadge}<b>${escapeHtml(ev.area)}</b>${escapeHtml(timeTag)} — ${escapeHtml(ev.summary)}`,
      );

      const metaParts: string[] = [];
      if (profile.format.includeGoogleMaps && ev.locationRef) {
        const locMsg = byRef.get(refKey(ev.locationRef));
        if (locMsg?.location) {
          const googleMapsUrl = buildGoogleMapsUrl(
            locMsg.location.latitude,
            locMsg.location.longitude,
          );
          if (googleMapsUrl) {
            metaParts.push(
              `<a href="${escapeHtml(googleMapsUrl)}">${emoji ? "📍 " : ""}Google Maps</a>`,
            );
          }
          const appleMapsUrl = buildAppleMapsUrl(
            locMsg.location.latitude,
            locMsg.location.longitude,
          );
          if (appleMapsUrl) {
            metaParts.push(
              `<a href="${escapeHtml(appleMapsUrl)}">Apple Maps</a>`,
            );
          }
        }
      }
      if (profile.format.includeSourceLinks && isSafeTelegramLink(firstMsg?.link)) {
        metaParts.push(
          `<a href="${escapeHtml(firstMsg.link)}">${emoji ? "💬 " : ""}Источник</a>`,
        );
      }
      if (metaParts.length > 0) {
        lines.push(`  ${metaParts.join(" · ")}`);
      }
    }
  }

  if (analysis.discussionSummary) {
    lines.push("");
    lines.push(emoji ? "<b>💬 Что говорят люди</b>" : "<b>Что говорят люди</b>");
    lines.push(escapeHtml(analysis.discussionSummary));
  }

  if (analysis.tips.length > 0) {
    lines.push("");
    lines.push(
      emoji ? "<b>💡 Советы участников</b>" : "<b>Советы участников</b>",
    );
    for (const tip of analysis.tips) {
      const tipMsg = tip.messageRefs
        .map((r) => byRef.get(refKey(r)))
        .find((m): m is SourceMessage => Boolean(m));
      const linkSuffix =
        profile.format.includeSourceLinks && isSafeTelegramLink(tipMsg?.link)
          ? ` (<a href="${escapeHtml(tipMsg.link)}">источник</a>)`
          : "";
      lines.push(`• ${escapeHtml(tip.summary)}${linkSuffix}`);
    }
  }

  let output = lines.join("\n").trim();
  const limit = Math.max(300, Math.min(profile.format.maxChars, 3900));
  if (output.length > limit) {
    // Truncate safely on line boundary so HTML tags are never split mid-tag
    const truncatedLines: string[] = [];
    let len = 0;
    for (const line of lines) {
      if (len + line.length + 1 > limit - 20) break;
      truncatedLines.push(line);
      len += line.length + 1;
    }
    truncatedLines.push("…");
    output = truncatedLines.join("\n").trim();
  }
  return output;
}
