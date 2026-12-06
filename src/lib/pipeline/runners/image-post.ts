import { db } from "@/db";
import { pipelineRuns, posts, postTargets, schedules, platforms } from "@/db/schema";
import type { PipelineStep } from "@/db/schema";
import { eq } from "drizzle-orm";
import crypto from "node:crypto";

import {
  getTopStories,
  markPosted,
  markDedupKeys,
  resolveStoryImageUrl,
} from "../feed-engine";
import { resolveAgentPersonaScheduleContent } from "../agent-persona-updates";
import { resolveFixedScheduleContent } from "../fixed-schedule-post";
import { publishPlatformTargets } from "../publish-service";
import { draftHumanPostContent } from "../human-post-writer";
import { approveFeedDrafts, isFeedGateEnabled } from "../feed-post-gate";
import {
  resolvePostStatusFromTargetResults,
  resolvePublishResultsStatus,
} from "../status";
import { enrichSummaryIfNeeded } from "../enrich-summary";
import type { Story } from "../feed-engine";
import { getWorkspaceRssSettings } from "@/lib/rss-config";
import { probeScheduleMediaUrl } from "@/lib/schedule-media";
import { isSafeRemoteHttpUrl } from "@/lib/safe-remote-fetch";
import { selectFeedStoryForSchedule } from "./feed-story-selection";
import { generateThesisForStory, isThesisStageEnabled } from "../thesis-generator";
import { confirmPostAgainstThesis } from "../thesis-confirm";

async function resolveStoryImages(
  stories: Story[],
  options: { requireImage: boolean; imageSelectionMode: "prefer_feed" | "prefer_open_graph" | "feed_only" }
) {
  if (!options.requireImage) return stories;

  return Promise.all(
    stories.map(async (story) => ({
      ...story,
      imageUrl: (await resolveStoryImageUrl(story, options.imageSelectionMode)) ?? undefined,
    }))
  );
}

/**
 * A run that never settles stays "running" forever and silently skips the slot
 * (seen 2026-10-15 3 PM and 2026-10-16 1 PM / 3 PM). Fail it loudly instead.
 */
export const IMAGE_POST_RUN_DEADLINE_MS = 5 * 60_000;

