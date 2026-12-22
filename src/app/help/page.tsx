import { notFound } from "next/navigation";
import type { Metadata } from "next";
import { EntityShell } from "@/components/seo/entity-shell";
import { getCanonicalUrl } from "@/lib/site-domains";
import { isSiteFlagOn } from "@/lib/seo-flags";
import {
  HELP_DESCRIPTION, HELP_H1, HELP_INTRO, HELP_ITEMS, HELP_TITLE, buildHelpJsonLd,
} from "@/lib/seo/entity-pages";

export function generateMetadata(): Metadata {
  if (!isSiteFlagOn("seo_h020")) return {};
  return {
    title: { absolute: HELP_TITLE },
    description: HELP_DESCRIPTION,
    alternates: { canonical: getCanonicalUrl("/help") },
  };
}

export default async function HelpPage() {
  if (!isSiteFlagOn("seo_h020")) notFound();
  return (
    <EntityShell h1={HELP_H1} intro={HELP_INTRO}>
      <script
        type="application/ld+json"
        dangerouslySetInnerHTML={{ __html: JSON.stringify(buildHelpJsonLd()) }}
      />
      <div className="mt-8 space-y-6">
        {HELP_ITEMS.map((i) => (
          <section key={i.q}>
            <h2 className="text-xl font-semibold">{i.q}</h2>
            <p className="mt-2 leading-7 text-[var(--muted)]">{i.a}</p>
          </section>
        ))}
      </div>
    </EntityShell>
  );
}
