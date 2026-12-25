import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterEach, describe, expect, it, vi } from "vitest";
import bundledConfig from "../../../config/x-post-rules.json";
import { evaluateXPost } from "./engine";
import traceVectors from "../../../config/x-post-gate-trace-vectors.json";
import { checkXPostWithHistory } from "./index";
import { aggregateRuleEvals, appendRuleEvals, readRuleEvals, renderRuleStats, rotatedFiles } from "./rule-evals";
import type { XGateConfig, XPostInput, XRuleEval } from "./types";

const NOW = Date.parse("2026-12-07T19:00:00Z");
const cfg: XGateConfig = {
  version: 1,
  timezone: "UTC",
  rules: [
    { id: "always_passes", type: "max_length", limit: 10_000 },
    { id: "too_short", type: "min_text_chars", limit: 20 },
    { id: "soft_short", type: "min_text_chars", limit: 30, severity: "warn" },
    { id: "never_runs", type: "max_length", limit: 5, kinds: ["quote"] },
    { id: "weird", type: "no_such_type" },
    { id: "other_runtime", type: "max_length", limit: 5, runtimes: ["py"] },
    { id: "sched_only", type: "max_length", limit: 5, phases: ["schedule"] },
  ],
};

function run(text: string) {
  const trace: XRuleEval[] = [];
  const verdict = evaluateXPost({ kind: "reply", text }, { config: cfg, history: [], now: NOW, trace });
  return { verdict, byId: Object.fromEntries(trace.map((t) => [t.rule_id, t])) };
}

describe("rule telemetry", () => {
  it("records outcome and skip reason per rule", () => {
    const { byId } = run("x".repeat(25));
    expect(byId.always_passes.outcome).toBe("pass");
    expect(byId.soft_short.outcome).toBe("warn");
    expect(byId.never_runs).toEqual({ rule_id: "never_runs", outcome: "skipped", reason: "kind" });
    expect(byId.weird.reason).toBe("unknown_type");
    expect(byId.other_runtime.reason).toBe("runtime");
    expect(byId.sched_only.reason).toBe("phase");
    expect(run("hi").byId.too_short.outcome).toBe("block");
  });

  it("does not change the verdict", () => {
    for (const text of ["hi", "x".repeat(25), "x".repeat(40)]) {
      const plain = evaluateXPost({ kind: "reply", text }, { config: cfg, history: [], now: NOW });
      expect(run(text).verdict).toEqual(plain);
    }
  });

  it("marks every rule skipped for another account", () => {
    const trace: XRuleEval[] = [];
    const config = { ...cfg, handle: "petrusenko_max" };
    const v = evaluateXPost({ kind: "reply", text: "hi", account: { handle: "someone_else" } }, { config, history: [], now: NOW, trace });
    expect(v.verdict).toBe("pass");
    expect(trace).toHaveLength(cfg.rules.length);
    expect(new Set(trace.map((t) => t.outcome))).toEqual(new Set(["skipped"]));
  });

  it("writes compact rows without text and counts a never-firing rule", () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "rule-evals-"));
    const file = path.join(dir, "sub", "rule_evals.jsonl");
    for (const [ts, text] of [["2026-11-01T10:00:00Z", "hi"], ["2026-12-05T10:00:00Z", "x".repeat(25)], ["2026-12-06T10:00:00Z", "x".repeat(40)]]) {
      const trace: XRuleEval[] = [];
      const v = evaluateXPost({ kind: "reply", text }, { config: cfg, history: [], now: NOW, trace });
      appendRuleEvals(file, { kind: "reply", text }, v.verdict, trace, Date.parse(ts));
    }
    fs.appendFileSync(file, "{broken\n");
    expect(fs.readFileSync(file, "utf8")).not.toContain("xxxx");
    const rows = readRuleEvals(file, NOW - 30 * 86_400_000);
    expect(rows).toHaveLength(2);
    const stats = Object.fromEntries(aggregateRuleEvals(rows, cfg.rules.map((r) => r.id)).map((s) => [s.rule_id, s]));
    expect(stats.always_passes).toMatchObject({ evaluations: 2, passes: 2, last_fired: null });
    expect(stats.soft_short).toMatchObject({ warns: 1, last_fired: "2026-12-05" });
    expect(stats.never_runs).toMatchObject({ evaluations: 0, skipped: 2, last_fired: null });
    expect(renderRuleStats(Object.values(stats), 30)).toContain("never_runs");
    expect(readRuleEvals(path.join(dir, "missing.jsonl"), 0)).toEqual([]);
  });

  it("checkXPostWithHistory appends one row only when a path is given", () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "rule-evals-"));
    const file = path.join(dir, "rule_evals.jsonl");
    const config = bundledConfig as unknown as XGateConfig;
    checkXPostWithHistory({ kind: "original", text: "shipped the retry fix and the queue is calm again today" }, { config, now: NOW });
    expect(fs.existsSync(file)).toBe(false);
    const withFile = checkXPostWithHistory({ kind: "original", text: "shipped the retry fix and the queue is calm again today" }, { config, now: NOW, evalsPath: file });
    const rows = fs.readFileSync(file, "utf8").trim().split("\n");
    expect(rows).toHaveLength(1);
    const row = JSON.parse(rows[0]);
    expect(row.verdict).toBe(withFile.verdict);
    expect(row.rules).toHaveLength(config.rules.length);
    expect(rows[0]).not.toContain("shipped");
  });
});

