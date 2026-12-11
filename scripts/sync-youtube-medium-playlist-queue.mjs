#!/usr/bin/env node

import { mkdir, writeFile } from "node:fs/promises";
import path from "node:path";
import {
  DEFAULT_PLAYLIST_URL,
  RATING_TARGET,
  defaultPackageSearchRoots,
  describeReason,
  extractMediumPostId,
  fetchPlaylist,
  findPendingVideos,
  loadPriority,
  orderQueue,
} from "./lib/playlist-queue.mjs";

const PROJECT_ROOT = process.cwd();
const WORKSPACE_ROOT = process.env.ARTICLE_WORKSPACE_DIR || path.join(PROJECT_ROOT, "data", "article-workspace");
const OUTPUT_PATH = path.join(WORKSPACE_ROOT, "youtube-medium-playlist-queue.json");
const PRIORITY_PATH = process.env.PLAYLIST_PRIORITY_FILE || path.join(WORKSPACE_ROOT, "playlist-priority.json");
const DEFAULT_MEDIUM_RSS_URL = "https://medium.com/feed/@max.petrusenko";

const playlistUrl = process.env.YOUTUBE_MEDIUM_PLAYLIST_URL || DEFAULT_PLAYLIST_URL;
const mediumRssUrl = process.env.MEDIUM_RSS_URL || DEFAULT_MEDIUM_RSS_URL;
const packageSearchRoots = defaultPackageSearchRoots(WORKSPACE_ROOT);

const generatedAt = new Date().toISOString();
const playlist = await fetchPlaylist(playlistUrl);
const mediumPosts = await fetchMediumPosts(mediumRssUrl);
const { records: articleRecords, dirIds } = await findPendingVideos(playlist.items, {
  workspaceRoot: WORKSPACE_ROOT,
  packageSearchRoots,
});

const priority = await loadPriority(PRIORITY_PATH);
const ordered = orderQueue(playlist.items, priority);
const items = ordered.queue.map((entry) => {
  const record = articleRecords.get(entry.videoId);
  const matchingMediumPost = findMatchingMediumPost(record, mediumPosts);
  const queueItem = !record && dirIds.has(entry.videoId) ? buildDirOnlyItem(entry) : buildQueueItem(entry, record, matchingMediumPost);
  return {
    ...queueItem,
    tier: entry.tier,
    deadline: entry.deadline,
    rank: entry.rank,
    priorityReason: describeReason({ ...entry, untagged: ordered.untagged.includes(entry.videoId) }),
  };
});

const historical = buildHistoricalPostedItems(articleRecords, mediumPosts, new Set(items.map((item) => item.videoId)));
const summary = summarizeQueue(items, historical);

const queue = {
  generatedAt,
  playlistUrl,
  playlistId: playlist.playlistId,
  playlistTitle: playlist.playlistTitle,
  mediumRssUrl,
  packageSearchRoots,
  priorityFile: PRIORITY_PATH,
  untagged: items.filter((item) => item.status === "missing_article" && ordered.untagged.includes(item.videoId)).map((item) => item.videoId),
  summary,
  items,
  historical,
};

await mkdir(path.dirname(OUTPUT_PATH), { recursive: true });
await writeFile(OUTPUT_PATH, `${JSON.stringify(queue, null, 2)}\n`, "utf8");
console.log(`Wrote ${path.relative(PROJECT_ROOT, OUTPUT_PATH)} (${items.length} playlist items, ${historical.length} historical posted).`);
console.log(`Approval needed: ${summary.needsApproval}. Missing article packages: ${summary.missingArticle}. Posted: ${summary.posted}.`);


async function fetchMediumPosts(url) {
  const response = await fetch(url, {
    headers: {
      "user-agent": "Mozilla/5.0 SocialPosterQueue/1.0",
      accept: "application/rss+xml,text/xml;q=0.9,*/*;q=0.8",
    },
  });
  if (!response.ok) {
    throw new Error(`Medium RSS ${response.status}: ${await response.text().then((text) => text.slice(0, 240))}`);
  }
  const xml = await response.text();
  const itemMatches = [...xml.matchAll(/<item>([\s\S]*?)<\/item>/g)];
  return itemMatches.map((match) => {
    const item = match[1] || "";
    const title = decodeXml(readXmlTag(item, "title"));
    const link = decodeXml(readXmlTag(item, "link"));
    const pubDate = decodeXml(readXmlTag(item, "pubDate"));
    const guid = decodeXml(readXmlTag(item, "guid"));
    return {
      title,
      link,
      guid,
      postId: extractMediumPostId(link) || extractMediumPostId(guid),
      pubDate,
    };
  });
}



function buildDirOnlyItem(video) {
  return {
    ...video,
    status: "needs_review",
    statusLabel: "Needs approval",
    needsApproval: true,
    articleTitle: null,
    articleSlug: null,
    articlePackagePath: null,
    articleFilePath: null,
    dashboardUrl: null,
    publicPreviewUrl: null,
    mediumUrl: null,
    mediumPublishedAt: null,
    rating: null,
    ratingTarget: RATING_TARGET,
    nextAction: "Package directory found by video id; review it before Medium mutation.",
    proof: ["Package directory name contains this video ID.", "No readable package metadata."],
  };
}

