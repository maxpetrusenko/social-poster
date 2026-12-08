import { readdirSync, readFileSync, statSync } from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

// Enforces the product rule "no dark mode" that used to live in AGENTS.md.
// The app forces a light color-scheme in globals.css, so Tailwind `dark:` variants and `.dark`
// selectors would never render as intended and signal a drifting design.
// Scope: `dark:` variants inside string literals of .ts/.tsx files, `.dark` selectors in .css files.
// Comments, `obj.dark` property access and sibling test files are ignored.
const SRC = path.resolve(__dirname, "../..");

// One scan over comments and string literals, so a `//` inside a string is not mistaken for a comment.
const TOKEN = /\/\*[\s\S]*?\*\/|\/\/[^\n]*|"(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*'|`(?:[^`\\]|\\.)*`/g;
const DARK_VARIANT = /(^|[\s"'`:])dark:[\w[-]/;
const DARK_SELECTOR = /(^|[^\w-])\.dark(?![\w-])/;

export function darkInScript(text: string): string[] {
  const hits: string[] = [];
  for (const m of text.matchAll(TOKEN)) {
    const token = m[0];
    if (token.startsWith("//") || token.startsWith("/*")) continue;
    if (DARK_VARIANT.test(token)) hits.push(token.slice(0, 80));
  }
  return hits;
}

export function darkInCss(text: string): string[] {
  const stripped = text.replace(/\/\*[\s\S]*?\*\//g, "");
  return stripped.split("\n").filter((line) => DARK_SELECTOR.test(line)).map((l) => l.trim());
}

function walk(dir: string): string[] {
  return readdirSync(dir).flatMap((name) => {
    const full = path.join(dir, name);
    if (statSync(full).isDirectory()) return name === "__tests__" ? [] : walk(full);
    if (/\.test\.[tj]sx?$/.test(name)) return [];
    return [".ts", ".tsx", ".css"].includes(path.extname(name)) ? [full] : [];
  });
}

describe("no dark mode: detector", () => {
  it("flags dark: variants in string literals", () => {
    expect(darkInScript('const c = "bg-white dark:bg-black";')).toHaveLength(1);
    expect(darkInScript("const c = `p-2 dark:text-white`;")).toHaveLength(1);
  });
  it("ignores property access, comments and non-variant text", () => {
    expect(darkInScript("const x = getTheme().dark; const y = colors[0].dark;")).toEqual([]);
    expect(darkInScript("// dark:bg-black in a comment\n/* \"dark:bg-black\" */ const a = 1;")).toEqual([]);
    expect(darkInScript('const url = "https://example.com/a"; const s = "dark mode: off";')).toEqual([]);
  });
  it("flags .dark selectors in css but not .dark-zone or comments", () => {
    expect(darkInCss(".dark .card { color: white; }")).toHaveLength(1);
    expect(darkInCss(".dark-zone { color: white; } /* .dark .x */")).toEqual([]);
  });
});

describe("no dark mode: src", () => {
  it("has no dark: variants or .dark selectors", () => {
    const offenders = walk(SRC).flatMap((file) => {
      const text = readFileSync(file, "utf8");
      const hits = file.endsWith(".css") ? darkInCss(text) : darkInScript(text);
      return hits.map((h) => `${path.relative(SRC, file)}: ${h}`);
    });
    expect(offenders).toEqual([]);
  });
});
