/**
 * Natural-language & structured settings patch proposal and validation.
 *
 * Security boundary: natural language can only propose changes to schedule,
 * format, prompts, pause state, or allowed model selection. It can NEVER modify
 * secrets, destination chat_id, source allowlist, or budget caps.
 */

import {
  formatLocalDateTime,
  formatWindowsSummary,
  listNextRuns,
  validateSchedule,
} from "./schedule.js";
import type {
  MonitorProfile,
  ProfilePatch,
  ProviderName,
  ScheduleConfig,
  TimeWindow,
} from "./types.js";

export interface SettingsProposal {
  ok: true;
  patch: ProfilePatch;
  diffLines: string[];
  summary: string;
}

export interface SettingsRejection {
  ok: false;
  reason: string;
}

export type SettingsParseResult = SettingsProposal | SettingsRejection;

const FORBIDDEN_RE =
  /бюджет|budget|лимит.*usd|токен|token|секрет|secret|chat_id|канал назначения|добав[а-яё]* источник/i;

function padHour(h: string, m?: string): string {
  const hour = Number(h);
  const min = m ? Number(m) : 0;
  return `${String(hour).padStart(2, "0")}:${String(min).padStart(2, "0")}`;
}

function extractWindows(text: string): TimeWindow[] | null {
  const windows: TimeWindow[] = [];
  // Matches: "с 8 до 22", "с 08:00 до 23:30", "08:00-22:00", "07:00–12:00"
  const re =
    /(?:с\s+)?(\d{1,2})(?::(\d{2}))?\s*(?:до|-|–|—)\s*(\d{1,2})(?::(\d{2}))?/gi;
  let match: RegExpExecArray | null;
  while ((match = re.exec(text)) !== null) {
    const h1 = Number(match[1]);
    const h2 = Number(match[3]);
    if (h1 > 23 || h2 > 24) continue;
    windows.push({
      from: padHour(match[1]!, match[2]),
      to: padHour(match[3]!, match[4]),
    });
  }
  return windows.length > 0 ? windows : null;
}

