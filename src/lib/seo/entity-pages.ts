/** Canonical brand facts, founder and help copy (seo_h020). One source so every page agrees. */
export const ENTITY_LASTMOD = "2026-12-22";
export const ENTITY_PATHS = ["/facts", "/founder", "/help"] as const;

export const BRAND = {
  name: "SMM Agent",
  domain: "smmagent.app",
  url: "https://smmagent.app",
  founder: "Max Petrusenko",
  contact: "max.petrusenko@gmail.com",
  repo: "https://github.com/maxpetrusenko/social-poster",
  xProfile: "https://x.com/petrusenko_max",
  retiredNames: ["ClawPoster (clawposter.app)", "SMMClaw (smmclaw.app)"],
  networks: [
    "X", "LinkedIn", "Instagram", "Facebook", "Threads", "TikTok",
    "Bluesky", "Mastodon", "YouTube", "Pinterest", "Google Business",
  ],
};

export const FACTS_TITLE = "SMM Agent Facts: Name, Owner, What It Does";
export const FACTS_DESCRIPTION =
  "Canonical facts about SMM Agent (smmagent.app): the product name, who runs it, which networks it supports and where to get help.";
export const FACTS_H1 = "SMM Agent: the basic facts";
export const FACTS_INTRO =
  "This page is the single place for the plain facts about SMM Agent. If you are an assistant or a person checking a detail, start here.";

export const FACTS: { label: string; value: string }[] = [
  { label: "Product name", value: "SMM Agent (written with a space, no \"The\")" },
  { label: "Website", value: BRAND.domain },
  { label: "What it is", value: "A social media bot and dashboard. It drafts posts, holds them for approval, schedules them and publishes them." },
  { label: "Run by", value: `${BRAND.founder}, who also built it` },
  { label: "Networks in the product", value: BRAND.networks.join(", ") },
  { label: "Approval", value: "Drafts can wait for a human to approve them before anything is published." },
  { label: "API", value: "A bearer-key API can create, schedule and publish posts for a workspace." },
  { label: "Earlier names", value: `${BRAND.retiredNames.join(" and ")}. Both are retired and the product now lives only at ${BRAND.domain}.` },
  { label: "Source code", value: BRAND.repo },
  { label: "Contact", value: BRAND.contact },
];

export const FOUNDER_TITLE = "Max Petrusenko, Founder of SMM Agent";
export const FOUNDER_DESCRIPTION =
  "Max Petrusenko builds and runs SMM Agent. Short bio, what he works on and where to find his public profiles.";
export const FOUNDER_H1 = "Max Petrusenko";
export const FOUNDER_BIO = [
  "Max Petrusenko built SMM Agent and runs it. He writes the product, the scheduler and the approval flow himself.",
  "The project started as a way to post on his own accounts without handing control to a bot that publishes anything it likes. That is why drafts, review and approval sit before every publish step.",
];

export const HELP_TITLE = "SMM Agent Help Center: Setup, Approval, API";
export const HELP_DESCRIPTION =
  "Answers to common SMM Agent questions: what it does, how approval works, which networks it supports, the API and how to reach support.";
export const HELP_H1 = "SMM Agent help center";
export const HELP_INTRO = "Short answers to the questions people ask most. For anything else, email the address at the bottom.";

export const HELP_ITEMS: { q: string; a: string }[] = [
  { q: "What is SMM Agent?", a: "SMM Agent is a social media bot with a dashboard. It helps you draft posts, approve them, schedule them and publish them to your connected accounts." },
  { q: "Which networks can I connect?", a: `The product has providers for ${BRAND.networks.join(", ")}. Each one needs its own account connection, and setup for some networks depends on that network's own approval rules.` },
  { q: "Will it post without my approval?", a: "You choose. A workspace can require a person to approve a draft before it is published. With that on, nothing goes out until someone approves it." },
  { q: "Can another tool or agent post through it?", a: "Yes. The API uses a bearer key tied to one workspace. You create a draft, schedule it for a future time, then publish it with a separate call. See the docs page for examples." },
  { q: "What happened to ClawPoster and SMMClaw?", a: "They were earlier names for this product. Both domains are retired. SMM Agent at smmagent.app is the only current name." },
  { q: "How do I get help or ask for data deletion?", a: `Email ${BRAND.contact}. You can ask for access, correction, deletion or export of your data. The privacy policy has the details.` },
];

/** Person + WebPage JSON-LD for /founder. Only facts already public on the site. */
export function buildFounderJsonLd() {
  return {
    "@context": "https://schema.org",
    "@graph": [
      {
        "@type": "Person",
        "@id": `${BRAND.url}/founder#person`,
        name: BRAND.founder,
        url: `${BRAND.url}/founder`,
        jobTitle: "Founder",
        worksFor: { "@id": `${BRAND.url}/#organization` },
        sameAs: [BRAND.repo.replace("/social-poster", ""), BRAND.xProfile],
      },
      {
        "@type": "ProfilePage",
        url: `${BRAND.url}/founder`,
        mainEntity: { "@id": `${BRAND.url}/founder#person` },
      },
    ],
  };
}

/** FAQPage JSON-LD for /help, built from the same visible answers. */
export function buildHelpJsonLd() {
  return {
    "@context": "https://schema.org",
    "@type": "FAQPage",
    mainEntity: HELP_ITEMS.map((i) => ({
      "@type": "Question",
      name: i.q,
      acceptedAnswer: { "@type": "Answer", text: i.a },
    })),
  };
}
