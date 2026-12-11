// Mechanical checks for a YouTube-to-Medium article package.
//
// FRAMEWORK.md V6 forbids numeric score targets and source quotas, so nothing
// here counts sources or compares a rating to a threshold. Every check asks a
// yes/no question a script can answer: does a review record exist for the file
// that will be published, does it list zero open blockers, is the text free of
// timestamp links, recap narration, disclaimer headings and em dashes, does the
// V6 format verifier pass.
//
// Each check takes a package snapshot (see loadPackage) and returns
// { id, ok, detail }. Checks that only apply to schemaVersion >= 2 packages
// return { id, skipped: true, reason } for older packages; a skip is never a pass.
import { createHash } from "node:crypto";
import { spawnSync } from "node:child_process";
import { existsSync, lstatSync, readdirSync, readFileSync, realpathSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import zlib from "node:zlib";

export const MAX_ARTICLE_VERSIONS = 3;
export const SCHEMA_V2 = 2;
export const DEFAULT_FRAMEWORK_PATH = path.join(os.homedir(), "Desktop/Projects/medium-automation/FRAMEWORK.md");
export const DEFAULT_V6_VERIFIER = path.join(os.homedir(), "Desktop/Projects/medium-automation/scripts/verify-medium-v6.py");

const ARTICLE_NAME = /^article(?:-(medium))?-v(\d+)(?:-(packaged))?\.md$/;
const RECAP_PATTERN =
  /\b(Mic (says|explains|describes)|Greg (says|explains)|Greg's analogy|in this video|in the video|the episode shows|the viewer learns|the (host|speaker|presenter|narrator) (says|explains|argues|describes))\b/gi;
const TIMESTAMP_LINK_PATTERNS = [
  /\[\s*\d{1,2}:\d{2}(?::\d{2})?\s*\]/g,
  /(?:youtube\.com\/watch\?[^\s)]*|youtu\.be\/[^\s)]*)[?&]t=\d+/gi,
];
const DISCLAIMER_HEADING = /^#{1,6}\s*(reality\s+(check|contact)|limitations?|practical\s+takeaways?)\b/gim;
const LABEL_DEFINITION = /^(?:\*\*|__)?[A-Z][A-Za-z0-9'’ -]{0,28}[A-Za-z0-9](?:\*\*|__)?:(?:\*\*|__)?\s+\S/;

const result = (id, ok, detail = "") => ({ id, ok, detail });
const skipped = (id, reason) => ({ id, skipped: true, reason });

export function sha256(value) {
  return createHash("sha256").update(value).digest("hex");
}

// ---------------------------------------------------------------- articles

export function parseArticleName(name) {
  const match = ARTICLE_NAME.exec(name);
  if (!match) return null;
  return { name, version: Number(match[2]), medium: Boolean(match[1]), packaged: Boolean(match[3]) };
}

export function articleVersionNumber(name) {
  return parseArticleName(name)?.version ?? null;
}

/**
 * The file that will be published: version.json's articleFile when it exists on
 * disk, else the highest version, preferring packaged over medium over plain.
 */
export function latestArticleFile(articleNames, declared = "") {
  if (declared && articleNames.includes(declared) && parseArticleName(declared)) return declared;
  const rank = (p) => p.version * 10 + (p.packaged ? 2 : 0) + (p.medium ? 1 : 0);
  const parsed = articleNames.map(parseArticleName).filter(Boolean).sort((a, b) => rank(b) - rank(a));
  return parsed[0]?.name ?? null;
}

function latestOf(pkg) {
  return latestArticleFile(pkg.articleFiles || [], pkg.version?.articleFile);
}

function latestText(pkg) {
  const latest = latestOf(pkg);
  return latest ? String(pkg.articles?.[latest] ?? "") : "";
}

function withText(id, pkg, fn) {
  const latest = latestOf(pkg);
  if (!latest) return result(id, false, "no article-vN.md found");
  const text = latestText(pkg);
  if (!text.trim()) return result(id, false, `${latest} is empty`);
  return fn(text, latest);
}

export function checkVersionCount(pkg) {
  const versions = new Set((pkg.articleFiles || []).map(articleVersionNumber).filter((n) => n !== null));
  return result("versions_max_three", versions.size <= MAX_ARTICLE_VERSIONS, `${versions.size} article versions, max ${MAX_ARTICLE_VERSIONS}`);
}

// ---------------------------------------------------------- review records

export function yamlScalar(text, keys) {
  for (const key of keys) {
    const match = new RegExp(`^${key}:\\s*(.+)$`, "m").exec(text);
    if (match) return match[1].trim().replace(/^["']|["']$/g, "");
  }
  return "";
}

/** Returns an array of blocker entries, or null when the record does not list blockers. */
export function yamlBlockers(text) {
  const match = /^blockers:[ \t]*(.*)$/m.exec(text);
  if (!match) return null;
  const inline = match[1].trim();
  if (inline === "[]" || inline === "") {
    if (inline === "[]") return [];
    const rest = text.slice(match.index + match[0].length).split(/\r?\n/).slice(1);
    const items = [];
    for (const line of rest) {
      if (/^\s+-\s+/.test(line)) items.push(line.trim());
      else if (line.trim() === "" || /^\s+\S/.test(line)) continue;
      else break;
    }
    return items;
  }
  if (inline.startsWith("[")) return inline.replace(/^\[|\]$/g, "").split(",").map((s) => s.trim()).filter(Boolean);
  return [inline];
}

const HASH_KEYS = ["articleHash", "article_hash", "article_sha256", "sha256"];

/** Normalise a review/rating record (json or yaml) into { name, hash, file, blockers, reviewer }. */
export function parseReviewRecord(name, raw) {
  const text = String(raw);
  if (name.endsWith(".json")) {
    let data;
    try {
      data = JSON.parse(text);
    } catch {
      return { name, hash: "", file: "", blockers: null, reviewer: "" };
    }
    const hash = HASH_KEYS.map((k) => data[k]).find((v) => typeof v === "string") || "";
    const blockers = Array.isArray(data.blockers) ? data.blockers : null;
    const reviewer = [data.reviewerModel, data.reviewer_model, data.reviewer].find((v) => typeof v === "string") || "";
    return { name, hash, file: data.articleFile || data.article || "", blockers, reviewer };
  }
  return {
    name,
    hash: yamlScalar(text, HASH_KEYS),
    file: yamlScalar(text, ["articleFile", "article"]),
    blockers: yamlBlockers(text),
    reviewer: yamlScalar(text, ["reviewerModel", "reviewer_model", "reviewer"]),
  };
}

function boundRecords(pkg) {
  const latest = latestOf(pkg);
  if (!latest) return [];
  const hash = sha256(pkg.articles?.[latest] ?? "");
  return (pkg.reviewRecords || []).map((r) => parseReviewRecord(r.name, r.raw)).filter((r) => r.hash === hash);
}

export function checkReviewRecordBound(pkg) {
  const latest = latestOf(pkg);
  if (!latest) return result("review_record_bound", false, "no article-vN.md found");
  const bound = boundRecords(pkg);
  return result(
    "review_record_bound",
    bound.length > 0,
    bound.length ? `bound to ${latest}: ${bound.map((r) => r.name).join(", ")}` : `no review record carries the sha256 of ${latest}`
  );
}

export function checkReviewBlockers(pkg) {
  const bound = boundRecords(pkg);
  if (!bound.length) return result("review_blockers_open", false, "no hash-bound review record to read blockers from");
  const listing = bound.filter((r) => r.blockers !== null);
  if (!listing.length) return result("review_blockers_open", false, "bound review record does not list blockers");
  const open = listing.flatMap((r) => r.blockers.map((b) => `${r.name}: ${typeof b === "string" ? b : JSON.stringify(b)}`));
  return result("review_blockers_open", open.length === 0, open.length ? `${open.length} open: ${open.slice(0, 2).join(" | ")}` : "zero open blockers");
}

// ------------------------------------------------------------ text checks

function matches(text, patterns) {
  return patterns.flatMap((pattern) => [...text.matchAll(new RegExp(pattern.source, pattern.flags))].map((m) => m[0]));
}

const found = (list) => (list.length ? `found: ${list.slice(0, 3).join(" | ")}` : "none");

export function checkTimestampLinks(pkg) {
  return withText("timestamp_links", pkg, (text) => {
    const hits = matches(text, TIMESTAMP_LINK_PATTERNS);
    return result("timestamp_links", hits.length === 0, found(hits));
  });
}

export function checkRecapNarration(pkg) {
  return withText("recap_narration", pkg, (text) => {
    const hits = matches(text, [RECAP_PATTERN]);
    return result("recap_narration", hits.length === 0, found(hits));
  });
}

export function checkDisclaimerHeadings(pkg) {
  return withText("disclaimer_headings", pkg, (text) => {
    const hits = matches(text, [DISCLAIMER_HEADING]);
    return result("disclaimer_headings", hits.length === 0, found(hits));
  });
}

export function stripCodeFences(text) {
  const out = [];
  let fence = null;
  for (const line of String(text).split(/\r?\n/)) {
    const open = /^ {0,3}(`{3,}|~{3,})/.exec(line);
    if (fence) {
      if (open && open[1][0] === fence[0] && open[1].length >= fence.length) fence = null;
      out.push("");
    } else if (open) {
      fence = open[1];
      out.push("");
    } else {
      out.push(line);
    }
  }
  return out.join("\n");
}

export function checkEmDash(pkg) {
  return withText("em_dash", pkg, (text) => {
    const lines = stripCodeFences(text).split("\n");
    const hits = lines.flatMap((line, i) => (line.includes("—") ? [`line ${i + 1}`] : []));
    return result("em_dash", hits.length === 0, hits.length ? `em dash outside code fences at ${hits.slice(0, 3).join(", ")}` : "none");
  });
}

export function countLabelDefinitionFragments(text) {
  return String(text)
    .split(/\r?\n/)
    .filter((line) => !/^\s*([-*+>#|!]|\d+[.)]|\[)/.test(line) || /^\s*\*\*/.test(line))
    .filter((line) => !/^\s/.test(line))
    .filter((line) => LABEL_DEFINITION.test(line)).length;
}

export function checkLabelDefinitionFragments(pkg) {
  return withText("label_definition_fragments", pkg, (text) => {
    const fragments = countLabelDefinitionFragments(text);
    const strongest = /\bstrongest line\b/i.test(text);
    return result(
      "label_definition_fragments",
      fragments < 3 && !strongest,
      `${fragments} "Label: definition" fragments (fail at 3)${strongest ? ', contains "strongest line"' : ""}`
    );
  });
}

// ------------------------------------------------------------- v6 verifier

/**
 * Shells out to the existing V6 formatter checker instead of keeping a copy.
 * options.verifier is the script path (env MEDIUM_V6_VERIFIER, then the default).
 */
export function checkV6Format(pkg, options = {}) {
  const verifier = options.verifier || process.env.MEDIUM_V6_VERIFIER || DEFAULT_V6_VERIFIER;
  if (!existsSync(verifier)) return result("v6_verifier_missing", false, `verifier not found at ${verifier}`);
  const latest = latestOf(pkg);
  if (!latest || !pkg.packageDir) return result("v6_format", false, "no article-vN.md found");
  const run = spawnSync("python3", [verifier, path.join(pkg.packageDir, latest)], { encoding: "utf8", timeout: 60000 });
  if (run.error) return result("v6_format", false, `could not run verifier: ${run.error.message}`);
  if (run.status === 0) return result("v6_format", true, "V6 format checks passed");
  let detail = `verifier exit ${run.status}`;
  try {
    const parsed = JSON.parse(run.stdout);
    const codes = (parsed.errors || []).map((e) => e.code).slice(0, 5);
    if (codes.length) detail += `: ${codes.join(", ")}`;
  } catch {
    detail += `: ${String(run.stderr || run.stdout).slice(0, 120)}`;
  }
  return result("v6_format", false, detail);
}

// ---------------------------------------------------------------- approval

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

// ------------------------------------------------------- schemaVersion >= 2

export function schemaVersionOf(pkg) {
  return Number(pkg.workflow?.schemaVersion ?? pkg.version?.schemaVersion ?? 0) || 0;
}

export function modelFamily(model) {
  const value = String(model || "").toLowerCase();
  if (!value) return "";
  if (/claude|opus|sonnet|haiku|anthropic/.test(value)) return "anthropic";
  if (/gpt|openai|codex|terra|\bo\d/.test(value)) return "openai";
  if (/gemini|google/.test(value)) return "google";
  if (/deepseek/.test(value)) return "deepseek";
  if (/grok|xai/.test(value)) return "xai";
  return "";
}

function writerModel(pkg) {
  const workflow = pkg.workflow || {};
  const version = pkg.version || {};
  return workflow.writer?.model ?? workflow.writerModel ?? version.writer?.model ?? version.writerModel ?? version.models?.writer ?? "";
}

function reviewerModel(pkg) {
  const fromRecord = boundRecords(pkg).map((r) => r.reviewer).find(Boolean);
  return fromRecord || pkg.workflow?.review?.model || pkg.version?.reviewerModel || "";
}

export function checkWriterModelRecorded(pkg) {
  if (schemaVersionOf(pkg) < SCHEMA_V2) return skipped("writer_model_missing", "schemaVersion < 2");
  const writer = writerModel(pkg);
  return result("writer_model_missing", Boolean(writer), writer ? `writer ${writer}` : "schemaVersion >= 2 but writer.model not recorded in workflow.json");
}

export function checkReviewerDiffersFromWriter(pkg) {
  if (schemaVersionOf(pkg) < SCHEMA_V2) return skipped("reviewer_model_differs", "schemaVersion < 2");
  const writer = writerModel(pkg);
  const reviewer = reviewerModel(pkg);
  if (!writer || !reviewer) return result("reviewer_model_differs", false, `writer "${writer}" or reviewer "${reviewer}" not recorded`);
  const writerFamily = modelFamily(writer);
  const reviewerFamily = modelFamily(reviewer);
  if (!writerFamily || !reviewerFamily) {
    return result("reviewer_model_differs", false, `unrecognized model family (writer ${writer}, reviewer ${reviewer})`);
  }
  return result("reviewer_model_differs", writerFamily !== reviewerFamily, `writer ${writerFamily}, reviewer ${reviewerFamily}`);
}

export function recordedFrameworkSha(pkg) {
  const fromJson = pkg.workflow?.framework?.sha256 ?? pkg.version?.framework?.sha256;
  if (fromJson) return String(fromJson);
  const match = /^framework:\s*\n(?:[ \t]+.*\n)*?[ \t]+sha256:\s*["']?([0-9a-f]{64})/m.exec(pkg.runYaml || "");
  return match?.[1] ?? "";
}

export function checkFrameworkSha(pkg, options = {}) {
  if (schemaVersionOf(pkg) < SCHEMA_V2) return skipped("framework_sha256", "schemaVersion < 2");
  const frameworkPath = options.frameworkPath || process.env.MEDIUM_FRAMEWORK_PATH || DEFAULT_FRAMEWORK_PATH;
  if (!existsSync(frameworkPath)) return result("framework_sha256", false, `FRAMEWORK.md not found at ${frameworkPath}`);
  const expected = sha256(readFileSync(frameworkPath));
  const recorded = recordedFrameworkSha(pkg);
  if (!recorded) return result("framework_sha256", false, "package does not record framework.sha256");
  return result("framework_sha256", recorded === expected, recorded === expected ? "matches FRAMEWORK.md" : `recorded ${recorded.slice(0, 12)}..., FRAMEWORK.md is ${expected.slice(0, 12)}...`);
}

// ------------------------------------------------------------ hero image

// Size floor: a repo choice, not a quoted Medium number. 1200 px wide keeps the proven Gemini output (1376x768)
// valid and the post-media still (1600x900) comfortably above it. UNVERIFIED: how wide Medium renders the column
// and what resolution Medium recommends; this repo does not cite a source for either.
export const HERO_MIN_WIDTH = 1200;
export const HERO_MIN_HEIGHT = 600;
export const HERO_CAPTION_MAX = 200; // keep in step with CAPTION_MAX in scripts/article_orchestrator/hero.py
export const HERO_SIDECAR = "assets/hero.json";
export const HERO_PROVIDER_ALLOWLIST = ["gemini_antigravity", "gpt_codex_imagegen", "claude_post_media"];
// The code-owned disclosure suffix per provider (same labels as PROVIDER_LABELS in hero.py): the caption must end
// with `Image made with AI (<label>).` for the provider named in the sidecar.
export const HERO_DISCLOSURE_LABELS = { gemini_antigravity: "Gemini", gpt_codex_imagegen: "GPT", claude_post_media: "Claude and HyperFrames" };
// A third-party image is only allowed with one of these licence values on the sidecar.
export const HERO_LICENSE_ALLOWLIST = ["cc0", "cc-by-4.0", "cc-by-sa-4.0", "public-domain", "own-work"];
const HERO_REQUIRED_FIELDS = ["file", "provider", "model", "route", "prompt", "created_at", "sha256", "width", "height", "caption", "ai_generated", "rights_basis", "c2pa"];
const HERO_ORIGIN_FIELDS = ["source_url", "source", "origin", "third_party"];
const HERO_FILE = /^assets\/[A-Za-z0-9._-]+\.(png|jpe?g)$/i;
// A caption that denies the AI origin ("not AI-generated", "never made with AI") is rejected even when the suffix is there.
const HERO_DISCLOSURE_NEGATION = /\b(?:not|never|no|non|without|isn['’]t|wasn['’]t|aren['’]t|weren['’]t)\b[\s-]+(?:[\w'’]+[\s-]+){0,2}(?:AI|A\.I\.|artificial|machine|generated)/i;
// The disclosure rule is the repo's reading of Medium's AI-image policy (reported as updated 2026-12-02;
// UNVERIFIED, no source for it is kept in this repo). It is an allowlisted phrase, not a judgment of intent.

let crcTable = null;
function crc32(buf) {
  if (!crcTable) {
    crcTable = new Uint32Array(256);
    for (let n = 0; n < 256; n += 1) {
      let c = n;
      for (let k = 0; k < 8; k += 1) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
      crcTable[n] = c >>> 0;
    }
  }
  let c = 0xffffffff;
  for (let i = 0; i < buf.length; i += 1) c = crcTable[(c ^ buf[i]) & 0xff] ^ (c >>> 8);
  return (c ^ 0xffffffff) >>> 0;
}

const PNG_SIG = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]);
const PNG_CHANNELS = { 0: 1, 2: 3, 3: 1, 4: 2, 6: 4 };

// PNG: signature, IHDR first, every chunk length and CRC checked, IDAT present, IEND last with nothing after, and the
// inflated pixel stream has exactly the size the header implies (non-interlaced). Interlaced files are only
// checked for chunk structure and a clean inflate. Limit: pixel values are not examined.
function pngSize(buf) {
  if (buf.length < 33 || !buf.subarray(0, 8).equals(PNG_SIG)) return null;
  let pos = 8;
  let ihdr = null;
  const idat = [];
  let ended = false;
  while (pos + 12 <= buf.length) {
    const len = buf.readUInt32BE(pos);
    const tag = buf.toString("latin1", pos + 4, pos + 8);
    const end = pos + 8 + len + 4;
    if (end > buf.length) return null;
    if (crc32(buf.subarray(pos + 4, pos + 8 + len)) !== buf.readUInt32BE(pos + 8 + len)) return null;
    if (pos === 8 && (tag !== "IHDR" || len !== 13)) return null;
    if (tag === "IHDR") ihdr = buf.subarray(pos + 8, pos + 21);
    else if (tag === "IDAT") idat.push(buf.subarray(pos + 8, pos + 8 + len));
    pos = end;
    if (tag === "IEND") { ended = true; break; }
  }
  if (!ended || pos !== buf.length || !ihdr || !idat.length) return null;
  const width = ihdr.readUInt32BE(0);
  const height = ihdr.readUInt32BE(4);
  const depth = ihdr[8];
  const channels = PNG_CHANNELS[ihdr[9]];
  if (!width || !height || !channels || ![1, 2, 4, 8, 16].includes(depth) || ihdr[12] > 1) return null;
  const expected = height * (1 + Math.ceil((width * channels * depth) / 8));
  try {
    const raw = zlib.inflateSync(Buffer.concat(idat), { maxOutputLength: ihdr[12] === 0 ? expected + 1 : 1 << 30 });
    if (ihdr[12] === 0 && raw.length !== expected) return null;
  } catch {
    return null;
  }
  return { width, height };
}

// JPEG: SOI, well-formed marker segments up to SOS with a SOF before it, and EOI as the last two bytes.
// Limit: the entropy-coded scan data is not decoded.
function jpegSize(buf) {
  if (buf.length < 4 || buf[0] !== 0xff || buf[1] !== 0xd8) return null;
  if (buf[buf.length - 2] !== 0xff || buf[buf.length - 1] !== 0xd9) return null;
  let i = 2;
  let dims = null;
  while (i + 4 <= buf.length) {
    if (buf[i] !== 0xff) return null;
    const marker = buf[i + 1];
    if (marker === 0xff) { i += 1; continue; }
    if (marker === 0x01 || (marker >= 0xd0 && marker <= 0xd7)) { i += 2; continue; }
    const seg = buf.readUInt16BE(i + 2);
    if (seg < 2 || i + 2 + seg > buf.length) return null;
    if (marker >= 0xc0 && marker <= 0xcf && ![0xc4, 0xc8, 0xcc].includes(marker)) {
      if (seg < 8) return null;
      dims = { width: buf.readUInt16BE(i + 7), height: buf.readUInt16BE(i + 5) };
    }
    if (marker === 0xda) return dims && dims.width && dims.height ? dims : null;
    i += 2 + seg;
  }
  return null;
}

export function imageSize(buf) {
  return pngSize(buf) || jpegSize(buf);
}

const stripEmphasis = (s) => s.replace(/[*_]/g, "").replace(/\s+/g, " ").trim();

function lstatOrNull(file) {
  try {
    return lstatSync(file);
  } catch {
    return null;
  }
}

/**
 * Read a file under <pkg>/assets without following a symlink out of the package. The file itself and the assets dir must
 * not be symlinks, and the real path must stay under the real assets dir. Returns { buf } or { code }.
 */
export function readAssetFile(packageDir, rel) {
  const assetsDir = path.join(packageDir, "assets");
  const dirStat = lstatOrNull(assetsDir);
  if (!dirStat) return { code: "missing" };
  if (dirStat.isSymbolicLink() || !dirStat.isDirectory()) return { code: "symlink" };
  const file = path.join(packageDir, rel);
  const st = lstatOrNull(file);
  if (!st) return { code: "missing" };
  if (st.isSymbolicLink()) return { code: "symlink" };
  if (!st.isFile()) return { code: "not_file" };
  let realAssets;
  let real;
  try {
    realAssets = realpathSync(assetsDir);
    real = realpathSync(file);
  } catch {
    return { code: "missing" };
  }
  if (!real.startsWith(realAssets + path.sep) || !realAssets.startsWith(realpathSync(packageDir) + path.sep)) return { code: "outside" };
  return { buf: readFileSync(real) };
}

/** True when the package carries an orchestrator stage log with a hero_image row: the orchestrator ran it, so a hero is required. */
export function orchestratorRequiresHero(packageDir) {
  return readStageLog(path.join(packageDir, "evals", "stage-log.jsonl")).some((r) => r.stage === "hero_image");
}

function readStageLog(file) {
  let text = "";
  try {
    text = readFileSync(file, "utf8");
  } catch {
    return [];
  }
  const rows = [];
  for (const line of text.split(/\r?\n/)) {
    if (!line.trim()) continue;
    try {
      rows.push(JSON.parse(line));
    } catch { /* a torn line is skipped */ }
  }
  return rows;
}

/**
 * hero_caption_rights: the hero image, its sidecar and the article agree, and the rights and caption rules hold.
 * Returns { id, ok, detail, reasons, binding } where reasons are stable machine-readable codes and binding holds the
 * sha256 of the exact image and sidecar bytes that were checked. With no sidecar the check does not apply unless
 * options.requireHero is set (the orchestrator's hero phase and package_gate set it) or the package carries an
 * orchestrator stage log with a hero_image row (the orchestrator-run marker). options.stageLog (a stage-log.jsonl path)
 * adds a cross-check of the sidecar provider and image sha against the newest ok hero_image row.
 * Limit: the provider in the sidecar is self-attested; the stage-log cross-check ties it to the orchestrator's own
 * record, which anyone with write access to the package can also edit.
 */
export function checkHeroCaptionRights(pkg, options = {}) {
  const id = "hero_caption_rights";
  const sidecarPath = pkg.packageDir ? path.join(pkg.packageDir, HERO_SIDECAR) : "";
  const present = Boolean(sidecarPath) && lstatOrNull(sidecarPath) !== null;
  const needHero = options.requireHero || (pkg.packageDir ? orchestratorRequiresHero(pkg.packageDir) : false);
  // No hero in this package and none required: the check does not apply (runChecks drops it, no skip row).
  if (!present && !needHero) return { id, notApplicable: true };
  const reasons = [];
  const binding = { imageFile: null, imageSha256: null, sidecarSha256: null };
  const fail = (code) => { if (!reasons.includes(code)) reasons.push(code); };
  const done = () => ({ ...result(id, reasons.length === 0, reasons.length ? reasons.join(", ") : "image, caption and rights hold"), reasons, binding });
  if (!present) { fail("sidecar_missing"); return done(); }
  const sc = readAssetFile(pkg.packageDir, HERO_SIDECAR);
  if (sc.code === "symlink" || sc.code === "outside") { fail("sidecar_symlink"); return done(); }
  if (!sc.buf) { fail("sidecar_invalid"); return done(); }
  binding.sidecarSha256 = sha256(sc.buf);
  let side;
  try {
    side = JSON.parse(sc.buf.toString("utf8"));
  } catch {
    fail("sidecar_invalid");
    return done();
  }
  if (!side || typeof side !== "object" || Array.isArray(side)) { fail("sidecar_invalid"); return done(); }
  const missing = HERO_REQUIRED_FIELDS.filter((k) => side[k] === undefined || side[k] === null || side[k] === "");
  if (missing.length) fail(`sidecar_incomplete:${missing.join("+")}`);

  // image file and hash
  let buf = null;
  if (typeof side.file !== "string" || !HERO_FILE.test(side.file) || side.file.includes("..")) {
    fail("image_path_invalid");
  } else {
    const img = readAssetFile(pkg.packageDir, side.file);
    if (img.code === "symlink" || img.code === "outside") fail("image_symlink");
    else if (!img.buf) fail("image_missing");
    else {
      buf = img.buf;
      binding.imageFile = side.file;
      binding.imageSha256 = sha256(buf);
      if (binding.imageSha256 !== side.sha256) fail("sha256_mismatch");
      const dims = imageSize(buf);
      if (!dims) fail("image_unreadable");
      else {
        if (dims.width !== side.width || dims.height !== side.height) fail("dimensions_mismatch");
        if (dims.width < HERO_MIN_WIDTH || dims.height < HERO_MIN_HEIGHT) fail("dimensions_too_small");
      }
    }
  }

  if (!HERO_PROVIDER_ALLOWLIST.includes(side.provider)) fail("provider_not_allowed");
  if (side.ai_generated !== true) fail("ai_generated_not_true");
  if (typeof side.rights_basis !== "string" || !side.rights_basis.trim()) fail("rights_basis_missing");
  if (!(side.c2pa === true || side.c2pa === false || side.c2pa === "unknown")) fail("c2pa_invalid");

  const caption = typeof side.caption === "string" ? side.caption.trim() : "";
  if (!caption) fail("caption_empty");
  else {
    if (caption.length > HERO_CAPTION_MAX) fail("caption_too_long");
    const label = HERO_DISCLOSURE_LABELS[side.provider];
    const suffix = label ? `Image made with AI (${label}).` : "";
    const body = suffix && caption.endsWith(suffix) ? caption.slice(0, caption.length - suffix.length) : null;
    if (body === null || (body.length > 0 && !/\s$/.test(body))) fail("caption_no_ai_disclosure");
    else if (HERO_DISCLOSURE_NEGATION.test(body)) fail("caption_denies_ai");
  }

  const origin = HERO_ORIGIN_FIELDS.filter((k) => side[k] !== undefined && side[k] !== null && side[k] !== "" && side[k] !== false);
  if (origin.length && !HERO_LICENSE_ALLOWLIST.includes(String(side.license ?? "").toLowerCase())) fail("third_party_origin_without_license");

  // the stage log says which provider made which image bytes
  if (options.stageLog) {
    const row = readStageLog(options.stageLog).filter((r) => r.stage === "hero_image" && r.status === "ok" && r.hero_binding).pop();
    if (!row) fail("hero_not_in_stage_log");
    else {
      if (row.provider !== side.provider) fail("provider_not_in_stage_log");
      if (buf && row.hero_binding.image_sha256 !== binding.imageSha256) fail("image_not_in_stage_log");
    }
  }

  // the article shows the image with its caption under it
  const text = latestText(pkg);
  const lines = text.split(/\r?\n/);
  const at = typeof side.file === "string" ? lines.findIndex((l) => l.trim().replace(/^!\[[^\]]*\]\(([^)\s]+)\)$/, "$1") === side.file) : -1;
  if (at < 0) fail("article_missing_hero_reference");
  else if (caption) {
    const next = lines.slice(at + 1).find((l) => l.trim());
    if (!next || !stripEmphasis(next).includes(stripEmphasis(caption))) fail("article_missing_caption");
  }
  return done();
}

// ------------------------------------------------------------------ runner

export const CHECKS = [
  checkVersionCount,
  checkReviewRecordBound,
  checkReviewBlockers,
  checkTimestampLinks,
  checkRecapNarration,
  checkDisclaimerHeadings,
  checkEmDash,
  checkLabelDefinitionFragments,
  checkV6Format,
  checkApprovalBeforeMutation,
  checkWriterModelRecorded,
  checkReviewerDiffersFromWriter,
  checkFrameworkSha,
  checkHeroCaptionRights,
];

// Checks that need the article text alone (no review records, workflow or framework hash).
// The orchestrator runs them before any model review: `verify-article-package.mjs --phase pre-review`.
export const PRE_REVIEW_CHECKS = [
  checkTimestampLinks,
  checkRecapNarration,
  checkDisclaimerHeadings,
  checkEmDash,
  checkLabelDefinitionFragments,
  checkV6Format,
];

// The hero phase: runs after hero_image and before any model review stage that follows it.
export const HERO_CHECKS = [checkHeroCaptionRights];

export function runChecks(pkg, options = {}) {
  const outcomes = (options.checks || CHECKS).map((check) => check(pkg, options)).filter((c) => !c.notApplicable);
  const checks = outcomes.filter((c) => !c.skipped);
  return {
    ok: checks.every((c) => c.ok),
    failed: checks.filter((c) => !c.ok).map((c) => c.id),
    skipped: outcomes.filter((c) => c.skipped).map((c) => ({ id: c.id, reason: c.reason })),
    checks,
    articleFile: latestOf(pkg),
    articleHash: latestOf(pkg) ? sha256(pkg.articles?.[latestOf(pkg)] ?? "") : "",
  };
}

// ----------------------------------------------------------------- loading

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

const REVIEW_RECORD_NAME = /^(review|rating|adversarial-review)[^/]*\.(json|ya?ml)$/i;

export function loadPackage(packageDir) {
  const names = readdirSync(packageDir);
  const articleFiles = names.filter((name) => parseArticleName(name));
  const articles = Object.fromEntries(articleFiles.map((name) => [name, readFileSync(path.join(packageDir, name))]));
  const evalsDir = path.join(packageDir, "evals");
  const reviewRecords = existsSync(evalsDir)
    ? readdirSync(evalsDir)
        .filter((name) => REVIEW_RECORD_NAME.test(name) && !/raw/i.test(name))
        .map((name) => ({ name: `evals/${name}`, raw: readTextIfPresent(path.join(evalsDir, name)) }))
    : [];
  return {
    packageDir,
    articleFiles,
    articles,
    reviewRecords,
    workflow: readJsonIfPresent(path.join(packageDir, "workflow.json")),
    version: readJsonIfPresent(path.join(packageDir, "version.json")),
    runYaml: readTextIfPresent(path.join(packageDir, "run.yaml")),
  };
}
