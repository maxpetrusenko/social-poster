import { describe, expect, it, vi } from "vitest";

vi.mock("server-only", () => ({}));

import type { BirdTweet } from "@/lib/replies/bird";
import type { SafeRemoteResponse } from "@/lib/safe-remote-fetch";
import {
  buildXLikedPlatformPostContent,
  detectThirdPartyProductLaunch,
  extractRawTweetUrls,
  resolveProductLaunchSources,
} from "../x-liked-autopost-format";
import { buildXLikedAutopostWriterPrompt } from "../x-liked-autopost-writer";
import { buildXLikedPlatformOverrides, resolveShortUrls } from "../x-liked-autopost";

const BLOODSHOT_SOURCE_URL = "https://x.com/builder_news/status/2136687239270736023";
const BLOODSHOT_TCO_URL = "https://t.co/w8rVjT1T8M";
const BLOODSHOT_REPO_URL = "https://github.com/anomalyco/bloodshot";
const BLOODSHOT_TEXT = [
  "Anomaly just open-sourced a tiny local screenshot studio for macOS.",
  "It's called Bloodshot, built in Zig and Swift.",
  "- instant window capture",
  "- clean background frames",
  "- local annotation tools",
  "The binary ships under 2 MB with zero Electron overhead.",
  "MIT licensed.",
  BLOODSHOT_TCO_URL,
].join("\n");

function mockResponse(status: number, location?: string): SafeRemoteResponse {
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: { get: (name: string) => (name.toLowerCase() === "location" ? (location ?? null) : null) },
    text: async () => "",
    arrayBuffer: async () => new ArrayBuffer(0),
  };
}

