import { execFileSync, spawnSync } from "node:child_process";
import { cpSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, describe, expect, it } from "vitest";
import {
  checkApprovalBeforeMutation,
  checkArticleHashBinding,
  checkDisclaimerHeadings,
  checkLabelDefinitionFragments,
  checkRatingThreshold,
  checkRecapNarration,
  checkReviewerDiffersFromWriter,
  checkSourceClassMix,
  checkSourceCount,
  checkTimestampLinks,
  checkTitleThreshold,
  checkVersionCount,
  checkWriterModelRecorded,
  countLabelDefinitionFragments,
  loadPackage,
  runChecks,
  sha256,
} from "../../../scripts/lib/article-package-gate.mjs";

const FIXTURE = join(process.cwd(), "src/lib/__tests__/fixtures/article-package/youtube-apple-ai-race-KSRsR7eSu7A");
const GATE = join(process.cwd(), "scripts/verify-article-package.mjs");
const cleanup: string[] = [];
afterEach(() => {
  while (cleanup.length) rmSync(cleanup.pop() as string, { recursive: true, force: true });
});

// eslint-disable-next-line @typescript-eslint/no-explicit-any
type Pkg = any;

function manifest(entries: Array<{ cls: string; challenges?: boolean }>) {
  return entries
    .map(
      (e, i) =>
        `  - id: S${i}\n    url: https://example.com/${i}\n    class: ${e.cls}\n    challenges_thesis: ${e.challenges ? "true" : "false"}\n`
    )
    .join("");
}

function pkgWithArticle(text: string): Pkg {
  return { articleFiles: ["article-v1.md"], articles: { "article-v1.md": text } };
}

function goodMix() {
  return [
    ...Array(2).fill({ cls: "x" }),
    ...Array(2).fill({ cls: "reddit" }),
    ...Array(2).fill({ cls: "linkedin" }),
    ...Array(4).fill({ cls: "specialist_forum" }),
    ...Array(5).fill({ cls: "official_primary" }),
    ...Array(5).fill({ cls: "independent" }),
    { cls: "independent", challenges: true },
    { cls: "independent", challenges: true },
    { cls: "independent", challenges: true },
  ];
}

describe("fixture package (real shape)", () => {
  it("passes every check", () => {
    const report = runChecks(loadPackage(FIXTURE));
    expect(report.failed).toEqual([]);
    expect(report.ok).toBe(true);
  });

  it("CLI exits 0 on the fixture and prints a failed list", () => {
    const out = JSON.parse(execFileSync("node", [GATE, FIXTURE], { encoding: "utf8" }));
    expect(out.ok).toBe(true);
    expect(out.failed).toEqual([]);
  });

  it("CLI exits 1 and lists failed ids when the article changes after review", () => {
    const dir = mkdtempSync(join(tmpdir(), "pkg-gate-"));
    cleanup.push(dir);
    cpSync(FIXTURE, dir, { recursive: true });
    const file = join(dir, "article-v3.md");
    writeFileSync(file, `${readFileSync(file, "utf8")}\nMic says this is true.\n`);
    const run = spawnSync("node", [GATE, dir], { encoding: "utf8" });
    expect(run.status).toBe(1);
    const out = JSON.parse(run.stdout);
    expect(out.failed).toEqual(expect.arrayContaining(["article_hash_binding", "recap_narration"]));
  });

  it("CLI exits 2 on a missing directory", () => {
    const run = spawnSync("node", [GATE, join(tmpdir(), "does-not-exist-pkg")], { encoding: "utf8" });
    expect(run.status).toBe(2);
  });
});

describe("source checks", () => {
  it("counts unique source urls", () => {
    expect(checkSourceCount({ sourceManifest: manifest(goodMix()) }).ok).toBe(true);
    expect(checkSourceCount({ sourceManifest: manifest(goodMix().slice(0, 10)) }).ok).toBe(false);
    expect(checkSourceCount({ sourceManifest: "" }).ok).toBe(false);
  });

  it("accepts the required class mix and challenge count", () => {
    expect(checkSourceClassMix({ sourceManifest: manifest(goodMix()) }).ok).toBe(true);
  });

  it("fails when a class is short and names it", () => {
    const mix = goodMix().filter((e) => e.cls !== "reddit");
    const res = checkSourceClassMix({ sourceManifest: manifest(mix) });
    expect(res.ok).toBe(false);
    expect(res.detail).toContain("reddit 0/2");
  });

  it("fails when too few sources challenge the thesis", () => {
    const mix = goodMix().map((e) => ({ ...e, challenges: false }));
    const res = checkSourceClassMix({ sourceManifest: manifest(mix) });
    expect(res.ok).toBe(false);
    expect(res.detail).toContain("challenging 0/3");
  });
});

