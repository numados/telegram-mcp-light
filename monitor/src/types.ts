/**
 * Core domain contracts for the Telegram cloud monitor.
 *
 * Single owner of configuration, Render wire format, analysis outputs,
 * delivery outbox records, and Cloudflare Worker environment bindings.
 */

export type MonitorMode = "live" | "dry_run";
export type PausePolicy = "skip" | "digest";
export type ProviderName = "glm" | "deepseek" | "rules";
export type EventStatus = "active" | "updated" | "resolved";
export type OutboxStatus =
  | "pending"
  | "sending"
  | "sent"
  | "retry"
  | "failed"
  | "uncertain";

export interface TimeWindow {
  /** Local start time inclusive, "HH:MM" (00:00..23:59). */
  from: string;
  /** Local end time exclusive, "HH:MM" (00:01..24:00). */
  to: string;
}

export interface ScheduleConfig {
  /** IANA timezone identifier, e.g. "UTC" or "Europe/Berlin". */
  timezone: string;
  /** Poll step in minutes (e.g. 5, 10, 15, 30, 60). */
  intervalMinutes: number;
  /** ISO weekdays: 1 = Monday .. 7 = Sunday. */
  daysOfWeek: number[];
  /** Non-overlapping local active windows [from, to). */
  windows: TimeWindow[];
  /** Behavior for messages posted outside active windows. */
  pausePolicy: PausePolicy;
}

export interface BudgetConfig {
  dailyUsd: number;
  monthlyUsd: number;
}

export interface FormatConfig {
  language: "ru" | "en";
  maxChars: number;
  includeGoogleMaps: boolean;
  includeSourceLinks: boolean;
  includeEmoji: boolean;
  separateTips: boolean;
  customFormatPrompt: string;
}

export interface MonitorProfile {
  id: string;
  name: string;
  version: number;
  enabled: boolean;
  sourceAliases: string[];
  destinationChatId: number;
  provider: ProviderName;
  analysisPrompt: string;
  schedule: ScheduleConfig;
  format: FormatConfig;
  budget: BudgetConfig;
  /** Optional UTC ISO floor set on /resume so only messages from the current local day are processed. */
  resumeCutoffIso?: string | null;
  updatedAt: string;
}

export interface LocationInfo {
  latitude: number;
  longitude: number;
  venue_name?: string;
  venue_address?: string;
  live_period?: number;
  live_expiry?: string | null;
}

export interface MediaInfo {
  kind: string;
  filename?: string;
  mime_type?: string;
  size?: number;
  width?: number;
  height?: number;
  duration_seconds?: number;
  grouped_id?: string;
}

export interface MonitorReplySummary {
  message_id: number;
  text: string;
  date: string | null;
  topic_id: number | null;
  media?: MediaInfo;
  location?: LocationInfo;
}

/** Wire item returned by Render POST /monitor/changes (sender-redacted). */
export interface MonitorWireMessage extends MonitorReplySummary {
  reply_to_message_id?: number;
  reply?: MonitorReplySummary;
  link?: string;
  truncated?: boolean;
}

export interface MonitorPageResponse {
  alias: string;
  source_version: string;
  mode: "head" | "changes";
  items: MonitorWireMessage[];
  scanned_through: number;
  has_more: boolean;
  skipped_count: number;
}

/** Normalized item tagged with its source alias inside the monitor. */
export interface SourceMessage {
  source: string;
  messageId: number;
  dateIso: string | null;
  text: string;
  topicId: number | null;
  media?: MediaInfo;
  location?: LocationInfo;
  replyToMessageId?: number;
  reply?: MonitorReplySummary;
  link?: string;
  truncated?: boolean;
}

export interface MessageRef {
  source: string;
  messageId: number;
}

export interface AnalysisEventProposal {
  action: "new_event" | "update_event" | "resolve_event";
  /** Stable slug for deduplication/updates across polls (e.g. "north-bridge"). */
  eventKey: string;
  area: string;
  summary: string;
  messageRefs: MessageRef[];
  locationRef?: MessageRef;
}

export interface AnalysisTipProposal {
  summary: string;
  messageRefs: MessageRef[];
}

export interface TokenUsage {
  provider: ProviderName;
  model: string;
  inputTokens: number;
  outputTokens: number;
  estimatedUsd: number;
}

export interface AnalysisResult {
  noop: boolean;
  events: AnalysisEventProposal[];
  tips: AnalysisTipProposal[];
  discussionSummary?: string;
  usage?: TokenUsage;
}

export interface EventRecord {
  monitorId: string;
  mode: MonitorMode;
  eventKey: string;
  version: number;
  status: EventStatus;
  area: string;
  summary: string;
  firstSeenIso: string;
  lastSeenIso: string;
  latitude: number | null;
  longitude: number | null;
  sourceLink: string | null;
  sourceRefsJson: string;
}

