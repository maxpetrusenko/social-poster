import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterEach, describe, expect, it, vi } from "vitest";
import vectors from "../../../config/x-post-gate-vectors.json";
import bundledConfig from "../../../config/x-post-rules.json";
import { evaluateXPost, mergeHistory } from "./engine";
import { loadXGateConfig } from "./rules-config";
import { buildSmmHistorySql, readLedgerHistory, readLedgerHistoryChecked, smmRowsToHistory } from "./history";
import { checkXPostWithHistory } from "./index";
import { logLedgerNoticeOnce, resetLedgerNotice } from "./ledger-notice";
import { loadXGateConfigSafe, resetLastKnownGood } from "./rules-config";
import { jaccard, normalizeTokens } from "./text";
import type { XGateConfig, XHistoryEntry, XPostInput } from "./types";

const config = bundledConfig as unknown as XGateConfig;

type VectorHistory =
  | { at: string; kind: XHistoryEntry["kind"]; text: string; status?: "published" | "scheduled"; author?: string }
  | { gen: { kind: XHistoryEntry["kind"]; count: number; start: string; step_min: number } };

function expandHistory(items: VectorHistory[]): XHistoryEntry[] {
  const out: XHistoryEntry[] = [];
  for (const item of items) {
    if ("gen" in item) {
      const { kind, count, start, step_min } = item.gen;
      for (let i = 0; i < count; i += 1) {
        out.push({
          ts: Date.parse(start) + i * step_min * 60_000,
          kind,
          text: `alpha${i}x beta${i}y gamma${i}z delta${i}q`,
          status: "published",
          source: "vector",
        });
      }
    } else {
      out.push({ ts: Date.parse(item.at), kind: item.kind, text: item.text, status: item.status ?? "published", source: "vector", author: item.author ?? null });
    }
  }
  return out;
}

const noLints: XGateConfig = {
  ...config,
  rules: config.rules.filter((rule) => !(vectors.skip_types as string[]).includes(rule.type)),
};

describe("x-post-gate golden vectors (shared with the mini Python engine)", () => {
  for (const c of vectors.cases) {
    it(c.name, () => {
      const verdict = evaluateXPost(c.input as XPostInput, {
        config: noLints,
        history: expandHistory(c.history as VectorHistory[]),
        now: Date.parse(c.now),
      });
      const failed = verdict.failures.map((f) => f.rule_id).filter((id, i, a) => a.indexOf(id) === i).sort();
      expect(failed).toEqual(c.expect.failures);
      expect(verdict.warnings.map((w) => w.rule_id).sort()).toEqual(c.expect.warnings);
      expect(verdict.verdict).toBe(c.expect.verdict);
    });
  }

  it("covers every non-lint rule id with a block or warn case", () => {
    const covered = new Set(vectors.cases.flatMap((c) => [...c.expect.failures, ...c.expect.warnings]));
    for (const rule of noLints.rules) expect(covered.has(rule.id), rule.id).toBe(true);
  });
});

const NOW = Date.parse("2026-12-07T19:00:00Z");
const clean = "shipped the retry fix in `queue.ts` after 2 days of flaky deploys and the queue is calm again";
const run = (input: Partial<XPostInput> & { text: string }, history: XHistoryEntry[] = []) =>
  evaluateXPost({ kind: "original", ...input }, { config, history, now: NOW });

