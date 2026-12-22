import Link from "next/link";
import type { ReactNode } from "react";
import { LandingNav } from "@/components/landing/nav";
import { getSession } from "@/lib/auth";

export async function EntityShell({ h1, intro, children }: { h1: string; intro: string; children: ReactNode }) {
  const session = await getSession();
  return (
    <>
      <LandingNav isLoggedIn={!!session} />
      <main className="pt-28 pb-20 px-6">
        <div className="container max-w-3xl">
          <h1 className="text-4xl md:text-5xl font-bold leading-[1.1]">{h1}</h1>
          <p className="mt-5 text-lg text-[var(--muted)] leading-relaxed">{intro}</p>
          {children}
          <p className="mt-12 text-sm text-[var(--muted)] leading-6">
            More: <Link href="/facts" className="text-[var(--accent-tech)] hover:underline">brand facts</Link>,{" "}
            <Link href="/founder" className="text-[var(--accent-tech)] hover:underline">founder</Link>,{" "}
            <Link href="/help" className="text-[var(--accent-tech)] hover:underline">help center</Link>,{" "}
            <Link href="/docs" className="text-[var(--accent-tech)] hover:underline">API docs</Link>.
          </p>
        </div>
      </main>
    </>
  );
}
