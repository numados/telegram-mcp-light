import { describe, expect, it } from "vitest";
import {
  currentWindowBounds,
  formatLocalDateTime,
  isWithinWindow,
  listNextRuns,
  localDayStartMs,
  nextScheduledRun,
  validateSchedule,
} from "../src/schedule.js";
import type { ScheduleConfig } from "../src/types.js";
import { SYNTHETIC_SCENARIOS } from "./fixtures/synthetic-dialogs.js";

const UTC_PLUS_7_SCHEDULE: ScheduleConfig = {
  timezone: "Etc/GMT-7",
  intervalMinutes: 10,
  daysOfWeek: [1, 2, 3, 4, 5, 6, 7],
  windows: [{ from: "07:00", to: "22:00" }],
  pausePolicy: "skip",
};

describe("schedule validation", () => {
  it("rejects empty windows, overlapping windows, invalid timezone, or inverted range", () => {
    expect(() =>
      validateSchedule({ ...UTC_PLUS_7_SCHEDULE, windows: [] }),
    ).toThrow(/At least one/);
    expect(() =>
      validateSchedule({
        ...UTC_PLUS_7_SCHEDULE,
        windows: [
          { from: "07:00", to: "13:00" },
          { from: "12:30", to: "20:00" },
        ],
      }),
    ).toThrow(/Overlapping/);
    expect(() =>
      validateSchedule({
        ...UTC_PLUS_7_SCHEDULE,
        windows: [{ from: "22:00", to: "07:00" }],
      }),
    ).toThrow(/earlier than end/);
    expect(() =>
      validateSchedule({ ...UTC_PLUS_7_SCHEDULE, timezone: "Not/A_Zone" }),
    ).toThrow(/Invalid IANA/);
    expect(() =>
      validateSchedule({ ...UTC_PLUS_7_SCHEDULE, daysOfWeek: [] }),
    ).toThrow(/daysOfWeek/);
  });
});

