import fs from "node:fs";
import type { XAccountScope, XHistoryEntry, XPostKind } from "./types";

const STALE_SCHEDULED_SECONDS = 24 * 3600;
const NEAR_TERM_SECONDS = 24 * 3600;

function sqlString(value: string): string {
  return `'${value.replace(/'/g, "''")}'`;
}

export type SmmHistoryOptions = {
  /** Count scheduled/publishing rows of other posts. */
  includeScheduled: boolean;
  /** epoch seconds; scheduled rows older than now - 24h are stale and ignored. Defaults to sinceSeconds. */
  nowSeconds?: number;
  /** Publish phase: only scheduled rows due within the next 24h count. Schedule phase has no upper bound. */
  nearTermOnly?: boolean;
  /** Restrict to one workspace and one X account (platform id, account id or handle). */
  scope?: XAccountScope | null;
};

/** SQL for X posts in SMM's SQLite (posts + post_targets + platforms). All numbers are integers computed by the caller. */
export function buildSmmHistorySql(sinceSeconds: number, options: SmmHistoryOptions | boolean): string {
  const opts: SmmHistoryOptions = typeof options === "boolean" ? { includeScheduled: options } : options;
  const since = Math.floor(sinceSeconds);
  const now = Math.floor(opts.nowSeconds ?? since);
  const lower = Math.max(since, now - STALE_SCHEDULED_SECONDS);
  const upper = opts.nearTermOnly ? ` AND p.scheduled_at <= ${now + NEAR_TERM_SECONDS}` : "";
  const scheduled = opts.includeScheduled
    ? `OR (p.status IN ('scheduled','publishing') AND pt.status IN ('pending','publishing') AND p.scheduled_at >= ${lower}${upper})`
    : "";

  const scope = opts.scope;
  const filters: string[] = [];
  if (scope?.workspaceId) filters.push(`p.workspace_id = ${sqlString(scope.workspaceId)}`);
  const account: string[] = [];
  if (scope?.platformId) account.push(`pl.id = ${sqlString(scope.platformId)}`);
  if (scope?.accountId) account.push(`pl.account_id = ${sqlString(scope.accountId)}`);
  const handle = (scope?.handle ?? "").trim().replace(/^@/, "").toLowerCase();
  if (handle) account.push(`lower(ltrim(COALESCE(pl.handle, ''), '@')) = ${sqlString(handle)}`);
  if (account.length > 0) filters.push(`(${account.join(" OR ")})`);
  const scopeSql = filters.length > 0 ? `\n   AND ${filters.join("\n   AND ")}` : "";

  return `SELECT p.id AS post_id, p.content AS content, p.scheduled_at AS scheduled_at,
       p.published_at AS post_published_at, pt.status AS target_status, pt.published_at AS target_published_at,
       pt.platform_post_id AS platform_post_id
  FROM posts p
  JOIN post_targets pt ON pt.post_id = p.id
  JOIN platforms pl ON pl.id = pt.platform_id
 WHERE lower(pl.type) IN ('x','twitter')${scopeSql}
   AND (
     (pt.status = 'published' AND COALESCE(pt.published_at, p.published_at) >= ${since})
     ${scheduled}
   )`;
}

export type SmmHistoryRow = {
  post_id: string;
  content: string | null;
  scheduled_at: number | null;
  post_published_at: number | null;
  target_status: string;
  target_published_at: number | null;
  platform_post_id: string | null;
};

// SQLite stores timestamps as seconds (drizzle mode "timestamp"); tolerate milliseconds.
function toMs(value: number | null | undefined): number | null {
  if (value == null || !Number.isFinite(value)) return null;
  return value > 1e11 ? value : value * 1000;
}

export function smmRowsToHistory(rows: SmmHistoryRow[], excludePostId?: string | null): XHistoryEntry[] {
  const out: XHistoryEntry[] = [];
  for (const row of rows) {
    if (excludePostId && row.post_id === excludePostId) continue;
    const published = row.target_status === "published";
    const ts = published
      ? toMs(row.target_published_at) ?? toMs(row.post_published_at)
      : toMs(row.scheduled_at);
    if (ts == null || !row.content) continue;
    out.push({
      ts,
      kind: "original",
      text: row.content,
      status: published ? "published" : "scheduled",
      source: "smm",
      id: row.platform_post_id || row.post_id,
    });
  }
  return out;
}

const KINDS: XPostKind[] = ["original", "reply", "quote"];

/** Hermes ledger: one JSON object per line {ts, kind, text, url?, lane?, id?}. Missing file is empty history. */
export function readLedgerHistory(filePath: string | undefined, sinceMs: number): XHistoryEntry[] {
  if (!filePath) return [];
  let raw: string;
  try {
    raw = fs.readFileSync(filePath, "utf8");
  } catch {
    return [];
  }
  const out: XHistoryEntry[] = [];
  for (const line of raw.split("\n")) {
    if (!line.trim()) continue;
    try {
      const row = JSON.parse(line) as Record<string, unknown>;
      const ts = Date.parse(String(row.ts ?? ""));
      const kind = row.kind as XPostKind;
      if (!Number.isFinite(ts) || ts < sinceMs || !KINDS.includes(kind) || typeof row.text !== "string") continue;
      out.push({
        ts,
        kind,
        text: row.text,
        status: "published",
        source: "ledger",
        id: typeof row.url === "string" ? row.url : typeof row.id === "string" ? row.id : null,
        author: typeof row.author === "string" ? row.author : null,
      });
    } catch {
      // damaged line: skip, the ledger is append-only and best effort
    }
  }
  return out;
}