export async function runImagePostJob(
  schedule: typeof schedules.$inferSelect,
  trigger: "cron" | "manual" | "api" = "cron"
): Promise<void> {
  const priorRuns = await db
    .select({ id: pipelineRuns.id })
    .from(pipelineRuns)
    .where(eq(pipelineRuns.scheduleId, schedule.id));

  const runId = crypto.randomUUID();
  const startedAt = new Date();
  const steps: PipelineStep[] = [];

  console.log(`[image-post] run ${runId} start`);

  await db.insert(pipelineRuns).values({
    id: runId,
    workspaceId: schedule.workspaceId,
    scheduleId: schedule.id,
    postId: null,
    trigger,
    status: "running",
    steps: [],
    startedAt,
  });

  let deadlineHit = false;
  const deadline = setTimeout(() => {
    deadlineHit = true;
    const stuckStep = steps[steps.length - 1]?.name ?? "startup";
    void fail(
      runId,
      steps,
      startedAt,
      `Run exceeded ${IMAGE_POST_RUN_DEADLINE_MS / 1000}s deadline while step "${stuckStep}" was running`
    ).catch((err) => console.error(`[image-post] run ${runId} deadline update failed:`, err));
  }, IMAGE_POST_RUN_DEADLINE_MS);
  deadline.unref?.();

  const targetIds = (schedule.targetPlatformIds || []) as string[];
  const platformRows = await Promise.all(
    targetIds.map((pid) => db.query.platforms.findFirst({ where: eq(platforms.id, pid) }))
  );
  const targets = platformRows.filter(Boolean).map((platform) => platform!);

  if (targets.length === 0) {
    clearTimeout(deadline);
    await fail(runId, steps, startedAt, "No target platforms");
    return;
  }

  try {
    const rssSettings = schedule.workspaceId
      ? await getWorkspaceRssSettings(schedule.workspaceId)
      : null;
    const scheduledContent =
      (await resolveAgentPersonaScheduleContent(
        schedule.config,
        targets.map((platform) => platform.type),
        startedAt
      )) ||
      resolveFixedScheduleContent(
      schedule.config,
      targets.map((platform) => platform.type),
      priorRuns.length,
      startedAt
      );

    // 1. Content source
    const s1: PipelineStep = {
      name: scheduledContent ? "content:load" : "feed:pull",
      status: "running",
      startedAt: new Date().toISOString(),
    };
    steps.push(s1);
    const story = scheduledContent
      ? {
          title: scheduledContent.title,
          summary: scheduledContent.summary,
          score: 100,
          link: "",
        }
      : await (async () => {
          const stories = await getTopStories(
            schedule.jobType === "image_post" ? 12 : 1,
            { workspaceId: schedule.workspaceId }
          );
          const resolvedStories = await resolveStoryImages(stories, {
            requireImage: schedule.jobType === "image_post",
            imageSelectionMode:
              rssSettings?.imageSelectionMode === "feed_only"
                ? "feed_only"
                : "prefer_open_graph",
          });
          const selectedStory = selectFeedStoryForSchedule(resolvedStories, {
            requireImage: schedule.jobType === "image_post",
            aiTopicGate: schedule.jobType === "image_post",
          });
          if (!selectedStory) {
            throw new Error(
              schedule.jobType === "image_post" ? "No stories with image" : "No stories"
            );
          }
          return selectedStory;
        })();
    s1.status = "completed";
    s1.completedAt = new Date().toISOString();
    s1.output = scheduledContent
      ? {
          title: scheduledContent.title,
          summary: scheduledContent.summary,
          variantIndex: scheduledContent.variantIndex,
          contentByPlatform: scheduledContent.contentByPlatform,
          mediaUrlByPlatform: scheduledContent.mediaUrlByPlatform,
          instagramContentTypeByPlatform:
            scheduledContent.instagramContentTypeByPlatform,
        }
      : {
          title: story.title,
          summary: story.summary,
          link: story.link,
          score: story.score,
          imageUrl: story.imageUrl ?? null,
          sourceName: story.sourceName ?? null,
        };

    // 1b. Enrich summary if RSS gave us garbage
    const enrichedSummary =
      !scheduledContent && story.link
        ? await enrichSummaryIfNeeded(story, schedule.workspaceId)
        : story.summary;
    const enrichedStory = { ...story, summary: enrichedSummary };

    // 1c. Thesis: a post without a point of view does not ship.
    const thesisStep: PipelineStep = {
      name: "thesis:decide",
      status: "pending",
    };
    steps.push(thesisStep);
    let thesis: import("../thesis").Thesis | null = null;
    if (!scheduledContent && isThesisStageEnabled()) {
      thesisStep.status = "running";
      thesisStep.startedAt = new Date().toISOString();
      const decision = await generateThesisForStory(
        {
          title: enrichedStory.title,
          summary: enrichedStory.summary,
          link: enrichedStory.link,
          sourceName: enrichedStory.sourceName,
        },
        { workspaceId: schedule.workspaceId }
      );
      if (decision.action === "skip") {
        thesisStep.status = "skipped";
        thesisStep.completedAt = new Date().toISOString();
        thesisStep.error = decision.reason;
        throw new Error(`thesis:skip: ${decision.reason}`);
      }
      thesis = decision.thesis;
      thesisStep.status = "completed";
      thesisStep.completedAt = new Date().toISOString();
      thesisStep.output = {
        claim: thesis.claim,
        stakes: thesis.stakes,
        falsifier: thesis.falsifier,
        confidence: thesis.confidence,
        evidenceCount: thesis.evidence.length,
      };
    } else {
      thesisStep.status = "skipped";
      thesisStep.error = scheduledContent
        ? "fixed schedule content, thesis stage not applicable"
        : "THESIS_STAGE not enabled";
    }

    // 2. Caption
    const s2: PipelineStep = { name: "caption:write", status: "running", startedAt: new Date().toISOString() };
    steps.push(s2);
    let humanDrafts = scheduledContent
      ? null
      : await draftHumanPostContent(
          {
            title: enrichedStory.title,
            summary: enrichedStory.summary,
            link: enrichedStory.link,
            sourceName: enrichedStory.sourceName,
            sourceHost: resolveSourceHost(enrichedStory.link),
            publishedAt: enrichedStory.publishedAt,
          },
          targets.map((platform) => platform.type),
          {
            workspaceId: schedule.workspaceId,
            rssSettings,
            thesis,
          }
        );
    let raterRounds: unknown = null;
    if (humanDrafts && isFeedGateEnabled()) {
      // Hold, never post, a fallback template or a draft the 3-run rater scores under 8 (rewrites up to 3 times first).
      const approved = await approveFeedDrafts(
        humanDrafts,
        {
          title: enrichedStory.title,
          summary: enrichedStory.summary,
          link: enrichedStory.link,
          sourceName: enrichedStory.sourceName,
        },
        schedule.workspaceId
      );
      humanDrafts = approved.drafts;
      raterRounds = approved.gate?.rounds ?? null;
    }
    const confirmStep: PipelineStep = {
      name: "thesis:confirm",
      status: "skipped",
    };
    steps.push(confirmStep);
    if (thesis) {
      const confirmText =
        resolveDraftForPlatform(humanDrafts?.contentByPlatform, targets[0]?.type) ?? "";
      confirmStep.status = "running";
      confirmStep.startedAt = new Date().toISOString();
      const confirm = confirmPostAgainstThesis(confirmText, thesis);
      confirmStep.completedAt = new Date().toISOString();
      if (!confirm.ok) {
        confirmStep.status = "failed";
        confirmStep.error = confirm.reasons.join("; ");
        throw new Error(`thesis:confirm: ${confirm.reasons.join("; ")}`);
      }
      confirmStep.status = "completed";
      confirmStep.output = { checked: confirm.checked };
    }

    const publishTargets = targets.map((platform) => {
      const platformType = scheduleContentPlatformKey(platform.type);
      const mediaUrl = (
        scheduledContent?.mediaUrlByPlatform[platformType] ??
        story.imageUrl ??
        undefined
      ) ?? undefined;

      const rawContent = scheduledContent
        ? scheduledContent.contentByPlatform[platformType] || scheduledContent.title
        : resolveDraftForPlatform(humanDrafts?.contentByPlatform, platform.type) ??
          enrichedStory.title;

      return {
        platform,
        content: rawContent,
        mediaUrl,
        mediaType: mediaUrl ? ("image" as const) : undefined,
        instagramContentType:
          platform.type === "instagram"
            ? scheduledContent?.instagramContentTypeByPlatform.instagram
            : undefined,
      };
    });
    s2.status = "completed";
    s2.completedAt = new Date().toISOString();
    s2.output = {
      rater: raterRounds,
      drafts: humanDrafts
        ? {
            source: humanDrafts.source,
            provider: humanDrafts.provider ?? null,
            model: humanDrafts.model ?? null,
            error: humanDrafts.error ?? null,
            qualityIssues: humanDrafts.qualityIssues ?? null,
          }
        : null,
      captions: publishTargets.map((target) => ({
        platform: target.platform.type,
        chars: target.content.length,
        content: target.content,
        mediaUrl: target.mediaUrl ?? null,
        mediaType: target.mediaType ?? null,
        instagramContentType: target.instagramContentType ?? null,
      })),
    };

    if (humanDrafts?.source === "fallback") {
      console.warn(
        `[image-post] caption:write used the deterministic fallback template (${runId}): ${
          humanDrafts.error ?? JSON.stringify(humanDrafts.qualityIssues ?? {})
        }`
      );
    }

    if (scheduledContent) {
      await assertScheduledMediaAvailable(publishTargets);
    }
    await assertPublicPublishMediaUrls(publishTargets);

    // 3. Publish (text only)
    if (deadlineHit) {
      throw new Error("Run deadline exceeded before publish; not publishing late");
    }
    const s3: PipelineStep = { name: "publish", status: "running", startedAt: new Date().toISOString() };
    steps.push(s3);
    const summary = await publishPlatformTargets(publishTargets);
    const results = summary.outcomes;
    const ok = results.filter((r) => r.success).map((r) => r.platform);
    const failed = results.filter(
      (result) => !result.success && result.classification !== "disabled"
    );
    const skipped = results.filter(
      (result) => result.classification === "disabled"
    );
    s3.status = failed.length > 0 ? "failed" : skipped.length > 0 ? "skipped" : "completed";
    s3.completedAt = new Date().toISOString();
    s3.output = {
      outcomes: results,
      published: summary.published,
      errors: summary.errors,
    };
    if (failed.length > 0) {
      s3.error = failed.map((result) => `${result.platform}: ${result.error}`).join("; ");
    }

    if (!scheduledContent) {
      await markPosted(story);
    } else if (scheduledContent.dedupKeys && scheduledContent.dedupKeys.length > 0) {
      await markDedupKeys(scheduledContent.dedupKeys, scheduledContent.title);
    }

    // Persist post + per-platform targets so the calendar/posts pages can show them
    const postId = crypto.randomUUID();
    const now = new Date();
    const firstSuccessful = publishTargets.find((t) =>
      results.find((r) => r.platform === t.platform.type && r.success)
    );
    const postContent =
      firstSuccessful?.content ??
      publishTargets[0]?.content ??
      story.title ??
      "";
    const postMediaUrl =
      firstSuccessful?.mediaUrl ??
      publishTargets[0]?.mediaUrl ??
      story.imageUrl ??
      null;
    const postContentType =
      postMediaUrl
        ? schedule.jobType === "avatar_video"
          ? "avatar_video"
          : "image"
        : "text";
    const postStatus = resolvePostStatusFromTargetResults(results);

    await db.insert(posts).values({
      id: postId,
      workspaceId: schedule.workspaceId,
      title: story.title ?? schedule.name,
      content: postContent,
      contentType: postContentType,
      mediaUrl: postMediaUrl ?? null,
      sourceUrl: story.link || null,
      sourceTitle: story.title ?? null,
      status: postStatus,
      publishedAt:
        postStatus === "published" || postStatus === "partial_failure"
          ? now
          : null,
      metadata: {
        sourceScheduleId: schedule.id,
        runId,
      },
      createdAt: now,
      updatedAt: now,
    });

    for (const target of publishTargets) {
      const result = results.find(
        (r) => r.platform === target.platform.type
      );
      const targetStatus = result?.success
        ? "published"
        : result?.classification === "disabled" ||
            result?.classification === "duplicate"
          ? "skipped"
          : "failed";

      await db.insert(postTargets).values({
        id: crypto.randomUUID(),
        postId,
        platformId: target.platform.id,
        status: targetStatus,
        publishedUrl: result?.postUrl ?? null,
        platformPostId: result?.postId ?? null,
        error:
          result?.classification === "disabled"
            ? null
            : result?.error ?? null,
        publishedAt: result?.success ? now : null,
        createdAt: now,
      });
    }

    await db.update(pipelineRuns).set({
      status: resolvePublishResultsStatus(results),
      postId,
      steps,
      durationMs: now.getTime() - startedAt.getTime(),
      completedAt: now,
    }).where(eq(pipelineRuns.id, runId));

    console.log(`[image-post] run ${runId} done — ${ok.length}/${results.length} → post ${postId}`);
  } catch (err) {
    if (!deadlineHit) {
      await fail(runId, steps, startedAt, err instanceof Error ? err.message : String(err));
    }
  } finally {
    clearTimeout(deadline);
  }
}

