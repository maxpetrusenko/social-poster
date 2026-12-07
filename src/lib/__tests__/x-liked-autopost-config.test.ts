import { describe, expect, it, vi } from "vitest";

import {
  isXLikedAutopostWorkerEnabled,
  readXLikedAutopostFetchCount,
  readXLikedAutopostBlackoutHours,
  readXLikedAutopostIntervalMinutes,
  readXLikedAutopostMaxPerDay,
  readXLikedAutopostLimit,
} from "../x-liked-autopost-config";

describe("X liked autopost config", () => {
  it("requires explicit publish mode for the background worker", () => {
    expect(
      isXLikedAutopostWorkerEnabled({
        X_LIKES_AUTOPUBLISH_ENABLED: "true",
      })
    ).toBe(false);

    expect(
      isXLikedAutopostWorkerEnabled({
        X_LIKES_AUTOPUBLISH_ENABLED: "true",
        X_LIKES_AUTOPUBLISH_MODE: "publish",
      })
    ).toBe(true);
  });

  it("clamps interval, limit, and fetch count", () => {
    const env = {
      X_LIKES_AUTOPUBLISH_INTERVAL_MINUTES: "0",
      X_LIKES_AUTOPUBLISH_LIMIT: "42",
      X_LIKES_AUTOPUBLISH_FETCH_COUNT: "10",
    };

    expect(readXLikedAutopostIntervalMinutes(env)).toBe(60);
    expect(readXLikedAutopostLimit(env)).toBe(10);
    expect(readXLikedAutopostFetchCount(env)).toBe(10);
  });

  it("defaults to one hourly import run", () => {
    expect(readXLikedAutopostIntervalMinutes({})).toBe(60);
    expect(readXLikedAutopostLimit({})).toBe(1);
    expect(readXLikedAutopostFetchCount({})).toBe(50);
  });

  it("reads the daily cap and blackout hours", () => {
    expect(readXLikedAutopostMaxPerDay({})).toBeNull();
    expect(readXLikedAutopostMaxPerDay({ X_LIKES_AUTOPUBLISH_MAX_PER_DAY: "2" })).toBe(2);
    expect(readXLikedAutopostBlackoutHours({})).toEqual([]);
    expect(readXLikedAutopostBlackoutHours({ X_LIKES_AUTOPUBLISH_BLACKOUT_HOURS: "11-13" })).toEqual([11, 12, 13]);
    expect(readXLikedAutopostBlackoutHours({ X_LIKES_AUTOPUBLISH_BLACKOUT_HOURS: "9, 15-16" })).toEqual([9, 15, 16]);
  });

  it("ignores invalid blackout parts instead of throwing", () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    expect(
      readXLikedAutopostBlackoutHours({ X_LIKES_AUTOPUBLISH_BLACKOUT_HOURS: "abc, 25, 13-11, 9-30, 14" })
    ).toEqual([14]);
    expect(warn).toHaveBeenCalledTimes(4);
    warn.mockRestore();
  });
});