describe("x-post-gate lint rules (reused checks)", () => {
  it("passes clean copy through every rule", () => {
    expect(run({ text: clean })).toEqual({ verdict: "pass", failures: [], warnings: [] });
  });

  it("slop_lint blocks no-ai-slop patterns", () => {
    const v = run({ text: "Here's the thing about retries. They matter a lot for queues and flaky deploys." });
    expect(v.verdict).toBe("block");
    expect(v.failures.some((f) => f.rule_id === "slop_lint")).toBe(true);
  });

  it("voice_lint blocks em dashes and AI tells", () => {
    const v = run({ text: "we shipped a robust retry fix — the queue is calm again after two days" });
    expect(v.failures.map((f) => f.rule_id)).toContain("voice_lint");
  });

  it("human_post_quality blocks hashtags on originals only", () => {
    const hash = run({ text: `${clean} #buildinpublic` });
    expect(hash.failures.map((f) => f.rule_id)).toContain("human_post_quality");
    const reply = run({ kind: "reply", text: `${clean} #buildinpublic` });
    expect(reply.failures.map((f) => f.rule_id)).not.toContain("human_post_quality");
  });

  it("does not turn long originals into x_limit failures", () => {
    const long = Array.from({ length: 60 }, (_, i) => `word${i}`).join(" ");
    expect(run({ text: long }).failures.map((f) => f.rule_id)).not.toContain("human_post_quality");
  });

  it("reply_lint is Python-only and skipped in TS", () => {
    const v = run({ kind: "reply", text: "Great question about retries and the queue behavior here!" });
    expect(v.failures.map((f) => f.rule_id)).not.toContain("reply_lint");
  });
});

describe("x-post-gate determinism and config behaviour", () => {
  const history: XHistoryEntry[] = [
    { ts: NOW - 3_600_000, kind: "original", text: "some earlier post about caching tool schemas", status: "published", source: "smm" },
    { ts: NOW - 7_200_000, kind: "reply", text: "agreed on the second point though", status: "published", source: "ledger" },
  ];

  it("same input gives byte-identical verdicts, independent of history order", () => {
    const first = JSON.stringify(run({ text: clean }, history));
    for (let i = 0; i < 25; i += 1) expect(JSON.stringify(run({ text: clean }, history))).toBe(first);
    expect(JSON.stringify(run({ text: clean }, [...history].reverse()))).toBe(first);
  });

  it("a new rule added in config alone takes effect (no code change)", () => {
    const extended: XGateConfig = {
      ...config,
      rules: [...config.rules, { id: "no_gm", type: "regex_block", kinds: ["original"], patterns: ["^gm\\b"], phases: ["publish"] }],
    };
    const verdict = evaluateXPost({ kind: "original", text: "gm builders, shipping today" }, { config: extended, history: [], now: NOW });
    expect(verdict.failures).toEqual([{ rule_id: "no_gm", detail: "matches /^gm\\b/" }]);
  });

  it("warns, never blocks, on an unknown rule type or unknown lint", () => {
    const broken: XGateConfig = {
      ...config,
      rules: [
        { id: "typo", type: "max_per_dya", kinds: ["original"] },
        { id: "nolint", type: "builtin_lint", name: "missing", kinds: ["original"] },
        { id: "badre", type: "regex_block", patterns: ["("], kinds: ["original"] },
      ],
    };
    const verdict = evaluateXPost({ kind: "original", text: clean }, { config: broken, history: [], now: NOW });
    expect(verdict.verdict).toBe("pass");
    expect(verdict.warnings.map((w) => w.rule_id)).toEqual(["gate_error", "gate_error", "gate_error"]);
  });

  it("content rules stay fail-closed next to a broken rule", () => {
    const mixed: XGateConfig = {
      ...config,
      rules: [
        { id: "typo", type: "nope", kinds: ["original"] },
        { id: "no_gm", type: "regex_block", kinds: ["original"], patterns: ["^gm\\b"] },
      ],
    };
    const verdict = evaluateXPost({ kind: "original", text: "gm all" }, { config: mixed, history: [], now: NOW });
    expect(verdict.verdict).toBe("block");
    expect(verdict.failures.map((f) => f.rule_id)).toEqual(["no_gm"]);
  });

  it("warn severity never blocks", () => {
    const warnOnly: XGateConfig = {
      ...config,
      rules: [{ id: "w", type: "max_length", kinds: ["original"], limit: 5, severity: "warn" }],
    };
    const verdict = evaluateXPost({ kind: "original", text: clean }, { config: warnOnly, history: [], now: NOW });
    expect(verdict.verdict).toBe("pass");
    expect(verdict.warnings).toHaveLength(1);
  });

  it("phase-scoped rules only run in their phase", () => {
    const scoped: XGateConfig = {
      ...config,
      rules: [{ id: "s", type: "max_length", kinds: ["original"], limit: 5, phases: ["schedule"] }],
    };
    expect(evaluateXPost({ kind: "original", text: clean }, { config: scoped, history: [], now: NOW }).verdict).toBe("pass");
    expect(evaluateXPost({ kind: "original", text: clean, phase: "schedule" }, { config: scoped, history: [], now: NOW }).verdict).toBe("block");
  });

  it("ships the starting rules with the agreed thresholds", () => {
    const byId = Object.fromEntries(config.rules.map((r) => [r.id, r]));
    expect([byId.original_daily_warn.limit, byId.original_daily_warn.severity]).toEqual([8, "warn"]);
    expect(byId.original_daily_cap.limit).toBe(10);
    expect([byId.original_min_gap.minutes, byId.original_min_gap.severity]).toEqual([20, "warn"]);
    expect([byId.reply_daily_warn.limit, byId.reply_daily_warn.severity]).toEqual([50, "warn"]);
    expect(byId.reply_daily_cap.limit).toBe(60);
    expect(byId.reply_hourly_cap.limit).toBe(6);
    expect(byId.reply_per_author_per_day.limit).toBe(1);
    expect(byId.near_duplicate.threshold).toBe(0.8);
    expect(byId.near_duplicate.window_days).toBe(30);
    expect(byId.canned_reply.threshold).toBe(0.7);
    expect(byId.canned_reply.last_n).toBe(50);
  });
});

