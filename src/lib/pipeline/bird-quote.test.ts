import {
  chmodSync,
  existsSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const gate = vi.hoisted(() => ({
  original: vi.fn(),
  reply: vi.fn(),
}));
vi.mock("@/lib/x-post-gate/publish-guard", () => ({
  guardXOriginalForPublish: gate.original,
  guardXSelfReplyForPublish: gate.reply,
}));

import {
  applyQuoteUrl,
  normalizeQuoteStatusUrl,
  publishToBird,
} from "./bird-publisher";

// Fake `bird` runner: logs exact argv JSON lines and returns synthetic tweet/reply URLs.
function makeRunner(dir: string) {
  const script = path.join(dir, "fake-bird.js");
  const logFile = path.join(dir, "calls.jsonl");
  writeFileSync(
    script,
    `#!${process.execPath}
const fs = require("node:fs");
const args = process.argv.slice(2);
fs.appendFileSync(${JSON.stringify(logFile)}, JSON.stringify(args) + "\\n");
if (args.includes("tweet")) {
  console.log("https://x.com/u/status/111");
  process.exit(0);
}
if (args.includes("reply")) {
  const count = fs.readFileSync(${JSON.stringify(logFile)}, "utf8").trim().split("\\n").length;
  console.log("https://x.com/u/status/" + (100 + count));
  process.exit(0);
}
process.exit(2);
`
  );
  chmodSync(script, 0o755);
  return { script, logFile };
}

function readCalls(logFile: string): string[][] {
  if (!existsSync(logFile)) return [];
  return readFileSync(logFile, "utf8")
    .trim()
    .split("\n")
    .filter(Boolean)
    .map((line) => JSON.parse(line) as string[]);
}

const makePlatform = (
  credentials: Record<string, unknown> = { useInstalledBirdSession: true }
) =>
  ({
    id: "p1",
    workspaceId: "w1",
    name: "X",
    type: "twitter",
    handle: "@u",
    accountId: null,
    provider: "bird",
    config: { credentials },
    enabled: true,
    createdAt: new Date(),
    updatedAt: new Date(),
  }) as Parameters<typeof publishToBird>[0]["platform"];

describe("bird quoteUrl helpers", () => {
  it("normalizes valid x.com and twitter.com status URLs and strips query params/trailing slash", () => {
    expect(
      normalizeQuoteStatusUrl("https://x.com/alice/status/1940061000000000001/?s=20&t=abc#top")
    ).toBe("https://x.com/alice/status/1940061000000000001");
    expect(
      normalizeQuoteStatusUrl("https://mobile.twitter.com/Bob_1/status/987654321/")
    ).toBe("https://twitter.com/Bob_1/status/987654321");
    expect(normalizeQuoteStatusUrl(undefined)).toBeUndefined();
    expect(normalizeQuoteStatusUrl("   ")).toBeUndefined();
  });

  it("rejects non-status or invalid quoteUrl values", () => {
    const invalidUrls = [
      "not-a-url",
      "https://example.com/alice/status/123",
      "https://x.com.evil.com/alice/status/123",
      "http://x.com/alice/status/123",
      "https://x.com/alice",
      "https://x.com/alice/status/abc",
      "https://x.com/alice/status/0",
      "https://x.com/alice/status/123/extra",
      "https://x.com/alice/status/123\nhttps://evil.com",
    ];
    for (const url of invalidUrls) {
      expect(() => normalizeQuoteStatusUrl(url)).toThrow(/Invalid quoteUrl/);
      expect(() => applyQuoteUrl("hello", url)).toThrow(/Invalid quoteUrl/);
    }
  });

  it("avoids duplicating when content already contains the same status ID URL", () => {
    expect(
      applyQuoteUrl(
        "My take\nhttps://x.com/alice/status/123456",
        "https://x.com/alice/status/123456?s=20"
      )
    ).toBe("My take\nhttps://x.com/alice/status/123456");

    expect(
      applyQuoteUrl(
        "Context: https://twitter.com/Alice/status/123456/",
        "https://x.com/alice/status/123456"
      )
    ).toBe("Context: https://twitter.com/Alice/status/123456/");

    // Different status ID with a shared prefix still gets appended.
    expect(
      applyQuoteUrl(
        "Related https://x.com/alice/status/1234560",
        "https://x.com/alice/status/123456"
      )
    ).toBe("Related https://x.com/alice/status/1234560\nhttps://x.com/alice/status/123456");
  });
});

describe("publishToBird quoteUrl behavior", () => {
  let dir: string;
  let logFile: string;
  let prevGateMode: string | undefined;

  beforeEach(() => {
    prevGateMode = process.env.X_POST_GATE_MODE;
    process.env.X_POST_GATE_MODE = "off";
    gate.original.mockResolvedValue({ ok: true, warnings: [] });
    gate.reply.mockResolvedValue({ ok: true, warnings: [] });
    dir = mkdtempSync(path.join(tmpdir(), "bird-quote-"));
    const runner = makeRunner(dir);
    logFile = runner.logFile;
    process.env.BIRD_RUNNER = runner.script;
  });

  afterEach(() => {
    delete process.env.BIRD_RUNNER;
    if (prevGateMode === undefined) {
      delete process.env.X_POST_GATE_MODE;
    } else {
      process.env.X_POST_GATE_MODE = prevGateMode;
    }
    rmSync(dir, { recursive: true, force: true });
  });

  it("appends normalized quoteUrl to part0 when absent", async () => {
    const result = await publishToBird({
      platform: makePlatform(),
      content: "Short commentary",
      quoteUrl: "https://x.com/alice/status/555666777/?s=20",
    });

    expect(result.success).toBe(true);
    expect(result.postId).toBe("111");
    const calls = readCalls(logFile);
    expect(calls).toHaveLength(1);
    expect(calls[0]).toEqual([
      "tweet",
      "--plain",
      "Short commentary\nhttps://x.com/alice/status/555666777",
    ]);
  });

  it("does not duplicate quoteUrl when content already contains the status URL", async () => {
    const result = await publishToBird({
      platform: makePlatform(),
      content: "Already quoted below\nhttps://twitter.com/alice/status/555666777/?ref=1",
      quoteUrl: "https://x.com/alice/status/555666777",
    });

    expect(result.success).toBe(true);
    const calls = readCalls(logFile);
    expect(calls).toHaveLength(1);
    expect(calls[0]).toEqual([
      "tweet",
      "--plain",
      "Already quoted below\nhttps://twitter.com/alice/status/555666777/?ref=1",
    ]);
  });

  it("rejects invalid quoteUrl safely with validation_error and never calls bird", async () => {
    const result = await publishToBird({
      platform: makePlatform(),
      content: "Should not publish",
      quoteUrl: "https://example.com/not-a-tweet",
    });

    expect(result.success).toBe(false);
    expect(result.classification).toBe("validation_error");
    expect(result.error).toMatch(/Invalid quoteUrl/);
    expect(readCalls(logFile)).toHaveLength(0);
  });

  it("keeps quoteUrl on part0 in a multi-part thread and omits it from reply parts", async () => {
    const platform = makePlatform({
      useInstalledBirdSession: true,
      tweetCharLimit: 30,
      threadChunkLimit: 40,
    });
    const result = await publishToBird({
      platform,
      content: [
        "First thread part has enough detail.",
        "Second thread part continues here.",
      ].join("\n\n"),
      threadLongPosts: true,
      quoteUrl: "https://x.com/alice/status/888999?s=46",
    });

    expect(result.success).toBe(true);
    expect(result.raw).toMatchObject({ threadParts: 2 });

    const calls = readCalls(logFile);
    expect(calls).toHaveLength(2);
    expect(calls[0]?.slice(0, 2)).toEqual(["tweet", "--plain"]);
    expect(calls[0]?.[2]).toContain("1/2 ");
    expect(calls[0]?.[2]).toMatch(/\nhttps:\/\/x\.com\/alice\/status\/888999$/);

    expect(calls[1]?.slice(0, 3)).toEqual([
      "reply",
      "--plain",
      "https://x.com/u/status/111",
    ]);
    expect(calls[1]?.[3]).toContain("2/2 ");
    expect(calls[1]?.[3]).not.toContain("888999");
  });
});
