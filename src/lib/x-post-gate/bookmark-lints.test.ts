import { describe, expect, it } from "vitest";
import bundledConfig from "../../../config/x-post-rules.json";
import { confidentialHits, confidentialSoftHits, qualityChecks, scoreXPost } from "./bookmark-lints";
import { evaluateXPost } from "./engine";
import type { XGateConfig, XPostInput } from "./types";

const config = bundledConfig as unknown as XGateConfig;
const NOW = Date.parse("2026-12-07T19:00:00Z");
const run = (input: Partial<XPostInput> & { text: string }) =>
  evaluateXPost({ kind: "original", ...input }, { config, history: [], now: NOW });
const failIds = (text: string, kind: XPostInput["kind"] = "original") => run({ text, kind }).failures.map((f) => f.rule_id);
const warnIds = (text: string) => run({ text }).warnings.map((f) => f.rule_id);

const good = "47 stale browser sessions removed in one pass.\n\nI ran `auth ensure browser` on every box and the dead sets are gone.";

describe("confidentiality rule (block)", () => {
  it("blocks Project Dawn and suggests our recorder", () => {
    const v = run({ text: "Project Dawn runs 12 tasks a day and I fixed the typing path in `recorder.ts`." });
    expect(v.verdict).toBe("block");
    const detail = v.failures.find((f) => f.rule_id === "confidential_terms")?.detail ?? "";
    expect(detail).toContain("Project Dawn");
    expect(detail).toContain('say "our recorder"');
  });

  it("passes the same draft with our recorder", () => {
    expect(failIds("Our recorder runs 12 tasks a day and I fixed the typing path in `recorder.ts`.")).toEqual([]);
  });

  it("blocks Dawn task, run and lane contexts, any case", () => {
    for (const t of ["the dawn task failed", "DAWN RUN 4 done", "Dawn lane is stuck", "the dawn-task-flow skill"]) {
      expect(confidentialHits(t).length, t).toBeGreaterThan(0);
    }
  });

  it("does not block dawn as a time of day", () => {
    for (const t of ["woke at dawn and shipped the fix", "the dawn of agent harnesses", "pushed before dawn"]) {
      expect(confidentialHits(t), t).toEqual([]);
      expect(confidentialSoftHits(t), t).toEqual([]);
    }
  });

  it("warns on a bare Dawn that could be the project", () => {
    expect(confidentialHits("Dawn is down again")).toEqual([]);
    expect(confidentialSoftHits("Dawn is down again").length).toBeGreaterThan(0);
    expect(warnIds("Dawn is down again, 3 retries failed")).toContain("confidential_plain_words");
    expect(run({ text: "Dawn is down again, 3 retries failed" }).verdict).toBe("pass");
  });

  it("blocks Studio in the Mercor sense and warns on bare studio", () => {
    expect(confidentialHits("Studio task field typing is flaky").length).toBeGreaterThan(0);
    expect(confidentialHits("Mercor Studio session expired").length).toBeGreaterThan(0);
    expect(confidentialHits("opened Visual Studio and fixed 3 lints")).toEqual([]);
    expect(confidentialSoftHits("opened Visual Studio and fixed 3 lints")).toEqual([]);
    expect(confidentialSoftHits("the studio tab is open").length).toBeGreaterThan(0);
  });

  it("blocks the ported deny terms with word boundaries", () => {
    for (const t of [
      "mercor pays per task",
      "johto lane 3",
      "masterball keep click",
      "keystroke logging for 2 hours",
      "the golden set",
      "annotation queue",
      "my client seat",
      "talked to my employer",
      "uniclaw is up",
      "ssh mini then restart",
      "my mini runs 90 jobs",
    ]) {
      expect(failIds(t), t).toContain("confidential_terms");
    }
  });

  it("replaces tantra with Wellness", () => {
    expect(confidentialHits("Tantra Studio newsletter shipped")[0]).toContain('say "Wellness"');
  });

  it("does not trip on lookalikes", () => {
    for (const t of ["minimal diff in 3 files", "mini-batch size 32", "fabled by the docs", "annotations in the docs are fine"]) {
      expect(confidentialHits(t), t).toEqual(t.startsWith("annotations") ? [expect.stringContaining("annotation")] : []);
    }
  });

  it("applies to replies and quotes too", () => {
    expect(failIds("Project Dawn is great", "reply")).toContain("confidential_terms");
    expect(failIds("Project Dawn is great", "quote")).toContain("confidential_terms");
  });
});

