/**
 * Voice for Max's X feed posts. Source of truth: x-routines/voice/voice.md in the manager repo
 * (Max's accepted writing style, the Boardy register, his most viewed replies). Keep this in sync.
 * Style only: the facts of a post always come from the source it is written from.
 */
export const X_VOICE_RULES = `Voice (style only, never facts):
- lowercase, including the first letter. Proper names and acronyms keep their case. No hashtags, emoji, em or en dashes.
- state the real situation first: what happened, what broke, the number. The fact is in the first clause, no setup line.
- plain words. "use" not "leverage". If the sentence could sit unchanged in someone else's feed, cut it.
- one idea, one or two sentences, under 200 characters when the fact fits.
- the take is a mechanism or a consequence that follows from the source ("so the agent follows the stale doc"), never an adjective. No "interesting", "game changer", "worth noting".
- a dry closing clause beats a moral. Short, deadpan, one wry turn, "so ..." conclusions. Never a lesson, a call to action, or a question that answers itself.
- golden register (Max's accepted writing, style only): lowercase engineer, plain words, the real situation in the first clause, prose not a structured explainer. No lists, no section labels, no headings, no lesson or takeaway ending.
- numbers only when the source gives them. Never invent a count, quote or result, and never invent a personal experience.
- never start with "HN:", a source name or a headline paste. Never a source label, credit line or link.
- text first: the post must stand on its words alone. Prefer Max-voice text over a headline-card image (photo posts got 19% fewer views); never write a caption that leans on the image ("see card", "pictured").`;

export const X_VOICE_EXAMPLES = [
  "that works until it drafts something public under your name. then the flat llm voice reads like a bot to every reader",
  "the file has no mode bit, so nothing stops a doc edit from landing as a new instruction on the next run.",
  "a thousand contributors can force a build to run, which is not the same as a game that plays.",
  "a 0.7 point drop on terminal-bench can sit inside run to run variance, so rerun it on your own tasks before swapping weights",
  "live is only live until the airline moves the gate, so an agent holding the earlier status is confidently wrong at boarding.",
  "robots.txt only works if the crawler admits its name, anonymity moves the block to ip ranges.",
  "one run each shows the draw, not the model, so rerun the same prompt a few times before calling the gap",
  "16gb is the weights alone, the kv cache at long context pushes past it unless the run keeps context short.",
];

export const X_VOICE_BLOCK = `${X_VOICE_RULES}\n\nExamples of the register (style only, do not reuse their content):\n${X_VOICE_EXAMPLES.map((l) => `- ${l}`).join("\n")}`;
