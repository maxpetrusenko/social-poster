// "Status doc: docs/tasks.md (keep updated)": a PR that changes non-test source under src/ must also change docs/tasks.md.
// usage: node scripts/ci/check-status-doc.mjs <base-ref>   (e.g. origin/main)
import { execFileSync } from "node:child_process";

const base = process.argv[2];
if (!base) {
  console.error("usage: check-status-doc.mjs <base-ref>");
  process.exit(2);
}
const changed = execFileSync("git", ["diff", "--name-only", `${base}...HEAD`], { encoding: "utf8" })
  .split("\n")
  .filter(Boolean);
const isTest = (f) => /(^|\/)__tests__\//.test(f) || /\.test\.[tj]sx?$/.test(f);
const srcChanged = changed.filter((f) => f.startsWith("src/") && !isTest(f));
if (srcChanged.length && !changed.includes("docs/tasks.md")) {
  console.error(`docs/tasks.md not updated; changed source:\n${srcChanged.map((f) => `  ${f}`).join("\n")}`);
  process.exit(1);
}
console.log(`status doc ok (${srcChanged.length} source files changed)`);
