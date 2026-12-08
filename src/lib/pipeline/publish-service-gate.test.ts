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
vi.mock("@/lib/connection-config", () => ({ readStoredConnectionConfig: () => ({}) }));
vi.mock("@/lib/platform-capabilities", () => ({
  getPlatformCapabilities: () => ({}),
  getCapabilityFailureReason: () => null,
}));

import { publishPlatformTargets } from "./publish-service";

const row = (over: Record<string, unknown>) =>
  ({ type: "twitter", workspaceId: "w1", enabled: true, accountId: null, config: {}, ...over }) as never;

describe("publishPlatformTargets gates the executing X account", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.guard.mockResolvedValue({ ok: true, warnings: [] });
    mocks.bird.mockResolvedValue({ platform: "twitter", provider: "bird", success: true, classification: "success" });
  });

  it("#2 a direct target redirected to Bird is gated as the Bird platform, and as itself", async () => {
    const direct = row({ id: "d1", provider: "direct", handle: "@other" });
    const bird = row({ id: "b1", provider: "bird", handle: "@petrusenko_max" });
    mocks.rows = [bird];
    await publishPlatformTargets([{ platform: direct, content: "hello there friend" }]);
    const gated = mocks.guard.mock.calls.map((c) => c[0].platform.id);
    expect(gated).toEqual(["b1", "d1"]);
    expect(mocks.bird).toHaveBeenCalledWith(expect.objectContaining({ gateChecked: true, platform: bird }));
  });

  it("#2 a block on the Bird primary stops the publish", async () => {
    const direct = row({ id: "d1", provider: "direct", handle: "@other" });
    mocks.rows = [row({ id: "b1", provider: "bird", handle: "@petrusenko_max" })];
    mocks.guard.mockResolvedValueOnce({ ok: false, error: "x-post-gate blocked: exact_duplicate" });
    const summary = await publishPlatformTargets([{ platform: direct, content: "hello there friend" }]);
    expect(summary.outcomes[0].error).toContain("exact_duplicate");
    expect(mocks.bird).not.toHaveBeenCalled();
  });

  it("a Bird target is gated once as itself", async () => {
    const bird = row({ id: "b1", provider: "bird", handle: "@petrusenko_max" });
    await publishPlatformTargets([{ platform: bird, content: "hello there friend" }]);
    expect(mocks.guard).toHaveBeenCalledTimes(1);
    expect(mocks.guard.mock.calls[0][0].platform.id).toBe("b1");
  });
});