describe("version count", () => {
  it("allows three versions and rejects a fourth", () => {
    expect(checkVersionCount({ articleFiles: ["article-v1.md", "article-v2.md", "article-v3.md"] }).ok).toBe(true);
    expect(checkVersionCount({ articleFiles: ["article-v1.md", "article-v2.md", "article-v3.md", "article-v4.md"] }).ok).toBe(false);
  });
});

describe("title and rating thresholds", () => {
  const chosen = { title: "T", subtitle: "S" };
  it("reads chosen candidate scores", () => {
    const pass = { titleEval: { chosen, candidates: [{ title: "T", titleScore: 9.5, subtitleScore: 9.3 }] } };
    const fail = { titleEval: { chosen, candidates: [{ title: "T", titleScore: 9.5, subtitleScore: 9.1 }] } };
    expect(checkTitleThreshold(pass).ok).toBe(true);
    expect(checkTitleThreshold(fail).ok).toBe(false);
  });

  it("falls back to gate scores and fails with no scores", () => {
    expect(checkTitleThreshold({ titleEval: { chosen, candidates: [], gate: { titleScore: 9.4, subtitleScore: 9.4 } } }).ok).toBe(true);
    expect(checkTitleThreshold({ titleEval: null }).ok).toBe(false);
  });

  it("passes at target, passes the labeled cap, fails below", () => {
    expect(checkRatingThreshold({ ratingEval: { score: 9.5, requiredTarget: 9.5 } }).ok).toBe(true);
    expect(checkRatingThreshold({ ratingEval: { score: 9.0, requiredTarget: 9.5, blockers: [], verdict: "reviewable_at_cap" } }).ok).toBe(true);
    expect(checkRatingThreshold({ ratingEval: { score: 9.0, requiredTarget: 9.5, blockers: [] } }).ok).toBe(false);
    expect(checkRatingThreshold({ ratingEval: { score: 8.5, requiredTarget: 9.5, blockers: [], verdict: "reviewable_at_cap" } }).ok).toBe(false);
    expect(checkRatingThreshold({ ratingEval: { score: 9.0, requiredTarget: 9.5, blockers: ["x"], verdict: "reviewable_at_cap" } }).ok).toBe(false);
    expect(checkRatingThreshold({ ratingEval: null }).ok).toBe(false);
  });
});

describe("article hash binding", () => {
  const body = "# Title\n\nBody.\n";
  const bound = (hash: string) => ({
    articleFiles: ["article-v1.md", "article-v2.md"],
    articles: { "article-v1.md": "old", "article-v2.md": body },
    titleEval: { articleFile: "article-v2.md", articleHash: hash },
    ratingEval: { articleFile: "article-v2.md", articleHash: hash },
  });

  it("passes when both evals hash the latest article", () => {
    expect(checkArticleHashBinding(bound(sha256(body))).ok).toBe(true);
  });

  it("fails on a stale hash or a stale file binding", () => {
    expect(checkArticleHashBinding(bound(sha256("old"))).ok).toBe(false);
    const stale = bound(sha256(body));
    stale.ratingEval.articleFile = "article-v1.md";
    expect(checkArticleHashBinding(stale).ok).toBe(false);
  });

  it("fails when an eval is missing", () => {
    const pkg = bound(sha256(body)) as Pkg;
    pkg.titleEval = null;
    expect(checkArticleHashBinding(pkg).ok).toBe(false);
  });
});

