import { evaluateXPost } from "./engine";
import { readLedgerHistory } from "./history";
import { loadXGateConfig } from "./rules-config";
import type { XGateConfig, XGateVerdict, XHistoryEntry, XPostInput } from "./types";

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
};

/** Evaluate one post against config + merged history. Pure given its inputs (no clock when `now` is passed). */
export function checkXPostWithHistory(input: XPostInput, options: CheckOptions = {}): XGateVerdict {
  const config = options.config ?? loadXGateConfig();
  const now = options.now ?? Date.now();
  const ledger = readLedgerHistory(options.ledgerPath ?? defaultLedgerPath(), now - historyWindowMs(config));
  return evaluateXPost(input, { config, now, history: [...(options.smmHistory ?? []), ...ledger] });
}

export function formatGateFailure(verdict: XGateVerdict): string {
  return `x-post-gate blocked: ${verdict.failures.map((f) => `${f.rule_id} (${f.detail})`).join("; ")}`;
}