const tmp = () => fs.mkdtempSync(path.join(os.tmpdir(), "rule-evals-"));
const POST = "shipped the retry fix and the queue is calm again today";

describe("rule telemetry failure safety", () => {
  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it("an unwritable evals path leaves the verdict identical and never throws", () => {
    const dir = tmp();
    const config = bundledConfig as unknown as XGateConfig;
    const input = { kind: "reply" as const, text: "hi" };
    const baseline = checkXPostWithHistory(input, { config, now: NOW });
    const blocker = path.join(dir, "a-file");
    fs.writeFileSync(blocker, "x");
    const asDir = path.join(dir, "evals-dir");
    fs.mkdirSync(asDir);
    for (const evalsPath of [path.join(blocker, "sub", "rule_evals.jsonl"), asDir, "/dev/null/sub/rule_evals.jsonl"]) {
      expect(() => checkXPostWithHistory(input, { config, now: NOW, evalsPath })).not.toThrow();
      expect(checkXPostWithHistory(input, { config, now: NOW, evalsPath })).toEqual(baseline);
    }
  });

  it("now=NaN does not throw when telemetry is on", () => {
    const file = path.join(tmp(), "rule_evals.jsonl");
    const trace: XRuleEval[] = [{ rule_id: "a", outcome: "pass" }];
    expect(() => appendRuleEvals(file, { kind: "reply", text: "x" }, "pass", trace, Number.NaN)).not.toThrow();
    expect(JSON.parse(fs.readFileSync(file, "utf8")).rules).toEqual([["a", "pass"]]);
  });

  it("a truncated last line does not swallow the next row", () => {
    const file = path.join(tmp(), "rule_evals.jsonl");
    fs.writeFileSync(file, '{"ts":"2026-12-06T10:00:00+00:00","rules":[["a","pa');
    appendRuleEvals(file, { kind: "reply", text: "x" }, "pass", [{ rule_id: "b", outcome: "pass" }], NOW);
    const rows = readRuleEvals(file, 0);
    expect(rows).toHaveLength(1);
    expect(rows[0].rules).toEqual([["b", "pass"]]);
  });

  it("rows carry mode, like the Python twin", () => {
    const file = path.join(tmp(), "rule_evals.jsonl");
    appendRuleEvals(file, { kind: "reply", text: "x" }, "pass", [{ rule_id: "b", outcome: "pass" }], NOW, "warn");
    expect(JSON.parse(fs.readFileSync(file, "utf8"))).toMatchObject({ mode: "warn", kind: "reply", phase: "publish" });
    const config = bundledConfig as unknown as XGateConfig;
    vi.stubEnv("X_POST_GATE_MODE", "warn");
    checkXPostWithHistory({ kind: "original", text: POST }, { config, now: NOW, evalsPath: file });
    const last = fs.readFileSync(file, "utf8").trim().split("\n").pop() as string;
    expect(JSON.parse(last).mode).toBe("warn");
  });
});

