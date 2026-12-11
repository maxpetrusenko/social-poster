import { execFileSync } from "node:child_process";
import { existsSync, readdirSync } from "node:fs";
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
  const pattern = videoIds.map(escapeRegExp).join("|");
  let files = [];
  try {
    const output = execFileSync(
      "rg",
      [
        "-l",
        pattern,
        ...packageSearchRoots,
        "--glob",
        "version.json",
        "--glob",
        "workflow.json",
        "--glob",
        "import-manifest.json",
        "--glob",
        "overview.md",
        "--glob",
        "article*.md",
        "--glob",
        "!node_modules/**",
        "--glob",
        "!.git/**",
        "--glob",
        "!.next/**",
      ],
      { encoding: "utf8", maxBuffer: 20 * 1024 * 1024 }
    );
    files = output.split(/\r?\n/).filter(Boolean);
  } catch (error) {
    if (error.status !== 1) throw error;
  }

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
  try {
    const output = execFileSync(
      "rg",
      [
        "-l",
        "youtube|youtu\\.be|medium.com",
        articlesRoot,
        "--glob",
        "version.json",
        "--glob",
        "workflow.json",
        "--glob",
        "import-manifest.json",
        "--glob",
        "!node_modules/**",
        "--glob",
        "!.git/**",
        "--glob",
        "!.next/**",
      ],
      { encoding: "utf8", maxBuffer: 20 * 1024 * 1024 }
    );
    return output.split(/\r?\n/).filter(Boolean).map(inferPackageDirectory).filter(Boolean);
  } catch (error) {
    if (error.status === 1) return [];
    throw error;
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
    const output = execFileSync("find", [packageDir, "-maxdepth", "1", "-type", "f", "-name", "article*.md"], {
      encoding: "utf8",
      maxBuffer: 1024 * 1024,
    });
    return output
      .split(/\r?\n/)
      .filter(Boolean)
      .sort((a, b) => b.localeCompare(a, undefined, { numeric: true, sensitivity: "base" }))[0];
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

/**
 * Video ids that already have a package directory, matched on the directory
 * name (case-insensitive). Catches packages whose files do not carry the id
 * in version.json/workflow.json, which the content search misses.
 */
export function videoIdsWithPackageDir(workspaceRoot, videoIds) {
  const articlesRoot = path.join(workspaceRoot, "articles");
  if (!existsSync(articlesRoot)) return new Set();
  const names = readdirSync(articlesRoot).map((name) => name.toLowerCase());
  return new Set(videoIds.filter((id) => names.some((name) => name.endsWith(`-${id.toLowerCase()}`))));
}

export function hasPackage(videoId, records, dirIds) {
  return records.has(videoId) || dirIds.has(videoId);
}

/**
 * Single source of truth for "which playlist items still need a package".
 * Used by the picker and the sync script so both report the same set.
 */
export async function findPendingVideos(items, { workspaceRoot, packageSearchRoots }) {
  const ids = items.map((item) => item.videoId);
  const records = await findArticleRecords(ids, { workspaceRoot, packageSearchRoots });
  const dirIds = videoIdsWithPackageDir(workspaceRoot, ids);
  return {
    records,
    dirIds,
    pending: items.filter((item) => !hasPackage(item.videoId, records, dirIds)),
  };
}
