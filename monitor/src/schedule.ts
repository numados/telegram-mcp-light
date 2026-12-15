/**
 * Single owner of working-hours schedule evaluation, validation, and next-alarm
 * calculation in IANA timezones (zero external dependencies, O(windows) CPU).
 */

import type { ScheduleConfig, TimeWindow } from "./types.js";

const TIME_RE = /^([01]\d|2[0-4]):([0-5]\d)$/;
const WEEKDAY_MAP: Record<string, number> = {
  Mon: 1,
  Tue: 2,
  Wed: 3,
  Thu: 4,
  Fri: 5,
  Sat: 6,
  Sun: 7,
};

interface LocalParts {
  year: number;
  month: number;
  day: number;
  weekday: number; // 1 = Mon .. 7 = Sun
  hour: number;
  minute: number;
}

const formatterCache = new Map<string, Intl.DateTimeFormat>();

function getFormatter(timezone: string): Intl.DateTimeFormat {
  let fmt = formatterCache.get(timezone);
  if (!fmt) {
    fmt = new Intl.DateTimeFormat("en-GB", {
      timeZone: timezone,
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      weekday: "short",
      hour: "2-digit",
      minute: "2-digit",
      hourCycle: "h23",
    });
    formatterCache.set(timezone, fmt);
  }
  return fmt;
}

export function isValidTimezone(timezone: string): boolean {
  if (!timezone || typeof timezone !== "string") return false;
  try {
    getFormatter(timezone);
    return true;
  } catch {
    return false;
  }
}

export function parseTimeToMinutes(value: string): number | null {
  const match = TIME_RE.exec(value.trim());
  if (!match) return null;
  const hour = Number(match[1]);
  const minute = Number(match[2]);
  if (hour === 24 && minute !== 0) return null;
  return hour * 60 + minute;
}

export function formatMinutes(totalMinutes: number): string {
  const h = Math.floor(totalMinutes / 60);
  const m = totalMinutes % 60;
  return `${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}`;
}

export function getLocalParts(timezone: string, utcMs: number): LocalParts {
  const parts = getFormatter(timezone).formatToParts(new Date(utcMs));
  let year = 0;
  let month = 0;
  let day = 0;
  let weekday = 1;
  let hour = 0;
  let minute = 0;
  for (const part of parts) {
    if (part.type === "year") year = Number(part.value);
    else if (part.type === "month") month = Number(part.value);
    else if (part.type === "day") day = Number(part.value);
    else if (part.type === "weekday") weekday = WEEKDAY_MAP[part.value] ?? 1;
    else if (part.type === "hour") hour = Number(part.value) % 24;
    else if (part.type === "minute") minute = Number(part.value);
  }
  return { year, month, day, weekday, hour, minute };
}

/**
 * Convert a local wall-clock time to UTC epoch ms in O(1).
 * Returns null if the local time does not exist (DST spring-forward gap).
 * On DST fall-back ambiguity, returns the earlier (first) UTC occurrence.
 */
export function localToUtcMs(
  timezone: string,
  year: number,
  month: number,
  day: number,
  hour: number,
  minute: number,
): number | null {
  const targetAsUtc = Date.UTC(year, month - 1, day, hour, minute, 0, 0);
  const p1 = getLocalParts(timezone, targetAsUtc);
  const offset1 =
    Date.UTC(p1.year, p1.month - 1, p1.day, p1.hour, p1.minute) - targetAsUtc;
  let candidate = targetAsUtc - offset1;

  // Refine once across possible DST transition boundary
  let p2 = getLocalParts(timezone, candidate);
  if (
    p2.year !== year ||
    p2.month !== month ||
    p2.day !== day ||
    p2.hour !== hour ||
    p2.minute !== minute
  ) {
    const offset2 =
      Date.UTC(p2.year, p2.month - 1, p2.day, p2.hour, p2.minute) - candidate;
    candidate = targetAsUtc - offset2;
    p2 = getLocalParts(timezone, candidate);
    if (
      p2.year !== year ||
      p2.month !== month ||
      p2.day !== day ||
      p2.hour !== hour ||
      p2.minute !== minute
    ) {
      // Non-existent local time (DST gap)
      return null;
    }
  }

  // On DST fall-back, prefer the first occurrence (60 minutes earlier) if identical wall clock
  const earlier = candidate - 3_600_000;
  const pe = getLocalParts(timezone, earlier);
  if (
    pe.year === year &&
    pe.month === month &&
    pe.day === day &&
    pe.hour === hour &&
    pe.minute === minute
  ) {
    return earlier;
  }

  return candidate;
}

