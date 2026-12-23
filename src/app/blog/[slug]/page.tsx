import { notFound } from "next/navigation";
import Link from "next/link";
import Image from "next/image";
import type { Metadata } from "next";
import { headers } from "next/headers";
import { BLOG_POSTS } from "@/lib/blog/posts";
import { findPublicBlogPost, getAllPublicBlogPosts } from "@/lib/blog/dynamic";
import { LandingNav } from "@/components/landing/nav";
import { WaitlistForm } from "@/components/landing/waitlist-form";
import { getSession } from "@/lib/auth";
import { getCanonicalUrl, getPublicSiteBrandName, normalizeHost } from "@/lib/site-domains";
import { SeoEditorNote, SeoRelated } from "@/components/seo/seo-blocks";
import { isVariant } from "@/lib/seo-flags";
import { BRAND } from "@/lib/seo/entity-pages";
import { BlogMarkdownRenderer } from "@/components/blog/markdown-renderer";

type Props = { params: Promise<{ slug: string }> };

export async function generateStaticParams() {
  return BLOG_POSTS.map((p) => ({ slug: p.slug }));
}

async function getBlogHost() {
  const h = await headers();
  return normalizeHost(h.get("x-forwarded-host") ?? h.get("host"));
}

export async function generateMetadata({ params }: Props): Promise<Metadata> {
  const host = await getBlogHost();
  const brandName = getPublicSiteBrandName(host);
  const { slug } = await params;
  const post = await findPublicBlogPost(slug, host);
  if (!post) return {};
  const canonicalUrl = getCanonicalUrl(`/blog/${post.slug}`, host);
  return {
    title: `${post.title} — ${brandName}`,
    description: post.excerpt,
    alternates: {
      canonical: canonicalUrl,
    },
    openGraph: {
      title: `${post.title} — ${brandName}`,
      description: post.excerpt,
      url: canonicalUrl,
      siteName: brandName,
      images: post.imageUrl
        ? [{ url: getCanonicalUrl(post.imageUrl, host), alt: post.imageAlt ?? post.title }]
        : undefined,
    },
  };
}

export default async function BlogPostPage({ params }: Props) {
  const host = await getBlogHost();
  const brandName = getPublicSiteBrandName(host);
  const { slug } = await params;
  const post = await findPublicBlogPost(slug, host);
  if (!post) notFound();

  const session = await getSession();

  let related: Array<{ href: string; label: string }> = [];
  if (isVariant("seo_h022_internal_links", `/blog/${post.slug}`)) {
    const others = (await getAllPublicBlogPosts(host)).filter((p) => p.slug !== post.slug);
    const sameCategory = others.filter((p) => p.category === post.category);
    const rest = others.filter((p) => p.category !== post.category);
    related = [...sameCategory, ...rest].slice(0, 4).map((p) => ({
      href: `/blog/${p.slug}`,
      label: p.title,
    }));
    related.push({ href: "/blog", label: `All ${brandName} posts` });
  }

  return (
    <>
      <LandingNav
        isLoggedIn={!!session}
        brandName={brandName}
        accessMode={brandName === "SMM Agent" ? "login" : "waitlist"}
      />
      <main className="pt-28 pb-20 px-6">
        <article className="container max-w-2xl">
          <Link href="/blog" className="text-sm text-[var(--accent-tech)] hover:underline mb-6 inline-block">
            &larr; All Posts
          </Link>

          <div className="flex items-center gap-3 mb-4">
            <span className="px-2.5 py-1 rounded-full text-xs font-medium bg-[var(--accent-tech)]/10 text-[var(--accent-tech)]">
              {post.category}
            </span>
            <span className="text-xs text-[var(--muted)]">{post.publishedAt}</span>
          </div>

          <h1 className="text-3xl md:text-4xl font-bold leading-tight mb-8">{post.title}</h1>

          {post.imageUrl ? (
            <figure className="mb-8 overflow-hidden rounded-2xl border border-[var(--line)] bg-[var(--paper)]">
              <Image
                src={post.imageUrl}
                alt={post.imageAlt || ""}
                width={1200}
                height={675}
                className="h-auto w-full object-cover"
                unoptimized
              />
            </figure>
          ) : null}

          {post.isMarkdown ? (
            <BlogMarkdownRenderer markdown={post.content} />
          ) : (
            <div className="prose prose-lg max-w-none text-[var(--ink-soft)] leading-relaxed">
              {post.content.split("\n\n").map((paragraph, i) => (
                <p key={i} className="mb-5 text-[0.95rem] leading-[1.75]">{paragraph}</p>
              ))}
            </div>
          )}

          {post.humanEditedBy && isVariant("seo_h024_human_edit", `/blog/${post.slug}`) ? (
            <SeoEditorNote editor={post.humanEditedBy} contact={BRAND.contact} />
          ) : null}

          <SeoRelated links={related} />

          <div className="mt-16 rounded-2xl border border-[var(--line)] bg-[var(--paper)] p-8 text-center">
            <h3 className="text-xl font-semibold mb-2 font-[family-name:var(--font-sans)]">
              Ready to automate your social posting?
            </h3>
            {brandName === "SMM Agent" ? (
              <>
                <p className="text-sm text-[var(--muted)] mb-6">
                  Sign in to create, schedule, publish, and get help from the dashboard.
                </p>
                <Link
                  href={session ? "/dashboard" : "/login"}
                  className="inline-flex h-11 items-center justify-center rounded-xl bg-[var(--ink)] px-6 text-sm font-semibold text-[var(--sand)] transition-colors hover:bg-[var(--ink-soft)] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--accent-tech)] focus-visible:ring-offset-2"
                >
                  {session ? "Open SMM Agent" : "Start using SMM Agent"}
                </Link>
              </>
            ) : (
              <>
                <p className="text-sm text-[var(--muted)] mb-6">
                  Join the waitlist for early access to {brandName}.
                </p>
                <div className="max-w-sm mx-auto">
                  <WaitlistForm source="blog" />
                </div>
              </>
            )}
          </div>
        </article>
      </main>
    </>
  );
}
