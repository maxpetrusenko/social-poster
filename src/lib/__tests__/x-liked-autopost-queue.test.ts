import { describe, expect, it } from "vitest";

import {
  findNextXLikedAutopostSlot,
  getXLikedRecurringScheduleSlots,
  validateXLikedPublishTargets,
  XLikedSlotUnavailableError,
  xLikedDayKey,
} from "../x-liked-autopost-queue";

describe("X liked autopost queue", () => {
  const timeZone = "America/New_York";

  it("uses the next hourly slot inside the 8 AM to 8 PM window", () => {
    const slot = findNextXLikedAutopostSlot({
      now: new Date("2026-06-10T13:15:00.000Z"),
      timeZone,
    });

    expect(slot.toISOString()).toBe("2026-06-10T14:00:00.000Z");
  });

  it("skips blackout hours", () => {
    const slot = findNextXLikedAutopostSlot({
      now: new Date("2026-06-10T14:15:00.000Z"), // 10:15 ET -> next free hour is 11, blacked out until 14
      timeZone,
      blockedHours: [11, 12, 13],
    });

    expect(slot.toISOString()).toBe("2026-06-10T18:00:00.000Z");
  });

  it("overflows occupied slots to the next day after 8 PM", () => {
    const existingSlots = [
      new Date("2026-06-10T14:00:00.000Z"),
      new Date("2026-06-10T15:00:00.000Z"),
      new Date("2026-06-10T16:00:00.000Z"),
      new Date("2026-06-10T17:00:00.000Z"),
      new Date("2026-06-10T18:00:00.000Z"),
      new Date("2026-06-10T19:00:00.000Z"),
      new Date("2026-06-10T20:00:00.000Z"),
      new Date("2026-06-10T21:00:00.000Z"),
      new Date("2026-06-10T22:00:00.000Z"),
      new Date("2026-06-10T23:00:00.000Z"),
      new Date("2026-06-11T00:00:00.000Z"),
    ];

    const slot = findNextXLikedAutopostSlot({
      now: new Date("2026-06-10T13:30:00.000Z"),
      existingSlots,
      timeZone,
    });

    expect(slot.toISOString()).toBe("2026-06-11T12:00:00.000Z");
  });

  it("skips recurring scheduler slots when queueing liked posts", () => {
    const now = new Date("2026-06-11T14:30:00.000Z");
    const recurringSlots = getXLikedRecurringScheduleSlots({
      now,
      cronTimeZone: "UTC",
      lookaheadDays: 1,
      schedules: [
        { cron: "0 15 * * *", enabled: true, jobType: "image_post" },
        { cron: "0 17 * * *", enabled: true, jobType: "image_post" },
        { cron: "0 19 * * *", enabled: true, jobType: "text_post" },
      ],
    });

    const slot = findNextXLikedAutopostSlot({
      now,
      existingSlots: recurringSlots,
      timeZone,
    });

    expect(slot.toISOString()).toBe("2026-06-11T16:00:00.000Z");
  });

  it("rejects empty final platform content before queueing", () => {
    expect(
      validateXLikedPublishTargets([
        { platform: { type: "x" }, content: "usable" },
        { platform: { type: "linkedin_personal" }, content: "   " },
      ])
    ).toEqual([
      {
        platform: "linkedin_personal",
        reason: "empty platform content",
      },
    ]);
  });
});

describe("X liked autopost slot guards", () => {
  const timeZone = "America/New_York";
  const now = new Date("2026-06-10T13:15:00.000Z"); // 09:15 ET

  it("throws instead of looping when blackout hours cover the whole window", () => {
    expect(() =>
      findNextXLikedAutopostSlot({ now, timeZone, blockedHours: Array.from({ length: 24 }, (_, i) => i) })
    ).toThrow(XLikedSlotUnavailableError);
  });

  it("throws when no free slot exists within maxDaysAhead", () => {
    expect(() => findNextXLikedAutopostSlot({ now, timeZone, maxDaysAhead: 2, isDayFull: () => true })).toThrow(
      /within 2 days/
    );
  });

  it("rolls a capped day to the next day's first slot", () => {
    const slot = findNextXLikedAutopostSlot({
      now,
      timeZone,
      isDayFull: (day) => day === xLikedDayKey(now, timeZone),
    });
    expect(slot.toISOString()).toBe("2026-06-11T12:00:00.000Z"); // 08:00 ET next day
  });

  it("ignores out-of-range blocked hours", () => {
    const slot = findNextXLikedAutopostSlot({ now, timeZone, blockedHours: [Number.NaN, -1, 99] });
    expect(slot.toISOString()).toBe("2026-06-10T14:00:00.000Z");
  });
});
