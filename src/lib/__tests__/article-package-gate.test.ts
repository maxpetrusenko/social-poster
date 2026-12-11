import { execFileSync, spawnSync } from "node:child_process";
import { chmodSync, cpSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, describe, expect, it } from "vitest";
import {
  checkApprovalBeforeMutation,
  checkDisclaimerHeadings,
  checkEmDash,
  checkFrameworkSha,
  checkLabelDefinitionFragments,
  checkRecapNarration,
  checkReviewBlockers,
  checkReviewRecordBound,
  checkReviewerDiffersFromWriter,
  checkTimestampLinks,
  checkV6Format,
  checkVersionCount,
  checkWriterModelRecorded,
  countLabelDefinitionFragments,
  latestArticleFile,
  loadPackage,
  modelFamily,
  parseReviewRecord,
  runChecks,
  sha256,
  stripCodeFences,
} from "../../../scripts/lib/article-package-gate.mjs";

const FIXTURE = join(process.cwd(), "src/lib/__tests__/fixtures/article-package/youtube-apple-ai-race-KSRsR7eSu7A");
const GATE = join(process.cwd(), "scripts/verify-article-package.mjs");
const cleanup: string[] = [];
afterEach(() => {
  while (cleanup.length) rmSync(cleanup.pop() as string, { recursive: true, force: true });
});

function tmp(prefix: string) {
  const dir = mkdtempSync(join(tmpdir(), prefix));
  cleanup.push(dir);
  return dir;
}

function stubVerifier(exitCode: number, body = '{"ok":false,"errors":[{"code":"title_missing"}]}') {
  const dir = tmp("v6-stub-");
  const file = join(dir, "verify.py");
  writeFileSync(file, `import sys\nprint('${body}')\nsys.exit(${exitCode})\n`);
  chmodSync(file, 0o755);
  return file;
}

const OK_V6 = () => stubVerifier(0, '{"ok":true}');
const CLEAN = "# Title\n\n### Subtitle\n\nA clean paragraph with a [link](https://example.com).\n";

// eslint-disable-next-line @typescript-eslint/no-explicit-any
type Pkg = any;
function pkgWith(files: Record<string, string>, extra: Record<string, unknown> = {}): Pkg {
  return { articleFiles: Object.keys(files), articles: files, reviewRecords: [], ...extra };
}

/** Materialise a package directory from the shape of a real package. */
function writePackage(files: Record<string, string>) {
  const dir = tmp("pkg-shape-");
  for (const [name, content] of Object.entries(files)) {
    const full = join(dir, name);
    mkdirSync(join(full, ".."), { recursive: true });
    writeFileSync(full, content);
  }
  return dir;
}

function run(dir: string, env: Record<string, string> = {}) {
  const res = spawnSync("node", [GATE, dir, "--no-write"], {
    encoding: "utf8",
    env: { ...process.env, MEDIUM_V6_VERIFIER: OK_V6(), ...env },
  });
  return { status: res.status, out: res.stdout ? JSON.parse(res.stdout) : null };
}

describe("shape 1: apple (json rating record, v1 package, version-controlled fixture)", () => {
  it("passes every applicable check and reports v2-only checks as skipped, not passed", () => {
    const report = runChecks(loadPackage(FIXTURE), { verifier: OK_V6() });
    expect(report.failed).toEqual([]);
    expect(report.skipped.map((s: { id: string }) => s.id).sort()).toEqual(["framework_sha256", "reviewer_model_differs", "writer_model_missing"]);
    expect(report.checks.map((c: { id: string }) => c.id)).not.toContain("framework_sha256");
  });

  it("CLI writes evals/gate-pass.json with the article hash and exits 0", () => {
    const dir = tmp("apple-copy-");
    cpSync(FIXTURE, dir, { recursive: true });
    const res = spawnSync("node", [GATE, dir], { encoding: "utf8", env: { ...process.env, MEDIUM_V6_VERIFIER: OK_V6() } });
    expect(res.status).toBe(0);
    const pass = JSON.parse(readFileSync(join(dir, "evals", "gate-pass.json"), "utf8"));
    expect(pass.ok).toBe(true);
    expect(pass.articleHash).toBe(sha256(readFileSync(join(dir, "article-v3.md"))));
    expect(pass.skipped).toContain("framework_sha256");
  });

  it("changing the article after review breaks the hash binding", () => {
    const dir = tmp("apple-edit-");
    cpSync(FIXTURE, dir, { recursive: true });
    writeFileSync(join(dir, "article-v3.md"), `${readFileSync(join(dir, "article-v3.md"), "utf8")}\nMic says this.\n`);
    const { status, out } = run(dir);
    expect(status).toBe(1);
    expect(out.failed).toEqual(expect.arrayContaining(["review_record_bound", "review_blockers_open", "recap_narration"]));
  });
});

