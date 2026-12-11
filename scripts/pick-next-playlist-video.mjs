#!/usr/bin/env node
// Deterministic picker for the YouTube playlist to Medium lane.
// Prints one JSON object (the chosen video) or, with --list, the full ordered queue.
import path from "node:path";
import {
  DEFAULT_PLAYLIST_URL,
  defaultPackageSearchRoots,
  describeReason,
  fetchPlaylist,
  applyRunState,
  findPendingVideos,
  loadRunState,
  loadPriority,
  orderQueue,
  recordPick,
} from "./lib/playlist-queue.mjs";

const args = process.argv.slice(2);
const listMode = args.includes("--list");
const noRecord = args.includes("--no-record");
const today = new Date().toISOString().slice(0, 10);
const workspaceRoot = process.env.ARTICLE_WORKSPACE_DIR || path.join(process.cwd(), "data", "article-workspace");
const priorityPath = process.env.PLAYLIST_PRIORITY_FILE || path.join(workspaceRoot, "playlist-priority.json");
const playlistUrl = process.env.YOUTUBE_MEDIUM_PLAYLIST_URL || DEFAULT_PLAYLIST_URL;

const playlist = await fetchPlaylist(playlistUrl);
const { pending, stalled } = await findPendingVideos(playlist.items, {
  workspaceRoot,
  packageSearchRoots: defaultPackageSearchRoots(workspaceRoot),
});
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

const runState = loadRunState(workspaceRoot);
const { chosen, alreadyPicked, needsHuman, eligible } = applyRunState(queue, { ...runState, today });
const base = {
  playlistUrl,
  totalInPlaylist: playlist.items.length,
  withPackage: playlist.items.length - pending.length,
  untagged,
  stalled,
  needsHuman,
};
if (listMode) {
  console.log(JSON.stringify({ ...base, queue: eligible.map(present) }, null, 2));
} else if (!chosen) {
  console.log(JSON.stringify({ ...base, videoId: null, reason: "no_unprocessed_video" }));
} else {
  const attempt = alreadyPicked || noRecord ? undefined : recordPick(workspaceRoot, chosen.videoId, today);
  console.log(JSON.stringify({ ...present(chosen), ...base, alreadyPicked, attempt }));
}
