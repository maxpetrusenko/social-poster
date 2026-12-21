/** Character limits for the free post length checker (seo_h012). */
export type PlatformLimit = { id: string; name: string; limit: number; note: string };

export const PLATFORM_LIMITS: PlatformLimit[] = [
  { id: "x", name: "X (standard account)", limit: 280, note: "Every link counts as 23. Emoji and CJK characters count as 2." },
  { id: "threads", name: "Threads", limit: 500, note: "Text posts." },
  { id: "bluesky", name: "Bluesky", limit: 300, note: "Counted in graphemes." },
  { id: "mastodon", name: "Mastodon (default)", limit: 500, note: "Every link counts as 23. Instances can set their own limit." },
  { id: "instagram", name: "Instagram caption", limit: 2200, note: "Only the first lines show before \"more\"." },
  { id: "linkedin", name: "LinkedIn post", limit: 3000, note: "Only the first lines show before \"see more\"." },
];

export const X_LINK_LENGTH = 23;
const URL_RE = /https?:\/\/[^\s]+/g;
const TRAILING_PUNCT_RE = /[.,!?)]+$/;
const EMOJI_RE = /\p{Extended_Pictographic}|\p{Regional_Indicator}|\u20E3/u;

/** Replace each link with 23 placeholder characters; trailing punctuation stays outside the link. */
function shortenLinks(text: string): string {
  return text.replace(URL_RE, (m) => {
    const trail = TRAILING_PUNCT_RE.exec(m)?.[0] ?? "";
    return "x".repeat(X_LINK_LENGTH) + trail;
  });
}

/** twitter-text v3 weight: 1 for Latin-like ranges, 2 for everything else. */
function codePointWeight(cp: number): number {
  if (
    (cp >= 0 && cp <= 4351) ||
    (cp >= 8192 && cp <= 8205) ||
    (cp >= 8208 && cp <= 8223) ||
    (cp >= 8242 && cp <= 8247)
  ) {
    return 1;
  }
  return 2;
}

/** Weighted length as X counts it: emoji sequences = 2, CJK = 2 per character. */
export function xWeightedLength(text: string): number {
  const norm = text.normalize("NFC");
  let total = 0;
  const segs: string[] =
    typeof Intl !== "undefined" && "Segmenter" in Intl
      ? Array.from(new Intl.Segmenter(undefined, { granularity: "grapheme" }).segment(norm), (x) => x.segment)
      : Array.from(norm);
  for (const g of segs) {
    if (EMOJI_RE.test(g)) {
      total += 2;
      continue;
    }
    for (const ch of g) total += codePointWeight(ch.codePointAt(0)!);
  }
  return total;
}

/** Number of user-perceived characters (emoji and accents count once). */
export function graphemeCount(text: string): number {
  if (typeof Intl !== "undefined" && "Segmenter" in Intl) {
    const seg = new Intl.Segmenter(undefined, { granularity: "grapheme" });
    return Array.from(seg.segment(text)).length;
  }
  return Array.from(text).length;
}

/** Length of the post on one platform. X counts each link as 23 characters. */
export function postLength(platformId: string, text: string): number {
  if (platformId === "x") return xWeightedLength(shortenLinks(text));
  if (platformId === "mastodon") return graphemeCount(shortenLinks(text));
  return graphemeCount(text);
}

export function remaining(platform: PlatformLimit, text: string): number {
  return platform.limit - postLength(platform.id, text);
}

export const TOOL_TITLE = "Post Length Checker for X, Threads, LinkedIn | SMM Agent";
export const TOOL_DESCRIPTION =
  "Paste a draft and see how many characters it uses on X, Threads, Bluesky, Mastodon, Instagram and LinkedIn. Free, runs in your browser.";
export const TOOL_H1 = "Post length checker";
export const TOOL_INTRO =
  "This post length checker shows how much room a draft has on X, Threads, Bluesky, Mastodon, Instagram and LinkedIn. Nothing you type leaves your browser.";

/** Date the tool page last changed in a way that matters (sitemap lastmod). */
export const TOOLS_LASTMOD = "2026-12-21";
