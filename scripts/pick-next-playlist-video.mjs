#!/usr/bin/env node
// Deterministic picker for the YouTube playlist to Medium lane.
// Prints one JSON object (the chosen video) or, with --list, the full ordered queue.
import path from "node:path";
import {
  DEFAULT_PLAYLIST_URL,
  defaultPackageSearchRoots,
  describeReason,
  fetchPlaylist,
  findArticleRecords,
  hasPackage,
  loadPriority,
  orderQueue,
  videoIdsWithPackageDir,
} from "./lib/playlist-queue.mjs";

const args = process.argv.slice(2);
const listMode = args.includes("--list");
const workspaceRoot = process.env.ARTICLE_WORKSPACE_DIR || path.join(process.cwd(), "data", "article-workspace");
const priorityPath = process.env.PLAYLIST_PRIORITY_FILE || path.join(workspaceRoot, "playlist-priority.json");
const playlistUrl = process.env.YOUTUBE_MEDIUM_PLAYLIST_URL || DEFAULT_PLAYLIST_URL;

const playlist = await fetchPlaylist(playlistUrl);
const records = await findArticleRecords(playlist.items.map((item) => item.videoId), {
  workspaceRoot,
  packageSearchRoots: defaultPackageSearchRoots(workspaceRoot),
});
const dirIds = videoIdsWithPackageDir(workspaceRoot, playlist.items.map((item) => item.videoId));
const pending = playlist.items.filter((item) => !hasPackage(item.videoId, records, dirIds));
const priority = await loadPriority(priorityPath);
const { queue, untagged } = orderQueue(pending, priority);
const present = (entry) => ({
  videoId: entry.videoId,
  title: entry.title,
  tier: entry.tier,
  deadline: entry.deadline,
  rank: entry.rank,
  position: entry.position,
  reason: describeReason({ ...entry, untagged: untagged.includes(entry.videoId) }),
});

const base = {
  playlistUrl,
  totalInPlaylist: playlist.items.length,
  withPackage: playlist.items.length - pending.length,
  untagged,
};
if (listMode) {
  console.log(JSON.stringify({ ...base, queue: queue.map(present) }, null, 2));
} else if (queue.length === 0) {
  console.log(JSON.stringify({ ...base, videoId: null, reason: "no_unprocessed_video" }));
} else {
  console.log(JSON.stringify({ ...present(queue[0]), ...base }));
}
