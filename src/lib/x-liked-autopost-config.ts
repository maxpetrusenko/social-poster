export type XLikedAutopostEnv = Record<string, string | undefined>;

export function isXLikedAutopostWorkerEnabled(env: XLikedAutopostEnv = process.env) {
  return (
    env.X_LIKES_AUTOPUBLISH_ENABLED === "true" &&
    env.X_LIKES_AUTOPUBLISH_MODE === "publish"
  );
}

export function readXLikedAutopostIntervalMinutes(env: XLikedAutopostEnv = process.env) {
  const minutes = Number(env.X_LIKES_AUTOPUBLISH_INTERVAL_MINUTES ?? 60);
  return Number.isFinite(minutes) && minutes > 0 ? minutes : 60;
}

export function readXLikedAutopostLimit(env: XLikedAutopostEnv = process.env) {
  const limit = Number(env.X_LIKES_AUTOPUBLISH_LIMIT ?? 1);
  return Number.isFinite(limit) && limit > 0 ? Math.min(10, Math.floor(limit)) : 1;
}

export function readXLikedAutopostFetchCount(env: XLikedAutopostEnv = process.env) {
  const count = Number(env.X_LIKES_AUTOPUBLISH_FETCH_COUNT ?? 50);
  if (!Number.isFinite(count) || count <= 0) return 50;
  return Math.min(100, Math.floor(count));
}

export function isXLikedAutopostLongPostEnabled(env: XLikedAutopostEnv = process.env) {
  // Long mode is the default; can be explicitly disabled with "false"
  return env.X_LIKES_AUTOPUBLISH_ALLOW_LONG_POSTS !== "false";
}

export function readXLikedAutopostLongPostLimit(env: XLikedAutopostEnv = process.env) {
  const limit = Number(env.X_LIKES_AUTOPUBLISH_LONG_POST_LIMIT ?? 2500);
  return Number.isFinite(limit) && limit > 0 ? Math.min(4000, Math.floor(limit)) : 2500;
}

/** Max liked-autopost posts per ET day. Unset or 0 = no cap. */
export function readXLikedAutopostMaxPerDay(env: XLikedAutopostEnv = process.env) {
  const max = Number(env.X_LIKES_AUTOPUBLISH_MAX_PER_DAY ?? 0);
  return Number.isFinite(max) && max > 0 ? Math.floor(max) : null;
}

/** ET hours with no liked-autopost slot, e.g. "11-13" or "11,12,13" (hour 11 = 11:00-11:59). Unset = none. */
export function readXLikedAutopostBlackoutHours(env: XLikedAutopostEnv = process.env) {
  const hours = new Set<number>();
  for (const part of (env.X_LIKES_AUTOPUBLISH_BLACKOUT_HOURS ?? "").split(",")) {
    const m = part.trim().match(/^(\d{1,2})(?:-(\d{1,2}))?$/);
    if (!m) continue;
    const from = Number(m[1]);
    const to = m[2] === undefined ? from : Number(m[2]);
    for (let h = from; h <= to && h <= 23; h++) hours.add(h);
  }
  return [...hours].sort((a, b) => a - b);
}