describe("third-party product release formatting and source resolution", () => {
  it("handles the Bloodshot post end-to-end with repo moved to a substantive first reply", () => {
    const tweet: BirdTweet = {
      id: "2136687239270736023",
      url: BLOODSHOT_SOURCE_URL,
      text: BLOODSHOT_TEXT,
      author: { username: "builder_news" },
      _raw: { legacy: { entities: { urls: [{ url: BLOODSHOT_TCO_URL }] } } },
    };

    expect(detectThirdPartyProductLaunch(BLOODSHOT_TEXT)).toBe(true);
    expect(extractRawTweetUrls({ tweet, rawText: BLOODSHOT_TEXT })).toContain(BLOODSHOT_TCO_URL);

    const productSource = resolveProductLaunchSources({
      tweet,
      rawText: BLOODSHOT_TEXT,
      resolvedUrls: [BLOODSHOT_REPO_URL],
      sourceUrl: BLOODSHOT_SOURCE_URL,
      authorHandle: "@builder_news",
    });
    expect(productSource).toEqual({
      isProductLaunch: true,
      repoUrl: BLOODSHOT_REPO_URL,
      productUrl: null,
      originalProductPostUrl: null,
      hasRequiredSource: true,
    });

    const formatted = buildXLikedPlatformPostContent({
      baseContent: [
        "anomaly dropped a lightweight mac screenshot tool.",
        "- instant window grab",
        "- framed exports",
        `repo: ${BLOODSHOT_REPO_URL}`,
        BLOODSHOT_SOURCE_URL,
      ].join("\n"),
      platformType: "x",
      media: null,
      sourceUrl: BLOODSHOT_SOURCE_URL,
      authorHandle: "@builder_news",
      sourceText: BLOODSHOT_TEXT,
      externalUrls: [BLOODSHOT_REPO_URL],
      productSource,
    });

    expect(formatted.mainContent).not.toContain(BLOODSHOT_REPO_URL);
    expect(formatted.mainContent).not.toContain(BLOODSHOT_SOURCE_URL);
    expect(formatted.mainContent).toContain("- instant window grab\n- framed exports");
    expect(formatted.quoteUrl).toBeUndefined();
    expect(formatted.firstComment).toBe(
      `full open source repo and build details for this release:\n${BLOODSHOT_REPO_URL}`
    );
    expect((formatted.firstComment ?? "").replace(/https?:\/\/\S+/g, "").trim().length).toBeGreaterThanOrEqual(40);
  });

  it("sets quoteUrl when quoting or linking an original product post on X", () => {
    const quotedTweet: BirdTweet = {
      id: "2136600000000000001",
      author: { username: "anomalyco" },
      text: "Introducing Bloodshot.",
    };
    const tweet: BirdTweet = {
      id: "2136687239270736023",
      url: BLOODSHOT_SOURCE_URL,
      text: BLOODSHOT_TEXT,
      quotedTweet,
      author: { username: "builder_news" },
    };

    const rawUrls = extractRawTweetUrls({ tweet, rawText: BLOODSHOT_TEXT });
    expect(rawUrls).toContain("https://x.com/anomalyco/status/2136600000000000001");

    const fromQuoted = resolveProductLaunchSources({
      tweet,
      rawText: BLOODSHOT_TEXT,
      resolvedUrls: [BLOODSHOT_REPO_URL],
      sourceUrl: BLOODSHOT_SOURCE_URL,
    });
    expect(fromQuoted.originalProductPostUrl).toBe(
      "https://x.com/anomalyco/status/2136600000000000001"
    );

    const fromLinked = resolveProductLaunchSources({
      tweet: { id: "2136687239270736023", url: BLOODSHOT_SOURCE_URL, text: BLOODSHOT_TEXT },
      rawText: BLOODSHOT_TEXT,
      resolvedUrls: [
        `${BLOODSHOT_SOURCE_URL}?s=20`,
        "https://x.com/anomalyco/status/2136600000000000002?s=46",
      ],
      sourceUrl: BLOODSHOT_SOURCE_URL,
    });
    expect(fromLinked.originalProductPostUrl).toBe(
      "https://x.com/anomalyco/status/2136600000000000002"
    );

    const formatted = buildXLikedPlatformPostContent({
      baseContent: "new lightweight mac screenshot app from anomaly.",
      platformType: "x",
      media: null,
      sourceUrl: BLOODSHOT_SOURCE_URL,
      productSource: fromLinked,
    });
    expect(formatted.quoteUrl).toBe("https://x.com/anomalyco/status/2136600000000000002");
  });

  it("marks product launches missing repo, product URL, and original post as unpublishable", () => {
    const productSource = resolveProductLaunchSources({
      rawText: "Someone just open-sourced a fast terminal markdown viewer written in Rust. MIT licensed.",
      resolvedUrls: [],
      sourceUrl: "https://x.com/random/status/1234567890",
    });

    expect(productSource.isProductLaunch).toBe(true);
    expect(productSource.hasRequiredSource).toBe(false);
    expect(productSource.repoUrl).toBeNull();
    expect(productSource.productUrl).toBeNull();
    expect(productSource.originalProductPostUrl).toBeNull();
  });

  it("excludes GitHub issue/PR links and supports official docs URLs", () => {
    const docsUrl = "https://docs.bloodshot.dev/quickstart";
    const productSource = resolveProductLaunchSources({
      rawText: "New open-source screenshot studio. It's called Bloodshot. Check the docs.\nhttps://github.com/anomalyco/bloodshot/issues/12",
      resolvedUrls: [
        "https://github.com/anomalyco/bloodshot/issues/12",
        "https://github.com/anomalyco/bloodshot/pull/15",
        docsUrl,
      ],
      sourceUrl: BLOODSHOT_SOURCE_URL,
    });

    expect(productSource.repoUrl).toBeNull();
    expect(productSource.productUrl).toBe(docsUrl);
    expect(productSource.hasRequiredSource).toBe(true);

    const formatted = buildXLikedPlatformPostContent({
      baseContent: "new local screenshot studio called bloodshot.",
      platformType: "x",
      media: null,
      sourceUrl: BLOODSHOT_SOURCE_URL,
      productSource,
    });
    expect(formatted.firstComment).toBe(
      `official product link and details for this release:\n${docsUrl}`
    );
    const nonUrlChars = (formatted.firstComment ?? "").replace(/https?:\/\/\S+/g, "").trim().length;
    expect(nonUrlChars).toBeGreaterThanOrEqual(40);
  });

  it("does not misclassify personal stories or pure opinion posts as product launches", () => {
    expect(
      detectThirdPartyProductLaunch("I went to a tech meetup today and learned a ton about hiring.")
    ).toBe(false);
    expect(
      detectThirdPartyProductLaunch("I think open-source tools are winning long term.")
    ).toBe(false);
    expect(
      detectThirdPartyProductLaunch("I am on the $200 Claude and $100 Codex plan this month.")
    ).toBe(false);
  });

  it("injects all 6 release breakdown angles and no-SKIP guidance into the writer prompt", () => {
    const productSource = resolveProductLaunchSources({
      rawText: BLOODSHOT_TEXT,
      resolvedUrls: [BLOODSHOT_REPO_URL],
      sourceUrl: BLOODSHOT_SOURCE_URL,
    });

    const prompt = buildXLikedAutopostWriterPrompt({
      authorHandle: "builder_news",
      sourceUrl: BLOODSHOT_SOURCE_URL,
      sourceText: BLOODSHOT_TEXT,
      externalUrls: [BLOODSHOT_REPO_URL],
      productSource,
      hasMedia: false,
      mediaType: null,
    });

    expect(prompt).toContain("Third-Party Product Release Breakdown");
    expect(prompt).toContain("Do NOT return SKIP");
    expect(prompt).toContain("1. Who released or open-sourced what");
    expect(prompt).toContain("2. Product name and language or stack");
    expect(prompt).toContain("3. Compact bullet list of concrete capabilities");
    expect(prompt).toContain("4. Standout technical spec or number");
    expect(prompt).toContain("5. Practical unlock");
    expect(prompt).toContain("6. License or availability kicker");
    expect(prompt).toContain("5+ word verbatim phrase");

    const regularPrompt = buildXLikedAutopostWriterPrompt({
      authorHandle: "someone",
      sourceUrl: "https://x.com/someone/status/55",
      sourceText: "Good planning beats raw speed.",
      hasMedia: false,
      mediaType: null,
    });
    expect(regularPrompt).not.toContain("Third-Party Product Release Breakdown");
  });

  it("persists firstComment and quoteUrl inside platformOverrides", () => {
    const repoReply = `full open source repo and build details for this release:\n${BLOODSHOT_REPO_URL}`;
    const quoteUrl = "https://x.com/anomalyco/status/2136600000000000001";
    const overrides = buildXLikedPlatformOverrides([
      { platform: { id: "plat-x-1" }, content: "clean release summary", firstComment: repoReply, quoteUrl },
      { platform: { id: "plat-li-1" }, content: "linkedin summary" },
    ]);

    expect(overrides).toEqual({
      "plat-x-1": { caption: "clean release summary", firstComment: repoReply, quoteUrl },
      "plat-li-1": { caption: "linkedin summary" },
    });
  });

  it("resolves t.co redirects cleanly, skips non-t.co URLs, and falls back on error", async () => {
    const fetchFn = vi.fn(async (url: string) => {
      if (url === BLOODSHOT_TCO_URL) return mockResponse(301, "https://t.co/hopTwo123");
      if (url === "https://t.co/hopTwo123") return mockResponse(302, BLOODSHOT_REPO_URL);
      if (url === "https://t.co/broken") throw new Error("timeout");
      return mockResponse(404);
    });

    const resolved = await resolveShortUrls(
      [BLOODSHOT_TCO_URL, "https://docs.example.com/guide", "https://t.co/broken"],
      fetchFn
    );

    expect(resolved).toEqual([BLOODSHOT_REPO_URL, "https://docs.example.com/guide", "https://t.co/broken"]);
    expect(fetchFn).toHaveBeenCalledTimes(3);
    expect(fetchFn).toHaveBeenNthCalledWith(1, BLOODSHOT_TCO_URL, expect.objectContaining({ method: "HEAD", redirect: "manual" }));
    expect(fetchFn).not.toHaveBeenCalledWith("https://docs.example.com/guide", expect.anything());
  });
});
