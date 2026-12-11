// Pure checks for a YouTube-to-Medium article package. Each check takes a
// package snapshot (see loadPackage) and returns { id, ok, detail }.
import { createHash } from "node:crypto";
import { existsSync, readdirSync, readFileSync } from "node:fs";
import path from "node:path";

export const MIN_SOURCES = 20;
export const CLASS_MINIMUMS = { x: 2, reddit: 2, linkedin: 2, forum: 4, primary: 5, independent: 5 };
export const MIN_CHALLENGING = 3;
export const MAX_ARTICLE_VERSIONS = 3;
export const TITLE_THRESHOLD = 9.2;
export const DEFAULT_RATING_TARGET = 9.5;
export const RATING_CAP_FLOOR = 9.0;

const RECAP_PATTERN =
  /\b(Mic (says|explains|describes)|Greg (says|explains)|Greg's analogy|in this video|the episode shows|the viewer learns)\b/gi;
const TIMESTAMP_LINK_PATTERNS = [
  /\[\s*\d{1,2}:\d{2}(?::\d{2})?\s*\]/g,
  /(?:youtube\.com\/watch\?[^\s)]*|youtu\.be\/[^\s)]*)[?&]t=\d+/gi,
];
const DISCLAIMER_HEADING = /^#{1,6}\s*(reality\s+(check|contact)|limitations?|practical\s+takeaways?)\b/gim;
const LABEL_DEFINITION = /^(?:\*\*|__)?[A-Z][A-Za-z0-9'’ -]{0,28}[A-Za-z0-9](?:\*\*|__)?:(?:\*\*|__)?\s+\S/;

const result = (id, ok, detail = "") => ({ id, ok, detail });

export function sha256(value) {
  return createHash("sha256").update(value).digest("hex");
}

export function articleVersionNumber(name) {
  const match = /^article-v(\d+)\.md$/.exec(name);
  return match ? Number(match[1]) : null;
}

export function latestArticleFile(articleNames) {
  const versions = articleNames
    .map((name) => [articleVersionNumber(name), name])
    .filter(([n]) => n !== null)
    .sort((a, b) => b[0] - a[0]);
  return versions[0]?.[1] ?? null;
}

/** Parse source-manifest.yaml entries without a YAML dependency (flat `- id:` list). */
export function parseSourceManifest(text) {
  const sources = [];
  let current = null;
  for (const line of String(text || "").split(/\r?\n/)) {
    const start = /^\s*-\s+(\w+):\s*(.*)$/.exec(line);
    if (start && (start[1] === "id" || start[1] === "url")) {
      current = {};
      sources.push(current);
      current[start[1]] = unquote(start[2]);
      continue;
    }
    const field = /^\s+(\w+):\s*(.*)$/.exec(line);
    if (field && current) current[field[1]] = unquote(field[2]);
  }
  return sources;
}

function unquote(value) {
  return value.trim().replace(/^["']|["']$/g, "");
}

export function normalizeSourceClass(raw) {
  const value = String(raw || "").toLowerCase();
  if (!value) return "unknown";
  if (/^(x|twitter)$|x_post|tweet/.test(value)) return "x";
  if (value.includes("reddit")) return "reddit";
  if (value.includes("linkedin")) return "linkedin";
  if (/forum|practitioner|community/.test(value)) return "forum";
  if (/reporting|independent|expert|research|press|news|academic|analysis/.test(value)) return "independent";
  if (/primary|official|company|gov|filing|paper/.test(value)) return "primary";
  if (value.includes("challenge")) return "challenge";
  return "unknown";
}

export function checkSourceCount(pkg) {
  const sources = parseSourceManifest(pkg.sourceManifest);
  const urls = new Set(sources.map((s) => s.url).filter(Boolean));
  const count = urls.size;
  return result("sources_count", count >= MIN_SOURCES, `${count} unique source urls, need ${MIN_SOURCES}`);
}

export function checkSourceClassMix(pkg) {
  const sources = parseSourceManifest(pkg.sourceManifest);
  const counts = {};
  let challenging = 0;
  for (const source of sources) {
    const cls = normalizeSourceClass(source.class);
    counts[cls] = (counts[cls] || 0) + 1;
    if (cls === "challenge" || /^true$/i.test(source.challenges_thesis || "")) challenging += 1;
  }
  const short = Object.entries(CLASS_MINIMUMS)
    .filter(([cls, min]) => (counts[cls] || 0) < min)
    .map(([cls, min]) => `${cls} ${counts[cls] || 0}/${min}`);
  if (challenging < MIN_CHALLENGING) short.push(`challenging ${challenging}/${MIN_CHALLENGING}`);
  return result("sources_class_mix", short.length === 0, short.length ? `short: ${short.join(", ")}` : "class mix met");
}

export function checkVersionCount(pkg) {
  const versions = pkg.articleFiles.filter((name) => articleVersionNumber(name) !== null);
  return result(
    "versions_max_three",
    versions.length <= MAX_ARTICLE_VERSIONS,
    `${versions.length} article versions, max ${MAX_ARTICLE_VERSIONS}`
  );
}

export function chosenTitleScores(titleEval) {
  if (!titleEval) return null;
  const chosen = titleEval.chosen || {};
  const candidate = (titleEval.candidates || []).find((c) => c.title === chosen.title);
  const gate = titleEval.gate || {};
  const titleScore = Number(candidate?.titleScore ?? gate.titleScore);
  const subtitleScore = Number(candidate?.subtitleScore ?? gate.subtitleScore);
  if (!Number.isFinite(titleScore) || !Number.isFinite(subtitleScore)) return null;
  return { titleScore, subtitleScore };
}

export function checkTitleThreshold(pkg) {
  const scores = chosenTitleScores(pkg.titleEval);
  if (!scores) return result("title_threshold", false, "no readable title/subtitle scores in evals/title-vN.json");
  const ok = scores.titleScore >= TITLE_THRESHOLD && scores.subtitleScore >= TITLE_THRESHOLD;
  return result("title_threshold", ok, `title ${scores.titleScore}, subtitle ${scores.subtitleScore}, need ${TITLE_THRESHOLD}`);
}

/**
 * Passes at the required target. A package whose reviewer recorded the
 * documented cap (`reviewable_at_cap`, zero blockers, score >= 9.0) is a
 * labeled review copy and also passes this gate; the approval gate still
 * blocks any Medium mutation.
 */
export function checkRatingThreshold(pkg) {
  const rating = pkg.ratingEval;
  if (!rating || !Number.isFinite(Number(rating.score))) {
    return result("rating_threshold", false, "no readable score in evals/rating-vN.json");
  }
  const score = Number(rating.score);
  const target = Number.isFinite(Number(rating.requiredTarget)) ? Number(rating.requiredTarget) : DEFAULT_RATING_TARGET;
  const blockers = Array.isArray(rating.blockers) ? rating.blockers.length : Number(rating.blockers || 0);
  if (score >= target) return result("rating_threshold", true, `score ${score} >= ${target}`);
  const atCap = rating.verdict === "reviewable_at_cap" && blockers === 0 && score >= RATING_CAP_FLOOR;
  return result("rating_threshold", atCap, `score ${score}, target ${target}, verdict ${rating.verdict ?? "none"}, blockers ${blockers}`);
}

export function checkArticleHashBinding(pkg) {
  const latest = latestArticleFile(pkg.articleFiles);
  if (!latest) return result("article_hash_binding", false, "no article-vN.md");
  const actual = sha256(pkg.articles[latest] ?? "");
  const problems = [];
  for (const [label, evalDoc] of [["title", pkg.titleEval], ["rating", pkg.ratingEval]]) {
    if (!evalDoc) {
      problems.push(`${label} eval missing`);
      continue;
    }
    if (evalDoc.articleFile && evalDoc.articleFile !== latest) problems.push(`${label} eval bound to ${evalDoc.articleFile}, latest is ${latest}`);
    if (evalDoc.articleHash !== actual) problems.push(`${label} eval articleHash does not match sha256(${latest})`);
  }
  return result("article_hash_binding", problems.length === 0, problems.join("; ") || `bound to ${latest}`);
}

function latestArticleText(pkg) {
  const latest = latestArticleFile(pkg.articleFiles);
  return latest ? String(pkg.articles[latest] ?? "") : "";
}

function matches(text, patterns) {
  return patterns.flatMap((pattern) => [...text.matchAll(new RegExp(pattern.source, pattern.flags))].map((m) => m[0]));
}

export function checkTimestampLinks(pkg) {
  const found = matches(latestArticleText(pkg), TIMESTAMP_LINK_PATTERNS);
  return result("timestamp_links", found.length === 0, found.length ? `found: ${found.slice(0, 3).join(" | ")}` : "none");
}

export function checkRecapNarration(pkg) {
  const found = matches(latestArticleText(pkg), [RECAP_PATTERN]);
  return result("recap_narration", found.length === 0, found.length ? `found: ${found.slice(0, 3).join(" | ")}` : "none");
}

export function checkDisclaimerHeadings(pkg) {
  const found = matches(latestArticleText(pkg), [DISCLAIMER_HEADING]);
  return result("disclaimer_headings", found.length === 0, found.length ? `found: ${found.slice(0, 3).join(" | ")}` : "none");
}

export function countLabelDefinitionFragments(text) {
  return String(text)
    .split(/\r?\n/)
    .filter((line) => !/^\s*([-*+>#|!]|\d+[.)]|\[)/.test(line) || /^\s*\*\*/.test(line))
    .filter((line) => !/^\s/.test(line))
    .filter((line) => LABEL_DEFINITION.test(line)).length;
}

export function checkLabelDefinitionFragments(pkg) {
  const text = latestArticleText(pkg);
  const fragments = countLabelDefinitionFragments(text);
  const strongest = /\bstrongest line\b/i.test(text);
  const ok = fragments < 3 && !strongest;
  return result(
    "label_definition_fragments",
    ok,
    `${fragments} "Label: definition" fragments (fail at 3)${strongest ? ', contains "strongest line"' : ""}`
  );
}

export function mediumMutationRecorded(workflow = {}, version = {}) {
  const draft = workflow.mediumDraft || {};
  if (draft.mutationAttempted === true || version.mediumMutation === true) return true;
  if (draft.status && !/^(not_created|none|not_started|blocked)$/i.test(draft.status)) return true;
  return /(^|_)(medium_draft_(created|updated)|scheduled|published)(_|$)/.test(String(workflow.phase || ""));
}

export function checkApprovalBeforeMutation(pkg) {
  const workflow = pkg.workflow || {};
  const version = pkg.version || {};
  if (!mediumMutationRecorded(workflow, version)) return result("approval_before_mutation", true, "no Medium mutation recorded");
  const status = workflow.approval?.status ?? version.approvalStatus;
  return result("approval_before_mutation", status === "granted", `Medium mutation recorded, approval.status ${status ?? "missing"}`);
}

export function modelFamily(model) {
  const value = String(model || "").toLowerCase();
  if (!value) return "";
  if (/claude|opus|sonnet|haiku|anthropic/.test(value)) return "claude";
  if (/gpt|openai|codex|terra|o\d/.test(value)) return "gpt";
  if (/gemini|google/.test(value)) return "gemini";
  if (/deepseek/.test(value)) return "deepseek";
  return value;
}

export const WRITER_MODEL_SCHEMA_VERSION = 2;

/** Packages written at schemaVersion >= 2 must record writer.model; older packages are exempt. */
export function checkWriterModelRecorded(pkg) {
  const workflow = pkg.workflow || {};
  const version = pkg.version || {};
  const schema = Number(workflow.schemaVersion ?? version.schemaVersion ?? 0);
  if (!(schema >= WRITER_MODEL_SCHEMA_VERSION)) return result("writer_model_missing", true, "pre-schema-2 package, exempt");
  const writer = workflow.writer?.model ?? workflow.writerModel ?? version.writer?.model ?? version.writerModel ?? version.models?.writer;
  return result("writer_model_missing", Boolean(writer), writer ? `writer ${writer}` : "schemaVersion >= 2 but writer.model not recorded in workflow.json");
}

export function checkReviewerDiffersFromWriter(pkg) {
  const workflow = pkg.workflow || {};
  const version = pkg.version || {};
  const writer = workflow.writer?.model ?? workflow.writerModel ?? version.writer?.model ?? version.writerModel ?? version.models?.writer;
  const reviewer = pkg.ratingEval?.reviewer ?? workflow.review?.model ?? version.reviewerModel;
  if (!writer || !reviewer) return result("reviewer_model_differs", true, "writer or reviewer model not recorded, skipped");
  const same = modelFamily(writer) === modelFamily(reviewer);
  return result("reviewer_model_differs", !same, `writer ${writer}, reviewer ${reviewer}`);
}

export const CHECKS = [
  checkSourceCount,
  checkSourceClassMix,
  checkVersionCount,
  checkTitleThreshold,
  checkRatingThreshold,
  checkArticleHashBinding,
  checkTimestampLinks,
  checkRecapNarration,
  checkDisclaimerHeadings,
  checkLabelDefinitionFragments,
  checkApprovalBeforeMutation,
  checkReviewerDiffersFromWriter,
  checkWriterModelRecorded,
];

export function runChecks(pkg) {
  const checks = CHECKS.map((check) => check(pkg));
  return { ok: checks.every((c) => c.ok), failed: checks.filter((c) => !c.ok).map((c) => c.id), checks };
}

function readJsonIfPresent(file) {
  try {
    return JSON.parse(readFileSync(file, "utf8"));
  } catch {
    return null;
  }
}

function readTextIfPresent(file) {
  try {
    return readFileSync(file, "utf8");
  } catch {
    return "";
  }
}

export function loadPackage(packageDir) {
  const names = readdirSync(packageDir);
  const articleFiles = names.filter((name) => articleVersionNumber(name) !== null);
  const articles = Object.fromEntries(articleFiles.map((name) => [name, readFileSync(path.join(packageDir, name))]));
  const latest = latestArticleFile(articleFiles);
  const n = latest ? articleVersionNumber(latest) : null;
  const evalsDir = path.join(packageDir, "evals");
  const evalFile = (kind) => {
    const exact = n !== null ? path.join(evalsDir, `${kind}-v${n}.json`) : "";
    if (exact && existsSync(exact)) return readJsonIfPresent(exact);
    return null;
  };
  return {
    packageDir,
    sourceManifest: readTextIfPresent(path.join(packageDir, "source-manifest.yaml")),
    articleFiles,
    articles,
    titleEval: evalFile("title"),
    ratingEval: evalFile("rating"),
    workflow: readJsonIfPresent(path.join(packageDir, "workflow.json")),
    version: readJsonIfPresent(path.join(packageDir, "version.json")),
  };
}
