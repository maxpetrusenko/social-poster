import { describe, expect, it } from "vitest";
import {
  applyRunState,
  describeReason,
  findPendingVideos,
  loadPriority,
  loadRunState,
  orderQueue,
  recordPick,
  walkFiles,
} from "../../../scripts/lib/playlist-queue.mjs";
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const video = (videoId: string, position: number) => ({ videoId, title: `Video ${videoId}`, position });
const entry = (tier: string, extra: Record<string, unknown> = {}) => ({ tier, ...extra });

describe("orderQueue", () => {
  it("orders deadline, then tier, then rank, then playlist position", () => {
    const priority = new Map([
      ["evg", entry("evergreen")],
      ["news-late", entry("news", { rank: 2 })],
      ["news-first", entry("news", { rank: 1 })],
      ["trend", entry("trend")],
      ["due", entry("evergreen", { deadline: "2026-12-20" })],
      ["due-sooner", entry("evergreen", { deadline: "2026-12-15" })],
    ]);
    const videos = ["evg", "news-late", "trend", "due", "news-first", "due-sooner"].map((id, i) => video(id, i + 1));
    const { queue, untagged } = orderQueue(videos, priority);
    expect(queue.map((v: { videoId: string }) => v.videoId)).toEqual(["due-sooner", "due", "news-first", "news-late", "trend", "evg"]);
    expect(untagged).toEqual([]);
  });

  it("defaults unknown videos to trend and reports them", () => {
    const priority = new Map([["a", entry("news")], ["b", entry("evergreen")]]);
    const { queue, untagged } = orderQueue([video("b", 1), video("new", 2), video("a", 3)], priority);
    expect(queue.map((v: { videoId: string }) => v.videoId)).toEqual(["a", "new", "b"]);
    expect(queue[1].tier).toBe("trend");
    expect(untagged).toEqual(["new"]);
  });

  it("breaks ties by playlist position and ranks unranked after ranked", () => {
    const priority = new Map([
      ["r", entry("news", { rank: 5 })],
      ["u1", entry("news")],
      ["u2", entry("news")],
    ]);
    const { queue } = orderQueue([video("u2", 2), video("u1", 1), video("r", 3)], priority);
    expect(queue.map((v: { videoId: string }) => v.videoId)).toEqual(["r", "u1", "u2"]);
  });

  it("builds a readable reason", () => {
    expect(describeReason({ tier: "news", deadline: "2026-12-15T00:00:00Z", rank: 1, position: 80 })).toBe(
      "deadline 2026-12-15, tier news, rank 1, playlist position 80"
    );
    expect(describeReason({ tier: "trend", deadline: null, rank: null, position: 4, untagged: true })).toBe(
      "tier trend (default, untagged), playlist position 4"
    );
  });
});

