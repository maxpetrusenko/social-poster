import fs from "node:fs";
import type { XAccountScope, XHistoryEntry, XPostKind } from "./types";

const STALE_SCHEDULED_SECONDS = 24 * 3600;
// 26h, not 24h: a US DST fall-back day is 25h long and must still be covered.
const NEAR_TERM_SECONDS = 26 * 3600;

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
  /** Every spelling of the account (config.handle + handle_aliases, normalized). Overrides scope.handle in the handle filter. */
  handles?: string[];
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
  const norm = (v: string) => v.trim().replace(/^@/, "").toLowerCase();
  const handles = [...new Set([...(opts.handles ?? [scope?.handle ?? ""]).map(norm).filter(Boolean)])];
  if (handles.length > 0) {
    account.push(
      `lower(trim(ltrim(trim(COALESCE(pl.handle, '')), '@'))) IN (${handles.map(sqlString).join(", ")})`
    );
  }
  if (account.length > 0) filters.push(`(${account.join(" OR ")})`);
  const scopeSql = filters.length > 0 ? `\n   AND ${filters.join("\n   AND ")}` : "";

  return `SELECT p.id AS post_id, p.content AS content, p.metadata AS metadata, pt.platform_id AS platform_id, pl.type AS platform_type, p.scheduled_at AS scheduled_at,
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
  /** posts.metadata (JSON text or object); platformOverrides carry the caption that really went to X. */
  metadata?: unknown;
  platform_id?: string | null;
  platform_type?: string | null;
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

/** The X copy of a row: the platform override caption when set, else the base content (may be empty for media-only posts). */
function resolveRowText(row: SmmHistoryRow): string {
  let metadata = row.metadata;
  if (typeof metadata === "string") {
    try {
      metadata = JSON.parse(metadata);
    } catch {
      metadata = null;
    }
  }
  const overrides = (metadata as { platformOverrides?: Record<string, { caption?: unknown }> } | null)?.platformOverrides;
  const override = overrides?.[row.platform_id ?? ""] ?? overrides?.[row.platform_type ?? ""];
  const caption = typeof override?.caption === "string" ? override.caption.trim() : "";
  return caption || row.content || "";
}

export function smmRowsToHistory(rows: SmmHistoryRow[], excludePostId?: string | null): XHistoryEntry[] {
  const out: XHistoryEntry[] = [];
  for (const row of rows) {
    if (excludePostId && row.post_id === excludePostId) continue;
    const published = row.target_status === "published";
    const ts = published
      ? toMs(row.target_published_at) ?? toMs(row.post_published_at)
      : toMs(row.scheduled_at);
    if (ts == null) continue;
    out.push({
      ts,
      kind: "original",
      text: resolveRowText(row),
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
  return readLedgerHistoryChecked(filePath, sinceMs).entries;
}

/** Like readLedgerHistory, but reports a read failure other than a missing file (permissions, directory, I/O). */
export function readLedgerHistoryChecked(
  filePath: string | undefined,
  sinceMs: number
): { entries: XHistoryEntry[]; error: string | null } {
  if (!filePath) return { entries: [], error: null };
  let raw: string;
  try {
    raw = fs.readFileSync(filePath, "utf8");
  } catch (error) {
    if ((error as NodeJS.ErrnoException)?.code === "ENOENT") return { entries: [], error: null };
    const message = `ledger ${filePath} unreadable: ${error instanceof Error ? error.message : String(error)}`;
    console.error(`[x-post-gate] ${message}; gating without ledger history`);
    return { entries: [], error: message };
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
  return { entries: out, error: null };
}
