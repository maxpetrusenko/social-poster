import { existsSync, readFileSync } from "node:fs";
import path from "node:path";
import { beforeEach, describe, expect, it, vi } from "vitest";

// Rules that used to be prose in AGENTS.md.
const ROOT = path.resolve(__dirname, "../../..");

const state = vi.hoisted(() => ({ session: null as unknown, host: "app.example.test" }));
class Redirected extends Error {
  constructor(public to: string) {
    super(`redirect:${to}`);
  }
}
vi.mock("next/navigation", () => ({
  redirect: (to: string) => {
    throw new Redirected(to);
  },
}));
vi.mock("next/headers", () => ({ headers: async () => new Headers({ host: state.host }) }));
vi.mock("@/lib/auth", () => ({ getSession: async () => state.session }));
const stub = vi.hoisted(() => () => null);
vi.mock("@/components/landing/nav", () => ({ LandingNav: stub, HeroSection: stub, WhoIsThisFor: stub, HowItWorks: stub, FeaturesGrid: stub, CtaSection: stub, HonestReviews: stub, SmmAgentHome: stub }));
vi.mock("@/components/landing/hero", () => ({ LandingNav: stub, HeroSection: stub, WhoIsThisFor: stub, HowItWorks: stub, FeaturesGrid: stub, CtaSection: stub, HonestReviews: stub, SmmAgentHome: stub }));
vi.mock("@/components/landing/who-is-this-for", () => ({ LandingNav: stub, HeroSection: stub, WhoIsThisFor: stub, HowItWorks: stub, FeaturesGrid: stub, CtaSection: stub, HonestReviews: stub, SmmAgentHome: stub }));
vi.mock("@/components/landing/how-it-works", () => ({ LandingNav: stub, HeroSection: stub, WhoIsThisFor: stub, HowItWorks: stub, FeaturesGrid: stub, CtaSection: stub, HonestReviews: stub, SmmAgentHome: stub }));
vi.mock("@/components/landing/features", () => ({ LandingNav: stub, HeroSection: stub, WhoIsThisFor: stub, HowItWorks: stub, FeaturesGrid: stub, CtaSection: stub, HonestReviews: stub, SmmAgentHome: stub }));
vi.mock("@/components/landing/cta-section", () => ({ LandingNav: stub, HeroSection: stub, WhoIsThisFor: stub, HowItWorks: stub, FeaturesGrid: stub, CtaSection: stub, HonestReviews: stub, SmmAgentHome: stub }));
vi.mock("@/components/landing/honest-reviews", () => ({ LandingNav: stub, HeroSection: stub, WhoIsThisFor: stub, HowItWorks: stub, FeaturesGrid: stub, CtaSection: stub, HonestReviews: stub, SmmAgentHome: stub }));
vi.mock("@/components/landing/smm-home", () => ({ LandingNav: stub, HeroSection: stub, WhoIsThisFor: stub, HowItWorks: stub, FeaturesGrid: stub, CtaSection: stub, HonestReviews: stub, SmmAgentHome: stub }));

describe("agent rules", () => {
  beforeEach(() => {
    state.host = "app.example.test";
  });

  it("dashboard first: a signed-in visitor to / is sent to /dashboard, an anonymous one to /login", async () => {
    const { default: HomePage } = await import("@/app/page");
    state.session = { user: { id: "u1" } };
    await expect(HomePage()).rejects.toMatchObject({ to: "/dashboard" });
    state.session = null;
    await expect(HomePage()).rejects.toMatchObject({ to: "/login" });
  });

  it("status doc exists and carries a valid Last updated date", () => {
    const file = path.join(ROOT, "docs/tasks.md");
    expect(existsSync(file)).toBe(true);
    const match = readFileSync(file, "utf8").match(/^Last updated: (\d{4}-\d{2}-\d{2})/m);
    expect(match).not.toBeNull();
    expect(Number.isNaN(Date.parse(match![1]))).toBe(false);
    expect(Date.parse(match![1])).toBeLessThanOrEqual(Date.now() + 864e5);
  });
});