describe("standalone voice checks", () => {
  it("flags timestamp links", () => {
    expect(checkTimestampLinks(pkgWithArticle("See [09:55] for more.")).ok).toBe(false);
    expect(checkTimestampLinks(pkgWithArticle("[clip](https://www.youtube.com/watch?v=abc&t=120)")).ok).toBe(false);
    expect(checkTimestampLinks(pkgWithArticle("A clean paragraph with a [link](https://example.com).")).ok).toBe(true);
  });

  it("flags recap narration", () => {
    expect(checkRecapNarration(pkgWithArticle("Mic explains the loop.")).ok).toBe(false);
    expect(checkRecapNarration(pkgWithArticle("In this video the host argues.")).ok).toBe(false);
    expect(checkRecapNarration(pkgWithArticle("The loop fails when nobody scores it.")).ok).toBe(true);
  });

  it("flags disclaimer headings", () => {
    expect(checkDisclaimerHeadings(pkgWithArticle("## Reality check\n\ntext")).ok).toBe(false);
    expect(checkDisclaimerHeadings(pkgWithArticle("### Limitations\n\ntext")).ok).toBe(false);
    expect(checkDisclaimerHeadings(pkgWithArticle("## Practical takeaways\n")).ok).toBe(false);
    expect(checkDisclaimerHeadings(pkgWithArticle("## The check that failed\n")).ok).toBe(true);
  });
});

describe("label-definition fragments", () => {
  const three = "Signal: a thing that moves.\n\nNoise: a thing that does not.\n\n**Drift:** slow change.\n";

  it("counts unbulleted Label: definition lines", () => {
    expect(countLabelDefinitionFragments(three)).toBe(3);
    expect(countLabelDefinitionFragments("- Signal: bullet\n> Quote: here\n## Heading: not\n")).toBe(0);
  });

  it("fails at three fragments or on strongest line", () => {
    expect(checkLabelDefinitionFragments(pkgWithArticle(three)).ok).toBe(false);
    expect(checkLabelDefinitionFragments(pkgWithArticle("Signal: one.\n\nNoise: two.\n")).ok).toBe(true);
    expect(checkLabelDefinitionFragments(pkgWithArticle("His strongest line is the last one.")).ok).toBe(false);
  });
});

describe("approval before Medium mutation", () => {
  it("passes when nothing touched Medium", () => {
    const pkg = { workflow: { phase: "preview_live_review_pending", mediumDraft: { status: "not_created", mutationAttempted: false }, approval: { status: "not_granted" } } };
    expect(checkApprovalBeforeMutation(pkg).ok).toBe(true);
  });

  it("fails when a draft exists without granted approval", () => {
    const pkg = { workflow: { mediumDraft: { status: "draft_created" }, approval: { status: "not_granted" } } };
    expect(checkApprovalBeforeMutation(pkg).ok).toBe(false);
    expect(checkApprovalBeforeMutation({ workflow: { phase: "scheduled", approval: {} } }).ok).toBe(false);
    expect(checkApprovalBeforeMutation({ workflow: { mediumDraft: { mutationAttempted: true } } }).ok).toBe(false);
  });

  it("passes when approval is granted", () => {
    const pkg = { workflow: { mediumDraft: { status: "draft_created" }, approval: { status: "granted" } } };
    expect(checkApprovalBeforeMutation(pkg).ok).toBe(true);
  });

  it("does not treat a waiting-for-approval phase as a mutation", () => {
    expect(checkApprovalBeforeMutation({ workflow: { phase: "preview_deployed_waiting_max_schedule_approval" } }).ok).toBe(true);
  });
});

describe("reviewer differs from writer", () => {
  it("skips when either model is unrecorded", () => {
    expect(checkReviewerDiffersFromWriter({ ratingEval: { reviewer: "claude" }, workflow: {} }).ok).toBe(true);
  });

  it("fails when both are the same model family", () => {
    const pkg = { workflow: { writer: { model: "claude-sonnet-5" } }, ratingEval: { reviewer: "claude" } };
    expect(checkReviewerDiffersFromWriter(pkg).ok).toBe(false);
  });

  it("passes when families differ", () => {
    const pkg = { workflow: { writer: { model: "gpt-5.6-terra" } }, ratingEval: { reviewer: "claude" } };
    expect(checkReviewerDiffersFromWriter(pkg).ok).toBe(true);
  });
});

describe("writer model recorded", () => {
  it("exempts pre-schema-2 packages (the existing 60)", () => {
    expect(checkWriterModelRecorded({ workflow: {}, version: {} }).ok).toBe(true);
    expect(checkWriterModelRecorded({ workflow: { schemaVersion: 1 } }).ok).toBe(true);
  });

  it("fails schemaVersion 2 without writer.model and passes with it", () => {
    const res = checkWriterModelRecorded({ workflow: { schemaVersion: 2 } });
    expect(res.ok).toBe(false);
    expect(res.id).toBe("writer_model_missing");
    expect(checkWriterModelRecorded({ workflow: { schemaVersion: 2, writer: { model: "gpt-5.6-terra" } } }).ok).toBe(true);
  });
});
