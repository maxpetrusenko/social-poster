import { existsSync, readFileSync } from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

// Rules that used to be prose in AGENTS.md.
const ROOT = path.resolve(__dirname, "../../..");

describe("agent rules", () => {
  it("dashboard first: a signed-in visitor to / lands on /dashboard", () => {
    const page = readFileSync(path.join(ROOT, "src/app/page.tsx"), "utf8");
    expect(page).toMatch(/redirect\(\s*session\s*\?\s*"\/dashboard"/);
  });

  it("status doc exists and carries a valid Last updated date", () => {
    const file = path.join(ROOT, "docs/tasks.md");
    expect(existsSync(file)).toBe(true);
    const match = readFileSync(file, "utf8").match(/^Last updated: (\d{4}-\d{2}-\d{2})/m);
    expect(match).not.toBeNull();
    expect(Number.isNaN(Date.parse(match![1]))).toBe(false);
  });
});
