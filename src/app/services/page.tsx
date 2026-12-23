import { notFound } from "next/navigation";
import Link from "next/link";
import type { Metadata } from "next";
import { LandingNav } from "@/components/landing/nav";
import { getSession } from "@/lib/auth";
import { getCanonicalUrl } from "@/lib/site-domains";
import { isSiteFlagOn } from "@/lib/seo-flags";
import { BUYER_PAGES } from "@/lib/seo/buyer-pages";
import {
  HUB_DESCRIPTION,
  HUB_H1,
  HUB_INTRO,
  HUB_TITLE,
  SERVICE_PAGES,
} from "@/lib/seo/hub-pages";

export function generateMetadata(): Metadata {
  if (!isSiteFlagOn("seo_h007")) return {};
  return {
    title: { absolute: HUB_TITLE },
    description: HUB_DESCRIPTION,
    alternates: { canonical: getCanonicalUrl("/services") },
  };
}

export default async function ServicesHubPage() {
  if (!isSiteFlagOn("seo_h007")) notFound();
  const session = await getSession();
  const showUseCases = isSiteFlagOn("seo_h006");

  return (
    <>
      <LandingNav isLoggedIn={!!session} />
      <main className="pt-28 pb-20 px-6">
        <div className="container max-w-3xl">
          <h1 className="text-4xl md:text-5xl font-bold leading-[1.1]">{HUB_H1}</h1>
          <p className="mt-5 text-lg text-[var(--muted)] leading-relaxed">{HUB_INTRO}</p>
          <h2 className="mt-12 text-2xl font-semibold">What it does</h2>
          <ul className="mt-5 grid gap-4 md:grid-cols-2">
            {SERVICE_PAGES.map((s) => (
              <li key={s.slug} className="rounded-2xl border border-[var(--line)] bg-[var(--paper)] p-6">
                <h3 className="text-lg font-semibold">
                  <Link href={`/services/${s.slug}`} className="text-[var(--accent-tech)] hover:underline">
                    {s.name}
                  </Link>
                </h3>
                <p className="mt-2 text-sm leading-6 text-[var(--muted)]">{s.description}</p>
              </li>
            ))}
          </ul>
          {showUseCases && (
            <>
              <h2 className="mt-12 text-2xl font-semibold">Who it is for</h2>
              <p className="mt-3 text-sm">
                <Link href="/for" className="text-[var(--accent-tech)] hover:underline">
                  Browse all use cases by team type
                </Link>
              </p>
              <ul className="mt-5 space-y-2 text-sm">
                {BUYER_PAGES.map((b) => (
                  <li key={b.slug}>
                    <Link href={`/for/${b.slug}`} className="text-[var(--accent-tech)] hover:underline">
                      {b.h1}
                    </Link>
                  </li>
                ))}
              </ul>
            </>
          )}
        </div>
      </main>
    </>
  );
}
