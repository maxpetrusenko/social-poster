import { notFound } from "next/navigation";
import type { Metadata } from "next";
import { EntityShell } from "@/components/seo/entity-shell";
import { getCanonicalUrl } from "@/lib/site-domains";
import { isSiteFlagOn } from "@/lib/seo-flags";
import { FACTS, FACTS_DESCRIPTION, FACTS_H1, FACTS_INTRO, FACTS_TITLE } from "@/lib/seo/entity-pages";

export function generateMetadata(): Metadata {
  if (!isSiteFlagOn("seo_h020")) return {};
  return {
    title: { absolute: FACTS_TITLE },
    description: FACTS_DESCRIPTION,
    alternates: { canonical: getCanonicalUrl("/facts") },
  };
}

export default async function FactsPage() {
  if (!isSiteFlagOn("seo_h020")) notFound();
  return (
    <EntityShell h1={FACTS_H1} intro={FACTS_INTRO}>
      <dl className="mt-8 divide-y divide-[var(--line)]">
        {FACTS.map((f) => (
          <div key={f.label} className="py-3 sm:grid sm:grid-cols-3 sm:gap-4">
            <dt className="font-semibold">{f.label}</dt>
            <dd className="mt-1 sm:mt-0 sm:col-span-2 text-[var(--muted)]">{f.value}</dd>
          </div>
        ))}
      </dl>
    </EntityShell>
  );
}
