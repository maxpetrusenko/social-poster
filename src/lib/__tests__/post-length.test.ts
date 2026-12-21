import { describe, expect, it } from "vitest";
import {
  PLATFORM_LIMITS,
  TOOL_TITLE,
  postLength,
  remaining,
} from "@/lib/seo/post-length";
import { variantMetaContent } from "@/lib/seo-flags";

describe("seo_h012 post length checker", () => {
  it("counts emoji and accents once", () => {
    expect(postLength("threads", "café 👍🏽")).toBe(6);
  });
  it("counts every X link as 23 characters", () => {
    expect(postLength("x", "see https://example.com/a/very/long/path?x=1")).toBe(4 + 23);
    expect(postLength("threads", "https://a.co")).toBe(12);
  });
  it("reports remaining room per platform", () => {
    const x = PLATFORM_LIMITS.find((p) => p.id === "x")!;
    expect(remaining(x, "a".repeat(281))).toBe(-1);
    expect(remaining(x, "")).toBe(280);
  });
  it("keeps the title within 60 chars with the brand last", () => {
    expect(TOOL_TITLE.length).toBeLessThanOrEqual(60);
    expect(TOOL_TITLE.endsWith("SMM Agent")).toBe(true);
  });
  it("reports h012 as a site flag", () => {
    expect(variantMetaContent("/tools/post-length-checker")).toMatch(/h012=s/);
  });
});
