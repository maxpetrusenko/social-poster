import fs from "node:fs";
import path from "node:path";
import type { XPostInput, XRuleEval } from "./types";

/**
 * Per-rule evaluation telemetry (twin of scripts/hermes-mirror/x_post_gate_evals.py, same row format).
 * One compact JSONL row per gate run: ts, kind, phase, mode, verdict, rules [[id, outcome, reason?], ...]. Rule ids and
 * outcomes only, never post text. Written only when X_POST_GATE_EVALS (a file path) is set; best effort.
 *
 * Rotation: when the file reaches MAX_BYTES (8 MB, about 40 days at 150 runs a day) it is renamed to
 * <stem>.<UTC stamp>.jsonl next to it; rotated files older than KEEP_DAYS (120) are deleted, so a 90-day report
 * always has its data. The report reads the live file plus every rotated file that can hold rows inside the window.
 * Every filesystem step is inside try/catch: telemetry never changes or delays a gate decision.
 */
export function ruleEvalsPath(): string | undefined {
  return process.env.X_POST_GATE_EVALS || undefined;
}

export const KEEP_DAYS = 120;
const DEFAULT_MAX_BYTES = 8 * 1024 * 1024;

function maxBytes(): number {
  const n = Number(process.env.X_POST_GATE_EVALS_MAX_BYTES);
  return Number.isFinite(n) && n > 0 ? n : DEFAULT_MAX_BYTES;
}

export type RuleEvalRow = {
  ts: string;
  kind: string;
  phase: string;
  mode: string;
  verdict: string;
  rules: Array<[string, string] | [string, string, string]>;
};

function stemOf(file: string): { dir: string; stem: string } {
  const base = path.basename(file);
  return { dir: path.dirname(file), stem: base.endsWith(".jsonl") ? base.slice(0, -6) : base };
}

/** Rotated siblings: <stem>.<stamp>.jsonl. */
export function rotatedFiles(file: string): string[] {
  const { dir, stem } = stemOf(file);
  try {
    return fs
      .readdirSync(dir)
      .filter((name) => name.startsWith(`${stem}.`) && name.endsWith(".jsonl") && name !== path.basename(file))
      .map((name) => path.join(dir, name));
  } catch {
    return [];
  }
}

function rotateIfNeeded(file: string): void {
  try {
    if (fs.statSync(file).size < maxBytes()) return;
    const { dir, stem } = stemOf(file);
    const stamp = new Date().toISOString().replace(/[-:]/g, "").replace(/\.\d{3}Z$/, "Z");
    const target = path.join(dir, `${stem}.${stamp}.jsonl`);
    if (fs.existsSync(target)) return;
    fs.renameSync(file, target);
    const cutoff = Date.now() - KEEP_DAYS * 86_400_000;
    for (const old of rotatedFiles(file)) if (fs.statSync(old).mtimeMs < cutoff) fs.unlinkSync(old);
  } catch {
    // no stat on a fresh file, rename race, permissions: keep appending to the live file
  }
}

/** True when the file ends mid-line (crash during a write): the next row must start on a new line. */
function endsMidLine(file: string): boolean {
  let fd: number | undefined;
  try {
    fd = fs.openSync(file, "r");
    const { size } = fs.fstatSync(fd);
    if (size === 0) return false;
    const buf = Buffer.alloc(1);
    fs.readSync(fd, buf, 0, 1, size - 1);
    return buf[0] !== 0x0a;
  } catch {
    return false;
  } finally {
    if (fd !== undefined) {
      try {
        fs.closeSync(fd);
      } catch {
        // ignore
      }
    }
  }
}

export function appendRuleEvals(
  file: string,
  input: XPostInput,
  verdict: string,
  trace: XRuleEval[],
  now = Date.now(),
  mode = "enforce"
): void {
  if (trace.length === 0) return;
  try {
    const at = Number.isFinite(now) ? now : Date.now();
    const row: RuleEvalRow = {
      ts: new Date(at).toISOString().replace(/\.\d{3}Z$/, "+00:00"),
      kind: input.kind,
      phase: input.phase ?? "publish",
      mode,
      verdict,
      rules: trace.map((t) => (t.reason ? [t.rule_id, t.outcome, t.reason] : [t.rule_id, t.outcome])),
    };
    fs.mkdirSync(path.dirname(file), { recursive: true });
    rotateIfNeeded(file);
    fs.appendFileSync(file, `${endsMidLine(file) ? "\n" : ""}${JSON.stringify(row)}\n`, "utf8");
  } catch {
    // telemetry must never break publishing
  }
}