describe("shape 2: china/new-scams (sha256 + open blockers in the bound record)", () => {
  const article = `${CLEAN}\nBody two.\n`;
  const hash = sha256(article);

  it("fails review_blockers_open when a hash-bound record lists blockers", () => {
    const dir = writePackage({
      "article-v3.md": article,
      "evals/rating-v3.json": JSON.stringify({ articleFile: "article-v3.md", sha256: hash, articleHash: hash, score: 7.8, blockers: ["B1 weak citation class"] }),
    });
    const { status, out } = run(dir);
    expect(status).toBe(1);
    expect(out.failed).toEqual(["review_blockers_open"]);
  });

  it("reads yaml review records keyed by articleHash and yaml sha256", () => {
    const withYaml = parseReviewRecord("evals/review-v1.yaml", `review: review-v1\narticle: article-v3.md\nsha256: ${hash}\nverdict: revise\nblockers:\n  - one\n  - two\n`);
    expect(withYaml.hash).toBe(hash);
    expect(withYaml.blockers).toHaveLength(2);
  });

  it("a numeric rating below any target is not a failure by itself", () => {
    const dir = writePackage({
      "article-v3.md": article,
      "evals/rating-v3.json": JSON.stringify({ articleHash: hash, score: 3, requiredTarget: 9.5, blockers: [] }),
    });
    expect(run(dir).out.failed).toEqual([]);
  });
});

describe("shape 3: ai-aliens (article-vN-packaged.md ships, record bound to the plain file)", () => {
  const plain = `${CLEAN}\nPlain body.\n`;
  const packaged = `${CLEAN}\nPackaged body with a different byte stream.\n`;

  it("picks the packaged file and fails when the review is bound to the plain article", () => {
    const dir = writePackage({
      "article-v3.md": plain,
      "article-v3-packaged.md": packaged,
      "evals/review-v2.yaml": `article_sha256: ${sha256(plain)}\nverdict: pass\nblockers: []\n`,
    });
    const { status, out } = run(dir);
    expect(status).toBe(1);
    expect(out.failed).toContain("review_record_bound");
    expect(out.checks.find((c: { id: string }) => c.id === "review_record_bound").detail).toContain("article-v3-packaged.md");
  });

  it("passes when the record is bound to the packaged file (yaml article_sha256, blockers: [])", () => {
    const dir = writePackage({
      "article-v3.md": plain,
      "article-v3-packaged.md": packaged,
      "evals/review-v2.yaml": `article_sha256: ${sha256(packaged)}\nverdict: pass\nblockers: []\n`,
    });
    expect(run(dir).out.failed).toEqual([]);
  });

  it("latest-file rules: declared file wins, else highest version, packaged then medium then plain", () => {
    expect(latestArticleFile(["article-v1.md", "article-v3.md", "article-v3-packaged.md"])).toBe("article-v3-packaged.md");
    expect(latestArticleFile(["article-v2.md", "article-medium-v3.md"])).toBe("article-medium-v3.md");
    expect(latestArticleFile(["article-v3.md", "article-v3-packaged.md"], "article-v3.md")).toBe("article-v3.md");
    expect(latestArticleFile(["notes.md"])).toBeNull();
  });
});

describe("shape 4: terrifying-line (article-medium-vN.md, no evals)", () => {
  it("sees the medium file, runs text checks on it, and fails for the missing review", () => {
    const dir = writePackage({ "article-medium-v3.md": `${CLEAN}\nIn this video the host explains.\n` });
    const { status, out } = run(dir);
    expect(status).toBe(1);
    expect(out.failed).toEqual(expect.arrayContaining(["review_record_bound", "recap_narration"]));
  });
});

describe("text checks never pass vacuously", () => {
  const ids = [checkTimestampLinks, checkRecapNarration, checkDisclaimerHeadings, checkEmDash, checkLabelDefinitionFragments];
  it("fail when there is no article file or the file is empty", () => {
    for (const check of ids) {
      expect(check(pkgWith({})).ok).toBe(false);
      expect(check(pkgWith({ "article-v1.md": "  \n" })).ok).toBe(false);
    }
  });
});

