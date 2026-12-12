import { spawnSync } from "node:child_process";
import path from "node:path";
import { describe, expect, it } from "vitest";

// pick-next-playlist-video.mjs --video-id: a requested id is validated strictly and never touches the playlist or the run state.
const ROOT = path.resolve(__dirname, "../../..");
const SCRIPT = path.join(ROOT, "scripts/pick-next-playlist-video.mjs");

function pick(args: string[]) {
  return spawnSync("node", [SCRIPT, ...args], { cwd: ROOT, encoding: "utf8" });
}

describe("pick-next-playlist-video --video-id", () => {
  it("returns the requested video without a playlist fetch", () => {
    const r = pick(["--video-id", "KSRsR7eSu7A"]);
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
