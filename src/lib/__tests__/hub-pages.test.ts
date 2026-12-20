import { describe, expect, it } from "vitest";
import { BUYER_PAGES } from "@/lib/seo/buyer-pages";
import { SERVICE_PAGES, HUB_TITLE, getRelatedBuyerPages } from "@/lib/seo/hub-pages";
import { variantMetaContent } from "@/lib/seo-flags";

describe("seo_h007 hub pages", () => {
  it("has unique slugs, titles <= 60 chars with brand last, keyword in H1 and intro", () => {
    expect(new Set(SERVICE_PAGES.map((p) => p.slug)).size).toBe(SERVICE_PAGES.length);
    for (const p of [...SERVICE_PAGES, { title: HUB_TITLE, h1: "", intro: "" }]) {
      expect(p.title.length).toBeLessThanOrEqual(60);
      expect(p.title.endsWith("SMM Agent")).toBe(true);
    }
    for (const p of SERVICE_PAGES) {
      expect(p.intro.toLowerCase()).toContain(p.h1.toLowerCase());
    }
  });
  it("only links to buyer pages that exist, and every buyer page is reachable", () => {
    const all = new Set(BUYER_PAGES.map((b) => b.slug));
    for (const s of SERVICE_PAGES) {
      expect(getRelatedBuyerPages(s).length).toBe(s.buyerSlugs.length);
      s.buyerSlugs.forEach((slug) => expect(all.has(slug)).toBe(true));
    }
  });
  it("gives every service page an audience for its answer-first line", () => {
    for (const p of SERVICE_PAGES) expect(p.audience.length).toBeGreaterThan(10);
  });
  it("reports h007 as a site flag", () => {
    expect(variantMetaContent("/services")).toMatch(/h007=s/);
  });
});
