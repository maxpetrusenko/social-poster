#!/usr/bin/env node
// Usage: node scripts/verify-article-package.mjs <packageDir> [--no-write]
// Prints JSON { ok, packageDir, failed, skipped, checks }.
// Exit 0 when every applicable check passes, 1 when any fails, 2 on usage or read errors.
// Writes evals/gate-pass.json (article file, article hash, ok, check ids) so side-effect
// scripts such as export-medium-public-preview.mjs can refuse to run without a fresh pass.
// Env: MEDIUM_V6_VERIFIER (python checker), MEDIUM_FRAMEWORK_PATH (FRAMEWORK.md).
import { existsSync, mkdirSync, statSync, writeFileSync } from "node:fs";
import path from "node:path";
import { loadPackage, runChecks } from "./lib/article-package-gate.mjs";

const args = process.argv.slice(2);
const noWrite = args.includes("--no-write");
const target = args.find((a) => !a.startsWith("--"));
const packageDir = target ? path.resolve(target) : "";
if (!packageDir || !existsSync(packageDir) || !statSync(packageDir).isDirectory()) {
  console.error("usage: verify-article-package.mjs <packageDir> [--no-write]");
  process.exit(2);
}

let report;
try {
  report = runChecks(loadPackage(packageDir));
} catch (error) {
  console.error(`verify-article-package: ${error instanceof Error ? error.message : String(error)}`);
  process.exit(2);
}

if (!noWrite) {
  const evalsDir = path.join(packageDir, "evals");
  mkdirSync(evalsDir, { recursive: true });
  writeFileSync(
    path.join(evalsDir, "gate-pass.json"),
    `${JSON.stringify(
      {
        ok: report.ok,
        articleFile: report.articleFile,
        articleHash: report.articleHash,
        checkedAt: new Date().toISOString(),
        passed: report.checks.filter((c) => c.ok).map((c) => c.id),
        failed: report.failed,
        skipped: report.skipped.map((s) => s.id),
      },
      null,
      2
    )}\n`
  );
}

console.log(JSON.stringify({ ok: report.ok, packageDir, failed: report.failed, skipped: report.skipped, checks: report.checks }, null, 2));
process.exit(report.ok ? 0 : 1);