export interface OutboxEntry {
  idempotencyKey: string;
  monitorId: string;
  mode: MonitorMode;
  profileVersion: number;
  destinationChatId: number;
  payloadText: string;
  status: OutboxStatus;
  telegramMessageId: number | null;
  retryAfterMs: number | null;
  attempts: number;
  lastError: string | null;
  createdAtMs: number;
  updatedAtMs: number;
}

export interface ProfilePatch {
  enabled?: boolean;
  provider?: ProviderName;
  analysisPrompt?: string;
  schedule?: ScheduleConfig;
  format?: Partial<FormatConfig>;
}

export interface DraftChange {
  draftId: string;
  ownerId: number;
  monitorId: string;
  baseVersion: number;
  summary: string;
  patch: ProfilePatch;
  expiresAtMs: number;
  createdAtMs: number;
}

export interface RunStatusSnapshot {
  monitorId: string;
  lastRunAtMs: number | null;
  lastSuccessAtMs: number | null;
  lastError: string | null;
  nextAlarmAtMs: number | null;
  messagesProcessed: number;
  notificationsSent: number;
}

export interface SourceReader {
  readHead(alias: string): Promise<MonitorPageResponse>;
  readChanges(params: {
    alias: string;
    afterId: number;
    limit: number;
    expectedSourceVersion?: string;
    sinceIso?: string;
  }): Promise<MonitorPageResponse>;
  ackRead?(params: {
    alias: string;
    maxId: number;
    expectedSourceVersion?: string;
  }): Promise<void>;
}

export interface MonitorEnv {
  MONITOR_OWNER: DurableObjectNamespace;
  MONITOR_RENDER_URL: string;
  MONITOR_SOURCE_ALIASES: string;
  MONITOR_NAME?: string;
  MONITOR_TIMEZONE?: string;
  MONITOR_READER_TOKEN?: string;
  OWNER_TELEGRAM_ID?: string;
  DESTINATION_CHANNEL_ID?: string;
  TELEGRAM_BOT_TOKEN?: string;
  TELEGRAM_WEBHOOK_SECRET?: string;
  GLM_API_KEY?: string;
  GLM_BASE_URL?: string;
  GLM_MODEL?: string;
  DEEPSEEK_API_KEY?: string;
  DEEPSEEK_BASE_URL?: string;
  DEEPSEEK_MODEL?: string;
  DEEPSEEK_REASONING_EFFORT?: string;
  MONITOR_DAILY_BUDGET_USD?: string;
  MONITOR_MONTHLY_BUDGET_USD?: string;
  /** When "true", acknowledges processed messages as read on Render (requires MCP_MONITOR_MARK_READ=1). */
  MONITOR_MARK_READ?: string;
  /** Must be explicitly "true" before any real messages are sent to an external AI provider. */
  AI_DATA_CONSENT?: string;
}

export const DEFAULT_ANALYSIS_PROMPT = [
  "Анализируй новые сообщения вместе с контекстом обсуждения.",
  "Отдельно выделяй: 1) подтверждённые важные события, их обновления и завершение; 2) практические советы участников.",
  "Игнорируй рекламу, спам, приветствия и неподтверждённые вопросы без ответа.",
  "Объединяй повторы из разных чатов в одно событие. Не придумывай координаты и ссылки.",
  "Если значимых изменений нет, верни noop=true.",
].join("\n");

export const DEFAULT_FORMAT_PROMPT = [
  "Пиши кратко на русском языке, с локальным временем.",
  "Разделяй события и советы участников. Не добавляй пустые разделы и таблицы.",
].join("\n");

export function createDefaultProfile(
  destinationChatId: number,
  sourceAliases: string[],
  nowIso: string = new Date().toISOString(),
  options?: { id?: string; name?: string; timezone?: string },
): MonitorProfile {
  return {
    id: options?.id ?? "default",
    name: options?.name ?? "Monitor",
    version: 1,
    enabled: false,
    sourceAliases,
    destinationChatId,
    provider: "glm",
    analysisPrompt: DEFAULT_ANALYSIS_PROMPT,
    schedule: {
      timezone: options?.timezone ?? "UTC",
      intervalMinutes: 10,
      daysOfWeek: [1, 2, 3, 4, 5, 6, 7],
      windows: [{ from: "07:00", to: "22:00" }],
      pausePolicy: "skip",
    },
    format: {
      language: "ru",
      maxChars: 1500,
      includeGoogleMaps: true,
      includeSourceLinks: true,
      includeEmoji: true,
      separateTips: true,
      customFormatPrompt: DEFAULT_FORMAT_PROMPT,
    },
    budget: {
      dailyUsd: 0,
      monthlyUsd: 0,
    },
    updatedAt: nowIso,
  };
}
