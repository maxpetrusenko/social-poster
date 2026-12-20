import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { NextRequest } from "next/server";
import { afterEach, describe, expect, it, vi } from "vitest";

import {
  applyQuoteUrl,
  normalizePostPublishMetadata,
  normalizeQuoteStatusUrl,
  resolvePlatformQuoteUrl,
  validateQuoteUrlOverrides,
} from "@/lib/post-publish-metadata";

const tenant = {
  user: { id: "user-1", email: "max@example.com" },
  currentWorkspace: { id: "workspace", name: "Workspace" },
};

const publishPlatformTargets = vi.fn();

vi.mock("server-only", () => ({}));
vi.mock("@/lib/api-authorization", () => ({
  requireApiWorkspaceEditor: vi.fn(async () => tenant),
  requireApiWorkspaceManagerRead: vi.fn(async () => tenant),
  requireApiWorkspacePublisher: vi.fn(async () => tenant),
}));
vi.mock("@/lib/audit", () => ({ recordTenantAuditEvent: vi.fn(async () => undefined) }));
vi.mock("@/lib/notifications/send", () => ({ sendNotificationEmail: vi.fn(async () => undefined) }));
vi.mock("@/lib/usage", () => ({ trackUsage: vi.fn(async () => undefined) }));
vi.mock("@/lib/x-post-gate/publish-guard", () => ({
  guardXSchedule: vi.fn(async () => ({ ok: true, warnings: [] })),
  platformCaptionOverrides: () => ({}),
}));
vi.mock("@/lib/pipeline/publish-service", () => ({ publishPlatformTargets }));

let tempDir: string | null = null;

afterEach(() => {
  vi.unstubAllEnvs();
  vi.resetModules();
  publishPlatformTargets.mockReset();
  if (tempDir) {
    fs.rmSync(tempDir, { recursive: true, force: true });
    tempDir = null;
  }
});

async function setupTempDb() {
  tempDir = fs.mkdtempSync(path.join(os.tmpdir(), "social-poster-quote-"));
  vi.stubEnv("DATABASE_URL", path.join(tempDir, "test.db"));
  vi.resetModules();

  const { sqlite } = await import("@/db");
  const nowSeconds = Math.floor(Date.now() / 1000);
  sqlite
    .prepare(
      `INSERT INTO organizations (id, name, slug, default_timezone, created_at, updated_at)
       VALUES (?, ?, ?, ?, ?, ?)`
    )
    .run("org", "Org", "org", "America/New_York", nowSeconds, nowSeconds);
  sqlite
    .prepare(
      `INSERT INTO workspaces (id, organization_id, name, slug, timezone, created_at, updated_at)
       VALUES (?, ?, ?, ?, ?, ?, ?)`
    )
    .run("workspace", "org", "Workspace", "workspace", "America/New_York", nowSeconds, nowSeconds);
  sqlite
    .prepare(
      `INSERT INTO platforms (id, workspace_id, name, type, account_id, provider, enabled, created_at, updated_at)
       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)`
    )
    .run("x-1", "workspace", "X Main", "twitter", "acct-1", "bird", 1, nowSeconds, nowSeconds);
  return { sqlite, nowSeconds };
}

function makeJsonRequest(url: string, body: unknown) {
  return new NextRequest(url, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(body),
  });
}

describe("post publish metadata quoteUrl helpers", () => {
  it("trims top-level and override quoteUrl values and resolves precedence", () => {
    const metadata = normalizePostPublishMetadata({
      quoteUrl: "  https://x.com/top/status/111  ",
      platformOverrides: {
        "x-1": { caption: "Custom", quoteUrl: "  https://x.com/byid/status/222  " },
        twitter: { quoteUrl: "  https://twitter.com/bytype/status/333  " },
        blank: { quoteUrl: "   " },
      },
    });

    expect(metadata.quoteUrl).toBe("https://x.com/top/status/111");
    expect(metadata.platformOverrides.blank).toEqual({});
    expect(resolvePlatformQuoteUrl(metadata, { id: "x-1", type: "twitter" })).toBe(
      "https://x.com/byid/status/222"
    );
    expect(resolvePlatformQuoteUrl(metadata, { id: "x-2", type: "twitter" })).toBe(
      "https://twitter.com/bytype/status/333"
    );
    expect(resolvePlatformQuoteUrl(metadata, { id: "x-3", type: "x" })).toBe(
      "https://x.com/top/status/111"
    );
    expect(
      resolvePlatformQuoteUrl(normalizePostPublishMetadata({}), { id: "x-3", type: "x" })
    ).toBeUndefined();
  });

  it("normalizes valid status URLs and rejects invalid or unsupported article URLs", () => {
    expect(
      normalizeQuoteStatusUrl("https://mobile.twitter.com/alice/status/42/?s=20#top")
    ).toBe("https://twitter.com/alice/status/42");
    expect(applyQuoteUrl("Take", "https://x.com/alice/status/42?s=20")).toBe(
      "Take\nhttps://x.com/alice/status/42"
    );
    expect(
      applyQuoteUrl("Take https://twitter.com/alice/status/42", "https://x.com/alice/status/42")
    ).toBe("Take https://twitter.com/alice/status/42");

    // /articles/<id> is rejected to stay aligned with bird-publisher.ts.
    expect(() => normalizeQuoteStatusUrl("https://x.com/alice/articles/42")).toThrow(
      /Invalid quoteUrl/
    );
    expect(validateQuoteUrlOverrides({ quoteUrl: 123 })).toMatchObject({ ok: false });
    expect(
      validateQuoteUrlOverrides({
        quoteUrl: "https://x.com/alice/status/10/?s=1",
        platformOverrides: {
          "x-1": { caption: "hi", quoteUrl: "https://twitter.com/bob/status/20/" },
          "x-2": { caption: "clear", quoteUrl: "   " },
        },
      })
    ).toEqual({
      ok: true,
      quoteUrl: "https://x.com/alice/status/10",
      platformOverrides: {
        "x-1": { caption: "hi", quoteUrl: "https://twitter.com/bob/status/20" },
        "x-2": { caption: "clear" },
      },
    });
  });
});