describe("x-post-gate text and history helpers", () => {
  it("normalizes urls, leading mentions, case and apostrophes", () => {
    expect(normalizeTokens("@a @b Don't STOP https://x.com/i/status/1 now!")).toEqual(["dont", "stop", "now"]);
    expect(jaccard(["a", "b"], ["b", "c"])).toBeCloseTo(1 / 3);
    expect(jaccard([], ["a"])).toBe(0);
  });

  it("mergeHistory collapses one post seen in SMM and the ledger", () => {
    const merged = mergeHistory([
      { ts: NOW, kind: "original", text: "same text here", status: "published", source: "smm", id: "1" },
      { ts: NOW + 30_000, kind: "original", text: "Same text here!", status: "published", source: "ledger", id: null },
      { ts: NOW + 3_600_000, kind: "original", text: "same text here", status: "published", source: "ledger" },
    ]);
    expect(merged).toHaveLength(2);
  });

  it("smmRowsToHistory handles seconds and ms, scheduled rows, and excludes the post itself", () => {
    const base = { post_published_at: null, platform_post_id: null };
    const rows = [
      { ...base, post_id: "a", content: "one", scheduled_at: null, target_status: "published", target_published_at: 1_800_000_000 },
      { ...base, post_id: "b", content: "two", scheduled_at: 1_800_000_000_000, target_status: "pending", target_published_at: null },
      { ...base, post_id: "c", content: "three", scheduled_at: null, target_status: "published", target_published_at: 1_800_000_100 },
    ];
    const out = smmRowsToHistory(rows, "c");
    expect(out.map((e) => [e.id, e.status, e.ts])).toEqual([
      ["a", "published", 1_800_000_000_000],
      ["b", "scheduled", 1_800_000_000_000],
    ]);
  });

  it("readLedgerHistory skips damaged and old lines and tolerates a missing file", () => {
    const file = path.join(fs.mkdtempSync(path.join(os.tmpdir(), "xgate-")), "ledger.jsonl");
    fs.writeFileSync(
      file,
      [
        JSON.stringify({ ts: "2026-12-06T10:00:00Z", kind: "reply", text: "ok one", url: "https://x.com/i/status/9" }),
        "{not json",
        JSON.stringify({ ts: "2025-01-01T00:00:00Z", kind: "reply", text: "too old" }),
        JSON.stringify({ ts: "2026-12-06T11:00:00Z", kind: "weird", text: "bad kind" }),
      ].join("\n")
    );
    const out = readLedgerHistory(file, Date.parse("2026-11-01T00:00:00Z"));
    expect(out.map((e) => e.text)).toEqual(["ok one"]);
    expect(readLedgerHistory(path.join(os.tmpdir(), "does-not-exist.jsonl"), 0)).toEqual([]);
  });
});