describe("text rules", () => {
  it("timestamp links", () => {
    expect(checkTimestampLinks(pkgWith({ "article-v1.md": "See [09:55] for more." })).ok).toBe(false);
    expect(checkTimestampLinks(pkgWith({ "article-v1.md": "[c](https://www.youtube.com/watch?v=abc&t=120)" })).ok).toBe(false);
    expect(checkTimestampLinks(pkgWith({ "article-v1.md": CLEAN })).ok).toBe(true);
  });

  it("recap narration, including generic speaker phrases", () => {
    for (const bad of ["Mic explains the loop.", "In this video the host argues.", "The speaker says it twice."]) {
      expect(checkRecapNarration(pkgWith({ "article-v1.md": bad })).ok).toBe(false);
    }
    expect(checkRecapNarration(pkgWith({ "article-v1.md": CLEAN })).ok).toBe(true);
  });

  it("disclaimer headings", () => {
    expect(checkDisclaimerHeadings(pkgWith({ "article-v1.md": "## Reality check\n\nx" })).ok).toBe(false);
    expect(checkDisclaimerHeadings(pkgWith({ "article-v1.md": "## The check that failed\n" })).ok).toBe(true);
  });

  it("em dash fails in prose but not inside code fences", () => {
    expect(checkEmDash(pkgWith({ "article-v1.md": "A line — with a dash." })).ok).toBe(false);
    expect(checkEmDash(pkgWith({ "article-v1.md": "Prose.\n\n```\nthe — is code\n```\n\nMore." })).ok).toBe(true);
    expect(stripCodeFences("a\n~~~\n—\n~~~\nb")).not.toContain("—");
  });

  it("label-definition fragments", () => {
    const three = "Signal: a thing.\n\nNoise: another.\n\n**Drift:** slow.\n";
    expect(countLabelDefinitionFragments(three)).toBe(3);
    expect(checkLabelDefinitionFragments(pkgWith({ "article-v1.md": three })).ok).toBe(false);
    expect(checkLabelDefinitionFragments(pkgWith({ "article-v1.md": "His strongest line is last." })).ok).toBe(false);
  });

  it("version count counts distinct version numbers", () => {
    expect(checkVersionCount(pkgWith({ "article-v1.md": "a", "article-v2.md": "b", "article-v3.md": "c", "article-v3-packaged.md": "d" })).ok).toBe(true);
    expect(checkVersionCount(pkgWith({ "article-v1.md": "a", "article-v2.md": "b", "article-v3.md": "c", "article-v4.md": "d" })).ok).toBe(false);
  });
});

describe("review record checks", () => {
  const article = "# T\n\nBody.\n";
  const hash = sha256(article);
  const withRecords = (records: Array<{ name: string; raw: string }>) => pkgWith({ "article-v1.md": article }, { reviewRecords: records });

  it("requires a record bound to the latest article hash", () => {
    expect(checkReviewRecordBound(withRecords([])).ok).toBe(false);
    expect(checkReviewRecordBound(withRecords([{ name: "evals/rating-v1.json", raw: JSON.stringify({ articleHash: "0".repeat(64) }) }])).ok).toBe(false);
    expect(checkReviewRecordBound(withRecords([{ name: "evals/rating-v1.json", raw: JSON.stringify({ articleHash: hash, blockers: [] }) }])).ok).toBe(true);
  });

  it("fails when the bound record omits blockers, lists one, or lists none", () => {
    const rec = (body: object) => withRecords([{ name: "evals/rating-v1.json", raw: JSON.stringify({ articleHash: hash, ...body }) }]);
    expect(checkReviewBlockers(rec({})).ok).toBe(false);
    expect(checkReviewBlockers(rec({ blockers: ["x"] })).ok).toBe(false);
    expect(checkReviewBlockers(rec({ blockers: [] })).ok).toBe(true);
    expect(checkReviewBlockers(withRecords([])).ok).toBe(false);
  });
});

