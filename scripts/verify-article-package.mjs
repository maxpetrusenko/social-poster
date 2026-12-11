#!/usr/bin/env node
// Usage: node scripts/verify-article-package.mjs <packageDir>
// Prints JSON { ok, packageDir, failed: [checkIds], checks: [...] }.
// Exit 0 when every check passes, 1 when any fails, 2 on usage or read errors.
import { existsSync, statSync } from "node:fs";
import path from "node:path";
import { loadPackage, runChecks } from "./lib/article-package-gate.mjs";

const packageDir = process.argv[2] ? path.resolve(process.argv[2]) : "";
if (!packageDir || !existsSync(packageDir) || !statSync(packageDir).isDirectory()) {
  console.error("usage: verify-article-package.mjs <packageDir>");
  process.exit(2);
}

let report;
try {
  report = runChecks(loadPackage(packageDir));
} catch (error) {
  console.error(`verify-article-package: ${error instanceof Error ? error.message : String(error)}`);
  process.exit(2);
}
console.log(JSON.stringify({ ok: report.ok, packageDir, failed: report.failed, checks: report.checks }, null, 2));
process.exit(report.ok ? 0 : 1);
