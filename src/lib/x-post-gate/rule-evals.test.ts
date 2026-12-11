import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { describe, expect, it } from "vitest";
import bundledConfig from "../../../config/x-post-rules.json";
import { evaluateXPost } from "./engine";
import { checkXPostWithHistory } from "./index";
import { aggregateRuleEvals, appendRuleEvals, readRuleEvals, renderRuleStats } from "./rule-evals";
import type { XGateConfig, XRuleEval } from "./types";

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
