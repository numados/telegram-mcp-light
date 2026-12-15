/**
 * Owner-only Telegram Manager Bot for the cloud monitor.
 *
 * Authenticates strictly by numeric owner Telegram ID in a private chat,
 * deduplicates update_id, presents menu + natural-language draft diffs with
 * single-use confirmation buttons, and sends previews only to the owner DM.
 */

import { buildStatusText, mainMenuKeyboard } from "./bot-views.js";
import type { BotApiClient, InlineButton } from "./delivery.js";
import { escapeHtml } from "./formatter.js";
import { dateKeysUtc } from "./providers.js";
import {
  formatLocalDateTime,
  formatWindowsSummary,
  listNextRuns,
  localDayStartMs,
} from "./schedule.js";
import { applyProfilePatch, proposeSettingsPatch } from "./settings.js";
import type { MonitorStore } from "./state.js";
import type { MonitorProfile, ProfilePatch, ProviderName } from "./types.js";

export interface TelegramUpdate {
  update_id: number;
  message?: {
    message_id: number;
    from?: { id: number };
    chat?: { id: number; type: string };
    text?: string;
  };
  callback_query?: {
    id: string;
    from?: { id: number };
    data?: string;
    message?: { chat?: { id: number; type: string } };
  };
}

export interface BotHandlerResult {
  authorized: boolean;
  duplicate: boolean;
  action: string;
  sendError?: string;
}

const DRAFT_TTL_MS = 15 * 60 * 1000;

function makeDraftId(nowMs: number): string {
  const rand = Math.floor(Math.random() * 1e9).toString(36);
  return `${nowMs.toString(36)}-${rand}`;
}

