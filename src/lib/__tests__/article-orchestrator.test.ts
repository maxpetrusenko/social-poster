import { execFile } from "node:child_process";
import path from "node:path";
import { promisify } from "node:util";
import { describe, expect, it } from "vitest";

// Runs the python unit tests for scripts/article_orchestrator so `npm run test:unit` covers them.
// One `it` per Python test file, run concurrently, so a failure names the file and the wall time is the slowest file
// instead of the sum. Measured on the mini (py 3.9), alone: test_orchestrator 9 s, test_hero 5 s, test_rounds 19 s, test_intake 0.4 s, test_research 3 s, test_research_web 1 s; all
// concurrent in vitest: 17.6 s wall (before: one 60 s `it` for all three, 52-59 s serial, red on CI). The 120 s limit
// is about 6x the slowest file, headroom for a loaded CI runner.
const ROOT = path.resolve(__dirname, "../../..");
const run = promisify(execFile);
const FILES = ["test_orchestrator", "test_hero", "test_rounds", "test_intake", "test_research", "test_research_web", "test_research_fix2", "test_e2e_fix"];
const LIMIT_MS = 120_000;

describe("article_orchestrator", () => {
  for (const f of FILES) {
    it.concurrent(`${f}.py passes`, async () => {
      let out = "";
      try {
        const r = await run("python3", ["-m", "unittest", `scripts/article_orchestrator/${f}.py`], { cwd: ROOT, encoding: "utf8", maxBuffer: 32 * 1024 * 1024 });
        out = r.stdout + r.stderr;
      } catch (e) {
        const err = e as { stdout?: string; stderr?: string };
        throw new Error(`${f}.py failed:\n${(err.stdout ?? "") + (err.stderr ?? "")}`.slice(-6000));
      }
      expect(out).toMatch(/\nOK/);
    }, LIMIT_MS);
  }
});
