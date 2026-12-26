import { describe, expect, it, vi } from "vitest";

vi.mock("server-only", () => ({}));

import { parseThreadChunks } from "@/components/platform-post-preview-helpers";
import { resolveBirdThreadParts } from "@/lib/pipeline/bird-publisher";
import type { BirdTweet } from "@/lib/replies/bird";
import { buildXLikedPlatformOverrides } from "@/lib/x-liked-autopost";
import { buildXLikedPlatformPostContent } from "@/lib/x-liked-autopost-format";
import {
  buildThreadSourceTexts,
  detectThreadRootSignal,
  extractAuthorThreadChain,
  stripThreadMarkersForSinglePost,
} from "@/lib/x-liked-autopost-thread";
import {
  buildXLikedAutopostWriterPrompt,
  getXLikedAutopostContentRejection,
} from "@/lib/x-liked-autopost-writer";

const SHONU_CHAIN: BirdTweet[] = [
  {
    id: "1001",
    authorId: "auth-shonu",
    author: { username: "shonuudle", name: "shonu" },
    createdAt: "Fri Dec 25 23:47:05 +0000 2026",
    replyCount: 67,
    text: "Last week I asked if big LLMs are a tiny reasoning core wrapped in trivia. We cut 87.5% to 99.5% of MoE neurons out of Qwen4-35B in ~20s on a Mac Studio. (1/7)",
  },
  {
    id: "1002",
    authorId: "auth-shonu",
    author: { username: "shonuudle", name: "shonu" },
    inReplyToStatusId: "1001",
    createdAt: "Fri Dec 25 23:47:05 +0000 2026",
    media: [{ type: "image", url: "https://pbs.twimg.com/media/chart2.png" }],
    text: "Give a 5.97B cut one 512-token math trace (3^19 mod 7) and unseen math rises from 5/24 to 16/24. Swap 16 traces for SQL/Regex (17/24), Socratic tutoring (15/16), Rust (10/16), Philosophy (12/16). (2/7)",
  },
  {
    id: "1003",
    authorId: "auth-shonu",
    author: { username: "shonuudle", name: "shonu" },
    inReplyToStatusId: "1002",
    createdAt: "Fri Dec 25 23:47:06 +0000 2026",
    text: "Multi-step math drops below 4B. Single-pass reflexes stay strong at 99.5% deleted (~161M routed, ~37ms): 93% bash catch, 90% intent routing, 83% ShellGuard at 99.9% cut (32M routed). (3/7)",
  },
  {
    id: "1004",
    authorId: "auth-shonu",
    author: { username: "shonuudle", name: "shonu" },
    inReplyToStatusId: "1003",
    createdAt: "Fri Dec 25 23:47:07 +0000 2026",
    text: "Ask the 6B math specialist for a 6-line poem about a midnight bakery and it traps inside <think> at an 83% loop rate out-of-domain because the untouched 35B backbone probes empty shelves. (4/7)",
  },
  {
    id: "1005",
    authorId: "auth-shonu",
    author: { username: "shonuudle", name: "shonu" },
    inReplyToStatusId: "1004",
    createdAt: "Fri Dec 25 23:47:08 +0000 2026",
    text: "Reasoning may be its own book on the shelf: reading docs, double-checking, recovering when stuck. Given tools and time it can cover missing skills. (5/7)",
  },
  {
    id: "1006",
    authorId: "auth-shonu",
    author: { username: "shonuudle", name: "shonu" },
    inReplyToStatusId: "1005",
    createdAt: "Fri Dec 25 23:47:09 +0000 2026",
    text: "Stop trying to approximate the whole parent model into 90% less space. Carve intact circuits into a smaller shell for sharp specialist behavior. (6/7)",
  },
  {
    id: "1007",
    authorId: "auth-shonu",
    author: { username: "shonuudle", name: "shonu" },
    inReplyToStatusId: "1006",
    createdAt: "Fri Dec 25 23:47:10 +0000 2026",
    text: "All 11 MLX cartridges plus 5.9B and 3B prototypes and CARVE_YOUR_OWN.md run under 10 minutes on a laptop: https://github.com/example/circuits (7/7)",
  },
];

