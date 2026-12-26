import { describe, expect, it, vi } from "vitest";

vi.mock("server-only", () => ({}));

import { parseThreadChunks } from "@/components/platform-post-preview-helpers";
import { resolveBirdThreadParts } from "@/lib/pipeline/bird-publisher";
import type { BirdTweet } from "@/lib/replies/bird";
import { buildXLikedPlatformOverrides } from "@/lib/x-liked-autopost";
import { buildXLikedPlatformPostContent, collectExternalArtifacts } from "@/lib/x-liked-autopost-format";
import {
  buildThreadSourceTexts,
  detectThreadRootSignal,
  extractAuthorThreadChain,
  stripThreadMarkersForSinglePost,
} from "@/lib/x-liked-autopost-thread";
import {
  buildXLikedAutopostWriterPrompt,
  getXLikedAutopostContentRejection,
  MAX_THREAD_JACCARD_SIMILARITY,
  MAX_THREAD_WORD_CONTAINMENT,
} from "@/lib/x-liked-autopost-writer";

const ARTIFACT_URLS = [
  "https://github.com/ParkingSoman/Cale_Experimentation/tree/main/prototypes",
  "https://huggingface.co/parkingsoman/Qwen4-35B-A3B-Programmable-Cartridges-MLX",
  "https://huggingface.co/parkingsoman/Qwen4-35B-A3B-5.9B-Reasoning-Core-MLX",
  "https://huggingface.co/parkingsoman/Qwen4-35B-A3B-3B-Reasoning-Core-BF16",
];

const SHONU_CHAIN: BirdTweet[] = [
  {
    id: "1001",
    authorId: "auth-shonu",
    author: { username: "shonuudle", name: "shonu" },
    createdAt: "Fri Dec 25 23:47:05 +0000 2026",
    replyCount: 67,
    text: 'Last week I asked if big LLMs are a tiny "reasoning core" wrapped in trivia. I think I got it wrong.\n\nWhat if a giant model is actually a library of circuits, and you can pull single books straight off the shelf? Could you use those books to create small specialist models and ultra small System-1 models?\n\nWe cut 87.5% to 99.5% of the MoE neurons out of Qwen4-35B (zero training, ~20s on a Mac Studio) using just a handful of example traces to put this to the test.\nSome even weirder stuff happened (1/7)',
  },
  {
    id: "1002",
    authorId: "auth-shonu",
    author: { username: "shonuudle", name: "shonu" },
    inReplyToStatusId: "1001",
    createdAt: "Fri Dec 25 23:47:05 +0000 2026",
    media: [{ type: "image", url: "https://pbs.twimg.com/media/chart2.png" }],
    text: "Give a 5.97B cut (87.5% of routed neurons deleted, zero training) ONE single 512-token math trace (3^19 mod 7), and suddenly it solves unseen calculus integrals, geometry, and combinatorics (5/24 -> 16/24 strict, with 3 other single traces all beating base too).\n\nSwap 16 traces on that exact same 5.97B shell and you get totally different books: live SQL/Regex (17/24), Socratic tutoring (15/16), Rust borrow-checking (10/16), Philosophy (12/16). Add Math + Python together and it starts writing working scientific Python neither one could write alone (2/7)",
  },
  {
    id: "1003",
    authorId: "auth-shonu",
    author: { username: "shonuudle", name: "shonu" },
    inReplyToStatusId: "1002",
    createdAt: "Fri Dec 25 23:47:06 +0000 2026",
    text: 'And not every book in the library is the same thickness.\n\nMulti-step math hits a sharp cliff below 4B. Single-pass "System-1" reflexes don\'t. Delete 99.5% of routed neurons (~161M routed params, ~37ms) and it still catches dangerous bash commands (93%) and routes intents (90%), and still hits 83% ShellGuard at 99.9% deleted (32M routed), while the bare backbone (attention, routing, and shared layers) alone scores a coin flip (3/7)',
  },
  {
    id: "1004",
    authorId: "auth-shonu",
    author: { username: "shonuudle", name: "shonu" },
    inReplyToStatusId: "1003",
    createdAt: "Fri Dec 25 23:47:07 +0000 2026",
    text: "The weirdest clue came from watching them fail. Ask the 6B math specialist to write a 6-line poem about a midnight bakery and it doesn't bluff. It traps itself inside <think> repeating \"'midnight bakery' likely refers to something about a midnight bakery...\" (83% loop rate out-of-domain).\n\nWhy? We left the 35B backbone untouched. It keeps reaching onto shelves we emptied instead of saying \"I don't know.\" Editing the backbone is next (4/7)",
  },
  {
    id: "1005",
    authorId: "auth-shonu",
    author: { username: "shonuudle", name: "shonu" },
    inReplyToStatusId: "1004",
    createdAt: "Fri Dec 25 23:47:08 +0000 2026",
    text: "While this research is still very early, it has completely changed how I think about reasoning. I used to assume reasoning was an ambient core humming underneath math and code. Now I think it might be its own separate book on the shelf: the circuit of what you do when you don't know (reading docs, double-checking, recovering when stuck).\n\nPull that circuit cleanly, and with enough time and tools, it can stand in for every other book in the library (5/7)",
  },
  {
    id: "1006",
    authorId: "auth-shonu",
    author: { username: "shonuudle", name: "shonu" },
    inReplyToStatusId: "1005",
    createdAt: "Fri Dec 25 23:47:09 +0000 2026",
    text: "This has also made me reconsider how we should distill models in the future. The key paradigm shift which helped me out with this process was to stop trying to approximate the WHOLE parent model! If you try to pack the same library into 90% less space, you're likely just going to get a shitty library. However, if we intelligently take these already beautifully crafted neurons and give them life within a smaller shell, maybe we can preserve the exact capabilities we care about in a vastly more efficient way (6/7 (haha so funny)).",
  },
  {
    id: "1007",
    authorId: "auth-shonu",
    author: { username: "shonuudle", name: "shonu" },
    inReplyToStatusId: "1006",
    createdAt: "Fri Dec 25 23:47:10 +0000 2026",
    text: `In the coming days I'll release the full article, honest caveats, and why I think we need to rethink what a reasoning circuit is in The Library of Circuits.\n\nIn the meantime I've uploaded all 11 cartridges + the 3B & 5.9B prototypes so you can break them, and CARVE_YOUR_OWN.md so you can make these models under 10 minutes on a laptop loading Qwen 4 35B.\n${ARTIFACT_URLS.join("\n")} (7/7)`,
  },
];

