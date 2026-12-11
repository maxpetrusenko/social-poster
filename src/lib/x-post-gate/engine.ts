import { DEFAULT_LINTS, type LintFn } from "./lints";
import {
  extractUrls,
  jaccard,
  localParts,
  normalizeTokens,
  normalizeAuthor,
  normalizedKey,
  stripUrls,
  urlHost,
} from "./text";
import type {
  XGateConfig,
  XGateIssue,
  XGateRule,
  XGateVerdict,
  XHistoryEntry,
  XPostInput,
  XPostKind,
  XRuleEval,
} from "./types";

const DAY_MS = 86_400_000;
const COLLAPSE_MS = 15 * 60_000;

function num(rule: XGateRule, key: string, fallback: number): number {
  const value = rule[key];
  return typeof value === "number" && Number.isFinite(value) ? value : fallback;
}

function kindList(rule: XGateRule, key: string, fallback: XPostKind[]): XPostKind[] {
  const value = rule[key];
  return Array.isArray(value) ? (value as XPostKind[]) : fallback;
}

/** Collapse the same post seen in two sources (SMM DB and the Hermes ledger). Pure and order independent. */
export function mergeHistory(entries: XHistoryEntry[]): XHistoryEntry[] {
  const sorted = [...entries].sort((a, b) => a.ts - b.ts || a.source.localeCompare(b.source));
  const out: XHistoryEntry[] = [];
  for (const entry of sorted) {
    const key = normalizedKey(entry.text);
    const twin = out.find(
      (kept) =>
        kept.kind === entry.kind &&
        Math.abs(kept.ts - entry.ts) <= COLLAPSE_MS &&
        ((entry.id && kept.id && entry.id === kept.id) ||
          // Same text from two different sources is one post seen twice; two rows of one source are distinct posts.
          (kept.source !== entry.source && key !== "" && normalizedKey(kept.text) === key))
    );
    if (!twin) out.push(entry);
  }
  return out;
}

export type EvaluateOptions = {
  config: XGateConfig;
  history: XHistoryEntry[];
  /** epoch ms */
  now: number;
  lints?: Record<string, LintFn>;
  /** Telemetry sink: one entry per rule, appended in rule order. Never changes the verdict. */
  trace?: XRuleEval[];
};

const KNOWN_TYPES = new Set([
  "max_per_day",
  "max_per_rolling",
  "max_per_author_per_day",
  "regex_per_day",
  "min_text_chars",
  "link_relay_shape",
  "min_gap_minutes",
  "exact_duplicate",
  "near_duplicate",
  "canned_reply",
  "regex_block",
  "max_links",
  "quiet_hours",
  "max_length",
  "builtin_lint",
]);

export function normalizeHandle(value: string | null | undefined): string {
  return (value ?? "").trim().replace(/^@/, "").toLowerCase();
}

/** config.handle first, then its aliases, normalized (no @, lowercase, trimmed). */
export function configHandleNames(config: XGateConfig): string[] {
  const aliases = Array.isArray(config.handle_aliases) ? config.handle_aliases : [];
  return [config.handle, ...aliases].filter((v): v is string => typeof v === "string").map(normalizeHandle).filter(Boolean);
}

/** Every spelling of the post's account: config.handle + aliases when the post's handle is one of them, else just its own. */
export function accountHandles(config: XGateConfig, input: XPostInput): string[] {
  const own = normalizeHandle(input.account?.handle);
  if (!own) return [];
  const names = configHandleNames(config);
  return names.includes(own) ? names : [own];
}

/** The rules are Max-specific: other accounts pass through untouched. An unknown account handle keeps the rules on. */
export function appliesToAccount(config: XGateConfig, input: XPostInput): boolean {
  const target = normalizeHandle(input.account?.handle);
  const names = configHandleNames(config);
  if (!target || names.length === 0 || !normalizeHandle(config.handle)) return true;
  return names.includes(target);
}

