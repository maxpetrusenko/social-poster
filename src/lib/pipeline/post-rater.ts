import { X_VOICE_BLOCK } from "@/lib/writing/x-voice";

/**
 * Gate for unattended X feed posts. Same rule as the x-routines rater on the mini: score value, facts and voice
 * 1 to 10, three runs, PASS needs every per-dimension median at 8 or higher and no unverified claim in at
 * least 2 of 3 runs, any errored run is NOT_RUN (a hold, never a pass). On HOLD the reasons go back to a
 * rewrite, up to three rounds. The rater here is the app's own writing model: this host holds no Claude login.
 */
export const RATER_THRESHOLD = 8;
export const RATER_RUNS = 3;
export const MAX_REWRITES = 3;

export type RaterStatus = "PASS" | "HOLD" | "NOT_RUN";

export type PostRating = {
  status: RaterStatus;
  scores?: { value: number; facts: number; voice: number };
  unverified: string[];
  reasons: string[];
};

/** One model call returning the raw reply text. Injected so tests need no network. */
export type RaterCall = (prompt: string) => Promise<string>;
export type RewriteCall = (prompt: string) => Promise<string>;

const DIMS = ["value", "facts", "voice"] as const;

export function buildRaterPrompt(text: string, facts: string): string {
  return `You review one draft X post before it is posted unattended under a person's name. Score 1 to 10 each:
value: would a stranger who does not know the author learn something that holds outside the author's setup;
facts: is every number, name and claim in the post supported by the SOURCE below (you have no tools; correct general knowledge that is not specific needs no source, specifics do);
voice: does it read like the VOICE REFERENCE (lowercase, plain words, the real situation first, a mechanism or consequence instead of an adjective, no selling, no stock framing, no advice ending, no stock AI phrasing, not a headline paste).
Reply with ONLY one JSON object: {"value":n,"facts":n,"voice":n,"unverified":["claim"],"reasons":["short, specific reason a 9 is not an 8, or what to change"]}.

VOICE REFERENCE:
${X_VOICE_BLOCK}

SOURCE:
${facts}

DRAFT:
${text}`;
}

function parseRating(raw: string): PostRating {
  const m = raw.match(/\{[\s\S]*\}/);
  if (!m) throw new Error("no JSON in rater reply");
  const d = JSON.parse(m[0]) as Record<string, unknown>;
  const scores = {} as Record<(typeof DIMS)[number], number>;
  for (const k of DIMS) {
    const n = Number(d[k]);
    if (!Number.isFinite(n)) throw new Error(`rater reply lacks ${k}`);
    scores[k] = n;
  }
  const list = (v: unknown) => (Array.isArray(v) ? v.map(String) : []);
  return { status: "PASS", scores, unverified: list(d.unverified), reasons: list(d.reasons) };
}

function median(values: number[]) {
  return [...values].sort((a, b) => a - b)[Math.floor(values.length / 2)];
}

export async function ratePost(
  text: string,
  facts: string,
  call: RaterCall,
  runs = RATER_RUNS
): Promise<PostRating> {
  const prompt = buildRaterPrompt(text, facts);
  const rs: PostRating[] = [];
  for (let i = 0; i < runs; i++) {
    try {
      rs.push(parseRating(await call(prompt)));
    } catch (err) {
      return {
        status: "NOT_RUN",
        unverified: [],
        reasons: [`rater error: ${err instanceof Error ? err.message : String(err)}`.slice(0, 160)],
      };
    }
  }
  const scores = {
    value: median(rs.map((r) => r.scores!.value)),
    facts: median(rs.map((r) => r.scores!.facts)),
    voice: median(rs.map((r) => r.scores!.voice)),
  };
  const clean = rs.filter((r) => r.unverified.length === 0).length;
  const low = DIMS.filter((k) => scores[k] < RATER_THRESHOLD);
  const reasons = Array.from(new Set(rs.flatMap((r) => r.reasons))).slice(0, 6);
  const unverified = Array.from(new Set(rs.flatMap((r) => r.unverified))).slice(0, 5);
  const needClean = Math.floor(runs / 2) + 1;
  if (low.length > 0 || clean < needClean) {
    return {
      status: "HOLD",
      scores,
      unverified,
      reasons: [
        ...(low.length ? [`median below ${RATER_THRESHOLD}: ${low.join(", ")}`] : []),
        ...(clean < needClean ? [`unverified claims in ${runs - clean} of ${runs} runs`] : []),
        ...reasons,
      ],
    };
  }
  return { status: "PASS", scores, unverified: [], reasons };
}

export function rewritePrompt(input: {
  previous: string;
  facts: string;
  rating: PostRating;
  hardProblems: string[];
}): string {
  const notes = [
    `scores ${JSON.stringify(input.rating.scores ?? {})}`,
    ...input.rating.reasons,
    ...input.rating.unverified.map((u) => `unverified, drop or soften: ${u}`),
    ...input.hardProblems.map((p) => `hard rule broken: ${p}`),
  ];
  return `Rewrite this X post so it passes review. Keep only facts the SOURCE supports. No new numbers, no links, no hashtags, no emoji, no dashes, 275 characters at most. Fix every note. If a claim is unverified, drop it instead of inventing support.

${X_VOICE_BLOCK}

NOTES:
${notes.map((n) => `- ${n}`).join("\n")}

SOURCE:
${input.facts}

PREVIOUS DRAFT:
${input.previous}

Return the post text only. No quotes, no explanation.`;
}

export type GateResult = {
  ok: boolean;
  text: string;
  rounds: Array<{ round: number; status: RaterStatus; scores?: PostRating["scores"]; reasons: string[] }>;
};

/**
 * Rate, then rewrite on the rater's reasons until it passes or the rewrites run out. `hardCheck` returns the
 * code-level problems of a candidate (length, slop patterns); a candidate that breaks one is never rated.
 */
export async function gatePost(input: {
  text: string;
  facts: string;
  rate: RaterCall;
  rewrite: RewriteCall;
  hardCheck: (candidate: string) => string[];
  clean?: (candidate: string) => string;
}): Promise<GateResult> {
  const rounds: GateResult["rounds"] = [];
  let text = input.text;
  let hard: string[] = [];
  let rating: PostRating | null = null;
  let needRate = true;
  for (let i = 0; i <= MAX_REWRITES; i++) {
    if (needRate) {
      rating = await ratePost(text, input.facts, input.rate);
      needRate = false;
      rounds.push({ round: i, status: rating.status, scores: rating.scores, reasons: rating.reasons });
      if (rating.status === "PASS") return { ok: true, text, rounds };
      if (rating.status === "NOT_RUN") return { ok: false, text, rounds };
    }
    if (i === MAX_REWRITES || !rating) break;
    let next = "";
    try {
      next = (await input.rewrite(rewritePrompt({ previous: text, facts: input.facts, rating, hardProblems: hard }))).trim();
      next = (input.clean ? input.clean(next) : next).trim();
    } catch {
      hard = ["the last rewrite call failed"];
      continue;
    }
    hard = next ? input.hardCheck(next) : ["the last rewrite was empty"];
    if (hard.length === 0) {
      text = next;
      needRate = true;
    }
  }
  return { ok: false, text, rounds };
}
