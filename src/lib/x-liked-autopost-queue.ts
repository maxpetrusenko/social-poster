import { getCronOccurrences } from "@/lib/dashboard/cron";
import {
  dateFromZonedParts,
  getScheduleCronTimeZone,
  getZonedDateParts,
} from "@/lib/timezone";

export const X_LIKED_AUTOPUBLISH_START_HOUR = 8;
export const X_LIKED_AUTOPUBLISH_END_HOUR = 20;
export const X_LIKED_AUTOPUBLISH_RECURRING_LOOKAHEAD_DAYS = 21;
/** Hard stop for the slot search: a full queue or a bad env must never spin forever. */
export const X_LIKED_AUTOPUBLISH_MAX_SLOT_DAYS_AHEAD = 30;

export class XLikedSlotUnavailableError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "XLikedSlotUnavailableError";
  }
}

/** Same format as the day key the caller uses for caps: YYYY-M-D in the queue time zone. */
export function xLikedDayKey(date: Date, timeZone: string) {
  const p = getZonedDateParts(date, timeZone);
  return `${p.year}-${p.month}-${p.day}`;
}

type SlotOptions = {
  now?: Date;
  existingSlots?: Date[];
  timeZone?: string;
  startHour?: number;
  endHour?: number;
  blockedHours?: number[];
  /** Search at most this many days past `now`; throws XLikedSlotUnavailableError beyond it. */
  maxDaysAhead?: number;
  /** True when a day (xLikedDayKey) is at its cap: its slots are skipped and the post rolls to the next day. */
  isDayFull?: (dayKey: string) => boolean;
};

type PublishTargetLike = {
  platform: { type: string };
  content: string;
};

type RecurringScheduleLike = {
  cron: string;
  enabled?: boolean | null;
  jobType?: string | null;
};

function slotKey(date: Date, timeZone: string) {
  const parts = getZonedDateParts(date, timeZone);
  return `${parts.year}-${parts.month}-${parts.day}:${parts.hour}`;
}

function addDays(parts: ReturnType<typeof getZonedDateParts>, days: number) {
  const utcNoon = new Date(Date.UTC(parts.year, parts.month - 1, parts.day + days, 12));
  return getZonedDateParts(utcNoon, "UTC");
}

function firstCandidateSlot(options: Required<Pick<SlotOptions, "now" | "timeZone" | "startHour" | "endHour">>) {
  const parts = getZonedDateParts(options.now, options.timeZone);
  let hour = options.startHour;
  let dayParts = parts;

  if (parts.hour < options.startHour) {
    hour = options.startHour;
  } else if (
    parts.hour < options.endHour ||
    (parts.hour === options.endHour && parts.minute === 0)
  ) {
    hour = parts.minute === 0 ? parts.hour : parts.hour + 1;
  } else {
    dayParts = addDays(parts, 1);
    hour = options.startHour;
  }

  if (hour > options.endHour) {
    dayParts = addDays(parts, 1);
    hour = options.startHour;
  }

  return dateFromZonedParts(
    {
      year: dayParts.year,
      month: dayParts.month,
      day: dayParts.day,
      hour,
      minute: 0,
    },
    options.timeZone
  );
}

function nextSlot(slot: Date, options: Required<Pick<SlotOptions, "timeZone" | "startHour" | "endHour">>) {
  const parts = getZonedDateParts(slot, options.timeZone);
  if (parts.hour < options.endHour) {
    return dateFromZonedParts(
      {
        year: parts.year,
        month: parts.month,
        day: parts.day,
        hour: parts.hour + 1,
        minute: 0,
      },
      options.timeZone
    );
  }

  const nextDay = addDays(parts, 1);
  return dateFromZonedParts(
    {
      year: nextDay.year,
      month: nextDay.month,
      day: nextDay.day,
      hour: options.startHour,
      minute: 0,
    },
    options.timeZone
  );
}

export function findNextXLikedAutopostSlot(options: SlotOptions = {}) {
  const normalized = {
    now: options.now ?? new Date(),
    timeZone: options.timeZone || "America/New_York",
    startHour: options.startHour ?? X_LIKED_AUTOPUBLISH_START_HOUR,
    endHour: options.endHour ?? X_LIKED_AUTOPUBLISH_END_HOUR,
  };
  const maxDays = options.maxDaysAhead ?? X_LIKED_AUTOPUBLISH_MAX_SLOT_DAYS_AHEAD;
  const occupied = new Set(
    (options.existingSlots ?? []).map((slot) => slotKey(slot, normalized.timeZone))
  );
  // Ignore garbage hours (NaN, out of range, non-integers) from the env.
  const blocked = new Set(
    (options.blockedHours ?? []).filter((h) => Number.isInteger(h) && h >= 0 && h <= 23)
  );
  let usable = 0;
  for (let h = normalized.startHour; h <= normalized.endHour; h += 1) if (!blocked.has(h)) usable += 1;
  if (usable === 0) {
    throw new XLikedSlotUnavailableError(
      `blackout hours cover the whole ${normalized.startHour}-${normalized.endHour} posting window`
    );
  }

  const deadline = normalized.now.getTime() + Math.max(1, maxDays) * 24 * 60 * 60 * 1000;
  let candidate = firstCandidateSlot(normalized);

  while (
    occupied.has(slotKey(candidate, normalized.timeZone)) ||
    blocked.has(getZonedDateParts(candidate, normalized.timeZone).hour) ||
    options.isDayFull?.(xLikedDayKey(candidate, normalized.timeZone))
  ) {
    candidate = nextSlot(candidate, normalized);
    if (candidate.getTime() > deadline) {
      throw new XLikedSlotUnavailableError(`no free liked-autopost slot within ${maxDays} days`);
    }
  }

  return candidate;
}

export function getXLikedRecurringScheduleSlots({
  schedules,
  now = new Date(),
  cronTimeZone = getScheduleCronTimeZone(),
  lookaheadDays = X_LIKED_AUTOPUBLISH_RECURRING_LOOKAHEAD_DAYS,
}: {
  schedules: RecurringScheduleLike[];
  now?: Date;
  cronTimeZone?: string;
  lookaheadDays?: number;
}) {
  const start = new Date(now.getTime() - 24 * 60 * 60 * 1000);
  const end = new Date(now.getTime() + lookaheadDays * 24 * 60 * 60 * 1000);

  return schedules.flatMap((schedule) => {
    if (schedule.enabled === false) return [];
    if (schedule.jobType === "reply_engine") return [];
    return getCronOccurrences(schedule.cron, start, end, 500, cronTimeZone);
  });
}

export function validateXLikedPublishTargets(targets: PublishTargetLike[]) {
  return targets
    .map((target) => ({
      platform: target.platform.type,
      reason: target.content.trim() ? null : "empty platform content",
    }))
    .filter((entry): entry is { platform: string; reason: string } =>
      Boolean(entry.reason)
    );
}
