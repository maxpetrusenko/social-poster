import { db } from "@/db";
import { platforms, posts, postTargets, profiles } from "@/db/schema";
import { and, eq, inArray } from "drizzle-orm";
import { NextRequest, NextResponse } from "next/server";
import {
  requireApiWorkspaceEditor,
  requireApiWorkspaceManagerRead,
} from "@/lib/api-authorization";
import {
  readStringArray,
  validateQuoteUrlOverrides,
} from "@/lib/post-publish-metadata";
import { guardXSchedule, platformCaptionOverrides } from "@/lib/x-post-gate/publish-guard";
import crypto from "node:crypto";

const MAX_ERROR_CHARS = 500;
function clip(value: string | null): string | null {
  return value && value.length > MAX_ERROR_CHARS ? `${value.slice(0, MAX_ERROR_CHARS)}...` : value;
}

/**
 * Read-only post status for API clients that must resolve an unknown publish outcome
 * (publish timed out, response unparsable). Workspace-scoped; never returns credentials,
 * metadata, or content.
 */
export async function GET(
  _request: NextRequest,
  { params }: { params: Promise<{ id: string }> }
) {
  const tenant = await requireApiWorkspaceManagerRead();
  if (tenant instanceof NextResponse) return tenant;

  try {
    const { id } = await params;
    const post = await db
      .select({ id: posts.id, status: posts.status, publishedAt: posts.publishedAt })
      .from(posts)
      .where(and(eq(posts.id, id), eq(posts.workspaceId, tenant.currentWorkspace.id)))
      .get();

    if (!post) {
      return NextResponse.json({ error: "Post not found" }, { status: 404 });
    }

    const targets = await db
      .select({
        platformId: postTargets.platformId,
        platformType: platforms.type,
        status: postTargets.status,
        publishedUrl: postTargets.publishedUrl,
        platformPostId: postTargets.platformPostId,
        firstCommentId: postTargets.firstCommentId,
        firstCommentUrl: postTargets.firstCommentUrl,
        firstCommentError: postTargets.firstCommentError,
        error: postTargets.error,
        publishedAt: postTargets.publishedAt,
      })
      .from(postTargets)
      .leftJoin(platforms, eq(platforms.id, postTargets.platformId))
      .where(eq(postTargets.postId, post.id));

    return NextResponse.json({
      id: post.id,
      status: post.status,
      published_at: post.publishedAt ? post.publishedAt.toISOString() : null,
      targets: targets.map((t) => ({
        platform_id: t.platformId,
        platform_type: t.platformType ?? null,
        status: t.status,
        published_url: t.publishedUrl,
        platform_post_id: t.platformPostId,
        first_comment_id: t.firstCommentId,
        first_comment_url: t.firstCommentUrl,
        first_comment_error: clip(t.firstCommentError),
        error: clip(t.error),
        published_at: t.publishedAt ? t.publishedAt.toISOString() : null,
      })),
    });
  } catch (error) {
    console.error("Error reading post:", error);
    return NextResponse.json({ error: "Failed to read post" }, { status: 500 });
  }
}

