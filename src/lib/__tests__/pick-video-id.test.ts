import { spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { describe, expect, it } from "vitest";
import { applyRunState, loadRunState, MAX_ATTEMPTS, PlaylistStateError, recordPick } from "../../../scripts/lib/playlist-queue.mjs";

// pick-next-playlist-video.mjs --video-id: a requested id is validated strictly and never fetches the playlist. The pick is recorded in
// the same run state the default pick writes (attempts and today's marker); --no-record (the orchestrator's --shadow mode) writes nothing.
const ROOT = path.resolve(__dirname, "../../..");
const SCRIPT = path.join(ROOT, "scripts/pick-next-playlist-video.mjs");

function pick(args: string[], workspace?: string) {
  const env = { ...process.env };
  if (workspace) env.ARTICLE_WORKSPACE_DIR = workspace;
  return spawnSync("node", [SCRIPT, ...args], { cwd: ROOT, encoding: "utf8", env });
}

describe("pick-next-playlist-video --video-id", () => {
  it("returns the requested video without a playlist fetch", () => {
    const r = pick(["--no-record", "--video-id", "KSRsR7eSu7A"]);
    expect(r.status).toBe(0);
    const out = JSON.parse(r.stdout);
    expect(out.videoId).toBe("KSRsR7eSu7A");
    expect(out.requested).toBe(true);
    expect(out.alreadyPicked).toBe(false);
  });

  it.each(["short", "has space!", "semi;colon12", "abcdefghijkl", "../../etc/pw"])("rejects %s", (bad) => {
    const r = pick(["--video-id", bad]);
    expect(r.status).toBe(2);
    expect(r.stdout).toBe("");
  });

  it("rejects a missing value", () => {
    expect(pick(["--video-id"]).status).toBe(2);
  });
});

describe("pick-next-playlist-video --video-id run state", () => {
  const ws = () => fs.mkdtempSync(path.join(os.tmpdir(), "pick-state-"));
  const today = () => new Date().toISOString().slice(0, 10);

  it("records a targeted pick in the same state the default picker uses", () => {
    const dir = ws();
    try {
      const r = pick(["--video-id", "KSRsR7eSu7A"], dir);
      expect(r.status).toBe(0);
      const out = JSON.parse(r.stdout);
      expect(out).toMatchObject({ videoId: "KSRsR7eSu7A", requested: true, recorded: true, attempt: 1 });
      const state = loadRunState(dir);
      expect(state.attempts).toEqual({ KSRsR7eSu7A: 1 });
      expect(state.marker).toEqual({ date: today(), videoId: "KSRsR7eSu7A" });
      // the default picker's own selection logic sees it: today's marker names the video, and enough attempts take it out of the queue
      const queue = [{ videoId: "KSRsR7eSu7A" }, { videoId: "other000000" }];
      expect(applyRunState(queue, { ...state, today: today() }).alreadyPicked).toBe(true);
      for (let i = 1; i < MAX_ATTEMPTS; i += 1) pick(["--video-id", "KSRsR7eSu7A"], dir);
      const after = applyRunState(queue, { ...loadRunState(dir), today: "1999-01-01" });
      expect(after.needsHuman).toContain("KSRsR7eSu7A");
      expect(after.chosen?.videoId).toBe("other000000");
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("does not record the pick with --no-record (shadow mode) and says so", () => {
    const dir = ws();
    try {
      const r = pick(["--no-record", "--video-id", "KSRsR7eSu7A"], dir);
      expect(r.status).toBe(0);
      const out = JSON.parse(r.stdout);
      expect(out).toMatchObject({ videoId: "KSRsR7eSu7A", requested: true, recorded: false });
      expect(out.attempt).toBeUndefined();
      expect(fs.readdirSync(dir)).toEqual([]);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("writes no state for a rejected id", () => {
    const dir = ws();
    try {
      expect(pick(["--video-id", "short"], dir).status).toBe(2);
      expect(fs.readdirSync(dir)).toEqual([]);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
  it("leaves a malformed attempts file untouched and fails with a typed error and exit 3", () => {
    const dir = ws();
    try {
      const file = path.join(dir, "playlist-attempts.json");
      const bad = '{"other000000": 1, "third000000": ';
      fs.writeFileSync(file, bad);
      const r = pick(["--video-id", "KSRsR7eSu7A"], dir);
      expect(r.status).toBe(3);
      expect(r.stderr).toContain("playlist_state_unreadable");
      expect(r.stdout).toBe("");
      expect(fs.readFileSync(file, "utf8")).toBe(bad);
      expect(fs.readdirSync(dir)).toEqual(["playlist-attempts.json"]);
      expect(() => recordPick(dir, "KSRsR7eSu7A", "2026-12-11", { strict: true })).toThrow(PlaylistStateError);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("rejects a state file that is not a JSON object and an unreadable one, writing nothing", () => {
    const dir = ws();
    try {
      const file = path.join(dir, "playlist-attempts.json");
      fs.writeFileSync(file, "[1,2]");
      expect(() => recordPick(dir, "KSRsR7eSu7A", "2026-12-11", { strict: true })).toThrow(PlaylistStateError);
      expect(fs.readFileSync(file, "utf8")).toBe("[1,2]");
      fs.rmSync(file);
      fs.mkdirSync(file); // reading a directory fails with EISDIR, not ENOENT
      expect(() => recordPick(dir, "KSRsR7eSu7A", "2026-12-11", { strict: true })).toThrow(PlaylistStateError);
      expect(fs.existsSync(path.join(dir, "playlist-picked.json"))).toBe(false);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("keeps the default pick's old tolerance: a malformed state file reads as empty and is rewritten, no error", () => {
    const dir = ws();
    try {
      fs.writeFileSync(path.join(dir, "playlist-attempts.json"), "{broken");
      fs.writeFileSync(path.join(dir, "playlist-picked.json"), "[not an object");
      expect(loadRunState(dir)).toEqual({ attempts: {}, marker: {} });
      expect(recordPick(dir, "KSRsR7eSu7A", "2026-12-11")).toBe(1); // same as on main: no throw, count starts at 1
      expect(JSON.parse(fs.readFileSync(path.join(dir, "playlist-attempts.json"), "utf8"))).toEqual({ KSRsR7eSu7A: 1 });
      expect(JSON.parse(fs.readFileSync(path.join(dir, "playlist-picked.json"), "utf8"))).toEqual({ date: "2026-12-11", videoId: "KSRsR7eSu7A" });
      expect(fs.readdirSync(dir).sort()).toEqual(["playlist-attempts.json", "playlist-picked.json"]);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  it("keeps other videos' attempt counts and leaves no temp file behind", () => {
    const dir = ws();
    try {
      fs.writeFileSync(path.join(dir, "playlist-attempts.json"), JSON.stringify({ other000000: 1 }));
      expect(recordPick(dir, "KSRsR7eSu7A", "2026-12-11")).toBe(1);
      expect(loadRunState(dir).attempts).toEqual({ other000000: 1, KSRsR7eSu7A: 1 });
      expect(fs.readdirSync(dir).sort()).toEqual(["playlist-attempts.json", "playlist-picked.json"]);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
});
