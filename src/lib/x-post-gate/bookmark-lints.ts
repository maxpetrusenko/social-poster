/**
 * Deterministic checks learned from Max's X bookmarks (299 posts, 167 builder posts, top vs bottom quartile)
 * plus the confidentiality deny list ported from the mini's x-routines/xr_safety.py.
 * Pure functions, no network, no LLM. TS only (the mini Python twin needs a parity port).
 */
import { extractUrls } from "./text";
import type { XPostInput } from "./types";

// ---------------------------------------------------------------- A. confidentiality (severity block)

export type ConfidentialTerm = { id: string; re: RegExp; say: string };

/**
 * Ported from xr_safety.py (safety-2): JOHTO, CLIENT_EMPLOYER, BRAND, host names. Added 2026-12-07: Dawn and Studio in the
 * Mercor sense. Max's rule: never name Project Dawn, but "our recorder" is fine.
 */
export const CONFIDENTIAL_TERMS: ConfidentialTerm[] = [
  {
    id: "dawn_project",
    re: /\bproject\s+dawn\b|\bdawn\s+(?:tasks?|runs?|lanes?|queue|handbook|checker|golden|flow|recordings?)\b|\bdawn[- ]task[- ]flow\b|\bdawn[- ]golden\b/i,
    say: 'say "our recorder"',
  },
  {
    id: "studio_mercor",
    re: /\bstudio[- ](?:tasks?|fields?|typ\w*|sign-?in|sessions?|runs?|lanes?|tabs?|pages?)\b|\bmercor studio\b/i,
    say: 'say "the recording tool" or drop it',
  },
  { id: "tantra", re: /tantra/i, say: 'say "Wellness"' },
  {
    id: "mercor_family",
    re: /mercor|johto|\bodin\b|\bfable\b|masterball|annotation|human[- ]?typ|\btyper\b|keystroke|\b(?:task|prompt)[ -](?:id|prep|handoff|bank|db|database|pool)\b|\bticket[ -](?:prep|handoff|bank|db|database|pool)\b|task[ -]prep|opening prompt|submission fields?|pre-submit|prompt approval|autosync|run[ -]counter|run-end\b|run-flow\b|\bgolden\b|ai[- ]detection|\bqc\b|autoqc|\brejections?\b|accepted examples?|goal[- ]writing|claim clock|offboarding/i,
    say: "drop it, describe the engineering idea only",
  },
  {
    id: "client_or_employer",
    re: /\bclient (?:seat|account|access|work|team|data|name|site|project|call)s?\b|\b(?:my|his|a|the|for|of|our) clients?\b(?! (?:side|code|lib))|\bemployers?\b|\bcontract(?:or|ing)? (?:work|role|gig)\b|\bgig\b|\bpaid task|\bpay rate|\bhourly (?:rate|pay)\b|\bpay ?(?:out|roll)s?\b|\bscale ai\b|\bsurge ai\b|\boutlier\b|\bturing\b|\bremotasks\b|\bdataannotation\b|\bappen\b|\btoloka\b|\bhandshake ai\b|\bcompensation\b|\bsalary\b/i,
    say: "drop it",
  },
  {
    id: "host_names",
    re: /\bmaxiclaw\b|\buniclaw\b|\bmaxsmacmini\b|\bmini\b(?!-)|\bmac mini\b|\bssh (?:pro|mini)\b/i,
    say: 'say "my server"',
  },
];

/** Bare words that are fine in other senses. Warn only (severity warn rule). */
export const CONFIDENTIAL_SOFT_TERMS: ConfidentialTerm[] = [
  {
    id: "dawn_plain",
    // "dawn" as time of day is fine: at/before/by/since/until/from/till dawn, dawn of, the dawn, dawn chorus.
    re: /(?<!\b(?:at|before|by|since|until|till|from|after|the|of|dusk to|pre)\s)\bdawn\b(?!\s+(?:of|chorus|patrol|raid|light|breaks?))/gi,
    say: 'if it means the Mercor project, say "our recorder"',
  },
  {
    id: "studio_plain",
    re: /(?<!\b(?:visual|sound|recording|design|film|photo|movie|art|yoga|dance|music|tv|dev|android|xcode)\s)\bstudio\b(?!\s+(?:code|ghibli|display|monitor|microphone|mic|lights?|gear|album|session\s+musician))/gi,
    say: 'if it means the Mercor tool, drop it or say "the recording tool"',
  },
];

function hits(text: string, terms: ConfidentialTerm[]): string[] {
  const out: string[] = [];
  for (const term of terms) {
    const re = new RegExp(term.re.source, term.re.flags.includes("g") ? term.re.flags : `${term.re.flags}g`);
    const seen = new Set<string>();
    for (const match of text.matchAll(re)) {
      const word = match[0].trim().toLowerCase();
      if (seen.has(word)) continue;
      seen.add(word);
      out.push(`"${match[0].trim()}" (${term.id}): ${term.say}`);
    }
  }
  return out;
}

