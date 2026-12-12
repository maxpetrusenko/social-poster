import { execFileSync } from "node:child_process";
import { closeSync, existsSync, fsyncSync, openSync, readdirSync, readFileSync, renameSync, statSync, mkdirSync, unlinkSync, writeSync } from "node:fs";
import { readFile } from "node:fs/promises";
import path from "node:path";

export const DEFAULT_PLAYLIST_URL = "https://www.youtube.com/playlist?list=PLOgmJw9hZGS8";
export const RATING_TARGET = 9.5;

export function defaultPackageSearchRoots(workspaceRoot) {
  return [
    path.join(workspaceRoot, "articles"),
    "/Users/maxpetrusenko/Desktop/Projects/medium-automation/articles",
    "/Users/maxpetrusenko/Desktop/Projects/medium-generator/articles",
    "/Users/maxpetrusenko/Documents/Codex",
  ].filter((root, index, roots) => existsSync(root) && roots.indexOf(root) === index);
}

export async function fetchPlaylist(url) {
  const output = execFileSync("yt-dlp", ["--flat-playlist", "--dump-json", url], {
    encoding: "utf8",
    env: { ...process.env, PATH: `${process.env.PATH || ""}:/opt/homebrew/bin:/usr/local/bin` },
    maxBuffer: 20 * 1024 * 1024,
  });
  const lines = output.split(/\r?\n/).filter(Boolean);
  const parsed = lines.map((line) => JSON.parse(line));
  const items = parsed
    .filter((entry) => entry.id)
    .map((entry, index) => ({
      position: index + 1,
      videoId: String(entry.id),
      title: String(entry.title || entry.fulltitle || "Untitled YouTube video"),
      channel: String(entry.channel || entry.uploader || ""),
      sourceUrl: `https://www.youtube.com/watch?v=${entry.id}`,
    }));
  return {
    playlistId: extractPlaylistId(url),
    playlistTitle: parsed.find((entry) => entry.playlist_title)?.playlist_title || "medium",
    items,
  };
}

export async function findArticleRecords(videoIds, { workspaceRoot, packageSearchRoots }) {
  const records = new Map();
  if (!videoIds.length || !packageSearchRoots.length) return records;
  const pattern = new RegExp(videoIds.map(escapeRegExp).join("|"));
  const files = walkFiles(packageSearchRoots, (name) =>
    /^(version|workflow|import-manifest)\.json$/.test(name) || name === "overview.md" || /^article.*\.md$/.test(name)
  ).filter((file) => pattern.test(readTextSafe(file)));

  const packageDirs = new Set(files.map(inferPackageDirectory).filter(Boolean));
  for (const packageDir of await findHistoricalYouTubePackageDirs(workspaceRoot)) {
    packageDirs.add(packageDir);
  }
  for (const packageDir of packageDirs) {
    const record = await readArticleRecord(packageDir);
    if (!record.videoId) continue;
    const existing = records.get(record.videoId);
    if (!existing || scoreArticleRecord(record) > scoreArticleRecord(existing)) {
      records.set(record.videoId, record);
    }
  }
  return records;
}

async function findHistoricalYouTubePackageDirs(workspaceRoot) {
  const articlesRoot = path.join(workspaceRoot, "articles");
  if (!existsSync(articlesRoot)) return [];
  return walkFiles([articlesRoot], (name) => /^(version|workflow|import-manifest)\.json$/.test(name))
    .filter((file) => /youtube|youtu\.be|medium.com/.test(readTextSafe(file)))
    .map(inferPackageDirectory)
    .filter(Boolean);
}

const SKIP_DIRS = new Set(["node_modules", ".git", ".next", "assets", "sources", "research", "images", "raw"]);