export async function handleTelegramUpdate(params: {
  store: MonitorStore;
  bot: BotApiClient;
  ownerId: number;
  profile: MonitorProfile;
  nextAlarmAtMs: number | null;
  update: TelegramUpdate;
  nowMs: number;
  onProfileSaved: (updated: MonitorProfile) => Promise<number | null>;
  onRunPreview: (profile: MonitorProfile) => Promise<string>;
  onResetSource?: (alias: string) => Promise<{ sourceVersion: string; scannedThrough: number }>;
}): Promise<BotHandlerResult> {
  const { store, bot, ownerId, update, nowMs } = params;
  let profile = params.profile;

  const fromId = update.message?.from?.id ?? update.callback_query?.from?.id;
  const chat = update.message?.chat ?? update.callback_query?.message?.chat;
  if (fromId !== ownerId || chat?.id !== ownerId || chat?.type !== "private") {
    return { authorized: false, duplicate: false, action: "rejected_unauthorized" };
  }

  if (!store.delivery.claimBotUpdate(update.update_id, nowMs)) {
    if (update.callback_query) {
      await bot.answerCallbackQuery(update.callback_query.id);
    }
    return { authorized: true, duplicate: true, action: "duplicate_ignored" };
  }

  let sendError: string | undefined;
  const sendOwner = async (text: string, keyboard?: InlineButton[][]) => {
    const outcome = await bot.sendMessage({
      chatId: ownerId,
      text,
      parseMode: "HTML",
      disableWebPagePreview: true,
      inlineKeyboard: keyboard,
    });
    if (!outcome.ok) {
      sendError =
        outcome.kind === "permanent"
          ? `${outcome.status}: ${outcome.description}`
          : `${outcome.kind}: ${outcome.description}`;
      console.error("bot.sendMessage failed:", sendError);
    }
    return outcome;
  };
  const reply = (action: string): BotHandlerResult =>
    sendError
      ? { authorized: true, duplicate: false, action, sendError }
      : { authorized: true, duplicate: false, action };

  const proposeAndSendDraft = async (
    patch: ProfilePatch,
    diffLines: string[],
    summary: string,
  ): Promise<BotHandlerResult> => {
    const draftId = makeDraftId(nowMs);
    store.delivery.createDraft({
      draftId,
      ownerId,
      monitorId: profile.id,
      baseVersion: profile.version,
      summary,
      patch,
      expiresAtMs: nowMs + DRAFT_TTL_MS,
      createdAtMs: nowMs,
    });
    const text = [
      "<b>⚙️ Предлагаемые изменения</b>",
      "",
      ...diffLines.map((l) => `• ${escapeHtml(l)}`),
      "",
      "Остальные настройки без изменений.",
    ].join("\n");
    await sendOwner(text, [
      [
        { text: "✅ Применить", callback_data: `apply:${draftId}` },
        { text: "❌ Отменить", callback_data: `cancel:${draftId}` },
      ],
    ]);
    return { authorized: true, duplicate: false, action: "draft_created" };
  };

  const executeCommand = async (cmd: string, arg: string): Promise<BotHandlerResult> => {
    switch (cmd) {
      case "start":
      case "menu":
      case "status": {
        const text = buildStatusText(store, profile, params.nextAlarmAtMs, nowMs);
        await sendOwner(text, mainMenuKeyboard(profile.enabled));
        return reply("status");
      }

      case "pause": {
        if (!profile.enabled) {
          await sendOwner("Мониторинг уже на паузе.", mainMenuKeyboard(false));
          return { authorized: true, duplicate: false, action: "already_paused" };
        }
        profile = store.saveProfileVersion(
          { ...profile, enabled: false },
          profile.version,
          "Paused via bot",
          new Date(nowMs).toISOString(),
        );
        await params.onProfileSaved(profile);
        await sendOwner("⏸ Мониторинг приостановлен. Фоновые опросы отключены.", mainMenuKeyboard(false));
        return { authorized: true, duplicate: false, action: "paused" };
      }

      case "resume": {
        if (profile.enabled) {
          await sendOwner("Мониторинг уже активен.", mainMenuKeyboard(true));
          return { authorized: true, duplicate: false, action: "already_active" };
        }
        const dayStartMs = localDayStartMs(profile.schedule.timezone, nowMs);
        const dayStartIso = new Date(dayStartMs).toISOString();
        profile = store.saveProfileVersion(
          { ...profile, enabled: true, resumeCutoffIso: dayStartIso },
          profile.version,
          "Resumed via bot (current-day cutoff)",
          new Date(nowMs).toISOString(),
        );
        const nextAlarm = await params.onProfileSaved(profile);
        const nextStr = nextAlarm
          ? formatLocalDateTime(profile.schedule.timezone, nextAlarm)
          : "не запланирован";
        const dayStartLocal = formatLocalDateTime(profile.schedule.timezone, dayStartMs);
        await sendOwner(
          `▶️ Мониторинг возобновлён.\nПропущенные сообщения берутся только за текущий день (с <b>${escapeHtml(dayStartLocal)}</b>).\nСледующий запуск: <b>${escapeHtml(nextStr)}</b>`,
          mainMenuKeyboard(true),
        );
        return { authorized: true, duplicate: false, action: "resumed" };
      }

      case "schedule": {
        if (!arg) {
          const runs = listNextRuns(profile.schedule, nowMs, 3).map((t) =>
            formatLocalDateTime(profile.schedule.timezone, t),
          );
          await sendOwner(
            [
              "<b>⏰ Текущее расписание</b>",
              `Окна: ${escapeHtml(formatWindowsSummary(profile.schedule.windows))}`,
              `Интервал: ${profile.schedule.intervalMinutes} мин`,
              `Часовой пояс: ${escapeHtml(profile.schedule.timezone)}`,
              `Ночные сообщения: ${profile.schedule.pausePolicy}`,
              `Ближайшие запуски: ${escapeHtml(runs.join(", "))}`,
              "",
              "Чтобы изменить, напишите текстом, например: «с 08:00 до 21:00 каждые 15 минут».",
            ].join("\n"),
          );
          return { authorized: true, duplicate: false, action: "schedule_view" };
        }
        const parsed = proposeSettingsPatch(arg, profile, nowMs);
        if (!parsed.ok) {
          await sendOwner(`⚠️ ${escapeHtml(parsed.reason)}`);
          return { authorized: true, duplicate: false, action: "schedule_rejected" };
        }
        return proposeAndSendDraft(parsed.patch, parsed.diffLines, parsed.summary);
      }

      case "prompt": {
        if (!arg) {
          await sendOwner(
            `<b>📝 Текущий промпт анализа</b>\n\n${escapeHtml(profile.analysisPrompt)}\n\nОтправьте <code>/prompt новый текст</code> для изменения.`,
          );
          return { authorized: true, duplicate: false, action: "prompt_view" };
        }
        return proposeAndSendDraft(
          { analysisPrompt: arg.slice(0, 2000) },
          [`Новый промпт анализа (${arg.slice(0, 120)}${arg.length > 120 ? "…" : ""})`],
          "Update analysis prompt",
        );
      }

      case "format": {
        if (!arg) {
          const f = profile.format;
          await sendOwner(
            [
              "<b>🎨 Настройки формата</b>",
              `Язык: ${f.language} · Макс. длина: ${f.maxChars}`,
              `Карты: ${f.includeGoogleMaps ? "вкл" : "выкл"} · Ссылки: ${f.includeSourceLinks ? "вкл" : "выкл"} · Эмодзи: ${f.includeEmoji ? "вкл" : "выкл"}`,
              `Инструкция: ${escapeHtml(f.customFormatPrompt)}`,
              "",
              "Напишите «убери эмодзи» или <code>/format новая инструкция</code>.",
            ].join("\n"),
          );
          return { authorized: true, duplicate: false, action: "format_view" };
        }
        const parsed = proposeSettingsPatch(arg, profile, nowMs);
        if (parsed.ok) {
          return proposeAndSendDraft(parsed.patch, parsed.diffLines, parsed.summary);
        }
        return proposeAndSendDraft(
          { format: { customFormatPrompt: arg.slice(0, 1500) } },
          [`Новая инструкция формата (${arg.slice(0, 120)}${arg.length > 120 ? "…" : ""})`],
          "Update format prompt",
        );
      }

      case "model": {
        const chosen = arg.trim().toLowerCase() as ProviderName | "";
        if (!chosen) {
          await sendOwner(
            `<b>🧠 Модель</b>\nТекущая: <b>${escapeHtml(profile.provider)}</b>\nДоступны: <code>/model glm</code>, <code>/model rules</code>, <code>/model deepseek</code> (требует бюджет > 0).`,
          );
          return { authorized: true, duplicate: false, action: "model_view" };
        }
        const parsed = proposeSettingsPatch(chosen, profile, nowMs);
        if (!parsed.ok) {
          await sendOwner(`⚠️ ${escapeHtml(parsed.reason)}`);
          return { authorized: true, duplicate: false, action: "model_rejected" };
        }
        return proposeAndSendDraft(parsed.patch, parsed.diffLines, parsed.summary);
      }

      case "preview": {
        const previewText = await params.onRunPreview(profile);
        await sendOwner(previewText);
        return { authorized: true, duplicate: false, action: "preview" };
      }

      case "history": {
        const versions = store.listProfileVersions(profile.id, 8);
        const lines = versions.map(
          (v) => `• <b>v${v.version}</b> — ${escapeHtml(v.changeSummary)} (${escapeHtml(v.createdAt.slice(0, 16))})`,
        );
        await sendOwner(`<b>📜 История настроек</b>\n\n${lines.join("\n")}`);
        return { authorized: true, duplicate: false, action: "history" };
      }

      case "undo": {
        const restored = store.restorePreviousVersion(profile.id, new Date(nowMs).toISOString());
        if (!restored) {
          await sendOwner("Нет предыдущей версии для отката.");
          return { authorized: true, duplicate: false, action: "undo_empty" };
        }
        await params.onProfileSaved(restored);
        await sendOwner(`↩️ Откат выполнен. Активна версия <b>v${restored.version}</b>.`);
        return { authorized: true, duplicate: false, action: "undo_done" };
      }

      case "usage": {
        const { dayKey, monthKey } = dateKeysUtc(nowMs);
        const u = store.budget.getSummary(profile.id, dayKey, monthKey);
        await sendOwner(
          [
            "<b>💰 Расходы и токены</b>",
            `Сегодня (${dayKey}): $${u.dailyUsd.toFixed(4)} / лимит $${profile.budget.dailyUsd.toFixed(2)}`,
            `Токены сегодня: in ${u.dailyInputTokens} / out ${u.dailyOutputTokens} (запросов: ${u.callsToday})`,
            `Месяц (${monthKey}): $${u.monthlyUsd.toFixed(4)} / лимит $${profile.budget.monthlyUsd.toFixed(2)}`,
          ].join("\n"),
        );
        return { authorized: true, duplicate: false, action: "usage" };
      }

      case "resolve": {
        const pending = store.delivery.listUncertainOrSendingOutbox(profile.id, "live");
        if (pending.length === 0) {
          await sendOwner("✅ Нет отправок с неясным исходом.");
          return { authorized: true, duplicate: false, action: "resolve_empty" };
        }
        const entry = pending[0]!;
        await sendOwner(
          [
            "<b>🚨 Неясный исход отправки</b>",
            `Ключ: <code>${escapeHtml(entry.idempotencyKey)}</code>`,
            `Причина: ${escapeHtml(entry.lastError ?? "таймаут")}`,
            "",
            "Проверьте приватный канал и выберите действие:",
          ].join("\n"),
          [
            [
              { text: "✅ Уже доставлено", callback_data: `outbox:sent:${entry.idempotencyKey}` },
              { text: "🔁 Повторить", callback_data: `outbox:retry:${entry.idempotencyKey}` },
            ],
            [{ text: "🗑 Отменить", callback_data: `outbox:cancel:${entry.idempotencyKey}` }],
          ],
        );
        return { authorized: true, duplicate: false, action: "resolve_prompted" };
      }

      case "reset_source": {
        const alias = arg.trim();
        if (!alias || !profile.sourceAliases.includes(alias)) {
          await sendOwner(
            `⚠️ Укажите разрешённый источник: ${escapeHtml(profile.sourceAliases.join(", "))}`,
          );
          return { authorized: true, duplicate: false, action: "reset_source_invalid" };
        }
        if (!params.onResetSource) {
          await sendOwner("⚠️ Сброс источника недоступен в этом режиме.");
          return { authorized: true, duplicate: false, action: "reset_source_unavailable" };
        }
        const reset = await params.onResetSource(alias);
        await sendOwner(
          `✅ Курсор источника <b>${escapeHtml(alias)}</b> сброшен на head (версия ${escapeHtml(reset.sourceVersion)}, ID ${reset.scannedThrough}).`,
        );
        return { authorized: true, duplicate: false, action: "reset_source_done" };
      }

      default: {
        await sendOwner("Неизвестная команда. Откройте меню командой /start.");
        return { authorized: true, duplicate: false, action: "unknown_command" };
      }
    }
  };

  if (update.callback_query) {
    const data = update.callback_query.data ?? "";
    await bot.answerCallbackQuery(update.callback_query.id);

    if (data.startsWith("cmd:")) {
      return executeCommand(data.slice(4), "");
    }
    if (data.startsWith("apply:")) {
      const draftId = data.slice(6);
      const draft = store.delivery.consumeDraft(draftId, ownerId, profile.version, nowMs);
      if (!draft) {
        await sendOwner("⚠️ Черновик устарел или уже использован. Отправьте запрос повторно.");
        return { authorized: true, duplicate: false, action: "draft_stale" };
      }
      const next = applyProfilePatch(profile, draft.patch);
      const saved = store.saveProfileVersion(
        next,
        profile.version,
        draft.summary,
        new Date(nowMs).toISOString(),
      );
      const nextAlarm = await params.onProfileSaved(saved);
      const nextStr = nextAlarm
        ? formatLocalDateTime(saved.schedule.timezone, nextAlarm)
        : "на паузе";
      await sendOwner(
        `✅ Изменения применены (v${saved.version}).\nСледующий запуск: <b>${escapeHtml(nextStr)}</b>`,
      );
      return { authorized: true, duplicate: false, action: "draft_applied" };
    }
    if (data.startsWith("cancel:")) {
      const draftId = data.slice(7);
      store.delivery.deleteDraft(draftId, ownerId);
      await sendOwner("❌ Изменения отменены.");
      return { authorized: true, duplicate: false, action: "draft_cancelled" };
    }
    if (data.startsWith("outbox:")) {
      const [, resolution, ...rest] = data.split(":");
      const key = rest.join(":");
      if (
        (resolution === "sent" || resolution === "retry" || resolution === "cancel") &&
        key &&
        store.delivery.resolveUncertainOutbox(key, resolution, nowMs)
      ) {
        const label =
          resolution === "sent"
            ? "отмечено как доставленное"
            : resolution === "retry"
              ? "поставлено на повторную отправку"
              : "отменено";
        await sendOwner(`✅ Сообщение ${label}. Автоматическая доставка разблокирована.`);
        return { authorized: true, duplicate: false, action: `outbox_${resolution}` };
      }
      await sendOwner("⚠️ Запись уже обработана или не найдена.");
      return { authorized: true, duplicate: false, action: "outbox_not_found" };
    }
    return { authorized: true, duplicate: false, action: "callback_ignored" };
  }

  const text = (update.message?.text ?? "").trim();
  if (!text) {
    return { authorized: true, duplicate: false, action: "empty_message" };
  }

  if (text.startsWith("/")) {
    const [rawCmd, ...rest] = text.slice(1).split(/\s+/);
    const cmd = (rawCmd ?? "").split("@")[0]!.toLowerCase();
    return executeCommand(cmd, rest.join(" ").trim());
  }

  // Free-form natural language instruction from owner
  const parsed = proposeSettingsPatch(text, profile, nowMs);
  if (!parsed.ok) {
    await sendOwner(`⚠️ ${escapeHtml(parsed.reason)}`);
    return { authorized: true, duplicate: false, action: "nl_rejected" };
  }
  return proposeAndSendDraft(parsed.patch, parsed.diffLines, parsed.summary);
}
