import { describe, expect, it, vi } from "vitest";

vi.mock("server-only", () => ({}));
vi.mock("@/lib/writing-model", () => ({ callWritingModel: vi.fn(), extractResponsesText: vi.fn() }));

import { approveFeedDrafts, FeedPostHold } from "@/lib/pipeline/feed-post-gate";
import { gatePost, ratePost, rewritePrompt } from "@/lib/pipeline/post-rater";
import { assessPostQuality } from "@/lib/pipeline/human-post-quality";
import type { HumanPostDrafts } from "@/lib/pipeline/human-post-writer";

const OK = { value: 9, facts: 9, voice: 9, unverified: [], reasons: [] };
const reply = (o: object) => JSON.stringify(o);
const STORY = {
  title: "Mistral Vibe rebranded from Le Chat as a coding agent",
  summary: "Mistral renamed Le Chat to Vibe and ships a macOS download for long running coding tasks.",
  sourceName: "HN",
};
const GOOD = "mistral renamed le chat to vibe and ships a macOS download, so the chat brand is now a coding agent name";

function seq(...replies: string[]) {
  let i = 0;
  return async () => replies[Math.min(i++, replies.length - 1)];
}

function drafts(over: Partial<HumanPostDrafts> = {}): HumanPostDrafts {
  return { contentByPlatform: { twitter: GOOD }, perspective: null, factsUsed: [], source: "llm", ...over };
}

describe("ratePost", () => {
  it("passes on three clean runs at 8 or higher", async () => {
    const r = await ratePost("x", "src", seq(reply(OK)));
    expect(r.status).toBe("PASS");
  });
  it("holds when the median of one dimension is under 8", async () => {
    const low = reply({ ...OK, voice: 6, reasons: ["flat"] });
    expect((await ratePost("x", "s", seq(reply(OK), low, low))).status).toBe("HOLD");
    expect((await ratePost("x", "s", seq(reply(OK), low, reply(OK)))).status).toBe("PASS");
  });
  it("holds on unverified claims in two of three runs, passes on one", async () => {
    const bad = reply({ ...OK, unverified: ["47 users"] });
    expect((await ratePost("x", "s", seq(bad, bad, reply(OK)))).status).toBe("HOLD");
    expect((await ratePost("x", "s", seq(bad, reply(OK), reply(OK)))).status).toBe("PASS");
  });
  it("is NOT_RUN on any error or unreadable reply, never a pass", async () => {
    expect((await ratePost("x", "s", seq("no json"))).status).toBe("NOT_RUN");
    expect(
      (
        await ratePost("x", "s", async () => {
          throw new Error("429");
        })
      ).status
    ).toBe("NOT_RUN");
    expect((await ratePost("x", "s", seq(reply({ value: 9 })))).status).toBe("NOT_RUN");
  });
});

describe("gatePost", () => {
  const hardCheck = (c: string) => (c.includes("—") ? ["dash"] : []);
  it("rewrites on the rater's reasons and posts the rewrite once it passes", async () => {
    const low = reply({ ...OK, facts: 5, unverified: ["a made up number"], reasons: ["facts: number not in source"] });
    const prompts: string[] = [];
    const r = await gatePost({
      text: "first",
      facts: "src",
      rate: seq(low, low, low, reply(OK)),
      rewrite: async (p) => {
        prompts.push(p);
        return "second draft";
      },
      hardCheck,
    });
    expect(r.ok).toBe(true);
    expect(r.text).toBe("second draft");
    expect(prompts[0]).toContain("facts: number not in source");
    expect(prompts[0]).toContain("unverified, drop or soften: a made up number");
    expect(r.rounds.map((x) => x.status)).toEqual(["HOLD", "PASS"]);
  });
  it("holds after three rewrites that never pass", async () => {
    const low = reply({ ...OK, value: 5, reasons: ["generic"] });
    let rewrites = 0;
    const r = await gatePost({ text: "a", facts: "s", rate: seq(low), rewrite: async () => `b${rewrites++}`, hardCheck });
    expect(r.ok).toBe(false);
    expect(rewrites).toBe(3);
    expect(r.rounds).toHaveLength(4);
  });
  it("holds at once on NOT_RUN without a rewrite", async () => {
    const rewrite = vi.fn();
    const r = await gatePost({ text: "a", facts: "s", rate: seq("garbage"), rewrite, hardCheck });
    expect(r.ok).toBe(false);
    expect(rewrite).not.toHaveBeenCalled();
  });
  it("never rates a rewrite that breaks a hard rule, and feeds the break back", async () => {
    const low = reply({ ...OK, voice: 6, reasons: ["flat"] });
    const prompts: string[] = [];
    const out = ["bad — dash", "clean one"];
    const r = await gatePost({
      text: "a",
      facts: "s",
      rate: seq(low, low, low, reply(OK)),
      rewrite: async (p) => {
        prompts.push(p);
        return out.shift() ?? "x";
      },
      hardCheck,
    });
    expect(r.ok).toBe(true);
    expect(r.text).toBe("clean one");
    expect(prompts[1]).toContain("hard rule broken: dash");
  });
  it("rewrite prompt carries the voice and the source", () => {
    const p = rewritePrompt({
      previous: "p",
      facts: "FACTS",
      rating: { status: "HOLD", unverified: [], reasons: ["r"] },
      hardProblems: [],
    });
    expect(p).toContain("lowercase");
    expect(p).toContain("FACTS");
  });
});

