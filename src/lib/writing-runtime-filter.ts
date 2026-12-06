import type { WritingRuntime } from "./model-runtime";

/**
 * Feed posts write on DeepSeek alone while it answers (Max 2026-12-05: no paid API top-ups, OpenAI returns 429).
 * With no DeepSeek runtime the list is unchanged. FEED_WRITER_OPENAI_FALLBACK=1 restores the OpenAI fallback.
 */
export function preferDeepseekOnly(runtimes: WritingRuntime[]): WritingRuntime[] {
  if (process.env.FEED_WRITER_OPENAI_FALLBACK === "1") return runtimes;
  const deepseek = runtimes.filter((r) => r.provider === "deepseek");
  return deepseek.length > 0 ? deepseek : runtimes;
}
