import { beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({ checkXPost: vi.fn() }));
vi.mock("@/db", () => ({ db: { select: vi.fn(), all: vi.fn() } }));
vi.mock("./smm-history", () => ({ checkXPost: mocks.checkXPost }));

import { guardXOriginalForPublish } from "./publish-guard";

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

  it("fails closed when the gate itself throws", async () => {
    mocks.checkXPost.mockRejectedValueOnce(new Error("db locked"));
    const result = await guardXOriginalForPublish({ text: "x" });
    expect(result).toEqual({ ok: false, error: "x-post-gate error: db locked" });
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