describe("x-post-gate account scope, quiet hours and phases", () => {
  const quiet: XGateConfig = {
    ...config,
    rules: config.rules.filter((r) => r.id === "quiet_hours" || r.id === "exact_duplicate"),
  };
  // 2026-12-08T06:00Z = 01:00 America/New_York, inside quiet hours.
  const NIGHT = Date.parse("2026-12-08T06:00:00Z");
  const ids = (v: ReturnType<typeof evaluateXPost>) => v.failures.map((f) => f.rule_id);

  it("other accounts pass through untouched; Max's and unknown accounts are gated", () => {
    const dup: XHistoryEntry = { ts: NOW - 3_600_000, kind: "original", text: clean, status: "published", source: "smm" };
    const gated = (handle: string | null) =>
      evaluateXPost({ kind: "original", text: clean, account: { handle } }, { config, history: [dup], now: NOW });
    expect(gated("@Petrusenko_Max").verdict).toBe("block");
    expect(gated(null).verdict).toBe("block");
    expect(gated("someone_else")).toEqual({ verdict: "pass", failures: [], warnings: [] });
  });

  it("publish phase judges quiet hours against scheduled_at, not the late publish time", () => {
    const base = { kind: "original" as const, text: clean };
    const late = evaluateXPost({ ...base, scheduledAt: "2026-12-07T19:00:00Z" }, { config: quiet, history: [], now: NIGHT });
    expect(ids(late)).toEqual([]);
    expect(ids(evaluateXPost(base, { config: quiet, history: [], now: NIGHT }))).toEqual(["quiet_hours"]);
    const approved = { ...base, scheduledAt: "2026-12-08T06:00:00Z", slotApproved: true };
    expect(ids(evaluateXPost(approved, { config: quiet, history: [], now: NIGHT + 3_600_000 }))).toEqual([]);
    expect(ids(evaluateXPost({ ...approved, slotApproved: false }, { config: quiet, history: [], now: NIGHT }))).toEqual(["quiet_hours"]);
    expect(ids(evaluateXPost({ ...approved, phase: "schedule" }, { config: quiet, history: [], now: NOW }))).toEqual(["quiet_hours"]);
  });
});

describe("buildSmmHistorySql scope and scheduled window", () => {
  const NOW_S = 1_800_000_000;
  it("filters by workspace and account, escaping quotes", () => {
    const sql = buildSmmHistorySql(NOW_S - 86_400 * 31, {
      includeScheduled: true,
      nowSeconds: NOW_S,
      scope: { workspaceId: "w'1", platformId: "p1", accountId: "acc", handle: "@Petrusenko_Max" },
    });
    expect(sql).toContain("p.workspace_id = 'w''1'");
    expect(sql).toContain("pl.id = 'p1'");
    expect(sql).toContain("pl.account_id = 'acc'");
    expect(sql).toContain("IN ('petrusenko_max')");
  });

  it("counts due and near-term scheduled rows at publish, ignores stale ones", () => {
    const sql = buildSmmHistorySql(NOW_S - 86_400 * 31, { includeScheduled: true, nowSeconds: NOW_S, nearTermOnly: true });
    expect(sql).toContain(`p.scheduled_at >= ${NOW_S - 86_400}`);
    expect(sql).toContain(`p.scheduled_at <= ${NOW_S + 26 * 3600}`);
    const sched = buildSmmHistorySql(NOW_S - 86_400 * 31, { includeScheduled: true, nowSeconds: NOW_S });
    expect(sched).not.toContain("p.scheduled_at <=");
    expect(buildSmmHistorySql(NOW_S, false)).not.toContain("scheduled_at >=");
  });
});

