export type XPostKind = "original" | "reply" | "quote";
export type XGatePhase = "publish" | "schedule";
export type XGateSeverity = "block" | "warn";

export type XGateRule = {
  id: string;
  type: string;
  kinds?: XPostKind[];
  severity?: XGateSeverity;
  phases?: XGatePhase[];
  runtimes?: Array<"ts" | "py">;
  // Type specific parameters (limit, minutes, threshold, patterns, ...).
  [param: string]: unknown;
};

export type XGateConfig = {
  version: number;
  handle?: string;
  /** Other spellings of the same account (platform row handles that differ from `handle`). */
  handle_aliases?: string[];
  timezone: string;
  rules: XGateRule[];
};

/** The X account a post targets. Scopes history and decides whether the Max-specific rules apply. */
export type XAccountScope = {
  workspaceId?: string | null;
  platformId?: string | null;
  accountId?: string | null;
  /** Handle with or without @. Unknown (null) means the rules apply. */
  handle?: string | null;
};

export type XPostInput = {
  kind: XPostKind;
  text: string;
  media?: boolean;
  link?: boolean;
  /** ISO time the post is meant to go out. Defaults to now. */
  scheduledAt?: string | null;
  lane?: string | null;
  phase?: XGatePhase;
  /** Post id to ignore when it is already in history (schedule edits). */
  excludePostId?: string | null;
  /** Reply to our own post (a continuation). */
  selfReply?: boolean;
  /** Target account. Rules apply only when its handle matches config.handle (or it is unknown). */
  account?: XAccountScope | null;
  /** Publish phase: the post's slot already passed the schedule-phase gate, so quiet_hours is skipped. */
  slotApproved?: boolean;
  /** Handle of the account a reply/quote targets (no @). */
  author?: string | null;
};

export type XHistoryEntry = {
  /** epoch milliseconds */
  ts: number;
  kind: XPostKind;
  text: string;
  status: "published" | "scheduled";
  source: "smm" | "ledger" | string;
  id?: string | null;
  author?: string | null;
};

/** Per-rule telemetry for one gate run. `reason` is set for skipped rules. */
export type XRuleEval = {
  rule_id: string;
  outcome: "pass" | "warn" | "block" | "skipped";
  reason?: "runtime" | "kind" | "phase" | "lane" | "account" | "unknown_type" | "slot_approved" | "error";
};

export type XGateIssue = { rule_id: string; detail: string };

export type XGateVerdict = {
  verdict: "pass" | "block";
  failures: XGateIssue[];
  warnings: XGateIssue[];
};
