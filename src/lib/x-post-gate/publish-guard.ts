import { eq, inArray } from "drizzle-orm";
import { db } from "@/db";
import { platforms, postTargets } from "@/db/schema";
import { gateMode } from "./gate-mode";
import { formatGateFailure } from "./index";
import { checkXPost } from "./smm-history";
import type { XPostInput } from "./types";

export type GuardResult = { ok: true; warnings: string[] } | { ok: false; error: string };

export async function guardXPost(input: XPostInput): Promise<GuardResult> {
  const mode = gateMode();
  if (mode === "off") return { ok: true, warnings: [] };
  try {
    const verdict = await checkXPost(input);
    const warnings = verdict.warnings.map((w) => `${w.rule_id}: ${w.detail}`);
    if (verdict.verdict === "pass") return { ok: true, warnings };
    const error = formatGateFailure(verdict);
    if (mode === "warn") {
      console.warn(`[x-post-gate:warn-only] ${error}`);
      return { ok: true, warnings };
    }
    return { ok: false, error };
  } catch (error) {
    const message = `x-post-gate error: ${error instanceof Error ? error.message : String(error)}`;
    if (mode === "warn") {
      console.warn(`[x-post-gate:warn-only] ${message}`);
      return { ok: true, warnings: [] };
    }
    return { ok: false, error: message };
  }
}

export async function guardXOriginalForPublish(args: {
  text: string;
  media?: boolean;
  postId?: string | null;
}): Promise<GuardResult> {
  return guardXPost({
    kind: "original",
    text: args.text,
    media: args.media,
    phase: "publish",
    excludePostId: args.postId ?? null,
  });
}

async function hasXTarget(platformIds: string[]): Promise<boolean> {
  if (platformIds.length === 0) return false;
  const rows = await db
    .select({ type: platforms.type })
    .from(platforms)
    .where(inArray(platforms.id, platformIds));
  return rows.some((row) => ["x", "twitter"].includes(row.type.toLowerCase()));
}

/** Schedule-time guard: reject slots that break spacing, daily caps or quiet hours. No-op when no X target. */
export async function guardXSchedule(args: {
  scheduledAt: Date;
  text: string;
  platformIds?: string[] | null;
  /** Existing post being rescheduled: its targets count when platformIds is not sent. */
  postId?: string | null;
}): Promise<GuardResult> {
  if (gateMode() === "off") return { ok: true, warnings: [] };
  let ids = args.platformIds ?? null;
  if (!ids && args.postId) {
    const rows = await db
      .select({ platformId: postTargets.platformId })
      .from(postTargets)
      .where(eq(postTargets.postId, args.postId));
    ids = rows.map((row) => row.platformId);
  }
  if (!(await hasXTarget(ids ?? []))) return { ok: true, warnings: [] };
  return guardXPost({
    kind: "original",
    text: args.text,
    phase: "schedule",
    scheduledAt: args.scheduledAt.toISOString(),
    excludePostId: args.postId ?? null,
  });
}