describe("quoteUrl API routes and scheduled publishing", () => {
  it("persists normalized quoteUrl on create/update, preserves or clears it, and rejects invalid URLs", async () => {
    const { sqlite } = await setupTempDb();
    const { POST: createPost } = await import("@/app/api/posts/route");
    const { POST: updatePost } = await import("@/app/api/posts/[id]/route");

    const badCreate = await createPost(
      makeJsonRequest("http://localhost/api/posts", {
        content: "Hello",
        platformIds: ["x-1"],
        quoteUrl: "https://example.com/not-x",
      })
    );
    expect(badCreate.status).toBe(400);
    expect(sqlite.prepare("SELECT COUNT(*) AS count FROM posts").get()).toEqual({ count: 0 });

    const badOverrideCreate = await createPost(
      makeJsonRequest("http://localhost/api/posts", {
        content: "Hello",
        platformIds: ["x-1"],
        platformOverrides: { "x-1": { quoteUrl: "https://x.com/alice/articles/123" } },
      })
    );
    expect(badOverrideCreate.status).toBe(400);
    expect(sqlite.prepare("SELECT COUNT(*) AS count FROM posts").get()).toEqual({ count: 0 });

    const created = await createPost(
      makeJsonRequest("http://localhost/api/posts", {
        content: "My take",
        platformIds: ["x-1"],
        quoteUrl: "https://x.com/alice/status/100/?s=20",
        platformOverrides: {
          "x-1": { caption: "Override take", quoteUrl: "https://twitter.com/bob/status/200/" },
        },
      })
    );
    expect(created.status).toBe(201);
    const { id } = (await created.json()) as { id: string };
    const stored = sqlite.prepare("SELECT metadata FROM posts WHERE id = ?").get(id) as {
      metadata: string;
    };
    expect(JSON.parse(stored.metadata)).toMatchObject({
      quoteUrl: "https://x.com/alice/status/100",
      platformOverrides: {
        "x-1": { caption: "Override take", quoteUrl: "https://twitter.com/bob/status/200" },
      },
    });

    const badUpdate = await updatePost(
      makeJsonRequest(`http://localhost/api/posts/${id}`, {
        content: "My take",
        quoteUrl: "http://x.com/alice/status/100",
      }),
      { params: Promise.resolve({ id }) }
    );
    expect(badUpdate.status).toBe(400);

    // Omitting quoteUrl preserves top-level quoteUrl.
    const preserved = await updatePost(
      makeJsonRequest(`http://localhost/api/posts/${id}`, { content: "Edited take" }),
      { params: Promise.resolve({ id }) }
    );
    expect(preserved.status).toBe(200);
    const afterPreserve = sqlite.prepare("SELECT metadata FROM posts WHERE id = ?").get(id) as {
      metadata: string;
    };
    expect(JSON.parse(afterPreserve.metadata).quoteUrl).toBe("https://x.com/alice/status/100");

    // Passing empty string clears top-level quoteUrl.
    const cleared = await updatePost(
      makeJsonRequest(`http://localhost/api/posts/${id}`, { content: "Edited take", quoteUrl: "  " }),
      { params: Promise.resolve({ id }) }
    );
    expect(cleared.status).toBe(200);
    const afterClear = sqlite.prepare("SELECT metadata FROM posts WHERE id = ?").get(id) as {
      metadata: string;
    };
    expect(JSON.parse(afterClear.metadata)).not.toHaveProperty("quoteUrl");

    sqlite.close();
  });

  it("forwards resolved quoteUrl in manual publish and blocks invalid stored quoteUrl", async () => {
    const { sqlite, nowSeconds } = await setupTempDb();
    const { POST: publishPost } = await import("@/app/api/posts/[id]/publish/route");
    publishPlatformTargets.mockResolvedValueOnce({
      outcomes: [
        {
          platform: "twitter",
          provider: "bird",
          accountId: "acct-1",
          success: true,
          classification: "success",
          postId: "555",
          postUrl: "https://x.com/u/status/555",
        },
      ],
      published: ["twitter"],
      errors: [],
    });

    const insertPost = (id: string, metadata: Record<string, unknown>) => {
      sqlite
        .prepare(
          `INSERT INTO posts (id, workspace_id, content, content_type, status, metadata, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)`
        )
        .run(id, "workspace", "Quote take", "text", "draft", JSON.stringify(metadata), nowSeconds, nowSeconds);
      sqlite
        .prepare(
          `INSERT INTO post_targets (id, post_id, platform_id, status, created_at)
           VALUES (?, ?, ?, ?, ?)`
        )
        .run(`t-${id}`, id, "x-1", "pending", nowSeconds);
    };

    insertPost("p-valid", {
      quoteUrl: "https://x.com/top/status/1",
      platformOverrides: { "x-1": { quoteUrl: "https://x.com/override/status/2/?s=20" } },
    });
    const okRes = await publishPost(makeJsonRequest("http://localhost/api/posts/p-valid/publish", {}), {
      params: Promise.resolve({ id: "p-valid" }),
    });
    expect(okRes.status).toBe(200);
    expect(publishPlatformTargets).toHaveBeenCalledWith([
      expect.objectContaining({ quoteUrl: "https://x.com/override/status/2" }),
    ]);

    publishPlatformTargets.mockClear();
    insertPost("p-bad", { quoteUrl: "https://example.com/bad" });
    const badRes = await publishPost(makeJsonRequest("http://localhost/api/posts/p-bad/publish", {}), {
      params: Promise.resolve({ id: "p-bad" }),
    });
    const badJson = (await badRes.json()) as {
      success: boolean;
      steps: Array<{ output: { classification: string; error: string } }>;
    };
    expect(badJson.success).toBe(false);
    expect(badJson.steps[0]?.output.classification).toBe("validation_error");
    expect(badJson.steps[0]?.output.error).toMatch(/Invalid quoteUrl/);
    expect(publishPlatformTargets).not.toHaveBeenCalled();

    sqlite.close();
  });

  it("forwards resolved quoteUrl in scheduled publishing and fails invalid stored quoteUrl", async () => {
    const { sqlite, nowSeconds } = await setupTempDb();
    const { processDueScheduledPosts } = await import("@/lib/pipeline/scheduled-post-publisher");
    publishPlatformTargets.mockResolvedValueOnce({
      outcomes: [
        {
          platform: "twitter",
          provider: "bird",
          accountId: "acct-1",
          success: true,
          classification: "success",
          postId: "777",
          postUrl: "https://x.com/u/status/777",
        },
      ],
      published: ["twitter"],
      errors: [],
    });

    const insertScheduled = (id: string, metadata: Record<string, unknown>, dueAt: number) => {
      sqlite
        .prepare(
          `INSERT INTO posts (id, workspace_id, content, content_type, status, scheduled_at, metadata, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)`
        )
        .run(
          id,
          "workspace",
          "Scheduled quote",
          "text",
          "scheduled",
          dueAt,
          JSON.stringify(metadata),
          nowSeconds,
          nowSeconds
        );
      sqlite
        .prepare(
          `INSERT INTO post_targets (id, post_id, platform_id, status, created_at)
           VALUES (?, ?, ?, ?, ?)`
        )
        .run(`t-${id}`, id, "x-1", "pending", nowSeconds);
    };

    insertScheduled("s-valid", { quoteUrl: "https://x.com/alice/status/321/?s=20" }, nowSeconds - 120);
    insertScheduled("s-bad", { quoteUrl: "https://example.com/bad" }, nowSeconds - 60);

    const summary = await processDueScheduledPosts({ now: new Date(), limit: 5 });
    expect(summary.processed).toBe(2);
    expect(publishPlatformTargets).toHaveBeenCalledTimes(1);
    expect(publishPlatformTargets).toHaveBeenCalledWith([
      expect.objectContaining({ quoteUrl: "https://x.com/alice/status/321" }),
    ]);
    expect(
      sqlite.prepare("SELECT status, error FROM post_targets WHERE post_id = ?").get("s-bad")
    ).toMatchObject({
      status: "failed",
      error: expect.stringMatching(/Invalid quoteUrl/),
    });

    sqlite.close();
  });
});