const FRESH_7_PART_THREAD = [
  "Deleting between 87.5% and 99.5% of routed MoE neurons inside Qwen4-35B finishes in ~20s on desktop Mac hardware with zero retraining. One prior guess viewed giant models as a tiny core wrapped around trivia. This test frames them like shelves full of separate skill volumes you pull one by one. (1/7)",
  "Feeding a 5.97B pruned slice just one 512 token example for 3^19 mod 7 lifts fresh math from 5/24 up to 16/24 strict scoring. Dropping in 16 new traces swaps that exact frame into SQL/Regex at 17/24, Socratic coaching at 15/16, Rust checks at 10/16, or Philosophy at 12/16. (2/7)",
  "Every skill volume carries different depth. Chained math hits a sharp drop below 4B params. Quick reflex checks stay surprisingly intact. Pruning 99.5% leaves ~161M routed weights near ~37ms latency, catching 93% of bad shell calls and 90% of intent routing. At 99.9% cut with 32M routed weights, ShellGuard still hits 83%. (3/7)",
  "Inspecting failure cases explains why specialists stall. Asking the 6B math build to compose 6 poem lines on a midnight bakery triggers an 83% repeating loop inside <think>. An unedited 35B frame keeps probing empty shelves where missing poem weights lived, pointing to base edits next. (4/7)",
  "This pattern shifts how thinking looks inside large weights. Reasoning behaves less like background glue and more like its own shelf volume focused on checking docs, auditing steps, and recovering from stalls. Given extra tools and time, that volume covers missing facts cleanly across new tasks. (5/7)",
  "Distillation guidance changes too. Squeezing an entire 35B library down by 90% yields blurry compromises across jobs. Keeping intact specialist neurons inside lean shells preserves crisp task scores while cutting local RAM needs dramatically, keeping every single target skill ready on desktop hardware. (6/7)",
  "Open artifacts include 11 MLX cartridges, 5.9B plus 3B builds, and CARVE_YOUR_OWN.md so laptops able to load Qwen4-35B can slice fresh builds under 10 minutes. Two puzzles stay wide open for builders: pulling general thinking cores and stopping out of domain <think> loops inside base layers. (7/7)",
].join("\n---\n");

