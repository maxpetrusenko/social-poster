#!/usr/bin/env node
// Deterministic picker for the YouTube playlist to Medium lane.
// Prints one JSON object (the chosen video) or, with --list, the full ordered queue. --video-id ID picks that video.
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
  PlaylistStateError,
  recordPick as recordPickUnchecked,
} from "./lib/playlist-queue.mjs";

// On the targeted path a malformed or unreadable run-state file stops the pick with exit 3 and a typed message; the file is left untouched.
// Only the targeted --video-id path is strict; the default pick keeps the old tolerance (the stricter default is an owner decision).
function recordPick(workspaceRoot, videoId, today, opts) {
  try {
    return recordPickUnchecked(workspaceRoot, videoId, today, opts);
  } catch (err) {
    if (err instanceof PlaylistStateError) {
      console.error(`pick-next-playlist-video: ${err.message}`);
      process.exit(3);
    }
    throw err;
  }
}

const args = process.argv.slice(2);
const listMode = args.includes("--list");
const noRecord = args.includes("--no-record");
const today = new Date().toISOString().slice(0, 10);
const workspaceRoot = process.env.ARTICLE_WORKSPACE_DIR || path.join(process.cwd(), "data", "article-workspace");
const priorityPath = process.env.PLAYLIST_PRIORITY_FILE || path.join(workspaceRoot, "playlist-priority.json");
const playlistUrl = process.env.YOUTUBE_MEDIUM_PLAYLIST_URL || DEFAULT_PLAYLIST_URL;

// --video-id ID: run this video instead of the playlist's next one. The id is checked against the strict YouTube id pattern
// before anything else happens; no playlist fetch. Exit 2 on a bad id. The pick is recorded in the same run state the default
// pick uses (recordPick: attempts count and today's marker), so the weekly job cannot pick this video again for the same
// attempt budget; with --no-record (the orchestrator's --shadow mode) nothing is written and the output says so.
const videoIdFlag = args.indexOf("--video-id");
if (videoIdFlag >= 0) {
  const wanted = args[videoIdFlag + 1] ?? "";
  if (!/^[A-Za-z0-9_-]{11}$/.test(wanted)) {
    console.error(`pick-next-playlist-video: --video-id must be 11 characters of [A-Za-z0-9_-], got ${JSON.stringify(wanted.slice(0, 20))}`);
    process.exit(2);
  }
  const attempt = noRecord ? undefined : recordPick(workspaceRoot, wanted, today, { strict: true });
  console.log(
    JSON.stringify({
      videoId: wanted,
      title: "",
      reason: "requested with --video-id",
      requested: true,
      alreadyPicked: false,
      recorded: !noRecord,
      attempt,
    }),
  );
  process.exit(0);
}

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
