import { readdirSync, readFileSync, statSync } from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

// Enforces the product rule "no dark mode" that used to live in AGENTS.md.
// The app forces a light color-scheme in globals.css, so Tailwind `dark:` variants and
// `.dark` selectors would never render as intended and signal a drifting design.
const SRC = path.resolve(__dirname, "../..");
const EXTENSIONS = new Set([".ts", ".tsx", ".css"]);
const DARK_VARIANT = /(^|[\s"'`:])dark:[\w[-]/;
const DARK_SELECTOR = /(^|[^\w-])\.dark(?![\w-])/;
const DARK_CONFIG = /darkMode\s*:/;

function walk(dir: string): string[] {
  return readdirSync(dir).flatMap((name) => {
    const full = path.join(dir, name);
    if (statSync(full).isDirectory()) return name === "__tests__" ? [] : walk(full);
    return EXTENSIONS.has(path.extname(name)) ? [full] : [];
  });
}

describe("no dark mode", () => {
  it("has no Tailwind dark: variants, .dark selectors or darkMode config in src", () => {
    const offenders = walk(SRC).flatMap((file) =>
      readFileSync(file, "utf8")
        .split("\n")
        .flatMap((line, i) =>
          DARK_VARIANT.test(line) || DARK_SELECTOR.test(line) || DARK_CONFIG.test(line)
            ? [`${path.relative(SRC, file)}:${i + 1}: ${line.trim()}`]
            : [],
        ),
    );
    expect(offenders).toEqual([]);
  });
});
