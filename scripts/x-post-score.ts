#!/usr/bin/env -S npx tsx
/**
 * x-post-score --text "..." | --text-file F | --json FILE [--kind original|reply|quote] [--media]
 * Prints, per post, the gate verdict (content rules only, no history) plus the 0-100 bookmark quality score.
 * --json takes bird output ({tweets:[{id,text,likeCount,...}]}) or an array of such objects; prints one JSON array.
 * Deterministic: no network, no LLM.
 */
import fs from "node:fs";
import { scoreXPost } from "../src/lib/x-post-gate/bookmark-lints";
import { evaluateXPost } from "../src/lib/x-post-gate/engine";
import { loadXGateConfig } from "../src/lib/x-post-gate/rules-config";
import type { XPostKind } from "../src/lib/x-post-gate/types";

const FIXED_NOW = Date.parse("2026-12-07T15:00:00Z"); // 10:00 ET: outside quiet hours, so only content rules speak

function arg(name: string): string | undefined {
  const i = process.argv.indexOf(`--${name}`);
  return i >= 0 ? process.argv[i + 1] : undefined;
}

function evaluate(text: string, kind: XPostKind, media: boolean) {
  const config = loadXGateConfig();
  const verdict = evaluateXPost({ kind, text, media }, { config, history: [], now: FIXED_NOW });
  const { score, checks } = scoreXPost({ text, media });
  return { score, verdict: verdict.verdict, failures: verdict.failures, warnings: verdict.warnings, checks: checks.map((c) => ({ id: c.id, pass: c.pass })) };
}

const kind = (arg("kind") as XPostKind | undefined) ?? "original";
const media = process.argv.includes("--media");
const jsonFile = arg("json");
if (jsonFile) {
  const raw = JSON.parse(fs.readFileSync(jsonFile, "utf8"));
  const tweets: Array<Record<string, unknown>> = Array.isArray(raw) ? raw : raw.tweets;
  const out = tweets.map((t) => ({
    id: t.id,
    likes: t.likeCount,
    author: (t.author as { username?: string } | undefined)?.username,
    text: t.text,
    ...evaluate(String(t.text ?? ""), kind, media),
  }));
  process.stdout.write(`${JSON.stringify(out, null, 1)}\n`);
} else {
  const textFile = arg("text-file");
  const text = arg("text") ?? (textFile ? fs.readFileSync(textFile, "utf8") : undefined);
  if (text === undefined) {
    process.stderr.write("x-post-score: --text, --text-file or --json required\n");
    process.exit(2);
  }
  const result = evaluate(text, kind, media);
  process.stdout.write(`${JSON.stringify(result)}\n`);
  process.exit(result.verdict === "block" ? 1 : 0);
}
