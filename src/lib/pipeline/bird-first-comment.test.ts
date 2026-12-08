import { chmodSync, mkdtempSync, readFileSync, writeFileSync } from "node:fs";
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

import { publishToBird } from "./bird-publisher";

// Fake `bird` runner: logs argv, prints a status URL; `reply` can be forced to fail.
function makeRunner(dir: string) {
  const script = path.join(dir, "fake-bird.sh");
  writeFileSync(
    script,
    `#!/bin/sh
echo "$@" >> "${dir}/calls.log"
for a in "$@"; do
  case "$a" in
    tweet) echo "https://x.com/u/status/111"; exit 0;;
    reply)
      if [ "$FAKE_REPLY_FAIL" = "1" ]; then echo "reply failed: rate limit" >&2; exit 1; fi
      echo "https://x.com/u/status/222"; exit 0;;
  esac
done
exit 2
`
  );
  chmodSync(script, 0o755);
  return script;
}

const platform = {
  id: "p1",
  workspaceId: "w1",
  name: "X",
  type: "twitter",
  handle: "@u",
  accountId: null,
  provider: "bird",
  config: { credentials: { useInstalledBirdSession: true } },
  enabled: true,
  createdAt: new Date(),
  updatedAt: new Date(),
} as Parameters<typeof publishToBird>[0]["platform"];

describe("bird first comment (X self-reply)", () => {
  let dir: string;
  beforeEach(() => {
    gate.original.mockResolvedValue({ ok: true, warnings: [] });
    gate.reply.mockResolvedValue({ ok: true, warnings: [] });
    dir = mkdtempSync(path.join(tmpdir(), "bird-fc-"));
    process.env.BIRD_RUNNER = makeRunner(dir);
  });
  afterEach(() => {
    delete process.env.BIRD_RUNNER;
    delete process.env.FAKE_REPLY_FAIL;
    process.env.X_POST_GATE_MODE = "off";
  });

  it("#6 a firstComment blocked by the reply rules is not posted; the original still succeeds", async () => {
    process.env.X_POST_GATE_MODE = "enforce";
    gate.reply.mockResolvedValueOnce({ ok: false, error: "x-post-gate blocked: self_reply_link_only" });
    const result = await publishToBird({ platform, content: "main", firstComment: "https://x.com" });
    expect(result.success).toBe(true);
    expect(result.firstComment).toEqual({ success: false, error: expect.stringContaining("self_reply_link_only") });
    expect(gate.reply).toHaveBeenCalledWith(expect.objectContaining({ text: "https://x.com" }));
    const calls = readFileSync(path.join(dir, "calls.log"), "utf8");
    expect(calls).not.toContain("reply");
  });

  it("replies to the returned tweet url and reports the reply id and url", async () => {
    const result = await publishToBird({ platform, content: "main", firstComment: "the link" });
    expect(result.success).toBe(true);
    expect(result.postId).toBe("111");
    expect(result.firstComment).toEqual({
      success: true,
      id: "222",
      url: "https://x.com/u/status/222",
    });
    const calls = readFileSync(path.join(dir, "calls.log"), "utf8");
    expect(calls).toContain("reply --plain https://x.com/u/status/111 the link");
  });

  it("keeps the main post successful and records the error when the reply fails", async () => {
    process.env.FAKE_REPLY_FAIL = "1";
    const result = await publishToBird({ platform, content: "main", firstComment: "the link" });
    expect(result.success).toBe(true);
    expect(result.postUrl).toBe("https://x.com/u/status/111");
    expect(result.firstComment?.success).toBe(false);
    expect(result.firstComment?.error).toMatch(/rate limit/);
  });

  it("does not reply without a firstComment", async () => {
    const result = await publishToBird({ platform, content: "main" });
    expect(result.success).toBe(true);
    expect(result.firstComment).toBeUndefined();
    expect(readFileSync(path.join(dir, "calls.log"), "utf8")).not.toContain("reply");
  });
});