export function evaluateXPost(input: XPostInput, options: EvaluateOptions): XGateVerdict {
  const { config, now } = options;
  const lints = options.lints ?? DEFAULT_LINTS;
  const phase = input.phase ?? "publish";
  const trace = options.trace;
  const note = (rule_id: string, outcome: XRuleEval["outcome"], reason?: XRuleEval["reason"]) => {
    if (trace) trace.push(reason ? { rule_id, outcome, reason } : { rule_id, outcome });
  };
  if (!appliesToAccount(config, input)) {
    for (const rule of config.rules) note(rule.id, "skipped", "account");
    return { verdict: "pass", failures: [], warnings: [] };
  }
  const scheduled = input.scheduledAt ? Date.parse(input.scheduledAt) : NaN;
  // Schedule phase judges the slot. Publish phase judges the real publish time, except quiet_hours (see below).
  const at = phase === "schedule" && Number.isFinite(scheduled) ? scheduled : now;
  // quiet_hours: a due slot (late cron or retry) is judged at its slot; an early manual publish is judged at now.
  const slotAt = Number.isFinite(scheduled) && (phase === "schedule" || scheduled <= now) ? scheduled : now;
  const history = mergeHistory(options.history);
  const failures: XGateIssue[] = [];
  const warnings: XGateIssue[] = [];

  for (const rule of config.rules) {
    if (Array.isArray(rule.runtimes) && !rule.runtimes.includes("ts")) {
      note(rule.id, "skipped", "runtime");
      continue;
    }
    if (Array.isArray(rule.kinds) && !rule.kinds.includes(input.kind)) {
      note(rule.id, "skipped", "kind");
      continue;
    }
    if (Array.isArray(rule.phases) && !rule.phases.includes(phase)) {
      note(rule.id, "skipped", "phase");
      continue;
    }
    if (Array.isArray(rule.lanes) && !(input.lane && (rule.lanes as string[]).includes(input.lane))) {
      note(rule.id, "skipped", "lane");
      continue;
    }

    if (!KNOWN_TYPES.has(rule.type)) {
      warnings.push({ rule_id: "gate_error", detail: `rule ${rule.id}: unknown rule type "${rule.type}", skipped` });
      note(rule.id, "skipped", "unknown_type");
      continue;
    }
    if (rule.type === "quiet_hours" && phase === "publish" && input.slotApproved) {
      note(rule.id, "skipped", "slot_approved");
      continue;
    }

    let details: string[];
    try {
      const ruleAt = rule.type === "quiet_hours" ? slotAt : at;
      details = runRule(rule, input, { config, history, at: ruleAt, now, lints });
    } catch (error) {
      // A broken rule (bad regex, missing lint) is a config problem, not a content verdict: warn, never block.
      warnings.push({
        rule_id: "gate_error",
        detail: `rule ${rule.id}: ${error instanceof Error ? error.message : String(error)}, skipped`,
      });
      note(rule.id, "skipped", "error");
      continue;
    }
    const warnOnly = rule.severity === "warn";
    const sink = warnOnly ? warnings : failures;
    for (const detail of details) sink.push({ rule_id: rule.id, detail });
    note(rule.id, details.length === 0 ? "pass" : warnOnly ? "warn" : "block");
  }

  return { verdict: failures.length > 0 ? "block" : "pass", failures, warnings };
}

type Ctx = {
  config: XGateConfig;
  history: XHistoryEntry[];
  at: number;
  now: number;
  lints: Record<string, LintFn>;
};

