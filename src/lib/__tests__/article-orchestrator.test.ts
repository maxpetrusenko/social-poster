import { spawnSync } from "node:child_process";
import path from "node:path";
import { describe, expect, it } from "vitest";

// Runs the python unit tests for scripts/article_orchestrator so `npm run test:unit` covers them.
const ROOT = path.resolve(__dirname, "../../..");

describe("article_orchestrator", () => {
  it("passes its python unit tests", () => {
    const r = spawnSync("python3", ["-m", "unittest", "scripts/article_orchestrator/test_orchestrator.py", "scripts/article_orchestrator/test_hero.py", "scripts/article_orchestrator/test_rounds.py"], { cwd: ROOT, encoding: "utf8" });
    expect(r.stderr + r.stdout).toMatch(/OK/);
    expect(r.status).toBe(0);
  }, 60000);
});