describe("v6 verifier delegation", () => {
  it("maps a nonzero exit to v6_format with the verifier's error codes", () => {
    const dir = writePackage({ "article-v1.md": CLEAN });
    const res = checkV6Format(loadPackage(dir), { verifier: stubVerifier(1) });
    expect(res.id).toBe("v6_format");
    expect(res.ok).toBe(false);
    expect(res.detail).toContain("title_missing");
  });

  it("passes on exit 0 and fails with v6_verifier_missing when the file is absent", () => {
    const dir = writePackage({ "article-v1.md": CLEAN });
    expect(checkV6Format(loadPackage(dir), { verifier: OK_V6() }).ok).toBe(true);
    const missing = checkV6Format(loadPackage(dir), { verifier: join(tmpdir(), "nope-verify.py") });
    expect(missing.id).toBe("v6_verifier_missing");
    expect(missing.ok).toBe(false);
  });

  it("honours MEDIUM_V6_VERIFIER from the environment", () => {
    const dir = writePackage({ "article-v1.md": CLEAN, "evals/rating-v1.json": JSON.stringify({ articleHash: sha256(CLEAN), blockers: [] }) });
    expect(run(dir, { MEDIUM_V6_VERIFIER: stubVerifier(1) }).out.failed).toEqual(["v6_format"]);
    expect(run(dir, { MEDIUM_V6_VERIFIER: join(tmpdir(), "absent.py") }).out.failed).toEqual(["v6_verifier_missing"]);
  });
});

describe("approval before mutation", () => {
  it("passes with no mutation, fails with a draft and no granted approval, passes when granted", () => {
    expect(checkApprovalBeforeMutation({ workflow: { phase: "preview_deployed_waiting_max_schedule_approval" } }).ok).toBe(true);
    expect(checkApprovalBeforeMutation({ workflow: { mediumDraft: { status: "draft_created" }, approval: { status: "not_granted" } } }).ok).toBe(false);
    expect(checkApprovalBeforeMutation({ workflow: { phase: "scheduled", approval: {} } }).ok).toBe(false);
    expect(checkApprovalBeforeMutation({ workflow: { mediumDraft: { status: "draft_created" }, approval: { status: "granted" } } }).ok).toBe(true);
  });
});

type Check = (pkg: Pkg, options?: Pkg) => Pkg;
const writerCheck = checkWriterModelRecorded as Check;
const reviewerCheck = checkReviewerDiffersFromWriter as Check;
const frameworkCheck = checkFrameworkSha as Check;

describe("schemaVersion 2 checks", () => {
  const article = `${CLEAN}\nBody.\n`;
  const frameworkDir = mkdtempSync(join(tmpdir(), "fw-"));
  const frameworkPath = join(frameworkDir, "FRAMEWORK.md");
  writeFileSync(frameworkPath, "# framework v6 stand-in\n");
  const fwSha = sha256("# framework v6 stand-in\n");

  const v2 = (workflow: Record<string, unknown>, reviewer = "claude") =>
    pkgWith(
      { "article-v1.md": article },
      {
        workflow: { schemaVersion: 2, ...workflow },
        reviewRecords: [{ name: "evals/review-v1.json", raw: JSON.stringify({ articleHash: sha256(article), blockers: [], reviewer }) }],
      }
    );

  it("model families map to the five providers", () => {
    expect(modelFamily("claude-sonnet-5")).toBe("anthropic");
    expect(modelFamily("gpt-5.6-terra")).toBe("openai");
    expect(modelFamily("gemini-3.8-flash")).toBe("google");
    expect(modelFamily("deepseek-flash")).toBe("deepseek");
    expect(modelFamily("grok-5")).toBe("xai");
    expect(modelFamily("mystery")).toBe("");
  });

  it("v1 packages skip all v2-only checks (skipped, not passed)", () => {
    for (const check of [writerCheck, reviewerCheck, frameworkCheck]) {
      const res = check(pkgWith({ "article-v1.md": article }));
      expect(res.skipped).toBe(true);
      expect(res.ok).toBeUndefined();
    }
  });

  it("writer_model_missing fails for v2 without writer.model", () => {
    expect(writerCheck(v2({})).ok).toBe(false);
    expect(writerCheck(v2({ writer: { model: "gpt-5.6-terra" } })).ok).toBe(true);
  });

  it("reviewer family must differ from the writer family, and both must be recorded", () => {
    expect(reviewerCheck(v2({ writer: { model: "gpt-5.6-terra" } }, "claude")).ok).toBe(true);
    expect(reviewerCheck(v2({ writer: { model: "claude-sonnet-5" } }, "claude-opus")).ok).toBe(false);
    expect(reviewerCheck(v2({})).ok).toBe(false);
    expect(reviewerCheck(v2({ writer: { model: "unknown-model" } }, "claude")).ok).toBe(false);
  });

  it("framework sha must equal sha256 of FRAMEWORK.md at the configured path", () => {
    const good = v2({ framework: { sha256: fwSha } });
    expect(frameworkCheck(good, { frameworkPath }).ok).toBe(true);
    expect(frameworkCheck(v2({ framework: { sha256: "0".repeat(64) } }), { frameworkPath }).ok).toBe(false);
    expect(frameworkCheck(v2({}), { frameworkPath }).ok).toBe(false);
    expect(frameworkCheck(good, { frameworkPath: join(frameworkDir, "none.md") }).ok).toBe(false);
  });

  it("full CLI run on a v2 package", () => {
    const dir = writePackage({
      "article-v1.md": article,
      "workflow.json": JSON.stringify({ schemaVersion: 2, writer: { model: "gpt-5.6-terra" }, framework: { sha256: fwSha } }),
      "evals/review-v1.json": JSON.stringify({ articleHash: sha256(article), blockers: [], reviewer: "claude" }),
    });
    const ok = run(dir, { MEDIUM_FRAMEWORK_PATH: frameworkPath });
    expect(ok.out.failed).toEqual([]);
    expect(ok.out.skipped).toEqual([]);
    expect(run(dir, { MEDIUM_FRAMEWORK_PATH: join(frameworkDir, "other.md") }).out.failed).toEqual(["framework_sha256"]);
  });
});