describe("loadPriority", () => {
  it("reads the videos map and ignores invalid tiers and dates", async () => {
    const dir = mkdtempSync(join(tmpdir(), "prio-"));
    try {
      const file = join(dir, "p.json");
      writeFileSync(
        file,
        JSON.stringify({
          _comment: "x",
          videos: {
            ok: { tier: "news", rank: 3, deadline: "2026-12-15" },
            badTier: { tier: "urgent" },
            badDate: { tier: "trend", deadline: "not a date" },
          },
        })
      );
      const map = await loadPriority(file);
      expect([...map.keys()].sort()).toEqual(["badDate", "ok"]);
      expect(map.get("ok")).toEqual({ tier: "news", deadline: "2026-12-15", rank: 3 });
      expect(map.get("badDate")?.deadline).toBeNull();
      expect((await loadPriority(join(dir, "missing.json"))).size).toBe(0);
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  });
});

describe("pending set agreement (picker and sync share findPendingVideos)", () => {
  it("matches package dir names case-insensitively and both scripts use the shared function", async () => {
    const root = mkdtempSync(join(tmpdir(), "pending-"));
    try {
      mkdirSync(join(root, "articles", "youtube-use-hermes-right-now-qqegio4juxg"), { recursive: true });
      mkdirSync(join(root, "articles", "youtube-other-ABCDEFGHIJK"), { recursive: true });
      const items = [video("QQEgIo4Juxg", 1), video("abcdefghijk", 2), video("freshvideo11", 3)];
      const { pending } = await findPendingVideos(items, { workspaceRoot: root, packageSearchRoots: [] });
      expect(pending.map((v: { videoId: string }) => v.videoId)).toEqual(["freshvideo11"]);
    } finally {
      rmSync(root, { recursive: true, force: true });
    }
    for (const script of ["pick-next-playlist-video.mjs", "sync-youtube-medium-playlist-queue.mjs"]) {
      expect(readFileSync(join(process.cwd(), "scripts", script), "utf8")).toContain("findPendingVideos(playlist.items");
    }
  });
});

describe("stalled packages, attempts cap, one pick per run", () => {
  it("lists id-named stubs and failed-phase packages in stalled instead of dropping them", async () => {
    const root = mkdtempSync(join(tmpdir(), "stalled-"));
    try {
      const art = join(root, "articles");
      mkdirSync(join(art, "youtube-stub-AAAAAAAAAAA"), { recursive: true });
      mkdirSync(join(art, "youtube-failed-bbbbbbbbbbb"), { recursive: true });
      writeFileSync(join(art, "youtube-failed-bbbbbbbbbbb", "article-v1.md"), "x");
      writeFileSync(join(art, "youtube-failed-bbbbbbbbbbb", "workflow.json"), JSON.stringify({ phase: "needs_human_resolution" }));
      mkdirSync(join(art, "youtube-fine-ccccccccccc"), { recursive: true });
      writeFileSync(join(art, "youtube-fine-ccccccccccc", "article-v1.md"), "x");
      writeFileSync(join(art, "youtube-fine-ccccccccccc", "workflow.json"), JSON.stringify({ phase: "preview_live_review_pending" }));
      const items = ["AAAAAAAAAAA", "bbbbbbbbbbb", "ccccccccccc", "ddddddddddd"].map((id, i) => video(id, i + 1));
      const { pending, stalled } = await findPendingVideos(items, { workspaceRoot: root, packageSearchRoots: [] });
      expect(pending.map((v: { videoId: string }) => v.videoId)).toEqual(["ddddddddddd"]);
      expect(stalled).toEqual([
        { videoId: "AAAAAAAAAAA", dir: "youtube-stub-AAAAAAAAAAA", phase: "no_article_file" },
        { videoId: "bbbbbbbbbbb", dir: "youtube-failed-bbbbbbbbbbb", phase: "needs_human_resolution" },
      ]);
    } finally {
      rmSync(root, { recursive: true, force: true });
    }
  });

  it("walkFiles finds package files with plain node fs and skips heavy dirs", () => {
    const root = mkdtempSync(join(tmpdir(), "walk-"));
    try {
      mkdirSync(join(root, "a", "node_modules"), { recursive: true });
      mkdirSync(join(root, "a", "sources"), { recursive: true });
      writeFileSync(join(root, "a", "workflow.json"), "{}");
      writeFileSync(join(root, "a", "node_modules", "workflow.json"), "{}");
      writeFileSync(join(root, "a", "sources", "workflow.json"), "{}");
      expect(walkFiles([root], (n: string) => n === "workflow.json")).toEqual([join(root, "a", "workflow.json")]);
    } finally {
      rmSync(root, { recursive: true, force: true });
    }
  });

  it("caps a video at two attempts, then needs_human, and picks the next", () => {
    const root = mkdtempSync(join(tmpdir(), "attempts-"));
    try {
      const queue = [video("first", 1), video("second", 2)];
      const day1 = applyRunState(queue, { ...loadRunState(root), today: "2026-12-14" });
      expect(day1.chosen?.videoId).toBe("first");
      expect(recordPick(root, "first", "2026-12-14")).toBe(1);

      const day2 = applyRunState(queue, { ...loadRunState(root), today: "2026-12-21" });
      expect(day2.chosen?.videoId).toBe("first");
      expect(recordPick(root, "first", "2026-12-21")).toBe(2);

      const day3 = applyRunState(queue, { ...loadRunState(root), today: "2026-12-28" });
      expect(day3.needsHuman).toEqual(["first"]);
      expect(day3.chosen?.videoId).toBe("second");
    } finally {
      rmSync(root, { recursive: true, force: true });
    }
  });

  it("returns the same video for a second call on the same day without a new attempt", () => {
    const root = mkdtempSync(join(tmpdir(), "marker-"));
    try {
      const queue = [video("first", 1), video("second", 2)];
      recordPick(root, "first", "2026-12-14");
      const again = applyRunState(queue, { ...loadRunState(root), today: "2026-12-14" });
      expect(again.alreadyPicked).toBe(true);
      expect(again.chosen?.videoId).toBe("first");
      expect(loadRunState(root).attempts.first).toBe(1);
    } finally {
      rmSync(root, { recursive: true, force: true });
    }
  });
});