function addCalendarDays(
  year: number,
  month: number,
  day: number,
  deltaDays: number,
): { year: number; month: number; day: number } {
  const d = new Date(Date.UTC(year, month - 1, day + deltaDays, 12, 0, 0));
  return {
    year: d.getUTCFullYear(),
    month: d.getUTCMonth() + 1,
    day: d.getUTCDate(),
  };
}

function calendarWeekday(year: number, month: number, day: number): number {
  const dow = new Date(Date.UTC(year, month - 1, day, 12, 0, 0)).getUTCDay();
  return dow === 0 ? 7 : dow;
}

export interface ParsedWindow {
  fromMin: number;
  toMin: number;
}

/**
 * Validate schedule strictly. Never falls back to 24/7 on empty or malformed input.
 */
export function validateSchedule(schedule: ScheduleConfig): ParsedWindow[] {
  if (!isValidTimezone(schedule.timezone)) {
    throw new Error(`Invalid IANA timezone: ${schedule.timezone}`);
  }
  if (
    !Number.isInteger(schedule.intervalMinutes) ||
    schedule.intervalMinutes < 1 ||
    schedule.intervalMinutes > 720
  ) {
    throw new Error("intervalMinutes must be an integer between 1 and 720.");
  }
  if (!Array.isArray(schedule.daysOfWeek) || schedule.daysOfWeek.length === 0) {
    throw new Error("daysOfWeek must contain at least one ISO weekday (1..7).");
  }
  for (const d of schedule.daysOfWeek) {
    if (!Number.isInteger(d) || d < 1 || d > 7) {
      throw new Error(`Invalid weekday in daysOfWeek: ${String(d)}`);
    }
  }
  if (schedule.pausePolicy !== "skip" && schedule.pausePolicy !== "digest") {
    throw new Error(`Invalid pausePolicy: ${String(schedule.pausePolicy)}`);
  }
  if (!Array.isArray(schedule.windows) || schedule.windows.length === 0) {
    throw new Error("At least one active time window is required.");
  }

  const parsed: ParsedWindow[] = [];
  for (const w of schedule.windows) {
    const fromMin = parseTimeToMinutes(w.from);
    const toMin = parseTimeToMinutes(w.to);
    if (fromMin === null || toMin === null) {
      throw new Error(`Invalid time window format: ${w.from}-${w.to}`);
    }
    if (fromMin >= toMin) {
      throw new Error(
        `Window start must be earlier than end (${w.from}-${w.to}); split overnight spans across days.`,
      );
    }
    parsed.push({ fromMin, toMin });
  }

  parsed.sort((a, b) => a.fromMin - b.fromMin);
  for (let i = 1; i < parsed.length; i++) {
    const prev = parsed[i - 1]!;
    const curr = parsed[i]!;
    if (curr.fromMin < prev.toMin) {
      throw new Error(
        `Overlapping active windows: ${formatMinutes(prev.fromMin)}-${formatMinutes(prev.toMin)} and ${formatMinutes(curr.fromMin)}-${formatMinutes(curr.toMin)}`,
      );
    }
  }
  return parsed;
}

/** True iff utcMs falls inside an active day and [from, to) window. */
export function isWithinWindow(schedule: ScheduleConfig, utcMs: number): boolean {
  const windows = validateSchedule(schedule);
  const local = getLocalParts(schedule.timezone, utcMs);
  if (!schedule.daysOfWeek.includes(local.weekday)) {
    return false;
  }
  const localMin = local.hour * 60 + local.minute;
  return windows.some((w) => localMin >= w.fromMin && localMin < w.toMin);
}

/** Return UTC bounds [startMs, endMs) of the active window containing utcMs, or null. */
export function currentWindowBounds(
  schedule: ScheduleConfig,
  utcMs: number,
): { startMs: number; endMs: number } | null {
  const windows = validateSchedule(schedule);
  const local = getLocalParts(schedule.timezone, utcMs);
  if (!schedule.daysOfWeek.includes(local.weekday)) {
    return null;
  }
  const localMin = local.hour * 60 + local.minute;
  const active = windows.find((w) => localMin >= w.fromMin && localMin < w.toMin);
  if (!active) return null;

  const startMs = resolveWindowBoundary(
    schedule.timezone,
    local.year,
    local.month,
    local.day,
    active.fromMin,
  );
  const endMs = resolveWindowBoundary(
    schedule.timezone,
    local.year,
    local.month,
    local.day,
    active.toMin,
  );
  if (startMs === null || endMs === null) return null;
  return { startMs, endMs };
}

