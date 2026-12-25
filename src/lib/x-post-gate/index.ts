import { evaluateXPost } from "./engine";
import { readLedgerHistoryChecked } from "./history";
import { gateMode } from "./gate-mode";
import { loadXGateConfigSafe } from "./rules-config";
import { appendRuleEvals, ruleEvalsPath } from "./rule-evals";
import type { XGateConfig, XGateIssue, XGateVerdict, XHistoryEntry, XPostInput, XRuleEval } from "./types";

export * from "./types";
export { evaluateXPost, mergeHistory } from "./engine";

const DAY_MS = 86_400_000;

export function defaultLedgerPath(): string | undefined {
  return process.env.X_POST_GATE_LEDGER || undefined;
}

/** Window the history loaders must cover: the longest `window_days` in config, at least one day plus slack. */
export function historyWindowMs(config: XGateConfig): number {
  const days = config.rules.map((r) => (typeof r.window_days === "number" ? r.window_days : 0));
  return (Math.max(1, ...days) + 1) * DAY_MS;
}

export type CheckOptions = {
  now?: number;
  config?: XGateConfig;
  /** Pre-loaded SMM history. The app passes its drizzle result; the CLI passes a sqlite result. */
  smmHistory?: XHistoryEntry[];
  ledgerPath?: string;
  /** gate_error notes from loaders (config fallback, history load failure); appended to verdict.warnings. */
  extraWarnings?: XGateIssue[];
  /** rule_evals.jsonl path; defaults to X_POST_GATE_EVALS. Unset means no telemetry is written. */
  evalsPath?: string;
};

/** Evaluate one post against config + merged history. Pure given its inputs (no clock when `now` is passed). */
export function checkXPostWithHistory(input: XPostInput, options: CheckOptions = {}): XGateVerdict {
  const loaded = options.config ? { config: options.config, errors: [] as string[] } : loadXGateConfigSafe();
  const config = loaded.config;
  const now = options.now ?? Date.now();
  const ledger = readLedgerHistoryChecked(options.ledgerPath ?? defaultLedgerPath(), now - historyWindowMs(config));
  const trace: XRuleEval[] = [];
  const verdict = evaluateXPost(input, { config, now, history: [...(options.smmHistory ?? []), ...ledger.entries], trace });
  const evalsPath = options.evalsPath ?? ruleEvalsPath();
  if (evalsPath) appendRuleEvals(evalsPath, input, verdict.verdict, trace, now, gateMode());
  const loaderWarnings = [
    ...(ledger.error ? [{ rule_id: "gate_error", detail: ledger.error }] : []),
    ...loaded.errors.map((detail) => ({ rule_id: "gate_error", detail })),
    ...(options.extraWarnings ?? []),
  ];
  return loaderWarnings.length > 0 ? { ...verdict, warnings: [...verdict.warnings, ...loaderWarnings] } : verdict;
}

export function formatGateFailure(verdict: XGateVerdict): string {
  return `x-post-gate blocked: ${verdict.failures.map((f) => `${f.rule_id} (${f.detail})`).join("; ")}`;
}
