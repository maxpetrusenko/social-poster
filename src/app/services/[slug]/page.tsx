import { notFound } from "next/navigation";
import Link from "next/link";
import type { Metadata } from "next";
import { LandingNav } from "@/components/landing/nav";
import { WaitlistForm } from "@/components/landing/waitlist-form";
import { getSession } from "@/lib/auth";
import { getCanonicalUrl } from "@/lib/site-domains";
import { isSiteFlagOn } from "@/lib/seo-flags";
import { SERVICE_PAGES, getRelatedBuyerPages, getServicePage } from "@/lib/seo/hub-pages";

type Props = { params: Promise<{ slug: string }> };

export const dynamicParams = false;

export function generateStaticParams() {
  return SERVICE_PAGES.map((p) => ({ slug: p.slug }));
}

export async function generateMetadata({ params }: Props): Promise<Metadata> {
  const { slug } = await params;
  const page = getServicePage(slug);
  if (!page || !isSiteFlagOn("seo_h007")) return {};
  return {
    title: { absolute: page.title },
    description: page.description,
    alternates: { canonical: getCanonicalUrl(`/services/${page.slug}`) },
  };
}

export default async function ServicePageRoute({ params }: Props) {
  const { slug } = await params;
  const page = getServicePage(slug);
  if (!page || !isSiteFlagOn("seo_h007")) notFound();
  const session = await getSession();
  const related = isSiteFlagOn("seo_h006") ? getRelatedBuyerPages(page) : [];

  return (
    <>
      <LandingNav isLoggedIn={!!session} />
      <main className="pt-28 pb-20 px-6">
        <div className="container max-w-3xl">
          <p className="text-sm">
            <Link href="/services" className="text-[var(--accent-tech)] hover:underline">
              All services
            </Link>
          </p>
          <h1 className="mt-4 text-4xl md:text-5xl font-bold leading-[1.1]">{page.h1}</h1>
          <p className="mt-5 text-lg text-[var(--muted)] leading-relaxed">{page.intro}</p>
          <p className="mt-3 text-base leading-relaxed" data-seo="answer-first">
            It is for {page.audience}. Next step: join the waitlist below.
          </p>
          <div className="mt-8 max-w-md">
            <p className="mb-3 text-sm font-semibold">Join the waitlist</p>
            <WaitlistForm source={`services-${page.slug}`} />
          </div>
          <div className="mt-14 grid gap-6 md:grid-cols-3">
            {page.points.map((pt) => (
              <section key={pt.heading} className="rounded-2xl border border-[var(--line)] bg-[var(--paper)] p-6">
                <h2 className="text-lg font-semibold">{pt.heading}</h2>
                <p className="mt-2 text-sm leading-6 text-[var(--muted)]">{pt.body}</p>
              </section>
            ))}
          </div>
          {related.length > 0 && (
            <nav aria-label="Use cases" className="mt-12 text-sm">
              <h2 className="mb-3 text-base font-semibold">Use cases</h2>
              <ul className="space-y-2">
                {related.map((b) => (
                  <li key={b.slug}>
                    <Link href={`/for/${b.slug}`} className="text-[var(--accent-tech)] hover:underline">
                      {b.h1}
                    </Link>
                  </li>
                ))}
              </ul>
            </nav>
          )}
        </div>
      </main>
    </>
  );
}
