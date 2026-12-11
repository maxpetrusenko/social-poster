import { describe, expect, it } from "vitest";
import { buildSiteJsonLd } from "@/lib/site/brand-json-ld";

describe("buildSiteJsonLd sameAs", () => {
  it("links the Organization to the GitHub repo the site already links", () => {
    const graph = buildSiteJsonLd("smmagent.app");
    const org = graph?.["@graph"].find((n) => n["@type"] === "Organization");
    expect(org?.sameAs).toEqual(["https://github.com/maxpetrusenko/social-poster"]);
    const names = graph?.["@graph"].map((n) => n.name).filter(Boolean);
    expect(new Set(names)).toEqual(new Set(["SMM Agent"]));
  });
});
