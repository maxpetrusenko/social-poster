import { beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({ checkXPost: vi.fn() }));
vi.mock("@/db", () => ({ db: { select: vi.fn(), all: vi.fn() } }));
vi.mock("./smm-history", () => ({ checkXPost: mocks.checkXPost }));

import { guardXOriginalForPublish, guardXSelfReplyForPublish, platformCaptionOverrides } from "./publish-guard";

const block = {
  verdict: "block",
  failures: [{ rule_id: "original_min_gap", detail: "90.0 min from a published original" }],
  warnings: [],
};

describe("publish guard modes", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    delete process.env.X_POST_GATE_MODE;
  });

  it("enforce (default) returns the failure text on block and passes on pass", async () => {
    mocks.checkXPost.mockResolvedValueOnce(block);
    const blocked = await guardXOriginalForPublish({ text: "hello world again" });
    expect(blocked).toEqual({ ok: false, error: expect.stringContaining("original_min_gap") });

    mocks.checkXPost.mockResolvedValueOnce({ verdict: "pass", failures: [], warnings: [{ rule_id: "original_links", detail: "2 external links" }] });
    expect(await guardXOriginalForPublish({ text: "hello world again" })).toEqual({ ok: true, warnings: ["original_links: 2 external links"] });
  });

  it("fails open with a loud error and a gate_error warning when the gate itself throws", async () => {
    const err = vi.spyOn(console, "error").mockImplementation(() => {});
    mocks.checkXPost.mockRejectedValueOnce(new Error("db locked"));
    const result = await guardXOriginalForPublish({ text: "x" });
    expect(result).toEqual({ ok: true, warnings: ["gate_error: x-post-gate error: db locked"] });
    expect(err).toHaveBeenCalledWith(expect.stringContaining("db locked"));
    err.mockRestore();
  });

  it("passes the target account and a scheduled slot through, never inferring slot approval", async () => {
    mocks.checkXPost.mockResolvedValue({ verdict: "pass", failures: [], warnings: [] });
    const slot = new Date("2026-12-07T19:00:00Z");
    await guardXOriginalForPublish({
      text: "x",
      postId: "p1",
      scheduledAt: slot,
      platform: { id: "pl1", workspaceId: "w1", accountId: "a1", handle: "@petrusenko_max" },
    });
    expect(mocks.checkXPost).toHaveBeenLastCalledWith(
      expect.objectContaining({
        account: { workspaceId: "w1", platformId: "pl1", accountId: "a1", handle: "@petrusenko_max" },
        scheduledAt: slot.toISOString(),
      })
    );
    await guardXOriginalForPublish({ text: "x" });
    expect(mocks.checkXPost).toHaveBeenLastCalledWith(expect.objectContaining({ scheduledAt: null }));
  });

  it("#1 does not set slotApproved from scheduledAt alone", async () => {
    mocks.checkXPost.mockResolvedValue({ verdict: "pass", failures: [], warnings: [] });
    await guardXOriginalForPublish({ text: "x", scheduledAt: new Date("2026-12-08T19:00:00Z") });
    expect(mocks.checkXPost.mock.calls.at(-1)?.[0].slotApproved).toBeUndefined();
  });

  it("#5 logs every gate_error warning loudly while failing open", async () => {
    const err = vi.spyOn(console, "error").mockImplementation(() => {});
    mocks.checkXPost.mockResolvedValueOnce({ verdict: "pass", failures: [], warnings: [{ rule_id: "gate_error", detail: "rule r1: bad regex, skipped" }] });
    expect((await guardXOriginalForPublish({ text: "x" })).ok).toBe(true);
    expect(err).toHaveBeenCalledWith(expect.stringContaining("bad regex"));
    err.mockRestore();
  });

  it("#6 self-replies run as kind reply with selfReply set", async () => {
    mocks.checkXPost.mockResolvedValue({ verdict: "pass", failures: [], warnings: [] });
    await guardXSelfReplyForPublish({ text: "https://example.com", platform: { id: "p", handle: "@petrusenko_max" } });
    expect(mocks.checkXPost).toHaveBeenLastCalledWith(expect.objectContaining({ kind: "reply", selfReply: true, phase: "publish" }));
  });

  it("#8 platformCaptionOverrides keeps only non-empty string captions", () => {
    expect(platformCaptionOverrides({ a: { caption: " hi " }, b: { caption: "" }, c: {}, d: null })).toEqual({ a: "hi" });
    expect(platformCaptionOverrides(null)).toEqual({});
  });

  it("warn mode never blocks and off mode skips the check", async () => {
    process.env.X_POST_GATE_MODE = "warn";
    mocks.checkXPost.mockResolvedValueOnce(block);
    expect((await guardXOriginalForPublish({ text: "x" })).ok).toBe(true);
    process.env.X_POST_GATE_MODE = "off";
    expect((await guardXOriginalForPublish({ text: "x" })).ok).toBe(true);
    expect(mocks.checkXPost).toHaveBeenCalledTimes(1);
  });
});
