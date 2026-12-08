import { eq, inArray } from "drizzle-orm";
import { db } from "@/db";
import { platforms, postTargets } from "@/db/schema";
import { gateMode } from "./gate-mode";
import { formatGateFailure } from "./index";
import { checkXPost } from "./smm-history";
import type { XAccountScope, XPostInput } from "./types";

export type GuardResult = { ok: true; warnings: string[] } | { ok: false; error: string };

export async function guardXPost(input: XPostInput): Promise<GuardResult> {
  const mode = gateMode();
  if (mode === "off") return { ok: true, warnings: [] };
  try {
    const verdict = await checkXPost(input);
    const warnings = verdict.warnings.map((w) => `${w.rule_id}: ${w.detail}`);
    for (const w of verdict.warnings) {
      if (w.rule_id === "gate_error") console.error(`[x-post-gate] gate_error (failing open): ${w.detail}`);
    }
    if (verdict.verdict === "pass") return { ok: true, warnings };
    const error = formatGateFailure(verdict);
    if (mode === "warn") {
      console.warn(`[x-post-gate:warn-only] ${error}`);
      return { ok: true, warnings };
    }
    return { ok: false, error };
  } catch (error) {
    // Infra failure (the gate itself broke): fail open so a DB or config problem never stops publishing.
    // Content verdicts (dupes, lints, bait) are the only thing that blocks.
    const message = `x-post-gate error: ${error instanceof Error ? error.message : String(error)}`;
    console.error(`[x-post-gate] ${message}; failing open`);
    return { ok: true, warnings: [`gate_error: ${message}`] };
  }
}

export type XTargetPlatform = {
  id?: string | null;
  type?: string | null;
  workspaceId?: string | null;
  accountId?: string | null;
  handle?: string | null;
};

export function accountScopeOf(platform?: XTargetPlatform | null): XAccountScope | null {
  if (!platform) return null;
  return {
    workspaceId: platform.workspaceId ?? null,
    platformId: platform.id ?? null,
    accountId: platform.accountId ?? null,
    handle: platform.handle ?? null,
  };
}

export async function guardXOriginalForPublish(args: {
  text: string;
  media?: boolean;
  postId?: string | null;
  platform?: XTargetPlatform | null;
  /** The post's scheduled_at. Quiet hours judge this slot only when it is already due (late cron, retry); an early manual publish is judged at now. */
  scheduledAt?: Date | string | null;
}): Promise<GuardResult> {
  const scheduledAt = args.scheduledAt ? new Date(args.scheduledAt) : null;
  const hasSlot = scheduledAt !== null && Number.isFinite(scheduledAt.getTime());
  return guardXPost({
    kind: "original",
    text: args.text,
    media: args.media,
    phase: "publish",
    excludePostId: args.postId ?? null,
    account: accountScopeOf(args.platform),
    scheduledAt: hasSlot ? scheduledAt.toISOString() : null,
  });
}

/** A self-reply (firstComment) goes through the reply rules. Same fail-open contract as guardXPost. */
export async function guardXSelfReplyForPublish(args: {
  text: string;
  platform?: XTargetPlatform | null;
}): Promise<GuardResult> {
  return guardXPost({
    kind: "reply",
    text: args.text,
    phase: "publish",
    selfReply: true,
    account: accountScopeOf(args.platform),
  });
}

async function xTargets(platformIds: string[]): Promise<XTargetPlatform[]> {
  if (platformIds.length === 0) return [];
  const rows = await db
    .select({
      id: platforms.id,
      type: platforms.type,
      workspaceId: platforms.workspaceId,
      accountId: platforms.accountId,
      handle: platforms.handle,
    })
    .from(platforms)
    .where(inArray(platforms.id, platformIds));
  return rows.filter((row) => ["x", "twitter"].includes(row.type.toLowerCase()));
}

/** Schedule-time guard: reject slots that break spacing, daily caps or quiet hours. No-op when no X target. */
export async function guardXSchedule(args: {
  scheduledAt: Date;
  text: string;
  platformIds?: string[] | null;
  /** Existing post being rescheduled: its targets count when platformIds is not sent. */
  postId?: string | null;
  /** Per-platform caption overrides keyed by platform id or type (platformOverrides). Falls back to `text`. */
  textByPlatformId?: Record<string, string> | null;
}): Promise<GuardResult> {
  if (gateMode() === "off") return { ok: true, warnings: [] };
  let targets: XTargetPlatform[];
  try {
    let ids = args.platformIds ?? null;
    if (!ids && args.postId) {
      const rows = await db
        .select({ platformId: postTargets.platformId })
        .from(postTargets)
        .where(eq(postTargets.postId, args.postId));
      ids = rows.map((row) => row.platformId);
    }
    targets = await xTargets(ids ?? []);
  } catch (error) {
    const message = `x-post-gate error: ${error instanceof Error ? error.message : String(error)}`;
    console.error(`[x-post-gate] ${message}; failing open`);
    return { ok: true, warnings: [`gate_error: ${message}`] };
  }
  const warnings: string[] = [];
  for (const platform of targets) {
    const result = await guardXPost({
      kind: "original",
      text: (platform.id ? args.textByPlatformId?.[platform.id] : undefined) ||
        (platform.type ? args.textByPlatformId?.[platform.type] : undefined) ||
        args.text,
      phase: "schedule",
      scheduledAt: args.scheduledAt.toISOString(),
      excludePostId: args.postId ?? null,
      account: accountScopeOf(platform),
    });
    if (!result.ok) return result;
    warnings.push(...result.warnings);
  }
  return { ok: true, warnings };
}

/** platformOverrides ({ [platformIdOrType]: { caption } }) -> { [platformIdOrType]: caption } for non-empty captions. */
export function platformCaptionOverrides(overrides: unknown): Record<string, string> {
  const out: Record<string, string> = {};
  if (!overrides || typeof overrides !== "object") return out;
  for (const [key, value] of Object.entries(overrides as Record<string, unknown>)) {
    const caption = (value as { caption?: unknown } | null)?.caption;
    if (typeof caption === "string" && caption.trim()) out[key] = caption.trim();
  }
  return out;
}