export function proposeSettingsPatch(
  rawText: string,
  current: MonitorProfile,
  nowMs: number,
): SettingsParseResult {
  const text = rawText.trim();
  if (!text) {
    return { ok: false, reason: "Пустой запрос. Опишите, что нужно изменить." };
  }
  if (FORBIDDEN_RE.test(text)) {
    return {
      ok: false,
      reason:
        "Бюджет, токены, список источников и канал назначения нельзя менять текстовой командой — это защищённые настройки.",
    };
  }

  const patch: ProfilePatch = {};
  const diffLines: string[] = [];

  // Schedule modifications
  const nextSchedule: ScheduleConfig = {
    ...current.schedule,
    windows: [...current.schedule.windows],
    daysOfWeek: [...current.schedule.daysOfWeek],
  };
  let scheduleChanged = false;

  const windows = extractWindows(text);
  if (windows) {
    nextSchedule.windows = windows;
    scheduleChanged = true;
    diffLines.push(
      `Расписание: ${formatWindowsSummary(current.schedule.windows)} → ${formatWindowsSummary(windows)}`,
    );
  }

  const intervalMatch = /(?:каждые|раз в|every)\s+(\d{1,3})\s*(?:мин|min)/i.exec(text);
  if (intervalMatch) {
    const mins = Number(intervalMatch[1]);
    nextSchedule.intervalMinutes = mins;
    scheduleChanged = true;
    diffLines.push(`Интервал: ${current.schedule.intervalMinutes} мин → ${mins} мин`);
  }

  if (/только по будням|по будням|пн[-–]пт/i.test(text)) {
    nextSchedule.daysOfWeek = [1, 2, 3, 4, 5];
    scheduleChanged = true;
    diffLines.push("Дни: Пн–Пт");
  } else if (/каждый день|ежедневно/i.test(text)) {
    nextSchedule.daysOfWeek = [1, 2, 3, 4, 5, 6, 7];
    scheduleChanged = true;
    diffLines.push("Дни: ежедневно");
  }

  if (/пропуска[а-яё]* ноч|игнорир[а-яё]* ноч/i.test(text)) {
    nextSchedule.pausePolicy = "skip";
    scheduleChanged = true;
    diffLines.push(`Ночные сообщения: ${current.schedule.pausePolicy} → skip`);
  } else if (/утренн[а-яё]* сводк|сводк[а-яё]* за ночь|digest/i.test(text)) {
    nextSchedule.pausePolicy = "digest";
    scheduleChanged = true;
    diffLines.push(`Ночные сообщения: ${current.schedule.pausePolicy} → digest`);
  }

  if (scheduleChanged) {
    try {
      validateSchedule(nextSchedule);
    } catch (err) {
      return {
        ok: false,
        reason: `Некорректное расписание: ${err instanceof Error ? err.message : String(err)}`,
      };
    }
    patch.schedule = nextSchedule;
    const nextRuns = listNextRuns(nextSchedule, nowMs, 3).map((t) =>
      formatLocalDateTime(nextSchedule.timezone, t),
    );
    if (nextRuns.length > 0) {
      diffLines.push(`Ближайшие запуски (${nextSchedule.timezone}): ${nextRuns.join(", ")}`);
    }
  }

  // Format modifications
  const fmt: NonNullable<ProfilePatch["format"]> = {};
  let fmtChanged = false;

  if (/убер[а-яё]* эмодзи|без эмодзи/i.test(text)) {
    fmt.includeEmoji = false;
    fmtChanged = true;
    diffLines.push("Эмодзи: вкл → выкл");
  } else if (/верн[а-яё]* эмодзи|добав[а-яё]* эмодзи|с эмодзи/i.test(text)) {
    fmt.includeEmoji = true;
    fmtChanged = true;
    diffLines.push("Эмодзи: выкл → вкл");
  }

  if (/добав[а-яё]* ссылк|с ссылк|включ[а-яё]* ссылк/i.test(text)) {
    fmt.includeSourceLinks = true;
    fmtChanged = true;
    diffLines.push("Ссылки на источник: вкл");
  } else if (/убер[а-яё]* ссылк|без ссыл/i.test(text)) {
    fmt.includeSourceLinks = false;
    fmtChanged = true;
    diffLines.push("Ссылки на источник: выкл");
  }

  if (/без карт|убер[а-яё]* карт/i.test(text)) {
    fmt.includeGoogleMaps = false;
    fmtChanged = true;
    diffLines.push("Карты (Google / Apple): выкл");
  } else if (/с картами|добав[а-яё]* карт/i.test(text)) {
    fmt.includeGoogleMaps = true;
    fmtChanged = true;
    diffLines.push("Карты (Google / Apple): вкл");
  }

  const maxCharsMatch = /(?:максимум|до|max)\s+(\d{3,4})\s*(?:символ|знак|char)/i.exec(text);
  if (maxCharsMatch) {
    const val = Number(maxCharsMatch[1]);
    if (val < 300 || val > 3900) {
      return { ok: false, reason: "Длина сообщения должна быть от 300 до 3900 символов." };
    }
    fmt.maxChars = val;
    fmtChanged = true;
    diffLines.push(`Макс. длина: ${current.format.maxChars} → ${val}`);
  }

  if (fmtChanged) {
    patch.format = fmt;
  }

  // Model selection
  let targetProvider: ProviderName | null = null;
  if (/\bglm\b/i.test(text)) targetProvider = "glm";
  else if (/\bdeepseek\b/i.test(text)) targetProvider = "deepseek";
  else if (/\brules\b|без\s+ai|только правила/i.test(text)) targetProvider = "rules";

  if (targetProvider && targetProvider !== current.provider) {
    if (
      targetProvider === "deepseek" &&
      (current.budget.dailyUsd <= 0 || current.budget.monthlyUsd <= 0)
    ) {
      return {
        ok: false,
        reason:
          "Нельзя переключить на DeepSeek при нулевом бюджете. Сначала согласуйте лимит расходов.",
      };
    }
    patch.provider = targetProvider;
    diffLines.push(`Модель: ${current.provider} → ${targetProvider}`);
  }

  if (diffLines.length === 0) {
    return {
      ok: false,
      reason:
        "Не удалось распознать конкретное изменение. Уточните часы (например: «с 08:00 до 22:00 каждые 15 минут»), формат или используйте команды /schedule, /prompt, /format, /model.",
    };
  }

  return {
    ok: true,
    patch,
    diffLines,
    summary: diffLines[0]!,
  };
}

export function applyProfilePatch(
  current: MonitorProfile,
  patch: ProfilePatch,
): MonitorProfile {
  const next: MonitorProfile = {
    ...current,
    enabled: patch.enabled ?? current.enabled,
    provider: patch.provider ?? current.provider,
    analysisPrompt: patch.analysisPrompt ?? current.analysisPrompt,
    schedule: patch.schedule ?? current.schedule,
    format: patch.format ? { ...current.format, ...patch.format } : current.format,
  };
  validateSchedule(next.schedule);
  return next;
}