describe("UTC+7 active hours and boundaries", () => {
  it("enforces [07:00, 22:00) strictly with 90 runs per day (07:00..21:50)", () => {
    // 2026-06-15 06:59 UTC+7 == 2026-06-14T23:59:00Z
    const at0659 = Date.parse("2026-06-14T23:59:00Z");
    const at0700 = Date.parse("2026-06-15T00:00:00Z");
    const at2150 = Date.parse("2026-06-15T14:50:00Z");
    const at2155 = Date.parse("2026-06-15T14:55:00Z");
    const at2200 = Date.parse("2026-06-15T15:00:00Z");

    expect(isWithinWindow(UTC_PLUS_7_SCHEDULE, at0659)).toBe(false);
    expect(isWithinWindow(UTC_PLUS_7_SCHEDULE, at0700)).toBe(true);
    expect(isWithinWindow(UTC_PLUS_7_SCHEDULE, at2150)).toBe(true);
    expect(isWithinWindow(UTC_PLUS_7_SCHEDULE, at2155)).toBe(true);
    expect(isWithinWindow(UTC_PLUS_7_SCHEDULE, at2200)).toBe(false);

    // Next run after 06:59 is 07:00
    expect(nextScheduledRun(UTC_PLUS_7_SCHEDULE, at0659)).toBe(at0700);
    // Next run after 21:50 is 07:00 NEXT day (no 22:00 run!)
    expect(nextScheduledRun(UTC_PLUS_7_SCHEDULE, at2150)).toBe(
      Date.parse("2026-06-16T00:00:00Z"),
    );

    // Count all runs on 2026-06-15: must be exactly 90 (07:00 .. 21:50)
    const runs = listNextRuns(UTC_PLUS_7_SCHEDULE, at0659, 91);
    expect(runs).toHaveLength(91);
    expect(formatLocalDateTime("Etc/GMT-7", runs[0]!)).toBe("2026-06-15 07:00");
    expect(formatLocalDateTime("Etc/GMT-7", runs[89]!)).toBe("2026-06-15 21:50");
    expect(formatLocalDateTime("Etc/GMT-7", runs[90]!)).toBe("2026-06-16 07:00");
  });

  it("supports split daytime windows with midday pause and weekday restrictions", () => {
    const split: ScheduleConfig = {
      timezone: "Etc/GMT-7",
      intervalMinutes: 15,
      daysOfWeek: [1, 2, 3, 4, 5], // Mon..Fri
      windows: [
        { from: "08:00", to: "12:00" },
        { from: "15:00", to: "20:00" },
      ],
      pausePolicy: "skip",
    };

    // Friday 2026-06-19 11:45 UTC+7 == 2026-06-19T04:45:00Z
    const fri1145 = Date.parse("2026-06-19T04:45:00Z");
    const nextAfter1145 = nextScheduledRun(split, fri1145)!;
    expect(formatLocalDateTime("Etc/GMT-7", nextAfter1145)).toBe("2026-06-19 15:00");

    // Friday 19:45 UTC+7 -> jumps over Saturday & Sunday to Monday 08:00
    const fri1945 = Date.parse("2026-06-19T12:45:00Z");
    const nextMon = nextScheduledRun(split, fri1945)!;
    expect(formatLocalDateTime("Etc/GMT-7", nextMon)).toBe("2026-06-22 08:00");
  });

  it("returns exact UTC bounds for the active window", () => {
    const at1400 = Date.parse("2026-06-15T07:00:00Z"); // 14:00 UTC+7
    const bounds = currentWindowBounds(UTC_PLUS_7_SCHEDULE, at1400);
    expect(bounds).toEqual({
      startMs: Date.parse("2026-06-15T00:00:00Z"),
      endMs: Date.parse("2026-06-15T15:00:00Z"),
    });
    expect(currentWindowBounds(UTC_PLUS_7_SCHEDULE, Date.parse("2026-06-15T15:00:00Z"))).toBeNull();

    // Local day start for 2026-06-15 02:30 UTC+7 (2026-06-14T19:30:00Z) is 2026-06-15 00:00 UTC+7 (2026-06-14T17:00:00Z)
    const dayStart = localDayStartMs("Etc/GMT-7", Date.parse("2026-06-14T19:30:00Z"));
    expect(new Date(dayStart).toISOString()).toBe("2026-06-14T17:00:00.000Z");
    expect(formatLocalDateTime("Etc/GMT-7", dayStart)).toBe("2026-06-15 00:00");
  });

  it("handles DST spring-forward gap and fall-back without duplicate local ticks", () => {
    const nySchedule: ScheduleConfig = {
      timezone: "America/New_York",
      intervalMinutes: 30,
      daysOfWeek: [7], // Sunday
      windows: [{ from: "01:00", to: "04:00" }],
      pausePolicy: "skip",
    };
    // 2026-03-08 is US spring-forward (02:00..02:59 skipped)
    const beforeSpring = Date.parse("2026-03-08T05:30:00Z"); // 00:30 EST
    const springRuns = listNextRuns(nySchedule, beforeSpring, 4).map((t) =>
      formatLocalDateTime("America/New_York", t),
    );
    expect(springRuns).toEqual([
      "2026-03-08 01:00",
      "2026-03-08 01:30",
      "2026-03-08 03:00",
      "2026-03-08 03:30",
    ]);

    // 2026-11-01 is US fall-back (01:00..01:59 repeated; must not fire twice)
    const beforeFall = Date.parse("2026-11-01T04:30:00Z"); // 00:30 EDT
    const fallRuns = listNextRuns(nySchedule, beforeFall, 6).map((t) =>
      formatLocalDateTime("America/New_York", t),
    );
    expect(fallRuns).toEqual([
      "2026-11-01 01:00",
      "2026-11-01 01:30",
      "2026-11-01 02:00",
      "2026-11-01 02:30",
      "2026-11-01 03:00",
      "2026-11-01 03:30",
    ]);
  });

  it("provides 30 synthetic scenarios matching active/off-hours expectations", () => {
    expect(SYNTHETIC_SCENARIOS).toHaveLength(30);
    for (const s of SYNTHETIC_SCENARIOS) {
      if (s.expectedOutcome === "off_hours_skip") {
        expect(isWithinWindow(UTC_PLUS_7_SCHEDULE, Date.parse(s.messages[0]!.dateIso!))).toBe(false);
      } else if (s.messages.length > 0 && s.messages[0]!.dateIso) {
        expect(isWithinWindow(UTC_PLUS_7_SCHEDULE, Date.parse(s.messages[0]!.dateIso))).toBe(true);
      }
    }
  });
});
