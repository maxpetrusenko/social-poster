#!/usr/bin/env node
// Usage: node scripts/verify-article-package.mjs <packageDir> [--no-write] [--phase pre-review|hero] [--require-hero] [--stage-log <file>]
// --phase pre-review runs only the text-only checks (timestamp_links, recap_narration, disclaimer_headings,
// em_dash, label_definition_fragments, v6_format) and writes evals/pre-review-gate.json bound to the article
// sha256 instead of gate-pass.json. Without the flag nothing changes.
// --phase hero runs only hero_caption_rights (a missing hero sidecar fails it) and writes evals/hero-gate.json bound to
// the article sha256, the hero image sha256 and the sidecar sha256 (heroImageSha256, heroSidecarSha256, read from the
// same bytes the check examined). Failing checks carry machine-readable codes in "reasons".
// --require-hero makes the full gate fail with sidecar_missing when there is no hero sidecar. The full gate also
// requires it by itself when the package has an orchestrator stage log (evals/stage-log.jsonl) with a hero_image row.
// A package from the older flow, with no stage log and no flag, is judged as before.
// --stage-log <file> cross-checks the sidecar provider and image sha against the newest ok hero_image row.
// Prints JSON { ok, packageDir, failed, skipped, checks }.
// Exit 0 when every applicable check passes, 1 when any fails, 2 on usage or read errors.
// Writes evals/gate-pass.json (article file, article hash, ok, check ids) so side-effect
// scripts such as export-medium-public-preview.mjs can refuse to run without a fresh pass.
// Env: MEDIUM_V6_VERIFIER (python checker), MEDIUM_FRAMEWORK_PATH (FRAMEWORK.md).
import { existsSync, mkdirSync, statSync, writeFileSync } from "node:fs";
import path from "node:path";
import { HERO_CHECKS, PRE_REVIEW_CHECKS, loadPackage, runChecks } from "./lib/article-package-gate.mjs";

const args = process.argv.slice(2);
const noWrite = args.includes("--no-write");
const phaseIdx = args.indexOf("--phase");
const phase = phaseIdx >= 0 ? args[phaseIdx + 1] : "";
const logIdx = args.indexOf("--stage-log");
const stageLog = logIdx >= 0 ? path.resolve(args[logIdx + 1] || "") : "";
if (logIdx >= 0 && !args[logIdx + 1]) {
  console.error("verify-article-package: --stage-log needs a file");
  process.exit(2);
}
const requireHero = args.includes("--require-hero");
const target = args.find((a, i) => !a.startsWith("--") && !(phaseIdx >= 0 && i === phaseIdx + 1) && !(logIdx >= 0 && i === logIdx + 1));
if (phaseIdx >= 0 && phase !== "pre-review" && phase !== "hero") {
  console.error("verify-article-package: --phase must be pre-review or hero");
  process.exit(2);
}
const packageDir = target ? path.resolve(target) : "";
if (!packageDir || !existsSync(packageDir) || !statSync(packageDir).isDirectory()) {
  console.error("usage: verify-article-package.mjs <packageDir> [--no-write]");
  process.exit(2);
}

let report;
try {
  const hero = stageLog ? { stageLog } : {};
  const options = phase === "pre-review" ? { checks: PRE_REVIEW_CHECKS } : phase === "hero" ? { checks: HERO_CHECKS, requireHero: true, ...hero } : { requireHero, ...hero };
  report = runChecks(loadPackage(packageDir), options);
} catch (error) {
  console.error(`verify-article-package: ${error instanceof Error ? error.message : String(error)}`);
  process.exit(2);
}

const reasons = report.checks.flatMap((c) => c.reasons || []);
const heroBinding = report.checks.find((c) => c.id === "hero_caption_rights")?.binding;
if (!noWrite && phase === "hero") {
  const evalsDir = path.join(packageDir, "evals");
  mkdirSync(evalsDir, { recursive: true });
  writeFileSync(
    path.join(evalsDir, "hero-gate.json"),
    `${JSON.stringify({ phase, ok: report.ok, articleFile: report.articleFile, articleHash: report.articleHash, heroImageFile: heroBinding?.imageFile ?? null, heroImageSha256: heroBinding?.imageSha256 ?? null, heroSidecarSha256: heroBinding?.sidecarSha256 ?? null, checkedAt: new Date().toISOString(), failed: report.failed, reasons, checks: report.checks }, null, 2)}\n`
  );
} else if (!noWrite && phase === "pre-review") {
  const evalsDir = path.join(packageDir, "evals");
  mkdirSync(evalsDir, { recursive: true });
  writeFileSync(
    path.join(evalsDir, "pre-review-gate.json"),
    `${JSON.stringify(
      {
        phase,
        ok: report.ok,
        articleFile: report.articleFile,
        articleHash: report.articleHash,
        checkedAt: new Date().toISOString(),
        passed: report.checks.filter((c) => c.ok).map((c) => c.id),
        failed: report.failed,
        checks: report.checks,
      },
      null,
      2
    )}\n`
  );
} else if (!noWrite) {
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

console.log(JSON.stringify({ ok: report.ok, packageDir, failed: report.failed, reasons, skipped: report.skipped, checks: report.checks }, null, 2));
process.exit(report.ok ? 0 : 1);
