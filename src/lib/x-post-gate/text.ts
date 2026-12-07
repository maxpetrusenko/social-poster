/** Shared normalization. The mini Python gate (x_post_gate.py) implements the same steps; keep them identical. */

const URL_RE = /https?:\/\/\S+/gi;
const LEADING_MENTIONS_RE = /^(?:\s*@\w+)+\s*/;

export function normalizeTokens(text: string): string[] {
  const cleaned = text
    .normalize("NFKC")
    .toLowerCase()
    .replace(URL_RE, " ")
    .replace(LEADING_MENTIONS_RE, "")
    .replace(/['‘’]/g, "");
  return cleaned.split(/[^\p{L}\p{N}]+/u).filter(Boolean);
}

export function normalizedKey(text: string): string {
  return normalizeTokens(text).join(" ");
}

export function jaccard(a: string[], b: string[]): number {
  const sa = new Set(a);
  const sb = new Set(b);
  if (sa.size === 0 || sb.size === 0) return 0;
  let inter = 0;
  for (const token of sa) if (sb.has(token)) inter += 1;
  return inter / (sa.size + sb.size - inter);
}

export function stripUrls(text: string): string {
  return text.replace(URL_RE, " ").replace(/\s+/g, " ").trim();
}

export function normalizeAuthor(author: string | null | undefined): string {
  return (author ?? "").trim().replace(/^@/, "").toLowerCase();
}

export function extractUrls(text: string): string[] {
  return text.match(URL_RE) ?? [];
}

export function urlHost(url: string): string {
  try {
    return new URL(url.replace(/[)\].,;!?]+$/, "")).hostname.toLowerCase().replace(/^www\./, "");
  } catch {
    return "";
  }
}

/** Local calendar day (YYYY-MM-DD) and hour for an instant in an IANA time zone. */
export function localParts(epochMs: number, timeZone: string): { day: string; hour: number } {
  const parts = new Intl.DateTimeFormat("en-CA", {
    timeZone,
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    hourCycle: "h23",
  }).formatToParts(new Date(epochMs));
  const get = (type: string) => parts.find((p) => p.type === type)?.value ?? "";
  return { day: `${get("year")}-${get("month")}-${get("day")}`, hour: Number(get("hour")) };
}
