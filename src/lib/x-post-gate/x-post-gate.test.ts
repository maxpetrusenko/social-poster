import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { describe, expect, it } from "vitest";
import vectors from "../../../config/x-post-gate-vectors.json";
import bundledConfig from "../../../config/x-post-rules.json";
import { evaluateXPost, mergeHistory } from "./engine";
import { readLedgerHistory, smmRowsToHistory } from "./history";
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
const clean = "shipped the retry fix after two days of flaky deploys and the queue is calm again";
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

  it("fails closed on an unknown rule type", () => {
    const broken: XGateConfig = { ...config, rules: [{ id: "typo", type: "max_per_dya", kinds: ["original"] }] };
    const verdict = evaluateXPost({ kind: "original", text: clean }, { config: broken, history: [], now: NOW });
    expect(verdict.verdict).toBe("block");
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