describe("x-post-gate config loading fails open", () => {
  const prev = process.env.X_POST_GATE_RULES;
  afterEach(() => {
    if (prev === undefined) delete process.env.X_POST_GATE_RULES;
    else process.env.X_POST_GATE_RULES = prev;
    resetLastKnownGood();
  });
  const write = (body: string) => {
    const file = path.join(fs.mkdtempSync(path.join(os.tmpdir(), "xgate-cfg-")), "rules.json");
    fs.writeFileSync(file, body);
    return file;
  };

  it("falls back to built-in defaults, then to the last-known-good config", () => {
    const err = vi.spyOn(console, "error").mockImplementation(() => {});
    process.env.X_POST_GATE_RULES = write("{not json");
    const first = loadXGateConfigSafe();
    expect(first.config.rules.length).toBe(config.rules.length);
    expect(first.errors[0]).toContain("built-in defaults");

    const good = { version: 1, timezone: "UTC", rules: [{ id: "only", type: "max_length", limit: 9 }] };
    process.env.X_POST_GATE_RULES = write(JSON.stringify(good));
    expect(loadXGateConfigSafe().errors).toEqual([]);

    process.env.X_POST_GATE_RULES = write(JSON.stringify({ version: 1, timezone: "Not/AZone", rules: [] }));
    const again = loadXGateConfigSafe();
    expect(again.config.rules).toEqual(good.rules);
    expect(again.errors[0]).toContain("last-known-good");
    expect(err).toHaveBeenCalled();
    err.mockRestore();
  });

  it("checkXPostWithHistory adds a gate_error warning and still blocks bad content", () => {
    const err = vi.spyOn(console, "error").mockImplementation(() => {});
    process.env.X_POST_GATE_RULES = write("[]");
    const verdict = checkXPostWithHistory({ kind: "original", text: "we shipped a robust fix — all calm" }, { now: NOW });
    expect(verdict.warnings.some((w) => w.rule_id === "gate_error")).toBe(true);
    expect(verdict.verdict).toBe("block");
    err.mockRestore();
  });

  it("logs the unset ledger once and never throws", () => {
    delete process.env.X_POST_GATE_LEDGER;
    resetLedgerNotice();
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    logLedgerNoticeOnce();
    logLedgerNoticeOnce();
    expect(warn).toHaveBeenCalledTimes(1);
    expect(String(warn.mock.calls[0][0])).toContain("X_POST_GATE_LEDGER");
    warn.mockRestore();
  });
});

