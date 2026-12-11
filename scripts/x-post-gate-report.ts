#!/usr/bin/env -S npx tsx
/**
 * x-post-gate-report [--days 30] [--json] [--file PATH] [--rules PATH]
 * Per rule: evaluations, passes, warns, blocks, skipped, last fired date, over the last N days.
 * Reads rule_evals.jsonl (X_POST_GATE_EVALS or --file). Rules listed in the rules file that never ran show zero evaluations.
 */
import { aggregateRuleEvals, readRuleEvals, renderRuleStats, ruleEvalsPath } from "../src/lib/x-post-gate/rule-evals";
import { loadXGateConfig } from "../src/lib/x-post-gate/rules-config";

const args = process.argv.slice(2);
const opt = (name: string) => {
  const i = args.indexOf(`--${name}`);
  return i >= 0 ? args[i + 1] : undefined;
};
const days = Number(opt("days") ?? 30);
const file = opt("file") ?? ruleEvalsPath();
if (!Number.isFinite(days) || days < 1 || !file) {
  process.stderr.write("usage: x-post-gate-report --file PATH|X_POST_GATE_EVALS=PATH [--days N>=1] [--json] [--rules PATH]\n");
  process.exit(2);
}
if (opt("rules")) process.env.X_POST_GATE_RULES = opt("rules");
const rows = readRuleEvals(file, Date.now() - days * 86_400_000);
const stats = aggregateRuleEvals(rows, (() => {
  try {
    return loadXGateConfig().rules.map((r) => r.id);
  } catch (error) {
    process.stderr.write(`x-post-gate-report: rules file unusable (${error instanceof Error ? error.message : error}); showing only rules seen in the data\n`);
    return [];
  }
})());
if (args.includes("--json")) process.stdout.write(`${JSON.stringify({ days, runs: rows.length, rules: stats }, null, 2)}\n`);
else process.stdout.write(`${renderRuleStats(stats, days)}\n${rows.length} gate run(s) in window\n`);