describe("bookmark quality rules (warn)", () => {
  it("a post that follows the patterns raises no bq warnings and never blocks", () => {
    const v = run({ text: good });
    expect(v.failures).toEqual([]);
    expect(v.warnings.filter((w) => w.rule_id.startsWith("bq_") || w.rule_id === "quality_score")).toEqual([]);
  });

  it("bq_result_first", () => {
    expect(warnIds("the retry path was flaky for a while and the queue is calm again")).toContain("bq_result_first");
    expect(warnIds("queue calm again after 3 retries")).not.toContain("bq_result_first");
    expect(warnIds("the retry fix lives in `queue.ts` now and the queue is calm")).not.toContain("bq_result_first");
  });

  it("bq_proof_before_claim", () => {
    expect(warnIds("Here's how it works: 3 retries then a 2 min backoff")).toContain("bq_proof_before_claim");
    expect(warnIds("3 retries then a 2 min backoff. Here's how it works.")).not.toContain("bq_proof_before_claim");
    expect(warnIds("the key is better retries")).toContain("bq_proof_before_claim");
  });

  it("bq_concrete_artifact", () => {
    expect(warnIds("the retry fix made the queue calmer and I feel good")).toContain("bq_concrete_artifact");
    for (const t of [
      "ran `rg -o isRecord . | wc -l` today",
      'asked it "rewrite this loop as a state machine" today',
      "edited AGENTS.md today",
      "code is at github.com/maxpetrusenko/earshot",
      "see https://github.com/x/y",
    ]) {
      expect(warnIds(t), t).not.toContain("bq_concrete_artifact");
    }
    expect(run({ text: "the retry fix made the queue calmer", media: true }).warnings.map((w) => w.rule_id)).not.toContain("bq_concrete_artifact");
  });

  it("ignores digits and colons inside links", () => {
    expect(warnIds("this is a really solid skill, worth a look https://t.co/4SKB8x2Q9z")).toContain("bq_result_first");
    expect(warnIds("here's the thing https://t.co/4SKB8x2Q9z")).toContain("bq_proof_before_claim");
  });

  it("bq_no_hashtags", () => {
    expect(warnIds(`${good} #buildinpublic`)).toContain("bq_no_hashtags");
    expect(warnIds(good)).not.toContain("bq_no_hashtags");
    expect(warnIds("issue #12 closed, 3 files changed")).toContain("bq_no_hashtags");
  });

  it("bq_no_hype allows hype only when a number follows", () => {
    expect(warnIds("so excited to share this retry fix in `queue.ts`")).toContain("bq_no_hype");
    expect(warnIds("game-changing retry fix 2 days in `queue.ts`")).not.toContain("bq_no_hype");
    expect(warnIds("\u{1F6A8} retry fix in `queue.ts` landed")).toContain("bq_no_hype");
    expect(warnIds(good)).not.toContain("bq_no_hype");
  });

  it("bq_no_question_ending", () => {
    expect(warnIds(`${good}\n\nHow do you handle retries?`)).toContain("bq_no_question_ending");
    expect(warnIds(good)).not.toContain("bq_no_question_ending");
  });

  it("bq_launch_format", () => {
    expect(warnIds("We launched a retry library for 3 queues\n\nhttps://example.com/lib")).toContain("bq_launch_format");
    expect(warnIds("Introducing retryq, 3 queues in one file.\nhttps://example.com/lib\nread the README")).toContain("bq_launch_format");
    expect(warnIds("Introducing retryq https://example.com/lib\n\n3 queues in one file.")).toContain("bq_launch_format");
    expect(warnIds("Introducing retryq, a retry library for 3 queues.\n\nhttps://example.com/lib")).not.toContain("bq_launch_format");
    expect(warnIds(good)).not.toContain("bq_launch_format");
  });

  it("does not duplicate the news relay prefix rule", () => {
    const v = run({ text: "HN: retries are hard https://example.com/a" });
    expect(v.failures.filter((f) => f.rule_id === "news_relay_prefix")).toHaveLength(1);
  });

  it("quality rules do not apply to replies", () => {
    const v = run({ kind: "reply", text: "agreed, the second point holds" });
    expect(v.warnings.filter((w) => w.rule_id.startsWith("bq_"))).toEqual([]);
  });
});

describe("quality score", () => {
  it("is 0-100 with weights that sum to 100", () => {
    const checks = qualityChecks({ text: good });
    expect(checks.reduce((s, c) => s + c.weight, 0)).toBe(100);
    const { score } = scoreXPost({ text: good });
    expect(score).toBeGreaterThanOrEqual(0);
    expect(score).toBeLessThanOrEqual(100);
  });

  it("scores a pattern-following post above a vague one, and the contrast opener is a bonus", () => {
    const vague = scoreXPost({ text: "So excited about the future of agents #ai\n\nWhat do you think?" }).score;
    const solid = scoreXPost({ text: good }).score;
    const contrast = scoreXPost({ text: `You shouldn't be prompting agents. 3 loops now run my queue in \`loops.md\`.` }).score;
    const both = scoreXPost({ text: "Run `rg -o isRecord . | wc -l` instead of guessing. 3 files, 1 answer." }).score;
    expect(solid).toBeGreaterThan(vague + 40);
    expect(contrast).toBe(solid + 7);
    expect(both).toBe(100);
    expect(solid).toBe(85);
  });

  it("quality_score warns below the floor", () => {
    expect(warnIds("So excited about the future of agents #ai\n\nWhat do you think?")).toContain("quality_score");
    expect(warnIds(good)).not.toContain("quality_score");
  });

  it("is deterministic", () => {
    const first = JSON.stringify(scoreXPost({ text: good }));
    for (let i = 0; i < 10; i += 1) expect(JSON.stringify(scoreXPost({ text: good }))).toBe(first);
  });
});
