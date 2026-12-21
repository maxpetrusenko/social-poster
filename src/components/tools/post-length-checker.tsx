"use client";

import { useState } from "react";
import { PLATFORM_LIMITS, postLength, remaining } from "@/lib/seo/post-length";

export function PostLengthChecker() {
  const [text, setText] = useState("");
  return (
    <div className="mt-8">
      <label htmlFor="post-draft" className="text-sm font-semibold">Your draft</label>
      <textarea
        id="post-draft"
        value={text}
        onChange={(e) => setText(e.target.value)}
        rows={7}
        placeholder="Paste or type your post here"
        className="mt-2 w-full rounded-2xl border border-[var(--line)] bg-[var(--paper)] p-4 text-base leading-6"
      />
      <ul className="mt-5 grid gap-3 md:grid-cols-2">
        {PLATFORM_LIMITS.map((p) => {
          const left = remaining(p, text);
          const over = left < 0;
          return (
            <li key={p.id} className="rounded-2xl border border-[var(--line)] bg-[var(--paper)] p-4">
              <div className="flex items-baseline justify-between gap-3">
                <span className="font-semibold">{p.name}</span>
                <span className={over ? "font-semibold text-red-600" : "text-[var(--muted)]"}>
                  {postLength(p.id, text)} / {p.limit}
                </span>
              </div>
              <p className="mt-1 text-sm text-[var(--muted)]">
                {over ? `${-left} over the limit.` : `${left} left.`} {p.note}
              </p>
            </li>
          );
        })}
      </ul>
    </div>
  );
}
