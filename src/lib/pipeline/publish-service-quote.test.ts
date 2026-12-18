import { beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  guard: vi.fn(),
  bird: vi.fn(),
  native: vi.fn(),
  rows: [] as unknown[],
}));

vi.mock("@/db", () => {
  const chain: Record<string, unknown> = {};
  chain.from = () => chain;
  chain.where = () => Promise.resolve(mocks.rows);
  return { db: { select: () => chain } };
});
vi.mock("@/db/schema", () => ({ platforms: {} }));
vi.mock("drizzle-orm", () => ({ and: () => null, eq: () => null }));
vi.mock("@/lib/x-post-gate/publish-guard", () => ({ guardXOriginalForPublish: mocks.guard }));
vi.mock("./bird-publisher", () => ({ publishToBird: mocks.bird }));
vi.mock("./publisher", () => ({ publishToLate: vi.fn() }));
vi.mock("@/lib/providers/native-publisher", () => ({
  shouldPublishViaNativeProvider: (p: { provider: string }) => p.provider === "direct",
  publishViaNativeProvider: mocks.native,
}));
vi.mock("@/lib/platform-auth-status", () => ({
  clearPlatformAuthFailure: vi.fn(),
  recordAuthFailureFromError: vi.fn(),
}));
vi.mock("@/lib/platform-connection-state", () => ({ readConnectionIssue: () => null }));
vi.mock("@/lib/connection-config", () => ({
  readStoredConnectionConfig: (cfg?: Record<string, unknown> | null) => ({
    enableDirectFallbackForPublishing: Boolean(
      (cfg?.credentials as Record<string, unknown> | undefined)?.enableDirectFallbackForPublishing
    ),
  }),
}));
vi.mock("@/lib/platform-capabilities", () => ({
  getPlatformCapabilities: () => ({}),
  getCapabilityFailureReason: () => null,
}));

import { publishPlatformTargets } from "./publish-service";

const row = (over: Record<string, unknown>) =>
  ({ type: "twitter", workspaceId: "w1", enabled: true, accountId: null, config: {}, ...over }) as never;

describe("publishPlatformTargets quoteUrl threading", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.rows = [];
    mocks.guard.mockResolvedValue({ ok: true, warnings: [] });
    mocks.bird.mockResolvedValue({
      platform: "twitter",
      provider: "bird",
      accountId: null,
      success: true,
      classification: "success",
    });
  });

  it("threads quoteUrl to publishToBird for Bird targets", async () => {
    const bird = row({ id: "b1", provider: "bird", handle: "@u" });
    await publishPlatformTargets([
      {
        platform: bird,
        content: "Comment",
        quoteUrl: "https://x.com/alice/status/12345",
      },
    ]);

    expect(mocks.bird).toHaveBeenCalledWith(
      expect.objectContaining({
        platform: bird,
        content: "Comment",
        quoteUrl: "https://x.com/alice/status/12345",
      })
    );
  });

  it("preserves quoteUrl on text-only Bird retry after a media fetch failure", async () => {
    const bird = row({ id: "b1", provider: "bird", handle: "@u" });
    mocks.bird
      .mockResolvedValueOnce({
        platform: "twitter",
        provider: "bird",
        accountId: null,
        success: false,
        classification: "provider_error",
        error: "Failed to fetch media: 404",
      })
      .mockResolvedValueOnce({
        platform: "twitter",
        provider: "bird",
        accountId: null,
        success: true,
        classification: "success",
      });

    const summary = await publishPlatformTargets([
      {
        platform: bird,
        content: "Comment",
        mediaUrls: ["https://cdn.example.com/missing.jpg"],
        quoteUrl: "https://x.com/alice/status/12345",
      },
    ]);

    expect(summary.outcomes[0]?.success).toBe(true);
    expect(mocks.bird).toHaveBeenNthCalledWith(
      2,
      expect.objectContaining({
        content: "Comment",
        quoteUrl: "https://x.com/alice/status/12345",
      })
    );
  });

  it("does not fall back to Direct X when Bird returns a quoteUrl validation_error", async () => {
    const bird = row({
      id: "b1",
      provider: "bird",
      handle: "@u",
      config: { credentials: { enableDirectFallbackForPublishing: true } },
    });
    mocks.rows = [row({ id: "d1", provider: "direct", handle: "@u" })];
    mocks.bird.mockResolvedValueOnce({
      platform: "twitter",
      provider: "bird",
      accountId: null,
      success: false,
      classification: "validation_error",
      error: "Invalid quoteUrl",
    });

    const summary = await publishPlatformTargets([
      { platform: bird, content: "Comment", quoteUrl: "https://example.com/bad" },
    ]);

    expect(summary.outcomes[0]?.success).toBe(false);
    expect(summary.outcomes[0]?.classification).toBe("validation_error");
    expect(mocks.native).not.toHaveBeenCalled();
  });

  it("omits quoteUrl property when callers do not pass one", async () => {
    const bird = row({ id: "b1", provider: "bird", handle: "@u" });
    await publishPlatformTargets([{ platform: bird, content: "Plain post" }]);
    expect(mocks.bird.mock.calls[0]?.[0]).not.toHaveProperty("quoteUrl");
  });
});
