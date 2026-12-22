import { notFound } from "next/navigation";
import type { Metadata } from "next";
import { EntityShell } from "@/components/seo/entity-shell";
import { getCanonicalUrl } from "@/lib/site-domains";
import { isSiteFlagOn } from "@/lib/seo-flags";
import {
  BRAND, FOUNDER_BIO, FOUNDER_DESCRIPTION, FOUNDER_H1, FOUNDER_TITLE, buildFounderJsonLd,
} from "@/lib/seo/entity-pages";

export function generateMetadata(): Metadata {
  if (!isSiteFlagOn("seo_h020")) return {};
  return {
    title: { absolute: FOUNDER_TITLE },
    description: FOUNDER_DESCRIPTION,
    alternates: { canonical: getCanonicalUrl("/founder") },
  };
}

export default async function FounderPage() {
  if (!isSiteFlagOn("seo_h020")) notFound();
  return (
    <EntityShell h1={FOUNDER_H1} intro="Founder of SMM Agent (smmagent.app).">
      <script
        type="application/ld+json"
        dangerouslySetInnerHTML={{ __html: JSON.stringify(buildFounderJsonLd()) }}
      />
      <div className="mt-8 space-y-4 leading-7">
        {FOUNDER_BIO.map((p) => (
          <p key={p}>{p}</p>
        ))}
      </div>
      <ul className="mt-8 space-y-2 text-sm">
        <li><a className="text-[var(--accent-tech)] hover:underline" href={BRAND.xProfile}>X: @petrusenko_max</a></li>
        <li><a className="text-[var(--accent-tech)] hover:underline" href="https://github.com/maxpetrusenko">GitHub: maxpetrusenko</a></li>
      </ul>
    </EntityShell>
  );
}