export function confidentialHits(text: string): string[] {
  return hits(text, CONFIDENTIAL_TERMS);
}

export function confidentialSoftHits(text: string): string[] {
  return hits(text, CONFIDENTIAL_SOFT_TERMS);
}

// ---------------------------------------------------------------- B. quality checks (severity warn)

export type QualityCheck = { id: string; pass: boolean; points: number; weight: number; reason: string };

const NUMBER_UNIT = /\b\d[\d,.]*\s?(?:x|%|k|ms|s|min|mins|minutes?|hours?|hrs?|days?|weeks?|agents?|files?|repos?|prs?|commits?|jobs?|tests?|rules?|lines?|posts?|likes?|replies|rows?|runs?|users?|stars?)\b|\$\s?\d|\b\d{2,}\b|\bpr \d+\b/i;
const ANY_DIGIT = /\d/;
const BACKTICK = /`[^`\n]+`/;
const QUOTED = /["“][^"”\n]{6,}["”]/;
const FILENAME = /\b[\w-]+\.(?:md|json|py|ts|tsx|js|sh|rs|toml|yml|yaml|html)\b/i;
const SLASH_CMD = /(?:^|\s)\/[a-z][\w-]{2,}\b/;
const IMPERATIVE = /^(?:if you (?:think|want|are|have)\b.*\b(?:try|use|ask|run)\b|(?:ask|tell|try|use|start|stop|send|run|read|give|get|here's)\b)/i;
const PROOF_ANY = new RegExp(
  [NUMBER_UNIT.source, ANY_DIGIT.source, BACKTICK.source, FILENAME.source, "https?:\\/\\/\\S+"].join("|"),
  "i"
);
const CLAIM_WORDS = /\b(?:how|here'?s|thread|important|matters?|key|better|best|powerful|improves?|transforms?|the reason|the secret|lesson)\b|:/i;
const CONTRAST = /\b(?:shouldn'?t|instead of|no longer|stop|rather than|vs\.?|not .{1,40}\bbut\b|isn'?t|aren'?t|can'?t fail)\b|->|→/i;
const HASHTAG = /(?:^|\s)#\w/;
const HYPE =
  /\b(?:excited|thrilled|game.?chang\w*|revolution\w*|supercharg\w*|unlock\w*|mind.?blow\w*|insane|nobody is talking about|quietly|about to (?:kill|change)|cooked)\b|\u{1F6A8}|\u{1F525}|\bHOLY\b/iu;
const LAUNCH = /\b(?:introducing|announcing|launch(?:ed|ing)|just shipped|now live|open.?sourc(?:ed|ing)|meet)\b/i;

export function firstLines(text: string, n = 2): string {
  return text
    .split("\n")
    .map((l) => l.trim())
    .filter(Boolean)
    .slice(0, n)
    .join("\n");
}

export function hasArtifact(text: string, media = false): boolean {
  return (
    media ||
    BACKTICK.test(text) ||
    QUOTED.test(text) ||
    FILENAME.test(text) ||
    SLASH_CMD.test(text) ||
    /\bgithub\.com\/[\w.-]+\/[\w.-]+/i.test(text) ||
    extractUrls(text).length > 0
  );
}

/** Replace each URL with same-length filler so digits and ":" inside links never count as proof or claim. */
function maskUrls(text: string): string {
  return text.replace(/https?:\/\/\S+/gi, (m) => "U".repeat(m.length));
}

/** True when the first claim word comes before any number, artifact or link (claim before proof). */
function claimBeforeProof(text: string): boolean {
  const masked = maskUrls(text);
  const claim = CLAIM_WORDS.exec(masked);
  if (!claim) return false;
  const indexes = [PROOF_ANY.exec(masked)?.index, /https?:\/\/\S+/i.exec(text)?.index].filter(
    (i): i is number => typeof i === "number"
  );
  if (indexes.length === 0) return true;
  return claim.index < Math.min(...indexes);
}

export function qualityChecks(input: Pick<XPostInput, "text" | "media" | "link">): QualityCheck[] {
  const text = input.text;
  const head = maskUrls(firstLines(text, 2));
  const lines = text.split("\n").map((l) => l.trim()).filter(Boolean);
  const first = lines[0] ?? "";
  const urls = extractUrls(text);
  const out: QualityCheck[] = [];
  const add = (id: string, pass: boolean, weight: number, reason: string) =>
    out.push({ id, pass, points: pass ? weight : 0, weight, reason });

  const resultFirst = NUMBER_UNIT.test(head) || ANY_DIGIT.test(head) || BACKTICK.test(head) || FILENAME.test(head) || QUOTED.test(head);
  add(
    "bq_result_first",
    resultFirst,
    22,
    "no number or concrete artifact in the first 2 lines; top builder bookmarks lead with the result (e.g. 47 listings removed, 59% more context, 200,000 ops/day)"
  );

  add(
    "bq_proof_before_claim",
    !claimBeforeProof(text),
    14,
    'an abstract claim word (how, here\'s, key, better, ":") comes before any number, artifact or link; show the proof first (vibeeval 46k likes: result line with counts, then "how")'
  );

  add(
    "bq_concrete_artifact",
    hasArtifact(text, input.media),
    20,
    "no concrete artifact (backticked command, filename, quoted prompt, repo or link, screenshot); 59% of top-quartile bookmarks carry one"
  );

  add(
    "bq_no_hashtags",
    !HASHTAG.test(text),
    8,
    "hashtag present; 0% of top-quartile bookmarks use one, 7% of the bottom"
  );

  const hype = HYPE.exec(text);
  const hypeOk = !hype || ANY_DIGIT.test(text.slice(hype.index));
  add(
    "bq_no_hype",
    hypeOk,
    8,
    `hype word "${hype?.[0] ?? ""}" with no number after it; practitioner bookmarks (steipete, mitchellh, thdxr) use none`
  );

  add(
    "bq_no_question_ending",
    !text.trim().endsWith("?"),
    8,
    "ends with a question; 4 of 299 bookmarks do. Builder posts assert, they do not ask"
  );

  // Launch format: "Introducing X" on line 1, the link last and never in line 1, at most one link.
  const launch = LAUNCH.test(first);
  let launchProblem = "";
  if (launch) {
    if (!/^\s*introducing\b/i.test(first)) launchProblem = 'launch post should open with "Introducing X"';
    else if (urls.length > 1) launchProblem = "launch post has more than one link";
    else if (urls.length === 1 && extractUrls(first).length > 0) launchProblem = "link is in line 1; put it last";
    else if (urls.length === 1 && !new RegExp(`${urls[0].replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}\\s*$`).test(text))
      launchProblem = "link is not last";
  }
  add(
    "bq_launch_format",
    launchProblem === "",
    5,
    `${launchProblem || "launch format"} (vercel "Introducing eve" 7332 likes, poteto "introducing samwise" 6677, link last)`
  );

  // Bonus: contrast / reframe opener (39% of top quartile vs 24% of bottom).
  add("bq_contrast_opener", CONTRAST.test(head), 7, "optional bonus: contrast or reframe in the first 2 lines (39% of top vs 24% of bottom)");
  // Bonus: imperative opener with a copy-pasteable action (17% of top quartile, 0% of bottom).
  add("bq_imperative_opener", IMPERATIVE.test(first), 8, "optional bonus: imperative opener (ask, try, use, run; 17% of top vs 0% of bottom)");
  return out;
}

export type PostScore = { score: number; checks: QualityCheck[]; confidential: string[] };

/** 0-100. Each check carries a weight (sums to 100). Confidential hits are reported alongside, not folded in. */
export function scoreXPost(input: Pick<XPostInput, "text" | "media" | "link">): PostScore {
  const checks = qualityChecks(input);
  const score = checks.reduce((sum, c) => sum + c.points, 0);
  return { score, checks, confidential: confidentialHits(input.text) };
}

export const QUALITY_SCORE_FLOOR = 60;

/** Lint functions registered in DEFAULT_LINTS. The check ids double as rule ids in x-post-rules.json. */
export const BOOKMARK_LINTS: Record<string, (input: XPostInput, rule: Record<string, unknown>) => string[]> = {
  confidential_terms: (input) => confidentialHits(input.text),
  confidential_plain_words: (input) => confidentialSoftHits(input.text),
  quality_score: (input, rule) => {
    const floor = typeof rule.floor === "number" ? rule.floor : QUALITY_SCORE_FLOOR;
    const { score } = scoreXPost(input);
    return score < floor ? [`score ${score}/100, floor ${floor} (bookmark-pattern quality score)`] : [];
  },
  ...Object.fromEntries(
    [
      "bq_result_first",
      "bq_proof_before_claim",
      "bq_concrete_artifact",
      "bq_no_hashtags",
      "bq_no_hype",
      "bq_no_question_ending",
      "bq_launch_format",
    ].map((id) => [
      id,
      (input: XPostInput) => {
        const check = qualityChecks(input).find((c) => c.id === id);
        return check && !check.pass ? [check.reason] : [];
      },
    ])
  ),
};