function buildQueueItem(video, record, mediumPost) {
  if (!record) {
    return {
      ...video,
      status: "missing_article",
      statusLabel: "Missing article",
      needsApproval: false,
      articleTitle: null,
      articleSlug: null,
      articlePackagePath: null,
      articleFilePath: null,
      dashboardUrl: null,
      publicPreviewUrl: null,
      mediumUrl: null,
      mediumPublishedAt: null,
      rating: null,
      ratingTarget: RATING_TARGET,
      nextAction: "Generate article package from this playlist video.",
      proof: ["Live YouTube playlist item found.", "No local article package found for this video ID."],
    };
  }

  if (mediumPost) {
    return {
      ...video,
      status: "posted",
      statusLabel: "Posted",
      needsApproval: false,
      articleTitle: record.title,
      articleSlug: record.slug,
      articlePackagePath: record.packagePath,
      articleFilePath: record.articleFilePath,
      dashboardUrl: dashboardUrlForPackage(record.packagePath),
      publicPreviewUrl: record.publicPreviewUrl || null,
      mediumUrl: mediumPost.link,
      mediumPublishedAt: mediumPost.pubDate || null,
      rating: record.rating || null,
      ratingTarget: record.ratingTarget || RATING_TARGET,
      nextAction: "No approval needed. Public Medium RSS contains this article.",
      proof: [
        "Local package found for this YouTube video ID.",
        `Public Medium RSS matched ${mediumPost.postId ? `post ${mediumPost.postId}` : "the article title"}.`,
      ],
    };
  }

  const rating = record.rating || null;
  const ratingTarget = record.ratingTarget || RATING_TARGET;
  const draftStatus = record.mediumDraftStatus || record.scheduledStatus || record.status || "";
  const reviewNeeded = !rating || rating < ratingTarget || /review|approval|blocked|waiting|not_created|low_rating/i.test(draftStatus);
  return {
    ...video,
    status: reviewNeeded ? "needs_review" : "generated_not_posted",
    statusLabel: reviewNeeded ? "Needs approval" : "Generated",
    needsApproval: reviewNeeded,
    articleTitle: record.title,
    articleSlug: record.slug,
    articlePackagePath: record.packagePath,
    articleFilePath: record.articleFilePath,
    dashboardUrl: dashboardUrlForPackage(record.packagePath),
    publicPreviewUrl: record.publicPreviewUrl || null,
    mediumUrl: record.mediumUrl || null,
    mediumPublishedAt: null,
    rating,
    ratingTarget,
    nextAction: reviewNeeded
      ? "Review package and fix blockers before Medium mutation."
      : "Approve, create Medium draft, add tags, schedule through visible browser.",
    proof: [
      "Local package found for this YouTube video ID.",
      rating ? `Recorded rating ${rating}/${ratingTarget}.` : "No rating found.",
      draftStatus ? `Workflow status: ${draftStatus}.` : "No Medium draft or schedule proof found.",
    ],
  };
}

function buildHistoricalPostedItems(articleRecords, mediumPosts, currentVideoIds) {
  const historical = [];
  for (const record of articleRecords.values()) {
    if (!record.videoId || currentVideoIds.has(record.videoId)) continue;
    const post = findMatchingMediumPost(record, mediumPosts);
    if (!post) continue;
    historical.push({
      videoId: record.videoId,
      title: record.title,
      articleSlug: record.slug,
      articlePackagePath: record.packagePath,
      dashboardUrl: dashboardUrlForPackage(record.packagePath),
      mediumUrl: post.link,
      mediumPublishedAt: post.pubDate || null,
      status: "posted_not_in_current_playlist",
      statusLabel: "Posted, not in playlist",
    });
  }
  return historical;
}

function summarizeQueue(items, historical) {
  return {
    totalCurrentPlaylist: items.length,
    posted: items.filter((item) => item.status === "posted").length,
    needsApproval: items.filter((item) => item.needsApproval).length,
    missingArticle: items.filter((item) => item.status === "missing_article").length,
    generatedNotPosted: items.filter((item) => item.status === "generated_not_posted").length,
    historicalPostedNotInPlaylist: historical.length,
  };
}

function findMatchingMediumPost(record, mediumPosts) {
  if (!record) return null;
  const postId = record.mediumPostId || extractMediumPostId(record.mediumUrl);
  if (postId) {
    const byId = mediumPosts.find((post) => post.postId === postId);
    if (byId) return byId;
  }
  const recordTitle = normalizeTitle(record.title);
  if (!recordTitle) return null;
  return mediumPosts.find((post) => normalizeTitle(post.title) === recordTitle) || null;
}


function dashboardUrlForPackage(packagePath) {
  const articlesRoot = path.join(WORKSPACE_ROOT, "articles");
  const relative = path.relative(articlesRoot, packagePath);
  if (relative.startsWith("..") || path.isAbsolute(relative)) return null;
  const slug = relative.split(path.sep)[0];
  return `/dashboard/articles?open=${encodeURIComponent(`articles:${encodeURIComponent(slug)}`)}`;
}



function readXmlTag(text, tag) {
  const match = text.match(new RegExp(`<${tag}[^>]*>([\\s\\S]*?)<\\/${tag}>`, "i"));
  return match?.[1]?.replace(/^<!\[CDATA\[/, "").replace(/\]\]>$/, "").trim() || "";
}

function decodeXml(value) {
  return value
    .replace(/&amp;/g, "&")
    .replace(/&lt;/g, "<")
    .replace(/&gt;/g, ">")
    .replace(/&quot;/g, "\"")
    .replace(/&#39;/g, "'");
}





function normalizeTitle(value = "") {
  return value.toLowerCase().replace(/[^a-z0-9]+/g, " ").trim();
}

