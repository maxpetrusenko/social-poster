import { notFound } from "next/navigation";
import Link from "next/link";
import type { Metadata } from "next";
import { LandingNav } from "@/components/landing/nav";
import { getSession } from "@/lib/auth";
import { getCanonicalUrl } from "@/lib/site-domains";
import { isSiteFlagOn } from "@/lib/seo-flags";
import {
  BUYER_PAGES,
  FOR_HUB_DESCRIPTION,
  FOR_HUB_H1,
  FOR_HUB_INTRO,
  FOR_HUB_TITLE,
  FOR_HUB_WHO,
} from "@/lib/seo/buyer-pages";

export function generateMetadata(): Metadata {
  if (!isSiteFlagOn("seo_h006")) return {};
  return {
    title: { absolute: FOR_HUB_TITLE },
    description: FOR_HUB_DESCRIPTION,
    alternates: { canonical: getCanonicalUrl("/for") },
  };
}

export default async function ForHubPage() {
  if (!isSiteFlagOn("seo_h006")) notFound();
  const session = await getSession();

  return (
    <>
      <LandingNav isLoggedIn={!!session} />
      <main className="pt-28 pb-20 px-6">
        <div className="container max-w-3xl">
          <h1 className="text-4xl md:text-5xl font-bold leading-[1.1]">{FOR_HUB_H1}</h1>
          <p className="mt-5 text-lg text-[var(--muted)] leading-relaxed">{FOR_HUB_INTRO}</p>
          <h2 className="mt-12 text-2xl font-semibold">Pick your setup</h2>
          <ul className="mt-5 grid gap-4 md:grid-cols-2">
            {BUYER_PAGES.map((b) => (
              <li key={b.slug} className="rounded-2xl border border-[var(--line)] bg-[var(--paper)] p-6">
                <h3 className="text-lg font-semibold">
                  <Link href={`/for/${b.slug}`} className="text-[var(--accent-tech)] hover:underline">
                    {b.h1}
                  </Link>
                </h3>
                <p className="mt-2 text-sm leading-6 text-[var(--muted)]">
                  {FOR_HUB_WHO[b.slug] ?? b.description}
                </p>
              </li>
            ))}
          </ul>
          <h2 className="mt-12 text-2xl font-semibold">What every setup shares</h2>
          <p className="mt-3 text-sm leading-6 text-[var(--muted)]">
            All four use the same agent: drafts in your brand voice, one idea adapted per platform, posts
            that go out at the slots you set, and an approval queue so nothing publishes unreviewed.
            SMM Agent is at waitlist stage today.
          </p>
          <p className="mt-6 text-sm">
            {isSiteFlagOn("seo_h007") && (
              <>
                <Link href="/services" className="text-[var(--accent-tech)] hover:underline">
                  See what SMM Agent does, service by service
                </Link>
                {" · "}
              </>
            )}
            <Link href="/" className="text-[var(--accent-tech)] hover:underline">
              SMM Agent home and waitlist
            </Link>
          </p>
        </div>
      </main>
    </>
  );
}
