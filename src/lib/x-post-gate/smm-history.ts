import { sql } from "drizzle-orm";
import { db } from "@/db";
import { buildSmmHistorySql, smmRowsToHistory, type SmmHistoryRow } from "./history";
import { historyWindowMs, checkXPostWithHistory, type CheckOptions } from "./index";
import { loadXGateConfig } from "./rules-config";
import type { XGateVerdict, XPostInput } from "./types";

/** App-side gate: loads X history from SMM's own DB (drizzle), then runs the shared engine. */
export async function checkXPost(
  input: XPostInput,
  options: Pick<CheckOptions, "now" | "config" | "ledgerPath"> = {}
): Promise<XGateVerdict> {
  const config = options.config ?? loadXGateConfig();
  const now = options.now ?? Date.now();
  const includeScheduled = (input.phase ?? "publish") === "schedule";
  const rows = db.all(
    sql.raw(buildSmmHistorySql((now - historyWindowMs(config)) / 1000, includeScheduled))
  ) as SmmHistoryRow[];
  return checkXPostWithHistory(input, {
    ...options,
    config,
    now,
    smmHistory: smmRowsToHistory(rows, input.excludePostId),
  });
}