describe("rule telemetry rotation", () => {
  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it("rotates at the size cap, keeps recent rotated files, and the report reads them", () => {
    vi.stubEnv("X_POST_GATE_EVALS_MAX_BYTES", "300");
    const dir = tmp();
    const file = path.join(dir, "rule_evals.jsonl");
    const trace: XRuleEval[] = [{ rule_id: "r1", outcome: "pass" }, { rule_id: "r2", outcome: "block" }];
    for (let i = 0; i < 12; i += 1) {
      appendRuleEvals(file, { kind: "reply", text: "x" }, "block", trace, NOW + i);
      if (i === 5) vi.useFakeTimers({ toFake: ["Date"], now: Date.now() + 2000 }); // distinct rotation stamps
    }
    vi.useRealTimers();
    expect(rotatedFiles(file).length).toBeGreaterThan(0);
    const rows = readRuleEvals(file, 0);
    expect(rows).toHaveLength(12);
    const stats = aggregateRuleEvals(rows).find((s) => s.rule_id === "r2");
    expect(stats?.blocks).toBe(12);
  });

  it("prunes rotated files older than 120 days and skips them in a short window", () => {
    vi.stubEnv("X_POST_GATE_EVALS_MAX_BYTES", "50");
    const dir = tmp();
    const file = path.join(dir, "rule_evals.jsonl");
    const ancient = path.join(dir, "rule_evals.20250101T000000Z.jsonl");
    const recent = path.join(dir, "rule_evals.20261101T000000Z.jsonl");
    const row = (ts: string) => `${JSON.stringify({ ts, kind: "reply", phase: "publish", mode: "enforce", verdict: "pass", rules: [["old", "pass"]] })}\n`;
    fs.writeFileSync(ancient, row("2025-01-01T00:00:00+00:00"));
    fs.writeFileSync(recent, row("2026-11-01T00:00:00+00:00"));
    const past = new Date("2025-01-02T00:00:00Z");
    fs.utimesSync(ancient, past, past);
    const recentTime = new Date("2026-11-02T00:00:00Z");
    fs.utimesSync(recent, recentTime, recentTime);
    // a rotated file whose last write is before the window is not read
    expect(readRuleEvals(file, Date.parse("2026-12-01T00:00:00Z"))).toHaveLength(0);
    expect(readRuleEvals(file, Date.parse("2026-10-01T00:00:00Z"))).toHaveLength(1);
    // rotation prunes the ancient one
    fs.writeFileSync(file, "x".repeat(100));
    appendRuleEvals(file, { kind: "reply", text: "x" }, "pass", [{ rule_id: "n", outcome: "pass" }], NOW);
    expect(fs.existsSync(ancient)).toBe(false);
    expect(fs.existsSync(recent)).toBe(true);
  });

  it("rotation failure never blocks the append", () => {
    vi.stubEnv("X_POST_GATE_EVALS_MAX_BYTES", "10");
    const file = path.join(tmp(), "rule_evals.jsonl");
    fs.writeFileSync(file, "x".repeat(50) + "\n");
    const spy = vi.spyOn(fs, "renameSync").mockImplementation(() => {
      throw new Error("EXDEV");
    });
    try {
      appendRuleEvals(file, { kind: "reply", text: "x" }, "pass", [{ rule_id: "n", outcome: "pass" }], NOW);
    } finally {
      spy.mockRestore();
    }
    expect(fs.readFileSync(file, "utf8")).toContain('"n"');
  });
});

describe("trace parity with the Python twin", () => {
  const cfg = traceVectors.config as unknown as XGateConfig;
  const runtimeOnly = new Set(["ts_only", "py_only"]);

  for (const c of traceVectors.cases as Array<{ name: string; now: string; input: XPostInput; expect_ts: Record<string, unknown>; expect_py: Record<string, unknown> }>) {
    it(`${c.name}: TS records expect_ts, and expect_py agrees outside runtime-pinned rules`, () => {
      const trace: XRuleEval[] = [];
      evaluateXPost(c.input, { config: cfg, history: [], now: Date.parse(c.now), trace });
      const got = Object.fromEntries(trace.map((t) => [t.rule_id, [t.outcome, t.reason ?? null]]));
      expect(got).toEqual(c.expect_ts);
      for (const id of Object.keys(c.expect_ts)) {
        if (!runtimeOnly.has(id)) expect(c.expect_py[id]).toEqual(c.expect_ts[id]);
      }
      expect(Object.keys(c.expect_py)).toEqual(Object.keys(c.expect_ts));
    });
  }
});
