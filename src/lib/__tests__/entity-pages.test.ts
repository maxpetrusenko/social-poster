import { describe, expect, it } from "vitest";
import { BRAND, FACTS, HELP_ITEMS, buildFounderJsonLd, buildHelpJsonLd } from "../seo/entity-pages";
import { variantMetaContent } from "../seo-flags";

describe("entity pages (seo_h020)", () => {
  it("uses one brand name everywhere", () => {
    const all = JSON.stringify([FACTS, HELP_ITEMS]);
    expect(all).toContain(BRAND.name);
    expect(all).not.toMatch(/SMMAgent|Smm Agent/);
  });
  it("founder JSON-LD has a Person", () => {
    const g = buildFounderJsonLd()["@graph"];
    expect(g[0]["@type"]).toBe("Person");
  });
  it("help JSON-LD mirrors visible answers", () => {
    expect(buildHelpJsonLd().mainEntity).toHaveLength(HELP_ITEMS.length);
  });
  it("meta shows h020 as a site flag", () => {
    expect(variantMetaContent("/facts")).toContain("h020=s");
  });
});