export type RuleStat = {
  rule_id: string;
  evaluations: number;
  passes: number;
  warns: number;
  blocks: number;
  skipped: number;
  last_fired: string | null;
};

/** Rows at or after `sinceMs` from the live file and the rotated files that can hold them; damaged lines are dropped. */
export function readRuleEvals(file: string, sinceMs: number): RuleEvalRow[] {
  const files = [file];
  for (const rotated of rotatedFiles(file)) {
    try {
      // a rotated file's mtime is its last write, so older than the window means no row inside it
      if (fs.statSync(rotated).mtimeMs >= sinceMs) files.push(rotated);
    } catch {
      // vanished between listing and stat
    }
  }
  const rows: RuleEvalRow[] = [];
  for (const f of files) {
    let text: string;
    try {
      text = fs.readFileSync(f, "utf8");
    } catch {
      continue;
    }
    for (const line of text.split("\n")) {
      try {
        const row = JSON.parse(line) as RuleEvalRow;
        if (Array.isArray(row.rules) && Date.parse(row.ts) >= sinceMs) rows.push(row);
      } catch {
        // damaged line
      }
    }
  }
  return rows;
}

/** Counters per rule. `knownRuleIds` seeds zero rows for rules that never show up in the rows. */
export function aggregateRuleEvals(rows: RuleEvalRow[], knownRuleIds: string[] = []): RuleStat[] {
  const stats = new Map<string, RuleStat & { lastMs: number }>();
  const slot = (id: string) => {
    let s = stats.get(id);
    if (!s) {
      s = { rule_id: id, evaluations: 0, passes: 0, warns: 0, blocks: 0, skipped: 0, last_fired: null, lastMs: -1 };
      stats.set(id, s);
    }
    return s;
  };
  for (const id of knownRuleIds) slot(id);
  for (const row of rows) {
    const at = Date.parse(row.ts);
    for (const [id, outcome] of row.rules) {
      const s = slot(id);
      if (outcome === "skipped") s.skipped += 1;
      else if (outcome === "pass" || outcome === "warn" || outcome === "block") {
        s.evaluations += 1;
        if (outcome === "pass") s.passes += 1;
        else {
          if (outcome === "warn") s.warns += 1;
          else s.blocks += 1;
          if (at > s.lastMs) {
            s.lastMs = at;
            s.last_fired = new Date(at).toISOString().slice(0, 10);
          }
        }
      }
    }
  }
  return [...stats.values()]
    .map((s) => ({ rule_id: s.rule_id, evaluations: s.evaluations, passes: s.passes, warns: s.warns, blocks: s.blocks, skipped: s.skipped, last_fired: s.last_fired }))
    .sort((a, b) => b.evaluations - a.evaluations || a.rule_id.localeCompare(b.rule_id));
}

export function renderRuleStats(stats: RuleStat[], days: number): string {
  const head = ["rule", "evals", "pass", "warn", "block", "skipped", "last_fired"];
  const lines = stats.map((s) => [s.rule_id, s.evaluations, s.passes, s.warns, s.blocks, s.skipped, s.last_fired ?? "never"].map(String));
  const table = [head, ...lines];
  const widths = head.map((_, i) => Math.max(...table.map((l) => l[i].length)));
  const fmt = (l: string[]) => l.map((c, i) => (i === 0 ? c.padEnd(widths[i]) : c.padStart(widths[i]))).join("  ");
  return [`x-post-gate rule telemetry, last ${days} day(s), ${stats.length} rule(s)`, fmt(head), widths.map((w) => "-".repeat(w)).join("  "), ...lines.map(fmt)].join("\n");
}
