/**
 * seo_h007: a /services hub plus one page per service. The hub links to every
 * service page and every /for buyer page, and the footer links to the hub, so
 * each landing page is two clicks from any page. Copy states only what the
 * product does today (waitlist stage, no pricing, no stats).
 */
import { BUYER_PAGES } from "@/lib/seo/buyer-pages";

export const HUB_PAGES_LASTMOD = "2026-12-20";

export type ServicePage = {
  slug: string;
  name: string;
  title: string; // <= 60 chars incl. brand
  description: string;
  h1: string;
  intro: string;
  /** Who the service is for, one short phrase, drawn from the /for buyer pages. */
  audience: string;
  points: { heading: string; body: string }[];
  /** /for buyer page slugs this service connects to. */
  buyerSlugs: string[];
};

export const HUB_TITLE = "Social Media Services and Use Cases | SMM Agent";
export const HUB_DESCRIPTION =
  "What SMM Agent does: AI post drafting, cross-platform posting, scheduling and an approval queue, plus the use-case pages for agencies, founders, small teams and creators.";
export const HUB_H1 = "SMM Agent services";
export const HUB_INTRO =
  "SMM Agent is an AI social media agent. These are the four things it does today, and the use-case pages that show how different teams use them.";

export const SERVICE_PAGES: ServicePage[] = [
  {
    slug: "ai-post-drafting",
    name: "AI post drafting",
    title: "AI Social Media Post Drafting | SMM Agent",
    description:
      "AI social media post drafting from your own notes, changelogs and articles, written in your brand voice. Join the SMM Agent waitlist.",
    h1: "AI social media post drafting",
    intro:
      "SMM Agent handles AI social media post drafting: it turns your notes, releases and articles into first drafts in your brand voice.",
    audience:
      "founders and small teams that have notes, releases or articles but no time to write posts from scratch",
    points: [
      { heading: "Start from your material", body: "Feed it changelogs, notes or articles instead of a blank page." },
      { heading: "Brand voice per account", body: "Each connected brand keeps its own tone, so drafts do not blur together." },
      { heading: "Edit before it ships", body: "Every draft lands in a queue where you can edit, approve or reject it." },
    ],
    buyerSlugs: ["social-media-automation-for-founders", "ai-social-media-manager-for-small-teams"],
  },
  {
    slug: "cross-platform-posting",
    name: "Cross-platform posting",
    title: "Cross-Platform Social Media Posting | SMM Agent",
    description:
      "Cross-platform social media posting: write one idea and get a version shaped for each connected platform. Join the SMM Agent waitlist.",
    h1: "Cross-platform social media posting",
    intro:
      "SMM Agent does cross-platform social media posting by adapting one idea to each connected platform, including X and LinkedIn, instead of pasting it unchanged.",
    audience:
      "creators and agencies that post the same idea to several platforms",
    points: [
      { heading: "One idea, many formats", body: "Length, tone and structure change per platform." },
      { heading: "Review each version", body: "Look at every platform version before it is scheduled." },
      { heading: "Connect what you use", body: "Link only the accounts you post to." },
    ],
    buyerSlugs: ["social-media-cross-posting-tool-for-creators", "social-media-scheduler-for-agencies"],
  },
  {
    slug: "post-scheduling",
    name: "Post scheduling",
    title: "Social Media Post Scheduling Tool | SMM Agent",
    description:
      "Social media post scheduling across connected accounts: posts go out at the slots you set. Join the SMM Agent waitlist.",
    h1: "Social media post scheduling",
    intro:
      "SMM Agent handles social media post scheduling: posts go out at the time slots you set, across the platforms you connect.",
    audience:
      "agencies and small teams that manage posts across several connected accounts",
    points: [
      { heading: "Slots you control", body: "Pick when posts go out for each account." },
      { heading: "Works with approvals", body: "With approvals on, only drafts a person approved enter the schedule." },
      { heading: "One calendar", body: "See what is queued across all connected accounts in one place." },
    ],
    buyerSlugs: ["social-media-scheduler-for-agencies", "ai-social-media-manager-for-small-teams"],
  },
  {
    slug: "approval-workflow",
    name: "Approval workflow",
    title: "Social Media Approval Workflow | SMM Agent",
    description:
      "A social media approval workflow: when approvals are on, drafts wait for sign-off before they publish. Join the SMM Agent waitlist.",
    h1: "Social media approval workflow",
    intro:
      "SMM Agent gives you a social media approval workflow: when approvals are on, drafts wait in a review queue until a person approves them.",
    audience:
      "agencies and small teams that need a person to sign off before anything publishes",
    points: [
      { heading: "Review queue", body: "Pending drafts sit in one list for approve, edit or reject." },
      { heading: "Human sign-off", body: "Publishing follows your approval mode, so you decide how much is automatic." },
      { heading: "Clients and teammates", body: "Agencies and small teams can hold drafts for the right reviewer." },
    ],
    buyerSlugs: ["social-media-scheduler-for-agencies", "ai-social-media-manager-for-small-teams"],
  },
];

export function getServicePage(slug: string): ServicePage | undefined {
  return SERVICE_PAGES.find((p) => p.slug === slug);
}

export function getRelatedBuyerPages(service: ServicePage) {
  return BUYER_PAGES.filter((b) => service.buyerSlugs.includes(b.slug));
}