const EXPANDED_7_PART_THREAD = [
  "Tests pruned 87.5% through 99.5% of Qwen4-35B MoE cells in ~20s on an Apple desktop, zero retraining. An earlier claim viewed giant models as a tiny logic seed plus trivia. Fresh runs flip that picture. Large networks behave like a rack holding separate skill binders.\n\nPull one binder off and spin up a compact specialist build or a micro System 1 reflex tool using several trace files. Strange outcomes followed right away. (1/7)",
  "Feed one 5.97B slice, 87.5% removed and zero retraining, one 512 token math sample for 3^19 mod 7. Fresh calculus, geometry, and counting scores leap from 5/24 up to 16/24 strict grading. Three separate lone samples beat baseline numbers too.\n\nRotate 16 samples onto that identical 5.97B body and new binders appear. Live SQL/Regex hits 17/24. Socratic coaching lands 15/16. Rust borrow checks score 10/16. Philosophy climbs to 12/16. Combine Math with Python and working science code emerges, beating both lone builds. (2/7)",
  "Skill depth varies sharply across jobs. Chained math plunges quickly below 4B params.\n\nSingle pass System 1 reflexes shrug off deep pruning. Trim 99.5% of routed cells, keeping ~161M routed weights near ~37ms speed. That lean build still flags 93% of bad shell calls and routes 90% of intents. Prune 99.9% down to 32M routed weights and ShellGuard stays at 83%. Bare backbone weights holding routing, attention, and shared layers perform like a plain coin flip. (3/7)",
  "Watching broken runs gave the clearest clue. Ask the 6B math build for 6 short poem lines about a late night bakery. Instead of faking prose, output freezes.\n\nAn 83% loop rate locks <think> repeating late night bakery text over and over. The 35B base frame stayed unedited. It keeps probing empty binder slots instead of admitting blank knowledge. Direct edits to that base frame come next. (4/7)",
  "These runs are early, yet they reshaped how agent thinking looks. Previously, reasoning felt like faint ambient glow beneath math and code.\n\nFresh evidence treats reasoning as one standalone binder beside code and math. That circuit encodes steps for stuck runs, including reading docs, checking intermediate logic, and recovering cleanly after stalls. Isolate that clean module, pair extra budget plus external tools, and it covers absent rack skills. (5/7)",
  "Making small models looks very new under this lens. Old plans crammed a full 35B rack into 90% tighter space. Pack all of it that tight and every reply turns fuzzy and weak.\n\nKeeping live skill cells in a lean frame works far better. You keep sharp skill on the one job you care about most. RAM drops fast, serving stays cheap, and local runs feel snappy and light. (6/7)",
  "A full writeup titled The Library of Circuits ships shortly with honest caveats and reasoning notes. Published today are 11 MLX packs, 5.9B MLX and 3B BF16 prototypes, plus CARVE_YOUR_OWN.md.\n\nAny laptop loading Qwen4-35B can slice fresh custom builds inside 10 minutes, hardware permitting. Bug reports and pull requests stay open on GitHub. Two community challenges remain. Pull one lean general thinking core, and stop out of domain <think> loops via backbone edits. (7/7)",
].join("\n---\n");

