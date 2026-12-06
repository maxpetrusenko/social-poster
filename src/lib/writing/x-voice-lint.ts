/**
 * Mirror of x-routines/xr_voice.lint in the manager repo (the regex unslop lint plus explainer-structure checks used by
 * Max's X lanes on the mini). Keep the two in sync. Returns hit strings; [] is clean.
 */
const DASH = /[—–]/;
const CURLY = /[‘’“”]/;
const AI_TELLS = new RegExp(
  "\\b(delve[sd]?|crucial|robust|seamless(ly)?|leverag(e|es|ed|ing)|comprehensive|notably|" +
    "furthermore|additionally|moreover|pivotal|underscor(e|es|ed|ing)|showcas(e|es|ed|ing)|" +
    "testament|tapestry|intricate|vibrant|enduring|fostering|garner|interplay|utiliz(e|es|ed|ing)|" +
    "facilitat(e|es|ed|ing)|paradigm|nexus|bedrock|flywheel|north star|" +
    "in conclusion|it'?s worth noting|it is important to note|plays? an? (key|vital|crucial|pivotal) role|" +
    "not just\\b.{0,60}\\bbut\\b|serves? as|stands? as|evolving landscape|" +
    "i hope this helps|great question)\\b",
  "i"
);
const LABELED = /^\s*(turn\s*\d+|t\d+|f\d+|follow[- ]?up\s*\d+)\b[^\n]{0,30}:/im;
const LIST_LINE = /^\s*(?:\d+[.)]|[-*•])\s+\S/gm;
const LABEL_LINE = /^\s*[^\n.!?]{2,60}:\s*$/m;
const LOG_LINE = /^\s*(?:[a-z]{3}\s+\d{1,2},?\s+)?\d{1,2}:\d{2}(?::\d{2})?\s+\S/gim;
const HEADING = /^\s*#{1,6}\s/m;
const LESSON = /(?:the (?:lesson|takeaway|moral)|what carries over|key takeaway|in short|so the rule is|takeaways?:)/i;

export function lintXVoice(text: string): string[] {
  const out: string[] = [];
  if (DASH.test(text)) out.push("em/en dash");
  if (CURLY.test(text)) out.push("curly quotes");
  const m = AI_TELLS.exec(text);
  if (m) out.push(`AI-tell: ${m[0]}`);
  if (LABELED.test(text)) out.push("labeled turn/follow-up lines (write prose)");
  if ((text.match(LIST_LINE) ?? []).length >= 2) out.push("numbered or bulleted list (write prose)");
  if (LABEL_LINE.test(text)) out.push("section label line ending in a colon");
  if ((text.match(LOG_LINE) ?? []).length >= 2) out.push("log-style lines (fold the facts into sentences)");
  if (HEADING.test(text)) out.push("heading");
  if (LESSON.test(text)) out.push("lesson or takeaway framing");
  return out;
}