/** Plain node walk (no rg dependency). Bounded depth; skips heavy directories. */
export function walkFiles(roots, nameFilter, maxDepth = 4) {
  const out = [];
  const visit = (dir, depth) => {
    let entries;
    try {
      entries = readdirSync(dir, { withFileTypes: true });
    } catch {
      return;
    }
    for (const entry of entries) {
      const full = path.join(dir, entry.name);
      if (entry.isDirectory()) {
        if (depth < maxDepth && !SKIP_DIRS.has(entry.name)) visit(full, depth + 1);
      } else if (nameFilter(entry.name)) {
        out.push(full);
      }
    }
  };
  for (const root of roots) visit(root, 0);
  return out;
}

function readTextSafe(file) {
  try {
    return readFileSync(file, "utf8");
  } catch {
    return "";
  }
}

export async function readArticleRecord(packageDir) {
  const version = await readJson(path.join(packageDir, "version.json"));
  const workflow = await readJson(path.join(packageDir, "workflow.json"));
  const manifest = await readJson(path.join(packageDir, "import-manifest.json"));
  const overview = await readText(path.join(packageDir, "overview.md"));
  const combined = JSON.stringify({ version, workflow, manifest, overview, packageDir });
  const sourceUrl = firstString(version.sourceUrl, workflow.source?.url, manifest.sourceUrl);
  const videoId = firstString(workflow.source?.videoId, extractYouTubeVideoId(sourceUrl), extractYouTubeVideoId(combined));
  const articleFilePath = firstString(
    version.articleFile,
    workflow.articleFile,
    workflow.articlePath,
    manifest.articleFile,
    findLatestRootArticle(packageDir)
  );
  const title = firstString(version.title, workflow.title, manifest.title, extractMarkdownTitle(overview), path.basename(packageDir));
  const mediumUrl = firstString(
    manifest.mediumUrl,
    version.mediumUrl,
    version.mediumPostUrl,
    workflow.mediumUrl,
    workflow.mediumDraft?.url,
    workflow.mediumDraft?.editUrl,
    workflow.titleGate?.mediumEditUrl,
    version.titleGate?.mediumEditUrl
  );
  const postId = extractMediumPostId(mediumUrl) || extractMediumPostId(combined);
  return {
    videoId,
    slug: firstString(version.slug, manifest.slug, path.basename(packageDir)),
    title,
    subtitle: firstString(version.subtitle, manifest.subtitle),
    packagePath: packageDir,
    articleFilePath,
    rating: firstNumber(version.consensusRating, version.rating, workflow.rating, workflow.consensusRating),
    ratingTarget: firstNumber(version.ratingTarget, workflow.ratingTarget) || RATING_TARGET,
    status: firstString(workflow.status, version.status, manifest.status),
    scheduledStatus: firstString(version.scheduledStatus, workflow.scheduledStatus),
    publicPreviewUrl: firstString(
      workflow.publicPreviewUrl,
      version.publicPreviewUrl,
      workflow.preview?.url,
      version.hostedPreviewUrl
    ),
    mediumUrl,
    mediumPostId: postId,
    mediumDraftStatus: firstString(workflow.mediumDraft?.status, version.mediumDraft?.status),
    updatedAt: firstString(version.updatedAt, workflow.updatedAt, manifest.importedAt),
  };
}

export function inferPackageDirectory(filePath) {
  const normalized = path.resolve(filePath);
  const parts = normalized.split(path.sep);
  const articleIndex = parts.lastIndexOf("articles");
  if (articleIndex >= 0 && parts[articleIndex + 1]) {
    return parts.slice(0, articleIndex + 2).join(path.sep);
  }
  const basename = path.basename(normalized);
  if (/^(version|workflow|import-manifest)\.json$/i.test(basename) || /^overview\.md$/i.test(basename)) {
    return path.dirname(normalized);
  }
  if (/^article.*\.mdx?$/i.test(basename)) return path.dirname(normalized);
  return null;
}

