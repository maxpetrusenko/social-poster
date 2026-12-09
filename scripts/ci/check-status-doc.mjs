// "Status doc: docs/tasks.md (keep updated)".
// A PR that changes non-test source under src/ should also advance the `Last updated:` line of docs/tasks.md.
// Advisory by default (prints a warning, exit 0) so trivial fixes and parallel PRs are not blocked.
// Strict mode (STATUS_DOC_STRICT=1, set by PR Gate when the PR has the `status-doc` label) exits 1 instead.
// usage: node scripts/ci/check-status-doc.mjs <base-ref>   (e.g. origin/main)
import { execFileSync } from "node:child_process";

const base = process.argv[2];
if (!base) {
  console.error("usage: check-status-doc.mjs <base-ref>");
  process.exit(2);
}
const strict = process.env.STATUS_DOC_STRICT === "1";
const git = (...args) => execFileSync("git", args, { encoding: "utf8" });
const changed = git("diff", "--name-only", `${base}...HEAD`).split("\n").filter(Boolean);
const isTest = (f) => /(^|\/)__tests__\//.test(f) || /\.test\.[tj]sx?$/.test(f);
const srcChanged = changed.filter((f) => f.startsWith("src/") && !isTest(f));

// The `Last updated:` date must move forward (or equal today, when another PR already advanced it today).
const today = new Date().toISOString().slice(0, 10);
let advanced = false;
if (changed.includes("docs/tasks.md")) {
  const diff = git("diff", "-U0", `${base}...HEAD`, "--", "docs/tasks.md");
  const oldDate = diff.match(/^-Last updated: (\d{4}-\d{2}-\d{2})/m)?.[1];
  const newDate = diff.match(/^\+Last updated: (\d{4}-\d{2}-\d{2})/m)?.[1];
  advanced = !!newDate && (!oldDate || newDate > oldDate || (newDate === oldDate && oldDate === today));
}

if (srcChanged.length && !advanced) {
  const msg = `docs/tasks.md "Last updated:" was not advanced; changed source:\n${srcChanged.map((f) => `  ${f}`).join("\n")}`;
  if (strict) {
    console.error(msg);
    process.exit(1);
  }
  console.log(`::warning::${msg.split("\n")[0]} (${srcChanged.length} files)`);
  process.exit(0);
}
console.log(`status doc ok (${srcChanged.length} source files changed)`);