async function assertScheduledMediaAvailable(
  targets: Array<{ mediaUrl?: string }>
) {
  const uniqueMediaUrls = Array.from(
    new Set(
      targets
        .map((target) => target.mediaUrl?.trim())
        .filter((value): value is string => Boolean(value))
    )
  );

  for (const mediaUrl of uniqueMediaUrls) {
    const probe = await probeScheduleMediaUrl(mediaUrl);
    if (!probe.ok) {
      throw new Error(
        `Schedule media is stale and must be rehydrated before publish: ${probe.sourceUrl}`
      );
    }
  }
}

async function assertPublicPublishMediaUrls(targets: Array<{ mediaUrl?: string }>) {
  const uniqueMediaUrls = Array.from(
    new Set(
      targets
        .map((target) => target.mediaUrl?.trim())
        .filter((value): value is string => Boolean(value))
    )
  );

  for (const mediaUrl of uniqueMediaUrls) {
    if (!/^https?:\/\//i.test(mediaUrl) || !(await isSafeRemoteHttpUrl(mediaUrl))) {
      throw new Error(
        `Publish media URL must be public and platform-safe: ${mediaUrl}`
      );
    }
  }
}

function resolveDraftForPlatform(
  drafts: Record<string, string> | undefined,
  platformType: string
) {
  if (!drafts) return undefined;
  const normalized =
    platformType === "x" || platformType === "twitter"
      ? "twitter"
      : platformType.toLowerCase().startsWith("linkedin")
        ? "linkedin"
        : platformType.toLowerCase();
  return drafts[normalized] ?? drafts[platformType];
}

function scheduleContentPlatformKey(platformType: string) {
  const normalized = platformType.toLowerCase();
  if (normalized === "x") return "twitter";
  if (normalized === "linkedin_personal" || normalized === "linkedin_company") {
    return "linkedin";
  }
  return normalized;
}

function resolveSourceHost(value: string | undefined) {
  if (!value) return undefined;
  try {
    return new URL(value).hostname.replace(/^www\./, "");
  } catch {
    return undefined;
  }
}

async function fail(runId: string, steps: PipelineStep[], startedAt: Date, error: string) {
  console.error(`[image-post] run ${runId} FAILED: ${error}`);
  for (const step of steps) {
    if (step.status === "running") {
      step.status = "failed";
      step.error = error;
      step.completedAt = new Date().toISOString();
    }
  }
  await db.update(pipelineRuns).set({
    status: "failed", steps, error,
    durationMs: Date.now() - startedAt.getTime(),
    completedAt: new Date(),
  }).where(eq(pipelineRuns.id, runId));
}
