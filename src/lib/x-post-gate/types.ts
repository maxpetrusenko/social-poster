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
  timezone: string;
  rules: XGateRule[];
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

export type XGateIssue = { rule_id: string; detail: string };

export type XGateVerdict = {
  verdict: "pass" | "block";
  failures: XGateIssue[];
  warnings: XGateIssue[];
};