describe("x-liked long-form threads", () => {
  it("detects thread roots and extracts only sequential same-author tweets", () => {
    expect(detectThreadRootSignal(SHONU_CHAIN[0])).toBe(true);
    expect(detectThreadRootSignal({ id: "9", text: "Just a single opinion post." })).toBe(false);

    const bystanderReply: BirdTweet = {
      id: "9999",
      authorId: "someone-else",
      author: { username: "reader", name: "Reader" },
      inReplyToStatusId: "1001",
      createdAt: "Fri Dec 25 23:47:05 +0000 2026",
      text: "Great experiment!",
    };

    const chain = extractAuthorThreadChain(SHONU_CHAIN[0], [bystanderReply, ...SHONU_CHAIN.slice(1).reverse()]);
    expect(chain.map((t) => t.id)).toEqual(["1001", "1002", "1003", "1004", "1005", "1006", "1007"]);
    expect(chain.some((t) => t.id === "9999")).toBe(false);
    expect(chain[1]?.media?.[0]?.url).toContain("chart2.png");
    expect(chain[6]?.text).toContain("https://github.com/example/circuits");
  });

  it("keeps every X Premium thread part intact in resolveBirdThreadParts when threadLongPosts is true", () => {
    const parts = resolveBirdThreadParts(
      FRESH_7_PART_THREAD,
      { threadLongPosts: false, tweetCharLimit: 25_000, threadChunkLimit: 260 },
      true
    );
    expect(parts).toHaveLength(7);
    expect(parts.every((p) => p.length > 260)).toBe(true);
    expect(parts[0]).toContain("(1/7)");
    expect(parts[6]).toContain("(7/7)");

    const single = resolveBirdThreadParts(
      FRESH_7_PART_THREAD,
      { threadLongPosts: true, tweetCharLimit: 25_000, threadChunkLimit: 260 },
      false
    );
    expect(single).toEqual([FRESH_7_PART_THREAD]);
  });

  it("accepts a fresh long 7-part thread draft and blocks compressed or verbatim drafts", () => {
    const { combinedCleanText } = buildThreadSourceTexts(SHONU_CHAIN, (s) => s);
    const prompt = buildXLikedAutopostWriterPrompt({
      authorHandle: "shonuudle",
      sourceUrl: "https://x.com/shonuudle/status/1001",
      sourceText: combinedCleanText,
      threadInfo: { isThread: true, partCount: 7 },
      hasMedia: true,
      mediaType: "image",
    });
    expect(prompt).toContain("Long-Form Multi-Tweet Thread Format");
    expect(prompt).toContain("7 tweets");
    expect(prompt).toContain("---");

    expect(
      getXLikedAutopostContentRejection({
        content: FRESH_7_PART_THREAD,
        sourceText: combinedCleanText,
        threadInfo: { isThread: true, partCount: 7 },
        hasMedia: true,
        sourceUrl: "https://x.com/shonuudle/status/1001",
        authorHandle: "shonuudle",
      })
    ).toBeNull();

    const compressed = "Short summary of Qwen4-35B pruning at 99.5% with zero retraining.";
    expect(
      getXLikedAutopostContentRejection({
        content: compressed,
        sourceText: combinedCleanText,
        threadInfo: { isThread: true, partCount: 7 },
        hasMedia: true,
        sourceUrl: "https://x.com/shonuudle/status/1001",
        authorHandle: "shonuudle",
      })
    ).toMatch(/compressed thread/i);

    const verbatim = SHONU_CHAIN.map((t) => t.text).join("\n---\n");
    expect(
      getXLikedAutopostContentRejection({
        content: verbatim,
        sourceText: combinedCleanText,
        threadInfo: { isThread: true, partCount: 7 },
        hasMedia: true,
        sourceUrl: "https://x.com/shonuudle/status/1001",
        authorHandle: "shonuudle",
      })
    ).toMatch(/too similar/i);
  });

  it("preserves --- dividers and format=thread on X, strips markers on LinkedIn, and parses preview chunks", () => {
    const xPost = buildXLikedPlatformPostContent({
      baseContent: `${FRESH_7_PART_THREAD}\nhttps://github.com/example/circuits`,
      platformType: "twitter",
      media: null,
      sourceUrl: "https://x.com/shonuudle/status/1001",
      authorHandle: "shonuudle",
      externalUrls: ["https://github.com/example/circuits"],
      isThread: true,
    });
    expect(xPost.format).toBe("thread");
    expect(xPost.mainContent).toContain("\n---\n");
    expect(xPost.firstComment).toContain("https://github.com/example/circuits");
    expect(xPost.mainContent).not.toContain("https://github.com/example/circuits");

    const overrides = buildXLikedPlatformOverrides([
      { platform: { id: "x-1" }, content: xPost.mainContent, firstComment: xPost.firstComment, format: xPost.format },
    ]);
    expect(overrides["x-1"]).toMatchObject({ format: "thread", firstComment: xPost.firstComment });

    const liPost = buildXLikedPlatformPostContent({
      baseContent: FRESH_7_PART_THREAD,
      platformType: "linkedin_personal",
      media: null,
      sourceUrl: "https://x.com/shonuudle/status/1001",
      isThread: true,
    });
    expect(liPost.format).toBeUndefined();
    expect(liPost.mainContent).not.toContain("---");
    expect(liPost.mainContent).not.toContain("(1/7)");
    expect(liPost.mainContent).toContain("Qwen4-35B");

    expect(stripThreadMarkersForSinglePost("Part A (1/2)\n---\nPart B (2/2)")).toBe("Part A\n\nPart B");
    const previewChunks = parseThreadChunks(FRESH_7_PART_THREAD);
    expect(previewChunks).toHaveLength(7);
    expect(previewChunks?.[0]).not.toContain("(1/7)");
  });
});
