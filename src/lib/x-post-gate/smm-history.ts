import { sql } from "drizzle-orm";
import { db } from "@/db";
import { buildSmmHistorySql, smmRowsToHistory, type SmmHistoryRow } from "./history";
import { historyWindowMs, checkXPostWithHistory, type CheckOptions } from "./index";
import { accountHandles } from "./engine";
import { loadXGateConfigSafe } from "./rules-config";
import type { XGateIssue, XGateVerdict, XHistoryEntry, XPostInput } from "./types";

/**
 * App-side gate: loads X history from SMM's own DB (drizzle), scoped to the post's workspace + X account, then runs the shared engine.
 * Counts SMM history only unless X_POST_GATE_LEDGER is set; Hermes posts are gated by the mini twin.
 * A DB error or a bad config never throws: content rules still run, a gate_error warning says history was missing.
 */
export async function checkXPost(
  input: XPostInput,
  options: Pick<CheckOptions, "now" | "config" | "ledgerPath"> = {}
): Promise<XGateVerdict> {
  const loaded = options.config ? { config: options.config, errors: [] as string[] } : loadXGateConfigSafe();
  const config = loaded.config;
  const now = options.now ?? Date.now();
  const phase = input.phase ?? "publish";
  const extraWarnings: XGateIssue[] = loaded.errors.map((detail) => ({ rule_id: "gate_error", detail }));
  let smmHistory: XHistoryEntry[] = [];
  try {
    const rows = db.all(
      sql.raw(
        buildSmmHistorySql((now - historyWindowMs(config)) / 1000, {
          includeScheduled: true,
          nowSeconds: Math.floor(now / 1000),
          nearTermOnly: phase === "publish",
          scope: input.account,
          handles: accountHandles(config, input),
        })
      )
    ) as SmmHistoryRow[];
    smmHistory = smmRowsToHistory(rows, input.excludePostId);
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    console.error(`[x-post-gate] history load failed, gating without SMM history: ${message}`);
    extraWarnings.push({ rule_id: "gate_error", detail: `history load failed (${message}), SMM history not counted` });
  }
  return checkXPostWithHistory(input, { ...options, config, now, smmHistory, extraWarnings });
}
