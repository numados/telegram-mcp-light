/** Rendering helpers for the Telegram Manager Bot menu and status summary. */

import type { InlineButton } from "./delivery.js";
import { escapeHtml } from "./formatter.js";
import { dateKeysUtc } from "./providers.js";
import { formatLocalDateTime, formatWindowsSummary } from "./schedule.js";
import type { MonitorStore } from "./state.js";
import type { MonitorProfile } from "./types.js";

export function mainMenuKeyboard(enabled: boolean): InlineButton[][] {
  return [
    [
      { text: "📊 Статус", callback_data: "cmd:status" },
      { text: enabled ? "⏸ Пауза" : "▶️ Запустить", callback_data: enabled ? "cmd:pause" : "cmd:resume" },
    ],
    [
      { text: "⏰ Расписание", callback_data: "cmd:schedule" },
      { text: "📝 Промпт", callback_data: "cmd:prompt" },
    ],
    [
      { text: "🎨 Формат", callback_data: "cmd:format" },
      { text: "🧠 Модель", callback_data: "cmd:model" },
    ],
    [
      { text: "👁 Предпросмотр", callback_data: "cmd:preview" },
      { text: "💰 Расходы", callback_data: "cmd:usage" },
    ],
    [
      { text: "📜 История", callback_data: "cmd:history" },
      { text: "↩️ Откат", callback_data: "cmd:undo" },
    ],
  ];
}

export function buildStatusText(
  store: MonitorStore,
  profile: MonitorProfile,
  nextAlarmAtMs: number | null,
  nowMs: number,
): string {
  const status = store.getRunStatus(profile.id, nextAlarmAtMs);
  const { dayKey, monthKey } = dateKeysUtc(nowMs);
  const usage = store.budget.getSummary(profile.id, dayKey, monthKey);
  const uncertain = store.delivery.hasUncertainOrSendingOutbox(profile.id, "live");

  const nextStr = nextAlarmAtMs
    ? formatLocalDateTime(profile.schedule.timezone, nextAlarmAtMs)
    : "не запланирован";
  const lastOk = status.lastSuccessAtMs
    ? formatLocalDateTime(profile.schedule.timezone, status.lastSuccessAtMs)
    : "ещё не было";

  const lines = [
    `<b>🤖 ${escapeHtml(profile.name)} Monitor (v${profile.version})</b>`,
    "",
    `Состояние: ${profile.enabled ? "🟢 активен" : "⏸ на паузе"}`,
    `⏰ Окна: ${escapeHtml(formatWindowsSummary(profile.schedule.windows))} (${escapeHtml(profile.schedule.timezone)})`,
    `🔄 Интервал: ${profile.schedule.intervalMinutes} мин · Ночь: ${profile.schedule.pausePolicy}`,
    `⏭ Следующий запуск: ${escapeHtml(nextStr)}`,
    `🧠 Модель: ${escapeHtml(profile.provider)}`,
    `📡 Источников: ${profile.sourceAliases.length}`,
    `✅ Последний успех: ${escapeHtml(lastOk)}`,
    `📨 Обработано: ${status.messagesProcessed} · Отправлено: ${status.notificationsSent}`,
    `💰 Сегодня: $${usage.dailyUsd.toFixed(4)} / Месяц: $${usage.monthlyUsd.toFixed(4)}`,
  ];
  if (status.lastError) {
    lines.push(`⚠️ Последняя ошибка: ${escapeHtml(status.lastError)}`);
  }
  if (uncertain) {
    lines.push(
      "🚨 Есть отправка с неясным исходом — автоматическая рассылка приостановлена до проверки. Откройте /resolve.",
    );
  }
  return lines.join("\n");
}
