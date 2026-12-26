import type { BirdTweet } from "@/lib/replies/bird";
import type { XLikedMedia } from "@/lib/x-liked-autopost-format";

export const THREAD_PART_DIVIDER = "\n---\n";
export const DIVIDER_SPLIT_PATTERN = /\n[ \t]*---[ \t]*\n/;
const THREAD_ROOT_SIGNAL_RE =
  /\(\s*1\s*\/\s*(?:[2-9]|[12]\d)\s*\)|(?:^|\s)1\s*\/\s*(?:[2-9]|[12]\d)(?:\b|$)|🧵/i;
const TRAILING_COUNTER_RE = /\s*\(\s*\d+\s*\/\s*\d+\s*\)\s*$/;
const LEADING_COUNTER_RE = /^\s*\d+\s*\/\s*\d+\s+/;

export type XLikedThreadContext = {
  isThread: boolean;
  partCount: number;
  tweets: BirdTweet[];
  combinedRawText: string;
  combinedCleanText: string;
  allRawUrls: string[];
  fallbackMedia: XLikedMedia | null;
};

function normalizeHandle(value?: string | null) {
  return value?.trim().replace(/^@/, "").toLowerCase() || "";
}

function getLocalAuthor(tweet: BirdTweet): string {
  return tweet.author?.username || tweet.authorId || "unknown";
}

function getLocalText(tweet: BirdTweet): string {
  return tweet.text || "";
}

function getLocalReplyCount(tweet: BirdTweet): number {
  return tweet.replyCount || tweet.public_metrics?.reply_count || 0;
}

function sameAuthor(root: BirdTweet, candidate: BirdTweet) {
  const rootId = root.authorId?.trim();
  const candId = candidate.authorId?.trim();
  if (rootId && candId) return rootId === candId;

  const rootHandle = normalizeHandle(getLocalAuthor(root));
  const candHandle = normalizeHandle(getLocalAuthor(candidate));
  return Boolean(rootHandle && candHandle && rootHandle !== "unknown" && rootHandle === candHandle);
}

function tweetTimestamp(tweet: BirdTweet): number {
  const raw = tweet.createdAt || tweet.created_at;
  if (!raw) return Number.POSITIVE_INFINITY;
  const parsed = Date.parse(raw);
  return Number.isFinite(parsed) ? parsed : Number.POSITIVE_INFINITY;
}

/** Detect whether a liked tweet is the root of a multi-part X thread. */
export function detectThreadRootSignal(tweet: BirdTweet): boolean {
  const text = getLocalText(tweet);
  if (!text.trim()) return false;
  if (THREAD_ROOT_SIGNAL_RE.test(text)) return true;
  return getLocalReplyCount(tweet) >= 1 && /\bthread\b/i.test(text);
}

/**
 * Walk a conversation slice from `root` along sequential self-replies by the
 * same author, ignoring third-party replies and avoiding cycles.
 */
export function extractAuthorThreadChain(
  root: BirdTweet,
  conversationTweets: BirdTweet[],
  maxParts = 12
): BirdTweet[] {
  const rootId = root.id?.trim();
  if (!rootId || !Array.isArray(conversationTweets) || conversationTweets.length === 0) {
    return [root];
  }

  const byParent = new Map<string, BirdTweet[]>();
  for (const tweet of conversationTweets) {
    const tid = tweet.id?.trim();
    const parentId = tweet.inReplyToStatusId?.trim();
    if (!tid || !parentId || tid === rootId) continue;
    if (!sameAuthor(root, tweet)) continue;
    const bucket = byParent.get(parentId) ?? [];
    bucket.push(tweet);
    byParent.set(parentId, bucket);
  }

  for (const bucket of byParent.values()) {
    bucket.sort((a, b) => tweetTimestamp(a) - tweetTimestamp(b) || (a.id ?? "").localeCompare(b.id ?? ""));
  }

  const chain: BirdTweet[] = [root];
  const seen = new Set<string>([rootId]);
  let currentId = rootId;

  while (chain.length < maxParts) {
    const nextCandidates = (byParent.get(currentId) ?? []).filter((tw) => {
      const tid = tw.id?.trim();
      return Boolean(tid && !seen.has(tid));
    });
    if (nextCandidates.length === 0) break;
    const next = nextCandidates[0];
    const nextId = next.id?.trim();
    if (!nextId) break;
    seen.add(nextId);
    chain.push(next);
    currentId = nextId;
  }

  return chain;
}

/** Format ordered thread tweets into combined raw and cleaned writer inputs. */
export function buildThreadSourceTexts(
  chain: BirdTweet[],
  cleanFn: (s: string) => string
): { combinedRawText: string; combinedCleanText: string } {
  if (chain.length <= 1) {
    const raw = chain[0] ? getLocalText(chain[0]) : "";
    return { combinedRawText: raw, combinedCleanText: cleanFn(raw) };
  }

  const total = chain.length;
  const rawParts = chain.map((tw, idx) => `[Part ${idx + 1}/${total}]\n${getLocalText(tw).trim()}`);
  const cleanParts = chain
    .map((tw, idx) => {
      const cleaned = cleanFn(getLocalText(tw)).trim();
      return cleaned ? `[Part ${idx + 1}/${total}]\n${cleaned}` : "";
    })
    .filter(Boolean);

  return {
    combinedRawText: rawParts.join("\n\n"),
    combinedCleanText: cleanParts.join("\n\n"),
  };
}

/** Split a drafted multi-part thread on explicit `---` divider lines. */
export function splitDraftThreadParts(content: string): string[] {
  return content
    .trim()
    .split(DIVIDER_SPLIT_PATTERN)
    .map((part) => part.trim())
    .filter(Boolean);
}

/** Remove `---` dividers and `(k/N)` counters so single-post targets read smoothly. */
export function stripThreadMarkersForSinglePost(content: string): string {
  const parts = splitDraftThreadParts(content);
  const cleaned = (parts.length > 0 ? parts : [content.trim()])
    .map((part) =>
      part
        .replace(LEADING_COUNTER_RE, "")
        .replace(TRAILING_COUNTER_RE, "")
        .trim()
    )
    .filter(Boolean);

  return cleaned.join("\n\n").replace(/\n{3,}/g, "\n\n").trim();
}
