import fs from "node:fs";
import path from "node:path";
import type { XPostInput, XRuleEval } from "./types";

/**
 * Per-rule evaluation telemetry (twin of scripts/hermes-mirror/x_post_gate_evals.py, same row format).
 * One compact JSONL row per gate run: ts, kind, phase, verdict, rules [[id, outcome, reason?], ...]. Rule ids and
 * outcomes only, never post text. Written only when X_POST_GATE_EVALS (a file path) is set; best effort.
 */
export function ruleEvalsPath(): string | undefined {
  return process.env.X_POST_GATE_EVALS || undefined;
}

export type RuleEvalRow = {
  ts: string;
  kind: string;
  phase: string;
  verdict: string;
  rules: Array<[string, string] | [string, string, string]>;
};

export function appendRuleEvals(file: string, input: XPostInput, verdict: string, trace: XRuleEval[], now = Date.now()): void {
  if (trace.length === 0) return;
  const row: RuleEvalRow = {
    ts: new Date(now).toISOString().replace(/\.\d{3}Z$/, "+00:00"),
    kind: input.kind,
    phase: input.phase ?? "publish",
    verdict,
    rules: trace.map((t) => (t.reason ? [t.rule_id, t.outcome, t.reason] : [t.rule_id, t.outcome])),
  };
  try {
    fs.mkdirSync(path.dirname(file), { recursive: true });
    fs.appendFileSync(file, `${JSON.stringify(row)}\n`, "utf8");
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

/** Rows at or after `sinceMs`; damaged lines are dropped. */
export function readRuleEvals(file: string, sinceMs: number): RuleEvalRow[] {
  let text: string;
  try {
    text = fs.readFileSync(file, "utf8");
  } catch {
    return [];
  }
  const rows: RuleEvalRow[] = [];
  for (const line of text.split("\n")) {
    try {
      const row = JSON.parse(line) as RuleEvalRow;
      if (Array.isArray(row.rules) && Date.parse(row.ts) >= sinceMs) rows.push(row);
    } catch {
      // damaged line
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
