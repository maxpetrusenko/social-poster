import { notFound } from "next/navigation";
import Link from "next/link";
import type { Metadata } from "next";
import { LandingNav } from "@/components/landing/nav";
import { PostLengthChecker } from "@/components/tools/post-length-checker";
import { getSession } from "@/lib/auth";
import { getCanonicalUrl } from "@/lib/site-domains";
import { isSiteFlagOn } from "@/lib/seo-flags";
import { TOOL_DESCRIPTION, TOOL_H1, TOOL_INTRO, TOOL_TITLE } from "@/lib/seo/post-length";

const PATH = "/tools/post-length-checker";

export function generateMetadata(): Metadata {
  if (!isSiteFlagOn("seo_h012")) return {};
  return {
    title: { absolute: TOOL_TITLE },
    description: TOOL_DESCRIPTION,
    alternates: { canonical: getCanonicalUrl(PATH) },
  };
}

export default async function PostLengthCheckerPage() {
  if (!isSiteFlagOn("seo_h012")) notFound();
  const session = await getSession();
  return (
    <>
      <LandingNav isLoggedIn={!!session} />
      <main className="pt-28 pb-20 px-6">
        <div className="container max-w-3xl">
          <h1 className="text-4xl md:text-5xl font-bold leading-[1.1]">{TOOL_H1}</h1>
          <p className="mt-5 text-lg text-[var(--muted)] leading-relaxed">{TOOL_INTRO}</p>
          <PostLengthChecker />
          <p className="mt-10 text-sm text-[var(--muted)] leading-6">
            Limits are the standard ones for each network and can change. On X, a link counts as 23
            characters whatever its length. Want to draft, approve and schedule the post too? See{" "}
            <Link href="/social-media-bot" className="text-[var(--accent-tech)] hover:underline">
              the SMM Agent social media bot
            </Link>
            .
          </p>
        </div>
      </main>
    </>
  );
}