export async function POST(
  request: NextRequest,
  { params }: { params: Promise<{ id: string }> }
) {
  const tenant = await requireApiWorkspaceEditor();
  if (tenant instanceof NextResponse) return tenant;

  try {
    const { id } = await params;
    const body = await request.json();
    const {
      title,
      content,
      contentType,
      sourceUrl,
      sourceEvidenceId,
      sourceEvidenceSnapshot,
      scheduledAt,
      intent,
      profileId,
      platformIds,
      mediaUrl,
      mediaUrls,
      quoteUrl,
      platformOverrides,
      previewSpecs,
      mediaUrlByPlatformId,
      mediaUrlByPlatformType,
      mediaUrlsByPlatformId,
      mediaUrlsByPlatformType,
    } = body;

    const normalizedContent = typeof content === "string" ? content : "";
    const normalizedMediaUrl =
      typeof mediaUrl === "string" && mediaUrl.trim() ? mediaUrl.trim() : null;
    const normalizedMediaUrls = readStringArray(mediaUrls);
    const normalizedMediaUrlsValue =
      normalizedMediaUrls.length > 0
        ? normalizedMediaUrls
        : normalizedMediaUrl
          ? [normalizedMediaUrl]
          : [];

    if (!normalizedContent && normalizedMediaUrlsValue.length === 0) {
      return NextResponse.json(
        { error: "Content or media is required" },
        { status: 400 }
      );
    }

    const hasQuoteUrlField = Object.prototype.hasOwnProperty.call(body, "quoteUrl");
    const quoteValidation = validateQuoteUrlOverrides({ quoteUrl, platformOverrides });
    if (!quoteValidation.ok) {
      return NextResponse.json({ error: quoteValidation.error }, { status: 400 });
    }

    const post = await db.query.posts.findFirst({
      where: and(eq(posts.id, id), eq(posts.workspaceId, tenant.currentWorkspace.id)),
    });

    if (!post) {
      return NextResponse.json({ error: "Post not found" }, { status: 404 });
    }

    const now = new Date();
    const normalizedIntent =
      intent === "schedule" || intent === "publish" ? intent : "draft";
    const nextScheduledAt = scheduledAt ? new Date(scheduledAt) : null;

    if (normalizedIntent === "schedule") {
      if (!nextScheduledAt || Number.isNaN(nextScheduledAt.getTime())) {
        return NextResponse.json(
          { error: "A valid schedule time is required" },
          { status: 400 }
        );
      }

      if (nextScheduledAt <= now) {
        return NextResponse.json(
          { error: "Schedule time must be in the future" },
          { status: 400 }
        );
      }
    }

    const status = normalizedIntent === "schedule" ? "scheduled" : "draft";
    const normalizedProfileId =
      typeof profileId === "string" && profileId.trim() ? profileId.trim() : null;
    const normalizedPlatformIds = Array.isArray(platformIds)
      ? Array.from(new Set(platformIds.filter((value: unknown): value is string => typeof value === "string")))
      : null;

    if (normalizedProfileId) {
      const matchingProfile = await db
        .select({ id: profiles.id })
        .from(profiles)
        .where(
          and(
            eq(profiles.id, normalizedProfileId),
            eq(profiles.workspaceId, tenant.currentWorkspace.id)
          )
        )
        .get();

      if (!matchingProfile) {
        return NextResponse.json(
          { error: "Selected profile is outside the current workspace." },
          { status: 400 }
        );
      }
    }

    if (normalizedPlatformIds && normalizedPlatformIds.length > 0) {
      const matchingPlatforms = await db
        .select({ id: platforms.id, workspaceId: platforms.workspaceId })
        .from(platforms)
        .where(inArray(platforms.id, normalizedPlatformIds));

      const allowedIds = new Set(
        matchingPlatforms
          .filter((platform) => platform.workspaceId === tenant.currentWorkspace.id)
          .map((platform) => platform.id)
      );

      if (allowedIds.size !== normalizedPlatformIds.length) {
        return NextResponse.json(
          { error: "One or more selected channels are outside the current workspace." },
          { status: 400 }
        );
      }
    }

    if (normalizedIntent === "schedule" && nextScheduledAt) {
      const slot = await guardXSchedule({
        scheduledAt: nextScheduledAt,
        text: normalizedContent,
        platformIds: normalizedPlatformIds,
        postId: id,
        textByPlatformId: platformCaptionOverrides(quoteValidation.platformOverrides),
      });
      if (!slot.ok) {
        return NextResponse.json({ error: slot.error, code: "x_post_gate" }, { status: 422 });
      }
    }

    await db
      .update(posts)
      .set({
        title: title || null,
        content: normalizedContent,
        contentType: contentType || "text",
        mediaUrl: normalizedMediaUrlsValue[0] ?? normalizedMediaUrl ?? null,
        sourceUrl: sourceUrl || null,
        profileId: normalizedProfileId,
        metadata: buildPostMetadata(post.metadata, {
          hasQuoteUrlField,
          quoteUrl: quoteValidation.quoteUrl,
          platformOverrides: quoteValidation.platformOverrides,
          previewSpecs,
          mediaUrls: normalizedMediaUrlsValue,
          mediaUrlsByPlatformId: mediaUrlsByPlatformId ?? mediaUrlByPlatformId,
          mediaUrlsByPlatformType: mediaUrlsByPlatformType ?? mediaUrlByPlatformType,
          sourceEvidenceId,
          sourceEvidenceSnapshot,
        }),
        status,
        scheduledAt: normalizedIntent === "schedule" ? nextScheduledAt : null,
        updatedAt: now,
      })
      .where(eq(posts.id, id));

    if (normalizedPlatformIds !== null) {
      await db
        .delete(postTargets)
        .where(eq(postTargets.postId, id));

      if (normalizedPlatformIds.length > 0) {
        const targetEntries = normalizedPlatformIds.map((platformId: string) => ({
          id: crypto.randomUUID(),
          postId: id,
          platformId,
          status: "pending" as const,
          publishedUrl: null,
          platformPostId: null,
          error: null,
          publishedAt: null,
          createdAt: now,
        }));

        await db.insert(postTargets).values(targetEntries);
      }
    }

    return NextResponse.json({
      id,
      message: "Post updated successfully",
    });
  } catch (error) {
    console.error("Error updating post:", error);
    return NextResponse.json(
      { error: "Failed to update post" },
      { status: 500 }
    );
  }
}

function sanitizeRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}

function buildPostMetadata(
  existingMetadata: unknown,
  input: {
    hasQuoteUrlField: boolean;
    quoteUrl?: string;
    platformOverrides: unknown;
    previewSpecs: unknown;
    mediaUrls: string[];
    mediaUrlsByPlatformId: unknown;
    mediaUrlsByPlatformType: unknown;
    sourceEvidenceId?: unknown;
    sourceEvidenceSnapshot?: unknown;
  }
): Record<string, unknown> {
  const metadata: Record<string, unknown> = {
    ...sanitizeRecord(existingMetadata),
    platformOverrides: sanitizeRecord(input.platformOverrides),
    previewSpecs: sanitizeRecord(input.previewSpecs),
    mediaUrls: input.mediaUrls,
    mediaUrlsByPlatformId: normalizeStringArrayMap(input.mediaUrlsByPlatformId),
    mediaUrlsByPlatformType: normalizeStringArrayMap(input.mediaUrlsByPlatformType),
  };

  if (input.hasQuoteUrlField) {
    if (input.quoteUrl) {
      metadata.quoteUrl = input.quoteUrl;
    } else {
      delete metadata.quoteUrl;
    }
  }

  const normalizedSourceEvidenceId =
    typeof input.sourceEvidenceId === "string" && input.sourceEvidenceId.trim()
      ? input.sourceEvidenceId.trim()
      : "";
  if (normalizedSourceEvidenceId) {
    metadata.sourceEvidenceId = normalizedSourceEvidenceId;
  }

  const normalizedSourceEvidenceSnapshot = sanitizeRecord(input.sourceEvidenceSnapshot);
  if (Object.keys(normalizedSourceEvidenceSnapshot).length > 0) {
    metadata.sourceEvidenceSnapshot = normalizedSourceEvidenceSnapshot;
  }

  return metadata;
}

function normalizeStringArrayMap(value: unknown): Record<string, string[]> {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return {};
  }

  const output: Record<string, string[]> = {};
  for (const [key, item] of Object.entries(value as Record<string, unknown>)) {
    const normalized = readStringArray(item);
    if (normalized.length > 0) {
      output[key] = normalized;
    }
  }

  return output;
}