function resolveWindowBoundary(
  timezone: string,
  year: number,
  month: number,
  day: number,
  minutes: number,
): number | null {
  if (minutes === 1440) {
    const next = addCalendarDays(year, month, day, 1);
    return localToUtcMs(timezone, next.year, next.month, next.day, 0, 0);
  }
  const h = Math.floor(minutes / 60);
  const m = minutes % 60;
  const direct = localToUtcMs(timezone, year, month, day, h, m);
  if (direct !== null) return direct;
  // If boundary falls inside a DST spring-forward gap, advance to next valid minute
  for (let probe = minutes + 1; probe < 1440; probe++) {
    const resolved = localToUtcMs(
      timezone,
      year,
      month,
      day,
      Math.floor(probe / 60),
      probe % 60,
    );
    if (resolved !== null) return resolved;
  }
  return null;
}

/**
 * Compute the next scheduled UTC timestamp strictly after `afterMs`
 * (or >= `afterMs` when `inclusive` is true).
 *
 * Slots within a window [fromMin, toMin) are aligned to:
 *   fromMin, fromMin + interval, fromMin + 2*interval, ... < toMin
 *
 * Skips DST non-existent local times and never fires twice on DST fall-back.
 */
export function nextScheduledRun(
  schedule: ScheduleConfig,
  afterMs: number,
  options?: { inclusive?: boolean },
): number | null {
  const windows = validateSchedule(schedule);
  const inclusive = options?.inclusive ?? false;
  const minUtcMs = inclusive ? afterMs : afterMs + 1;
  const localNow = getLocalParts(schedule.timezone, minUtcMs);
  const activeDays = new Set(schedule.daysOfWeek);

  // Search up to 14 local calendar days to cover any weekday pattern and DST edge
  for (let dayOffset = 0; dayOffset < 14; dayOffset++) {
    const cal = addCalendarDays(
      localNow.year,
      localNow.month,
      localNow.day,
      dayOffset,
    );
    const dow = calendarWeekday(cal.year, cal.month, cal.day);
    if (!activeDays.has(dow)) continue;

    for (const w of windows) {
      let startStep = 0;
      if (dayOffset === 0) {
        const nowMin = localNow.hour * 60 + localNow.minute;
        if (nowMin >= w.toMin) continue;
        if (nowMin > w.fromMin) {
          startStep = Math.floor((nowMin - w.fromMin) / schedule.intervalMinutes);
        }
      }

      for (
        let minute = w.fromMin + startStep * schedule.intervalMinutes;
        minute < w.toMin;
        minute += schedule.intervalMinutes
      ) {
        const utc = localToUtcMs(
          schedule.timezone,
          cal.year,
          cal.month,
          cal.day,
          Math.floor(minute / 60),
          minute % 60,
        );
        if (utc === null) continue; // DST gap
        if (utc >= minUtcMs) {
          return utc;
        }
      }
    }
  }
  return null;
}

/** Return the next `count` scheduled run timestamps for previewing schedule changes. */
export function listNextRuns(
  schedule: ScheduleConfig,
  afterMs: number,
  count: number,
): number[] {
  const runs: number[] = [];
  let cursor = afterMs;
  for (let i = 0; i < count; i++) {
    const next = nextScheduledRun(schedule, cursor);
    if (next === null) break;
    runs.push(next);
    cursor = next;
  }
  return runs;
}

/**
 * Return the UTC epoch ms corresponding to 00:00 on the local calendar date of
 * `utcMs` in `timezone` (DST-safe).
 */
export function localDayStartMs(timezone: string, utcMs: number): number {
  if (!isValidTimezone(timezone)) {
    throw new Error(`Invalid IANA timezone: ${timezone}`);
  }
  const local = getLocalParts(timezone, utcMs);
  const boundary = resolveWindowBoundary(
    timezone,
    local.year,
    local.month,
    local.day,
    0,
  );
  if (boundary === null) {
    throw new Error(`Could not resolve local day start for ${timezone}`);
  }
  return boundary;
}

/** Format a UTC epoch ms in the schedule's local timezone as "YYYY-MM-DD HH:MM". */
export function formatLocalDateTime(timezone: string, utcMs: number): string {
  const p = getLocalParts(timezone, utcMs);
  return `${p.year}-${String(p.month).padStart(2, "0")}-${String(p.day).padStart(2, "0")} ${String(p.hour).padStart(2, "0")}:${String(p.minute).padStart(2, "0")}`;
}

/** Format a UTC epoch ms as "HH:MM" in the schedule's local timezone. */
export function formatLocalTime(timezone: string, utcMs: number): string {
  const p = getLocalParts(timezone, utcMs);
  return `${String(p.hour).padStart(2, "0")}:${String(p.minute).padStart(2, "0")}`;
}

export function formatWindowsSummary(windows: TimeWindow[]): string {
  return windows.map((w) => `${w.from}–${w.to}`).join(", ");
}