describe("CLI", () => {
  it("exits 2 on a missing directory", () => {
    const res = spawnSync("node", [GATE, join(tmpdir(), "does-not-exist-pkg")], { encoding: "utf8" });
    expect(res.status).toBe(2);
  });

  it("is runnable with execFileSync on the fixture", () => {
    const out = JSON.parse(execFileSync("node", [GATE, FIXTURE, "--no-write"], { encoding: "utf8", env: { ...process.env, MEDIUM_V6_VERIFIER: OK_V6() } }));
    expect(out.ok).toBe(true);
  });
});

describe("--phase pre-review", () => {
  const SIX = ["timestamp_links", "recap_narration", "disclaimer_headings", "em_dash", "label_definition_fragments", "v6_format"];

  it("runs exactly the six text-only checks and writes evals/pre-review-gate.json bound to the article hash", () => {
    const dir = tmp("pre-review-");
    mkdirSync(dir, { recursive: true });
    const text = "A plain story about a ledger in a locked drawer.\n";
    writeFileSync(join(dir, "article-v1.md"), text);
    const res = spawnSync("node", [GATE, "--phase", "pre-review", dir], { encoding: "utf8", env: { ...process.env, MEDIUM_V6_VERIFIER: OK_V6() } });
    expect(res.status).toBe(0);
    const out = JSON.parse(res.stdout);
    expect(out.checks.map((c: { id: string }) => c.id)).toEqual(SIX);
    const report = JSON.parse(readFileSync(join(dir, "evals/pre-review-gate.json"), "utf8"));
    expect(report.articleHash).toBe(sha256(Buffer.from(text)));
    expect(report.phase).toBe("pre-review");
    expect(() => readFileSync(join(dir, "evals/gate-pass.json"))).toThrow();
  });

  it("fails on an em dash and rejects an unknown phase", () => {
    const dir = tmp("pre-review-bad-");
    writeFileSync(join(dir, "article-v1.md"), "A line — with a dash.\n");
    const res = spawnSync("node", [GATE, "--phase", "pre-review", dir], { encoding: "utf8", env: { ...process.env, MEDIUM_V6_VERIFIER: OK_V6() } });
    expect(res.status).toBe(1);
    expect(JSON.parse(res.stdout).failed).toEqual(["em_dash"]);
    expect(spawnSync("node", [GATE, "--phase", "nope", dir], { encoding: "utf8" }).status).toBe(2);
  });

  it("without the flag writes gate-pass.json and no pre-review file", () => {
    const dir = tmp("default-phase-");
    cpSync(FIXTURE, dir, { recursive: true });
    const res = spawnSync("node", [GATE, dir], { encoding: "utf8", env: { ...process.env, MEDIUM_V6_VERIFIER: OK_V6() } });
    expect(res.status).toBe(0);
    expect(JSON.parse(res.stdout).checks.length).toBeGreaterThan(6);
    expect(() => readFileSync(join(dir, "evals/gate-pass.json"))).not.toThrow();
    expect(() => readFileSync(join(dir, "evals/pre-review-gate.json"))).toThrow();
  });
});