describe("review fixes (PR #87 round 2)", () => {
  const quiet: XGateConfig = { ...config, rules: config.rules.filter((r) => r.id === "quiet_hours") };
  const NIGHT = Date.parse("2026-12-08T06:00:00Z"); // 01:00 New York
  const ids = (v: ReturnType<typeof evaluateXPost>) => v.failures.map((f) => f.rule_id);
  const base = { kind: "original" as const, text: clean };

  it("#1 an early manual publish of a future slot is judged at now, a due slot at its slot", () => {
    const future = { ...base, scheduledAt: "2026-12-08T19:00:00Z" }; // 14:00 NY, after NIGHT
    expect(ids(evaluateXPost(future, { config: quiet, history: [], now: NIGHT }))).toEqual(["quiet_hours"]);
    const due = { ...base, scheduledAt: "2026-12-07T19:00:00Z" };
    expect(ids(evaluateXPost(due, { config: quiet, history: [], now: NIGHT }))).toEqual([]);
  });

  it("#10 quiet_hours with start == end is an empty window", () => {
    const empty: XGateConfig = { ...config, rules: [{ id: "q", type: "quiet_hours", start_hour: 3, end_hour: 3 }] };
    expect(ids(evaluateXPost(base, { config: empty, history: [], now: NIGHT }))).toEqual([]);
  });

  it("#3 history SQL matches handle + aliases with trim, and selects metadata for overrides", () => {
    const sql = buildSmmHistorySql(1_700_000_000, { includeScheduled: false, handles: [" @Petrusenko_Max ", "maxpetrusenko"] });
    expect(sql).toContain("lower(trim(ltrim(trim(COALESCE(pl.handle, '')), '@'))) IN ('petrusenko_max', 'maxpetrusenko')");
    expect(sql).toContain("p.metadata AS metadata");
  });

  it("#3 media-only rows count and the X override caption is the history text", () => {
    const base = { post_published_at: null, platform_post_id: null, scheduled_at: null, target_status: "published", target_published_at: 1_800_000_000 };
    const out = smmRowsToHistory([
      { ...base, post_id: "m", content: "", metadata: null },
      { ...base, post_id: "o", content: "linkedin copy", platform_id: "pl-x", platform_type: "x", metadata: JSON.stringify({ platformOverrides: { "pl-x": { caption: "x copy" } } }) },
      { ...base, post_id: "t", content: "base", platform_type: "x", metadata: { platformOverrides: { x: { caption: "type copy" } } } },
    ]);
    expect(out.map((e) => [e.id, e.text])).toEqual([["m", ""], ["o", "x copy"], ["t", "type copy"]]);
  });

  it("#4 malformed handle, aliases and rule arrays are rejected by the strict loader", () => {
    const prev = process.env.X_POST_GATE_RULES;
    const write = (cfg: unknown) => {
      const f = path.join(fs.mkdtempSync(path.join(os.tmpdir(), "xgate-cfg-")), "r.json");
      fs.writeFileSync(f, JSON.stringify(cfg));
      process.env.X_POST_GATE_RULES = f;
    };
    try {
      for (const cfg of [
        { ...config, handle: 123 },
        { ...config, handle_aliases: "maxpetrusenko" },
        { ...config, rules: [{ id: "a", type: "max_length", kinds: 123 }] },
      ]) {
        write(cfg);
        expect(() => loadXGateConfig()).toThrow();
      }
    } finally {
      if (prev === undefined) delete process.env.X_POST_GATE_RULES;
      else process.env.X_POST_GATE_RULES = prev;
    }
  });

  it("#4 the engine tolerates non-array rule fields without throwing", () => {
    const bad = { ...config, handle_aliases: "x" as unknown as string[], rules: [{ id: "a", type: "max_length", limit: 5, kinds: 1 as unknown as [] }] };
    expect(() => evaluateXPost(base, { config: bad as XGateConfig, history: [], now: NIGHT })).not.toThrow();
  });

  it("#5 an unreadable ledger (not just missing) reports an error", () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "xgate-led-"));
    const err = vi.spyOn(console, "error").mockImplementation(() => {});
    expect(readLedgerHistoryChecked(path.join(dir, "missing.jsonl"), 0)).toEqual({ entries: [], error: null });
    const bad = readLedgerHistoryChecked(dir, 0); // a directory: EISDIR
    expect(bad.entries).toEqual([]);
    expect(bad.error).toContain("unreadable");
    err.mockRestore();
    const verdict = checkXPostWithHistory(base, { config, now: NIGHT, ledgerPath: dir });
    expect(verdict.warnings.some((w) => w.rule_id === "gate_error" && w.detail.includes("unreadable"))).toBe(true);
  });

  it("#9 two rows of one source with the same text stay distinct; cross-source twins collapse", () => {
    const mk = (source: string, ts: number): XHistoryEntry => ({ ts, kind: "original", text: "same text here", status: "scheduled", source });
    expect(mergeHistory([mk("smm", NOW), mk("smm", NOW + 60_000)])).toHaveLength(2);
    expect(mergeHistory([mk("smm", NOW), mk("ledger", NOW + 60_000)])).toHaveLength(1);
  });

  it("#12 near-term window covers a 25h DST day", () => {
    expect(buildSmmHistorySql(1, { includeScheduled: true, nowSeconds: 1000, nearTermOnly: true })).toContain(`<= ${1000 + 26 * 3600}`);
  });
});