describe("x-liked long-form threads (full length + tightened containment)", () => {
  it("exports tightened thread similarity caps (38% Jaccard / 48% containment)", () => {
    expect(MAX_THREAD_JACCARD_SIMILARITY).toBe(0.38);
    expect(MAX_THREAD_WORD_CONTAINMENT).toBe(0.48);
  });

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
    expect(chain[6]?.text).toContain("github.com/ParkingSoman/Cale_Experimentation");
  });

  it("keeps every X Premium thread part intact in resolveBirdThreadParts when threadLongPosts is true", () => {
    const parts = resolveBirdThreadParts(
      EXPANDED_7_PART_THREAD,
      { threadLongPosts: false, tweetCharLimit: 25_000, threadChunkLimit: 260 },
      true
    );
    expect(parts).toHaveLength(7);
    expect(parts.every((p) => p.length >= 360)).toBe(true);
    expect(parts[0]).toContain("(1/7)");
    expect(parts[6]).toContain("(7/7)");
  });

  it("accepts the full expanded 7-part draft and rejects half-length, high-containment, and verbatim drafts", () => {
    const { combinedCleanText } = buildThreadSourceTexts(SHONU_CHAIN, (s) => s);
    const prompt = buildXLikedAutopostWriterPrompt({
      authorHandle: "shonuudle",
      sourceUrl: "https://x.com/shonuudle/status/1001",
      sourceText: combinedCleanText,
      threadInfo: { isThread: true, partCount: 7 },
      hasMedia: true,
      mediaType: "image",
    });
    expect(prompt).toContain("max 48% word containment");
    expect(prompt).toContain("Hugging Face");

    expect(
      getXLikedAutopostContentRejection({
        content: EXPANDED_7_PART_THREAD,
        sourceText: combinedCleanText,
        threadInfo: { isThread: true, partCount: 7 },
        hasMedia: true,
        sourceUrl: "https://x.com/shonuudle/status/1001",
        authorHandle: "shonuudle",
      })
    ).toBeNull();

    const halfLength = Array.from({ length: 7 }, (_, i) =>
      `Fresh part ${i + 1} covers a short note on Qwen4-35B pruning at 99.5% with zero retraining (${i + 1}/7)`
    ).join("\n---\n");
    expect(
      getXLikedAutopostContentRejection({
        content: halfLength,
        sourceText: combinedCleanText,
        threadInfo: { isThread: true, partCount: 7 },
        hasMedia: true,
        sourceUrl: "https://x.com/shonuudle/status/1001",
        authorHandle: "shonuudle",
      })
    ).toMatch(/compressed thread too short/i);

    const verbatim = SHONU_CHAIN.map((t) =>
      (t.text ?? "").replace(/paradigm shift/gi, "new angle")
    ).join("\n---\n");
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

  it("collects all 4 GitHub + Hugging Face artifact links into X thread firstComment while preserving --- dividers", () => {
    const collected = collectExternalArtifacts(ARTIFACT_URLS, 4);
    expect(collected).toHaveLength(4);
    expect(collected.map((c) => c.type)).toEqual(["github", "huggingface", "huggingface", "huggingface"]);

    const xPost = buildXLikedPlatformPostContent({
      baseContent: `${EXPANDED_7_PART_THREAD}\n${ARTIFACT_URLS.join("\n")}`,
      platformType: "twitter",
      media: null,
      sourceUrl: "https://x.com/shonuudle/status/1001",
      authorHandle: "shonuudle",
      externalUrls: ARTIFACT_URLS,
      isThread: true,
    });
    expect(xPost.format).toBe("thread");
    expect(xPost.mainContent).toContain("\n---\n");
    for (const url of ARTIFACT_URLS) {
      expect(xPost.firstComment).toContain(url);
      expect(xPost.mainContent).not.toContain(url);
    }

    const overrides = buildXLikedPlatformOverrides([
      { platform: { id: "x-1" }, content: xPost.mainContent, firstComment: xPost.firstComment, format: xPost.format },
    ]);
    expect(overrides["x-1"]).toMatchObject({ format: "thread", firstComment: xPost.firstComment });

    const liPost = buildXLikedPlatformPostContent({
      baseContent: EXPANDED_7_PART_THREAD,
      platformType: "linkedin_personal",
      media: null,
      sourceUrl: "https://x.com/shonuudle/status/1001",
      isThread: true,
    });
    expect(liPost.format).toBeUndefined();
    expect(liPost.mainContent).not.toContain("---");
    expect(liPost.mainContent).not.toContain("(1/7)");

    expect(stripThreadMarkersForSinglePost("Part A (1/2)\n---\nPart B (2/2)")).toBe("Part A\n\nPart B");
    expect(parseThreadChunks(EXPANDED_7_PART_THREAD)).toHaveLength(7);
  });
});