export function findLatestRootArticle(packageDir) {
  try {
    return readdirSync(packageDir)
      .filter((name) => /^article.*\.md$/i.test(name))
      .map((name) => path.join(packageDir, name))
      .sort((x, y) => y.localeCompare(x, undefined, { numeric: true, sensitivity: "base" }))[0] || "";
  } catch {
    return "";
  }
}

export async function readJson(filePath) {
  try {
    return JSON.parse(await readFile(filePath, "utf8"));
  } catch {
    return {};
  }
}

export async function readText(filePath) {
  try {
    return await readFile(filePath, "utf8");
  } catch {
    return "";
  }
}

export function extractPlaylistId(url) {
  return new URL(url).searchParams.get("list") || "";
}


export function extractYouTubeVideoId(value) {
  const patterns = [
    /(?:youtube\.com\/watch\?v=|youtu\.be\/)([a-zA-Z0-9_-]{6,})/,
    /\b([a-zA-Z0-9_-]{11})\b/,
  ];
  for (const pattern of patterns) {
    const match = value.match(pattern);
    if (match?.[1]) return match[1];
  }
  return "";
}

export function extractMediumPostId(value = "") {
  const match = String(value).match(/(?:\/p\/|[-])([0-9a-f]{12})(?:\/|$|[?#])/i);
  return match?.[1]?.toLowerCase() || "";
}

export function extractMarkdownTitle(value) {
  const match = value.match(/^#\s+(.+)$/m);
  return match?.[1]?.trim() || "";
}

export function firstString(...values) {
  for (const value of values) {
    if (typeof value === "string" && value.trim()) return value.trim();
  }
  return "";
}

export function firstNumber(...values) {
  for (const value of values) {
    const number = Number(value);
    if (Number.isFinite(number) && number > 0) return number;
  }
  return null;
}

export function scoreArticleRecord(record) {
  return [
    record.mediumPostId ? 50 : 0,
    record.publicPreviewUrl ? 20 : 0,
    record.rating ? 10 : 0,
    record.articleFilePath ? 5 : 0,
  ].reduce((sum, value) => sum + value, 0);
}

export function escapeRegExp(value) {
  return value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

export const TIER_ORDER = { news: 0, trend: 1, evergreen: 2 };
export const DEFAULT_TIER = "trend";

export async function loadPriority(filePath) {
  const raw = await readJson(filePath);
  const entries = raw && typeof raw === "object" && raw.videos && typeof raw.videos === "object" ? raw.videos : raw;
  const priority = new Map();
  for (const [videoId, value] of Object.entries(entries || {})) {
    if (!value || typeof value !== "object" || Array.isArray(value)) continue;
    if (!(value.tier in TIER_ORDER)) continue;
    priority.set(videoId, {
      tier: value.tier,
      deadline: typeof value.deadline === "string" && !Number.isNaN(Date.parse(value.deadline)) ? value.deadline : null,
      rank: Number.isFinite(value.rank) ? value.rank : null,
    });
  }
  return priority;
}

/**
 * Pure ordering: deadline (soonest first, undated last), then tier
 * (news, trend, evergreen), then rank (lower first, unranked last), then
 * playlist position. Videos missing from the priority map are `trend` and
 * listed in `untagged`.
 */
export function orderQueue(videos, priority) {
  const untagged = [];
  const decorated = videos.map((video) => {
    const entry = priority.get(video.videoId);
    if (!entry) untagged.push(video.videoId);
    return {
      ...video,
      tier: entry?.tier || DEFAULT_TIER,
      deadline: entry?.deadline || null,
      rank: entry?.rank ?? null,
    };
  });
  decorated.sort((a, b) => {
    const deadlineA = a.deadline ? Date.parse(a.deadline) : Infinity;
    const deadlineB = b.deadline ? Date.parse(b.deadline) : Infinity;
    if (deadlineA !== deadlineB) return deadlineA < deadlineB ? -1 : 1;
    if (a.tier !== b.tier) return TIER_ORDER[a.tier] - TIER_ORDER[b.tier];
    const rankA = a.rank ?? Infinity;
    const rankB = b.rank ?? Infinity;
    if (rankA !== rankB) return rankA < rankB ? -1 : 1;
    return (a.position ?? 0) - (b.position ?? 0);
  });
  return { queue: decorated, untagged };
}

export function describeReason(item) {
  const parts = [];
  if (item.deadline) parts.push(`deadline ${item.deadline.slice(0, 10)}`);
  parts.push(`tier ${item.tier}${item.untagged ? " (default, untagged)" : ""}`);
  if (item.rank !== null && item.rank !== undefined) parts.push(`rank ${item.rank}`);
  parts.push(`playlist position ${item.position}`);
  return parts.join(", ");
}

const FAILED_PHASE = /research_insufficient|blocked|needs_human|failed/i;
const ARTICLE_FILE = /^article.*\.md$/i;

/**
 * Package directories whose name carries a video id (case-insensitive). Returns
 * Map(videoId -> { dir, phase, stalled }). A directory is stalled when it has
 * no article file or its recorded phase is a failed one; stalled videos are
 * not re-offered but are reported with their phase.
 */
export function packageDirsByVideoId(workspaceRoot, videoIds) {
  const articlesRoot = path.join(workspaceRoot, "articles");
  const found = new Map();
  if (!existsSync(articlesRoot)) return found;
  const dirs = readdirSync(articlesRoot).filter((name) => {
    try {
      return statSync(path.join(articlesRoot, name)).isDirectory();
    } catch {
      return false;
    }
  });
  for (const id of videoIds) {
    const dir = dirs.find((name) => name.toLowerCase().endsWith(`-${id.toLowerCase()}`));
    if (!dir) continue;
    const full = path.join(articlesRoot, dir);
    const hasArticle = readdirSync(full).some((name) => ARTICLE_FILE.test(name));
    let phase = "";
    for (const file of ["workflow.json", "state.json"]) {
      try {
        const data = JSON.parse(readFileSync(path.join(full, file), "utf8"));
        phase = [data.phase, data.terminalState, data.status].find((v) => typeof v === "string" && v) || phase;
        if (phase) break;
      } catch {
        // missing or unreadable: keep looking
      }
    }
    const stalled = !hasArticle || FAILED_PHASE.test(phase);
    found.set(id, { dir, phase: phase || (hasArticle ? "" : "no_article_file"), stalled });
  }
  return found;
}

export function videoIdsWithPackageDir(workspaceRoot, videoIds) {
  return new Set(packageDirsByVideoId(workspaceRoot, videoIds).keys());
}

export function hasPackage(videoId, records, dirIds) {
  return records.has(videoId) || dirIds.has(videoId);
}

/**
 * Single source of truth for "which playlist items still need a package".
 * Used by the picker and the sync script so both report the same set.
 * `stalled` lists id-named directories that are stubs or sit in a failed phase.
 */
export async function findPendingVideos(items, { workspaceRoot, packageSearchRoots }) {
  const ids = items.map((item) => item.videoId);
  const records = await findArticleRecords(ids, { workspaceRoot, packageSearchRoots });
  const dirs = packageDirsByVideoId(workspaceRoot, ids);
  const dirIds = new Set(dirs.keys());
  const stalled = [...dirs.entries()]
    .filter(([, info]) => info.stalled)
    .map(([videoId, info]) => ({ videoId, dir: info.dir, phase: info.phase }));
  return {
    records,
    dirIds,
    stalled,
    pending: items.filter((item) => !hasPackage(item.videoId, records, dirIds)),
  };
}

// ---------------------------------------------------------------- run state

export const MAX_ATTEMPTS = 2;

function readState(file) {
  try {
    return JSON.parse(readFileSync(file, "utf8"));
  } catch {
    return {};
  }
}

/**
 * Applies the attempts cap and the one-pick-per-day marker.
 * `attempts` maps videoId -> count of earlier picks that never produced a
 * package directory; at MAX_ATTEMPTS the video becomes needs_human and is not
 * offered again. `marker` is { date, videoId } from today's earlier pick.
 */
export function applyRunState(queue, { attempts = {}, marker = null, today }) {
  const needsHuman = queue.filter((v) => (attempts[v.videoId] || 0) >= MAX_ATTEMPTS).map((v) => v.videoId);
  const eligible = queue.filter((v) => !needsHuman.includes(v.videoId));
  if (marker && marker.date === today) {
    const same = queue.find((v) => v.videoId === marker.videoId);
    if (same) return { chosen: same, alreadyPicked: true, needsHuman, eligible };
  }
  return { chosen: eligible[0] ?? null, alreadyPicked: false, needsHuman, eligible };
}

/** Typed failure of the run-state files: an existing file that cannot be read or is not a JSON object. The file is left as it is. */
export class PlaylistStateError extends Error {
  constructor(file, why) {
    super(`playlist_state_unreadable: ${file}: ${why}`);
    this.name = "PlaylistStateError";
    this.code = "playlist_state_unreadable";
    this.file = file;
  }
}

/** Like readState, but a missing file is {} and an existing file that is unreadable or not a JSON object throws PlaylistStateError. */
function readStateStrict(file) {
  let raw;
  try {
    raw = readFileSync(file, "utf8");
  } catch (err) {
    if (err && err.code === "ENOENT") return {};
    throw new PlaylistStateError(file, `cannot be read (${err && err.code ? err.code : err})`);
  }
  let parsed;
  try {
    parsed = JSON.parse(raw);
  } catch {
    throw new PlaylistStateError(file, "is not valid JSON");
  }
  if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) throw new PlaylistStateError(file, "is not a JSON object");
  return parsed;
}

/** Temp file in the same directory, fsync, rename: a reader sees the old file or the whole new one, never half of it. */
function writeJsonAtomic(file, value) {
  const tmp = `${file}.${process.pid}.${Date.now()}.tmp`;
  const fd = openSync(tmp, "w");
  try {
    writeSync(fd, `${JSON.stringify(value, null, 2)}\n`);
    fsyncSync(fd);
  } catch (err) {
    closeSync(fd);
    try { unlinkSync(tmp); } catch { /* the temp file is ours */ }
    throw err;
  }
  closeSync(fd);
  try {
    renameSync(tmp, file);
  } catch (err) {
    try { unlinkSync(tmp); } catch { /* the temp file is ours */ }
    throw err;
  }
}

/**
 * Records the pick: bumps attempts and writes today's marker, each file atomically.
 * Default (the weekly job's path): an existing state file that is malformed reads as {} exactly as before (same tolerance and outputs).
 * `strict` (the targeted --video-id path the orchestrator uses): a malformed or unreadable existing state file throws
 * PlaylistStateError before anything is written, so other videos' attempt counts are never overwritten.
 */
export function recordPick(workspaceRoot, videoId, today, { strict = false } = {}) {
  const attemptsFile = path.join(workspaceRoot, "playlist-attempts.json");
  const markerFile = path.join(workspaceRoot, "playlist-picked.json");
  const read = strict ? readStateStrict : readState;
  const attempts = read(attemptsFile);
  if (strict) read(markerFile); // a bad marker file stops the pick before the attempts file changes
  attempts[videoId] = (attempts[videoId] || 0) + 1;
  mkdirSync(workspaceRoot, { recursive: true });
  writeJsonAtomic(attemptsFile, attempts);
  writeJsonAtomic(markerFile, { date: today, videoId });
  return attempts[videoId];
}

export function loadRunState(workspaceRoot) {
  return {
    attempts: readState(path.join(workspaceRoot, "playlist-attempts.json")),
    marker: readState(path.join(workspaceRoot, "playlist-picked.json")),
  };
}
