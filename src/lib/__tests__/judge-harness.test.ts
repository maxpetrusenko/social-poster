import { spawnSync } from "node:child_process";
import path from "node:path";
import { describe, expect, it } from "vitest";

// Runs the python unit tests for scripts/judge/judge_harness.py so `npm run test:unit` covers them.
const ROOT = path.resolve(__dirname, "../../..");

describe("judge_harness.py", () => {
  it("passes its python unit tests", () => {
    const r = spawnSync("python3", ["-m", "unittest", "scripts/test_judge_harness.py"], { cwd: ROOT, encoding: "utf8" });
    expect(r.stderr + r.stdout).toMatch(/OK/);
    expect(r.status).toBe(0);
  });
});
