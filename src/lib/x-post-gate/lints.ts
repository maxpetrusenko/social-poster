import { findNoAiSlopIssues } from "../writing/no-ai-slop";
import { lintXVoice } from "../writing/x-voice-lint";
import { assessPostQuality } from "../pipeline/human-post-quality";
import { BOOKMARK_LINTS } from "./bookmark-lints";
import type { XPostInput } from "./types";

export type LintFn = (input: XPostInput, rule: Record<string, unknown>) => string[];

function matchesIgnore(reason: string, ignore: string[]): boolean {
  return ignore.some((pattern) =>
    pattern.endsWith("*") ? reason.startsWith(pattern.slice(0, -1)) : reason === pattern
  );
}

/** Existing checks reused as-is. Returns hit strings; [] is clean. */
export const DEFAULT_LINTS: Record<string, LintFn> = {
  no_ai_slop: (input) =>
    findNoAiSlopIssues(input.text, { shortCopy: true }).map((issue) => issue.code),
  x_voice: (input) => lintXVoice(input.text),
  human_post_quality: (input, rule) => {
    const ignore = Array.isArray(rule.ignore_reasons) ? (rule.ignore_reasons as string[]) : [];
    const result = assessPostQuality(input.text, { title: "" }, "twitter");
    return result.reasons.filter((reason) => !matchesIgnore(reason, ignore));
  },
  ...BOOKMARK_LINTS,
};
