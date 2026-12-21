/** Character limits for the free post length checker (seo_h012). */
export type PlatformLimit = { id: string; name: string; limit: number; note: string };

export const PLATFORM_LIMITS: PlatformLimit[] = [
  { id: "x", name: "X (standard account)", limit: 280, note: "Every link counts as 23 characters." },
  { id: "threads", name: "Threads", limit: 500, note: "Text posts." },
  { id: "bluesky", name: "Bluesky", limit: 300, note: "Counted in graphemes." },
  { id: "mastodon", name: "Mastodon (default)", limit: 500, note: "Instances can set their own limit." },
  { id: "instagram", name: "Instagram caption", limit: 2200, note: "Only the first lines show before \"more\"." },
  { id: "linkedin", name: "LinkedIn post", limit: 3000, note: "Only the first lines show before \"see more\"." },
];

export const X_LINK_LENGTH = 23;
const URL_RE = /https?:\/\/[^\s]+/g;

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
  if (platformId === "x") {
    return graphemeCount(text.replace(URL_RE, "x".repeat(X_LINK_LENGTH)));
  }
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
