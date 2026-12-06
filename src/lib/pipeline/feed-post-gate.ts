import { resolveWritingRuntimes } from "@/lib/model-runtime";
import { preferDeepseekOnly } from "@/lib/writing-runtime-filter";
import { callWritingModel, extractResponsesText } from "@/lib/writing-model";
import {
  assessPostQuality,
  cleanHumanPostDraft,
  sanitizeHumanPostStory,
  type PostQualityStory,
} from "./human-post-quality";
import { gatePost, type GateResult } from "./post-rater";
import type { HumanPostDrafts } from "./human-post-writer";

const MODEL = process.env.OPENAI_SOCIAL_POST_MODEL || "gpt-4.1-mini";

export class FeedPostHold extends Error {
  constructor(message: string, readonly rounds: GateResult["rounds"] = []) {
    super(`caption:hold: ${message}`);
    this.name = "FeedPostHold";
  }
}

async function ask(name: string, prompt: string, workspaceId: string | null, json: boolean) {
  const runtimes = preferDeepseekOnly(
    await resolveWritingRuntimes({ workspaceId, fallbackModel: MODEL, slot: "writing" })
  );
  const result = await callWritingModel({
    runtimes,
    name,
    prompt,
    json,
    fallbackModel: MODEL,
    slot: "writing",
    workspaceId,
    tags: ["pipeline", "feed-post-gate"],
    metadata: { source: "pipeline" },
  });
  return (extractResponsesText(result.data) || result.text || "").trim();
}

export function isFeedGateEnabled() {
  return process.env.FEED_POST_RATER !== "off";
}

/**
 * Nothing unattended goes out on the deterministic template or below the rater bar.
 * Fallback drafts ("HN: <headline>...") averaged 0.75 likes; they are held instead of posted.
 * The twitter draft is rated (value, facts, voice 8+, 3 runs) and rewritten up to 3 times on the rater's reasons.
 * Returns the drafts with the approved twitter text, or throws FeedPostHold.
 */
export async function approveFeedDrafts(
  drafts: HumanPostDrafts,
  story: PostQualityStory,
  workspaceId: string | null,
  deps: { rate?: (p: string) => Promise<string>; rewrite?: (p: string) => Promise<string> } = {}
): Promise<{ drafts: HumanPostDrafts; gate: GateResult | null }> {
  if (drafts.source === "fallback") {
    throw new FeedPostHold(
      `deterministic fallback template is never posted (${drafts.error ?? JSON.stringify(drafts.qualityIssues ?? {})})`.slice(0, 400)
    );
  }
  const twitter = drafts.contentByPlatform.twitter;
  if (!twitter) return { drafts, gate: null };

  const clean = sanitizeHumanPostStory(story);
  const facts = [`Title: ${clean.title}`, `Source: ${clean.sourceName ?? "unknown"}`, clean.summary ? `Summary: ${clean.summary}` : ""]
    .filter(Boolean)
    .join("\n");

  const gate = await gatePost({
    text: twitter,
    facts,
    rate: deps.rate ?? ((p) => ask("pipeline-feed-post-rater", p, workspaceId, true)),
    rewrite: deps.rewrite ?? ((p) => ask("pipeline-feed-post-rewrite", p, workspaceId, false)),
    clean: (c) => cleanHumanPostDraft(c.replace(/^["'`]+|["'`]+$/g, ""), "twitter"),
    hardCheck: (c) => assessPostQuality(c, clean, "twitter").reasons,
  });
  if (!gate.ok) {
    const last = gate.rounds[gate.rounds.length - 1];
    throw new FeedPostHold(
      `rater ${last?.status ?? "NOT_RUN"} after ${gate.rounds.length} round(s): ${(last?.reasons ?? []).join("; ")}`.slice(0, 400),
      gate.rounds
    );
  }
  return {
    drafts: { ...drafts, contentByPlatform: { ...drafts.contentByPlatform, twitter: gate.text } },
    gate,
  };
}
