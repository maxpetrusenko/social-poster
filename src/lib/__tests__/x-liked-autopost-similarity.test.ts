import { describe, expect, it } from "vitest";

import {
  calculateTextSimilarity,
  calculateWordContainment,
  findSharedNgrams,
  shouldIncludeSourceLink,
} from "../x-liked-autopost-similarity";

describe("X liked autopost similarity", () => {
  describe("calculateTextSimilarity", () => {
    it("returns 1.0 for identical texts", () => {
      const text = "AI agents are transforming software development.";
      expect(calculateTextSimilarity(text, text)).toBe(1.0);
    });

    it("returns 1.0 for texts with only punctuation/case differences", () => {
      const text1 = "AI agents are transforming software development.";
      const text2 = "ai agents are transforming software development";
      expect(calculateTextSimilarity(text1, text2)).toBe(1.0);
    });

    it("ignores URLs when comparing", () => {
      const text1 = "Check this out https://example.com/article";
      const text2 = "Check this out https://different.com/page";
      expect(calculateTextSimilarity(text1, text2)).toBeGreaterThan(0.9);
    });

    it("returns high similarity for minor rewording", () => {
      const text1 = "AI agents are transforming software development.";
      const text2 = "AI agents are changing software development.";
      const similarity = calculateTextSimilarity(text1, text2);
      expect(similarity).toBeGreaterThan(0.7); // Word-level: 5 shared / 7 total words = 0.71
      expect(similarity).toBeLessThan(1.0);
    });

    it("returns lower similarity for substantial rewording", () => {
      const text1 = "AI agents are transforming software development.";
      const text2 = "machine learning models reshape how we build code.";
      const similarity = calculateTextSimilarity(text1, text2);
      expect(similarity).toBeLessThan(0.7); // Word-level similarity is higher than character-level
    });

    it("returns 0.0 for completely different texts", () => {
      const text1 = "AI agents transform development.";
      const text2 = "xyz qwerty";
      const similarity = calculateTextSimilarity(text1, text2);
      expect(similarity).toBeLessThan(0.3);
    });

    it("handles empty strings", () => {
      expect(calculateTextSimilarity("", "anything")).toBe(0.0);
      expect(calculateTextSimilarity("anything", "")).toBe(0.0);
      expect(calculateTextSimilarity("", "")).toBe(1.0); // Both empty = identical
    });
  });

  describe("shouldIncludeSourceLink", () => {
    it("returns false when texts are almost identical (above 0.75 threshold)", () => {
      const source = "AI just made the answer key free.";
      const repost = "AI just made the answer key free";
      expect(shouldIncludeSourceLink(repost, source)).toBe(false);
    });

    it("returns false for very minor rewording (still above threshold)", () => {
      const source = "AI agents are transforming software development rapidly.";
      const repost = "AI agents are transforming software development quickly.";
      // 6/7 words shared = 0.857 > 0.75 threshold
      expect(shouldIncludeSourceLink(repost, source)).toBe(false);
    });

    it("returns true when texts meaningfully differ (below threshold)", () => {
      const source = "I shipped a 0.7nm chip compiler in 48 hours using Claude.";
      const repost = "compiler work shifted toward automated toolchains over the past year.";
      expect(shouldIncludeSourceLink(repost, source)).toBe(true);
    });

    it("returns true for substantial rewording", () => {
      const source = "AI agents are transforming software development faster than expected.";
      const repost = "machine learning is reshaping how engineers build applications.";
      expect(shouldIncludeSourceLink(repost, source)).toBe(true);
    });

    it("ignores URLs in similarity calculation", () => {
      const source = "Check this insight https://x.com/founder/status/123";
      const repost = "Check this insight https://different.url/article";
      // URLs ignored, text is identical
      expect(shouldIncludeSourceLink(repost, source)).toBe(false);
    });

    it("allows custom threshold", () => {
      const source = "AI agents are building better tools.";
      const repost = "AI agents are creating better tools.";
      
      // With strict threshold (0.90), should include link (similarity 5/6 = 0.83 < 0.90)
      expect(shouldIncludeSourceLink(repost, source, 0.90)).toBe(true);
      
      // With loose threshold (0.50), should not include link (similarity 0.83 > 0.50)
      expect(shouldIncludeSourceLink(repost, source, 0.50)).toBe(false);
    });

    it("handles long posts with many details preserved", () => {
      const source = `Researchers proved that AI will cause something worse than unemployment.
They call it the Tragedy of the Cognitive Commons.
Junior employees build mastery through struggle.
But AI is annihilating junior-level work.`;

      const repost = `researchers proved ai causes something worse than unemployment.
they call it the tragedy of the cognitive commons.
junior employees build mastery through struggle.
but ai is annihilating junior work now.`;

      // Very similar (just case/punctuation + minor word changes) - should NOT include link
      expect(shouldIncludeSourceLink(repost, source)).toBe(false);
    });

    it("includes link when content is shortened significantly", () => {
      const source = `Researchers proved that AI will cause something worse than unemployment.
They call it the Tragedy of the Cognitive Commons.
Every industry relies on shared professional expertise.
Junior employees build mastery through struggle.
But AI is annihilating junior-level work.`;

      const repost = `researchers proved ai causes cognitive commons tragedy.
junior employees build mastery through struggle but ai eliminates that path.`;

      // Significantly shortened/rewritten - should include link
      expect(shouldIncludeSourceLink(repost, source)).toBe(true);
    });
  });

  describe("calculateWordContainment", () => {
    it("returns 1.0 when draft words are a subset of source words", () => {
      const source = "I went to a Tech Meetup today and met developers, designers, and marketers.";
      const subsetDraft = "met developers designers and marketers today";
      expect(calculateWordContainment(subsetDraft, source)).toBe(1.0);
    });

    it("measures ~79.2% containment on the Dec 15 Noah Reeves clone", () => {
      const noahSource = [
        "I went to a Tech Meetup today and was shocked at how far behind the average tech worker is.",
        "I met developers, designers, and marketers.",
        "I was telling them about my agent orchestration setup and how I manage swarms of agents and nobody else was doing that.",
        "One guy was still using VS Code and coding with one or two sessions at a time.",
        "I talked about my job hunting pipeline and how I can apply to 75-100 jobs per week and spend no more than 5 hours per week and they were asking how I did that.",
        "Nobody had a Hermes agent.",
        "Just wtf is going on here??",
      ].join("\n\n");

      const dec15Clone = [
        "went to a tech meetup today and was honestly shocked at how behind the average tech worker is.",
        "I met developers, designers, and marketers.",
        "I brought up my agent orchestration setup and how I run swarms of agents. nobody else was doing anything like it.",
        "one guy was still on VS Code, running one or two coding sessions at a time.",
        "I explained my job hunting pipeline, 75-100 applications a week in no more than 5 hours, and they wanted to know how it was possible.",
        "nobody had a Hermes agent.",
        "what is going on here?",
      ].join("\n\n");

      const containment = calculateWordContainment(dec15Clone, noahSource);
      expect(containment).toBeGreaterThan(0.75);
      expect(containment).toBeLessThan(0.85);
    });

    it("handles empty strings", () => {
      expect(calculateWordContainment("", "anything")).toBe(0.0);
      expect(calculateWordContainment("anything", "")).toBe(0.0);
      expect(calculateWordContainment("", "")).toBe(1.0);
    });
  });

  describe("findSharedNgrams", () => {
    it("catches verbatim 5+ word clauses inside otherwise different text", () => {
      const source = "Yesterday at an Austin event, nobody had a Hermes agent running locally.";
      const draft = "Most builders still work manually because nobody had a Hermes agent configured yet.";
      expect(findSharedNgrams(draft, source, 5)).toEqual(["nobody had a hermes agent"]);
    });

    it("coalesces longer verbatim spans into a single maximal phrase", () => {
      const source = "I met developers, designers, and marketers at the venue.";
      const draft = "At the room, I met developers, designers, and marketers talking about AI.";
      expect(findSharedNgrams(draft, source, 5)).toEqual([
        "i met developers designers and marketers",
      ]);
    });

    it("allows 4-word overlaps when n=5", () => {
      const source = "The quick brown fox jumps over the lazy dog.";
      const draft = "A quick brown fox jumps cleanly across a fence.";
      expect(findSharedNgrams(draft, source, 5)).toEqual([]);
    });

    it("ignores punctuation, case, and URLs", () => {
      const source = "Check https://example.com/a — Nobody had a Hermes agent!";
      const draft = "Honest take: nobody had a hermes agent. https://other.test/b";
      expect(findSharedNgrams(draft, source, 5)).toEqual(["nobody had a hermes agent"]);
    });
  });
});