describe("approveFeedDrafts", () => {
  it("never posts the deterministic fallback template", async () => {
    await expect(
      approveFeedDrafts(drafts({ source: "fallback", error: "All writing models failed" }), STORY, null)
    ).rejects.toBeInstanceOf(FeedPostHold);
  });
  it("returns the approved twitter text", async () => {
    const r = await approveFeedDrafts(drafts(), STORY, null, { rate: seq(reply(OK)), rewrite: vi.fn() });
    expect(r.drafts.contentByPlatform.twitter).toBe(GOOD);
    expect(r.gate?.ok).toBe(true);
  });
  it("holds when the rater says no three times over", async () => {
    const low = reply({ ...OK, value: 4, reasons: ["generic"] });
    await expect(
      approveFeedDrafts(drafts(), STORY, null, {
        rate: seq(low),
        rewrite: async () => "another plain draft about mistral vibe and the rename",
      })
    ).rejects.toThrow(/caption:hold: rater HOLD after 4 round/);
  });
});

describe("quality rules for the news lane", () => {
  it("rejects a source label prefix and a cut off ending", () => {
    expect(
      assessPostQuality("HN: mistral renamed le chat to vibe and shipped a mac download", STORY, "twitter").reasons
    ).toContain("source_label_prefix");
    expect(
      assessPostQuality(
        "mistral renamed le chat to vibe and shipped a mac download for long coding tasks....",
        STORY,
        "twitter"
      ).reasons
    ).toContain("cut_off");
    expect(assessPostQuality(GOOD, STORY, "twitter").reasons).toEqual([]);
  });
});

describe("x voice lint mirror", () => {
  it("flags dashes, ai tells, lists, labels and lesson endings, passes plain prose", async () => {
    const { lintXVoice } = await import("@/lib/writing/x-voice-lint");
    expect(lintXVoice("it ships today \u2014 and that is all")).toContain("em/en dash");
    expect(lintXVoice("it leverages the cache")).toEqual(["AI-tell: leverages"]);
    expect(lintXVoice("one\n1. a\n2. b")).toContain("numbered or bulleted list (write prose)");
    expect(lintXVoice("steps:\nthen it ran")).toContain("section label line ending in a colon");
    expect(lintXVoice("the lesson is to cap sends")).toContain("lesson or takeaway framing");
    expect(lintXVoice(GOOD)).toEqual([]);
  });
  it("feeds the twitter quality check but not linkedin", () => {
    const dashed = "mistral renamed le chat to vibe \u2014 and ships a macOS download for long coding tasks";
    expect(assessPostQuality(dashed, STORY, "twitter").reasons).toContain("x_lint:em/en dash");
    expect(assessPostQuality(dashed, STORY, "linkedin").reasons.some((r) => r.startsWith("x_lint"))).toBe(false);
  });
});