function runRule(rule: XGateRule, input: XPostInput, ctx: Ctx): string[] {
  switch (rule.type) {
    case "max_per_day": {
      const limit = num(rule, "limit", Infinity);
      const kinds = kindList(rule, "count_kinds", rule.kinds ?? [input.kind]);
      const hours = Array.isArray(rule.hours) ? (rule.hours as number[]) : null;
      const here = localParts(ctx.at, ctx.config.timezone);
      if (hours && !hours.includes(here.hour)) return [];
      const same = ctx.history.filter((h) => {
        if (!kinds.includes(h.kind)) return false;
        const p = localParts(h.ts, ctx.config.timezone);
        return p.day === here.day && (!hours || hours.includes(p.hour));
      });
      const scope = hours ? ` in hours ${hours.join(",")}` : "";
      return same.length + 1 > limit
        ? [`${same.length} ${kinds.join("/")} already on ${here.day}${scope}, limit ${limit}/day`]
        : [];
    }
    case "max_per_rolling": {
      const limit = num(rule, "limit", Infinity);
      const minutes = num(rule, "minutes", 60);
      const kinds = kindList(rule, "count_kinds", rule.kinds ?? [input.kind]);
      const recent = ctx.history.filter(
        (h) => kinds.includes(h.kind) && h.ts <= ctx.at && h.ts > ctx.at - minutes * 60_000
      );
      return recent.length + 1 > limit
        ? [`${recent.length} ${kinds.join("/")} in the last ${minutes} min, limit ${limit}`]
        : [];
    }
    case "max_per_author_per_day": {
      const author = normalizeAuthor(input.author);
      if (!author) return [];
      const limit = num(rule, "limit", 1);
      const day = localParts(ctx.at, ctx.config.timezone).day;
      const same = ctx.history.filter(
        (h) =>
          normalizeAuthor(h.author) === author &&
          localParts(h.ts, ctx.config.timezone).day === day
      );
      return same.length + 1 > limit ? [`${same.length} already to @${author} on ${day}, limit ${limit}/day`] : [];
    }
    case "regex_per_day": {
      const flags = typeof rule.flags === "string" ? rule.flags : "i";
      const patterns = (Array.isArray(rule.patterns) ? (rule.patterns as string[]) : []).map(
        (pattern) => new RegExp(pattern, flags)
      );
      const matches = (text: string) => patterns.some((re) => re.test(text));
      if (!matches(input.text)) return [];
      const limit = num(rule, "limit", 1);
      const kinds = rule.kinds ?? [input.kind];
      const day = localParts(ctx.at, ctx.config.timezone).day;
      const same = ctx.history.filter(
        (h) => kinds.includes(h.kind) && localParts(h.ts, ctx.config.timezone).day === day && matches(h.text)
      );
      return same.length + 1 > limit ? [`template used ${same.length}x on ${day}, limit ${limit}/day`] : [];
    }
    case "min_text_chars": {
      if (rule.only_self_reply && !input.selfReply) return [];
      const limit = num(rule, "limit", 0);
      const len = stripUrls(input.text).length;
      return len < limit ? [`${len} non-URL chars, need ${limit}`] : [];
    }
    case "link_relay_shape": {
      const urls = extractUrls(input.text);
      if (urls.length !== 1) return [];
      const rest = stripUrls(input.text);
      const words = rest.split(/\s+/).filter(Boolean).length;
      const firstPerson = /\b(?:i|i'm|i've|i'll|my|me|we|our|us)\b/i.test(rest.replace(/[\u2018\u2019]/g, "'"));
      const question = rest.includes("?");
      return words < num(rule, "max_words", 12) && !firstPerson && !question
        ? [`one link with ${words} words, no first person, no question (news relay shape)`]
        : [];
    }
    case "min_gap_minutes": {
      const minutes = num(rule, "minutes", 0);
      const kinds = kindList(rule, "count_kinds", rule.kinds ?? [input.kind]);
      let nearest: XHistoryEntry | null = null;
      for (const h of ctx.history) {
        if (!kinds.includes(h.kind)) continue;
        if (!nearest || Math.abs(h.ts - ctx.at) < Math.abs(nearest.ts - ctx.at)) nearest = h;
      }
      if (!nearest) return [];
      const gap = Math.abs(nearest.ts - ctx.at) / 60_000;
      return gap < minutes
        ? [`${gap.toFixed(1)} min from a ${nearest.status} ${nearest.kind} at ${new Date(nearest.ts).toISOString()}, need ${minutes}`]
        : [];
    }
    case "exact_duplicate": {
      const key = normalizedKey(input.text);
      if (!key) return [];
      const hit = windowed(ctx, rule).find((h) => normalizedKey(h.text) === key);
      return hit ? [`identical to a ${hit.kind} from ${new Date(hit.ts).toISOString()}`] : [];
    }
    case "near_duplicate": {
      const tokens = normalizeTokens(input.text);
      if (tokens.length < num(rule, "min_tokens", 1)) return [];
      const threshold = num(rule, "threshold", 0.8);
      let best = { score: 0, entry: null as XHistoryEntry | null };
      for (const h of windowed(ctx, rule)) {
        const score = jaccard(tokens, normalizeTokens(h.text));
        if (score > best.score) best = { score, entry: h };
      }
      return best.entry && best.score >= threshold
        ? [`jaccard ${best.score.toFixed(2)} >= ${threshold} vs a ${best.entry.kind} from ${new Date(best.entry.ts).toISOString()}`]
        : [];
    }
    case "canned_reply": {
      const tokens = normalizeTokens(input.text);
      if (tokens.length < num(rule, "min_tokens", 1)) return [];
      const threshold = num(rule, "threshold", 0.7);
      const recent = ctx.history
        .filter((h) => h.kind === "reply")
        .sort((a, b) => b.ts - a.ts)
        .slice(0, num(rule, "last_n", 50));
      let best = 0;
      for (const h of recent) best = Math.max(best, jaccard(tokens, normalizeTokens(h.text)));
      return best >= threshold ? [`jaccard ${best.toFixed(2)} >= ${threshold} vs the last ${recent.length} replies`] : [];
    }
    case "regex_block": {
      const flags = typeof rule.flags === "string" ? rule.flags : "i";
      const patterns = Array.isArray(rule.patterns) ? (rule.patterns as string[]) : [];
      return patterns
        .filter((pattern) => new RegExp(pattern, flags).test(input.text))
        .map((pattern) => `matches /${pattern}/`);
    }
    case "max_links": {
      const ignore = Array.isArray(rule.ignore_domains) ? (rule.ignore_domains as string[]) : [];
      const external = extractUrls(input.text).filter((url) => {
        const host = urlHost(url);
        return host !== "" && !ignore.some((d) => host === d || host.endsWith(`.${d}`));
      });
      const count = external.length + (input.link && external.length === 0 ? 1 : 0);
      const limit = num(rule, "limit", 1);
      return count > limit ? [`${count} external links, limit ${limit}`] : [];
    }
    case "quiet_hours": {
      const start = num(rule, "start_hour", 0);
      const end = num(rule, "end_hour", 0);
      if (start === end) return []; // empty window, not all day
      const hour = localParts(ctx.at, ctx.config.timezone).hour;
      const inside = start < end ? hour >= start && hour < end : hour >= start || hour < end;
      return inside ? [`local hour ${hour} is inside quiet hours ${start}:00-${end}:00 ${ctx.config.timezone}`] : [];
    }
    case "max_length": {
      const limit = num(rule, "limit", Infinity);
      return input.text.length > limit ? [`${input.text.length} chars, limit ${limit}`] : [];
    }
    case "builtin_lint": {
      const name = String(rule.name ?? "");
      const lint = ctx.lints[name];
      if (!lint) throw new Error(`unknown builtin lint "${name}"`);
      return lint(input, rule);
    }
    default:
      throw new Error(`unknown rule type "${rule.type}"`);
  }
}

function windowed(ctx: Ctx, rule: XGateRule): XHistoryEntry[] {
  const kinds = kindList(rule, "history_kinds", ["original", "reply", "quote"]);
  const since = ctx.now - num(rule, "window_days", 30) * DAY_MS;
  return ctx.history.filter((h) => kinds.includes(h.kind) && h.ts >= since);
}
