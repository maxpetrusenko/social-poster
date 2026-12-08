import { beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  publishToBird: vi.fn(),
  publishToLate: vi.fn(),
  guard: vi.fn(),
}));

vi.mock("@/db", () => ({ db: { select: vi.fn() } }));
vi.mock("@/lib/providers/native-publisher", () => ({
  publishViaNativeProvider: vi.fn(),
  shouldPublishViaNativeProvider: () => false,
}));
vi.mock("@/lib/pipeline/publisher", () => ({ publishToLate: mocks.publishToLate }));
vi.mock("@/lib/pipeline/bird-publisher", () => ({ publishToBird: mocks.publishToBird }));
vi.mock("@/lib/platform-capabilities", () => ({
  getPlatformCapabilities: () => ({}),
  getCapabilityFailureReason: () => null,
}));
vi.mock("@/lib/x-post-gate/publish-guard", () => ({ guardXOriginalForPublish: mocks.guard }));

import { publishPlatformTargets } from "@/lib/pipeline/publish-service";

type Platform = Parameters<typeof publishPlatformTargets>[0][number]["platform"];
const xPlatform = { id: "x1", type: "twitter", provider: "bird", accountId: "acc", enabled: true, config: {} } as unknown as Platform;
const liPlatform = { id: "l1", type: "linkedin", provider: "zernio", accountId: "acc", enabled: true, config: {} } as unknown as Platform;

describe("publishPlatformTargets x-post-gate wiring", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.publishToBird.mockResolvedValue({ platform: "twitter", provider: "bird", accountId: "acc", success: true, classification: "success" });
    mocks.publishToLate.mockResolvedValue([{ platform: "linkedin", provider: "late", accountId: "acc", success: true, classification: "success" }]);
  });

  it("blocks an X post the gate rejects and never calls bird", async () => {
    mocks.guard.mockResolvedValue({ ok: false, error: "x-post-gate blocked: original_min_gap (90 min)" });
    const summary = await publishPlatformTargets([{ platform: xPlatform, content: "hello there", postId: "p1" }]);
    expect(mocks.publishToBird).not.toHaveBeenCalled();
    expect(summary.outcomes[0]).toMatchObject({ success: false, classification: "validation_error" });
    expect(summary.errors[0].error).toContain("x-post-gate blocked");
    expect(mocks.guard).toHaveBeenCalledWith({ text: "hello there", media: false, postId: "p1", platform: xPlatform, scheduledAt: undefined });
  });

  it("publishes when the gate passes and marks the bird call as already gated", async () => {
    mocks.guard.mockResolvedValue({ ok: true, warnings: [] });
    const summary = await publishPlatformTargets([{ platform: xPlatform, content: "hello there" }]);
    expect(summary.published).toEqual(["twitter"]);
    expect(mocks.publishToBird).toHaveBeenCalledWith(expect.objectContaining({ gateChecked: true }));
  });

  it("does not gate non-X platforms", async () => {
    await publishPlatformTargets([{ platform: liPlatform, content: "hello there" }]);
    expect(mocks.guard).not.toHaveBeenCalled();
  });
});
