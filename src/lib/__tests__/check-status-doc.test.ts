import { execFileSync, spawnSync } from "node:child_process";
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterEach, describe, expect, it } from "vitest";

const SCRIPT = path.resolve(__dirname, "../../../scripts/ci/check-status-doc.mjs");
const dirs: string[] = [];
afterEach(() => {
  for (const d of dirs.splice(0)) rmSync(d, { recursive: true, force: true });
});

function repo(change: (root: string) => void) {
  const root = mkdtempSync(path.join(os.tmpdir(), "status-doc-"));
  dirs.push(root);
  const git = (...a: string[]) => execFileSync("git", ["-c", "user.email=a@b", "-c", "user.name=t", ...a], { cwd: root });
  git("init", "-q", "-b", "main");
  mkdirSync(path.join(root, "src"));
  mkdirSync(path.join(root, "docs"));
  writeFileSync(path.join(root, "src/a.ts"), "export const a = 1;\n");
  writeFileSync(path.join(root, "docs/tasks.md"), "Last updated: 2026-01-01\n\nnotes\n");
  git("add", "-A");
  git("commit", "-q", "-m", "base");
  git("checkout", "-q", "-b", "pr");
  change(root);
  git("add", "-A");
  git("commit", "-q", "-m", "change");
  return root;
}
const run = (root: string, strict: boolean) =>
  spawnSync("node", [SCRIPT, "main"], { cwd: root, encoding: "utf8", env: { ...process.env, STATUS_DOC_STRICT: strict ? "1" : "0" } });

const touchSrc = (root: string) => writeFileSync(path.join(root, "src/a.ts"), "export const a = 2;\n");

describe("check-status-doc", () => {
  it("strict mode fails a source change without a status doc change", () => {
    expect(run(repo(touchSrc), true).status).toBe(1);
  });
  it("advisory mode warns and passes", () => {
    const r = run(repo(touchSrc), false);
    expect(r.status).toBe(0);
    expect(r.stdout).toContain("::warning::");
  });
  it("a whitespace edit to the status doc does not satisfy strict mode", () => {
    const root = repo((r) => {
      touchSrc(r);
      writeFileSync(path.join(r, "docs/tasks.md"), "Last updated: 2026-01-01\n\nnotes \n");
    });
    expect(run(root, true).status).toBe(1);
  });
  it("advancing Last updated satisfies strict mode", () => {
    const root = repo((r) => {
      touchSrc(r);
      writeFileSync(path.join(r, "docs/tasks.md"), "Last updated: 2026-02-02\n\nnotes\n");
    });
    expect(run(root, true).status).toBe(0);
  });
  it("a trailing-space edit of the Last updated line does not satisfy strict mode", () => {
    const root = repo((r) => {
      touchSrc(r);
      writeFileSync(path.join(r, "docs/tasks.md"), "Last updated: 2026-01-01 \n\nnotes\n");
    });
    expect(run(root, true).status).toBe(1);
  });
  it("a backward date fails strict mode", () => {
    const root = repo((r) => {
      touchSrc(r);
      writeFileSync(path.join(r, "docs/tasks.md"), "Last updated: 2025-12-31\n\nnotes\n");
    });
    expect(run(root, true).status).toBe(1);
  });
  it("the same date passes only when it is today", () => {
    const today = new Date().toISOString().slice(0, 10);
    const make = (date: string) => repo((r) => {
      touchSrc(r);
      writeFileSync(path.join(r, "docs/tasks.md"), `Last updated: ${date}\n\nnotes\n`);
    });
    // base file carries 2026-01-01, so the same-date case is exercised by a base dated today
    const root = mkdtempSync(path.join(os.tmpdir(), "status-doc-today-"));
    dirs.push(root);
    const git = (...a: string[]) => execFileSync("git", ["-c", "user.email=a@b", "-c", "user.name=t", ...a], { cwd: root });
    git("init", "-q", "-b", "main");
    mkdirSync(path.join(root, "src"));
    mkdirSync(path.join(root, "docs"));
    writeFileSync(path.join(root, "src/a.ts"), "export const a = 1;\n");
    writeFileSync(path.join(root, "docs/tasks.md"), `Last updated: ${today}\n\nnotes\n`);
    git("add", "-A");
    git("commit", "-q", "-m", "base");
    git("checkout", "-q", "-b", "pr");
    writeFileSync(path.join(root, "src/a.ts"), "export const a = 2;\n");
    writeFileSync(path.join(root, "docs/tasks.md"), `Last updated: ${today} (more)\n\nnotes\n`);
    git("add", "-A");
    git("commit", "-q", "-m", "change");
    expect(run(root, true).status).toBe(0);
    expect(run(make("2026-01-01"), true).status).toBe(1);
  });
  it("test-only changes pass in strict mode", () => {
    const root = repo((r) => writeFileSync(path.join(r, "src/a.test.ts"), "export {};\n"));
    expect(run(root, true).status).toBe(0);
  });
});
