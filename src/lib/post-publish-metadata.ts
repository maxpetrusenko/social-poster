import type { ImageSpec } from "@/lib/platform-specs";

export type InstagramPublishContentType = "feed" | "reel" | "story" | "carousel";

export type StoredPlatformOverride = {
  caption?: string;
  firstComment?: string;
  format?: string;
  quoteUrl?: string;
  collaborators?: string[];
};

export type PostPublishMetadata = {
  quoteUrl?: string;
  platformOverrides: Record<string, StoredPlatformOverride>;
  previewSpecs: Record<string, ImageSpec>;
  mediaUrls: string[];
  mediaUrlsByPlatformId: Record<string, string[]>;
  mediaUrlsByPlatformType: Record<string, string[]>;
  mediaUrlByPlatformId: Record<string, string>;
  mediaUrlByPlatformType: Record<string, string>;
};

export type PublishPlatformIdentity = {
  id: string;
  type: string;
};

export function normalizePostPublishMetadata(
  value: unknown
): PostPublishMetadata {
  const record = isRecord(value) ? value : {};
  const mediaUrls = readStringArray(record.mediaUrls);
  const mediaUrlsByPlatformId = readStringArrayMap(record.mediaUrlsByPlatformId);
  const mediaUrlsByPlatformType = readStringArrayMap(record.mediaUrlsByPlatformType);
  const legacyMediaUrlsByPlatformId = readStringMap(record.mediaUrlByPlatformId);
  const legacyMediaUrlsByPlatformType = readStringMap(record.mediaUrlByPlatformType);
  const quoteUrl = typeof record.quoteUrl === "string" ? record.quoteUrl.trim() : "";

  return {
    ...(quoteUrl ? { quoteUrl } : {}),
    platformOverrides: readOverrideMap(record.platformOverrides),
    previewSpecs: readPreviewSpecMap(record.previewSpecs),
    mediaUrls,
    mediaUrlsByPlatformId,
    mediaUrlsByPlatformType,
    mediaUrlByPlatformId: mediaUrlsToStringMap(mediaUrlsByPlatformId, legacyMediaUrlsByPlatformId),
    mediaUrlByPlatformType: mediaUrlsToStringMap(mediaUrlsByPlatformType, legacyMediaUrlsByPlatformType),
  };
}

export function resolvePlatformOverride(
  metadata: PostPublishMetadata,
  platform: PublishPlatformIdentity
): StoredPlatformOverride {
  return (
    metadata.platformOverrides[platform.id] ??
    metadata.platformOverrides[platform.type] ??
    {}
  );
}

/**
 * Resolves the effective quote URL for a target platform, checking per-platform
 * ID override, then platform type override, then top-level post metadata.
 */
export function resolvePlatformQuoteUrl(
  metadata: PostPublishMetadata,
  platform: PublishPlatformIdentity
): string | undefined {
  const overrideUrl =
    metadata.platformOverrides[platform.id]?.quoteUrl?.trim() ||
    metadata.platformOverrides[platform.type]?.quoteUrl?.trim();
  if (overrideUrl) return overrideUrl;
  const topLevelUrl = metadata.quoteUrl?.trim();
  return topLevelUrl || undefined;
}

const QUOTE_URL_ERROR =
  "Invalid quoteUrl: expected https://x.com/<user>/status/<id> or https://twitter.com/<user>/status/<id>.";

function parseQuoteStatusUrl(url: string): { normalizedUrl: string; statusId: string } {
  const trimmed = url.trim();
  if (/\s/.test(trimmed)) {
    throw new Error(QUOTE_URL_ERROR);
  }

  let parsed: URL;
  try {
    parsed = new URL(trimmed);
  } catch {
    throw new Error(QUOTE_URL_ERROR);
  }

  const host = parsed.hostname.toLowerCase().replace(/^(?:www|mobile)\./, "");
  const pathMatch = parsed.pathname.match(
    /^\/(?:(i\/web)|([A-Za-z0-9_]+))\/status\/([1-9]\d*)\/?$/
  );

  if (
    parsed.protocol !== "https:" ||
    (host !== "x.com" && host !== "twitter.com") ||
    parsed.port !== "" ||
    parsed.username !== "" ||
    parsed.password !== "" ||
    !pathMatch
  ) {
    throw new Error(QUOTE_URL_ERROR);
  }

  const actor = pathMatch[1] ? "i/web" : pathMatch[2];
  const statusId = pathMatch[3];
  return {
    normalizedUrl: `https://${host}/${actor}/status/${statusId}`,
    statusId,
  };
}

/**
 * Validates and normalizes an X or Twitter status URL for quote-posting.
 * Mirrors bird-publisher.ts so stored URLs match what Bird accepts.
 */
export function normalizeQuoteStatusUrl(url?: string): string | undefined {
  const trimmed = url?.trim();
  if (!trimmed) return undefined;
  return parseQuoteStatusUrl(trimmed).normalizedUrl;
}

/**
 * Appends a normalized quote status URL unless the content already contains
 * a status URL with the same status ID.
 */
export function applyQuoteUrl(content: string, quoteUrl?: string): string {
  const trimmed = quoteUrl?.trim();
  if (!trimmed) return content;

  const { normalizedUrl, statusId } = parseQuoteStatusUrl(trimmed);
  const existingStatusPattern = new RegExp(
    `https?:\\/\\/(?:(?:www|mobile)\\.)?(?:x\\.com|twitter\\.com)\\/(?:i\\/web|[A-Za-z0-9_]+)\\/status\\/${statusId}(?=$|[^0-9])`,
    "i"
  );
  if (existingStatusPattern.test(content)) {
    return content;
  }

  const base = content.trimEnd();
  return base ? `${base}\n${normalizedUrl}` : normalizedUrl;
}

function normalizeOptionalQuoteUrlField(
  value: unknown
): { ok: true; quoteUrl?: string } | { ok: false; error: string } {
  if (value === undefined || value === null) {
    return { ok: true, quoteUrl: undefined };
  }
  if (typeof value !== "string") {
    return { ok: false, error: QUOTE_URL_ERROR };
  }
  try {
    return { ok: true, quoteUrl: normalizeQuoteStatusUrl(value) };
  } catch (error) {
    return { ok: false, error: error instanceof Error ? error.message : QUOTE_URL_ERROR };
  }
}

/**
 * Validates top-level `quoteUrl` and every `platformOverrides[key].quoteUrl`
 * before persisting post metadata, returning normalized copies when valid.
 */
export function validateQuoteUrlOverrides(input: {
  quoteUrl?: unknown;
  platformOverrides?: unknown;
}):
  | { ok: true; quoteUrl?: string; platformOverrides: Record<string, unknown> }
  | { ok: false; error: string } {
  const topLevel = normalizeOptionalQuoteUrlField(input.quoteUrl);
  if (!topLevel.ok) return topLevel;

  const rawOverrides = isRecord(input.platformOverrides) ? input.platformOverrides : {};
  const nextOverrides: Record<string, unknown> = {};

  for (const [key, value] of Object.entries(rawOverrides)) {
    if (!isRecord(value) || !Object.prototype.hasOwnProperty.call(value, "quoteUrl")) {
      nextOverrides[key] = value;
      continue;
    }

    const validated = normalizeOptionalQuoteUrlField(value.quoteUrl);
    if (!validated.ok) return validated;

    const nextEntry = { ...value };
    if (validated.quoteUrl) {
      nextEntry.quoteUrl = validated.quoteUrl;
    } else {
      delete nextEntry.quoteUrl;
    }
    nextOverrides[key] = nextEntry;
  }

  return {
    ok: true,
    quoteUrl: topLevel.quoteUrl,
    platformOverrides: nextOverrides,
  };
}

export function resolvePlatformMediaUrls(
  metadata: PostPublishMetadata,
  platform: PublishPlatformIdentity,
  fallbackMediaUrl: string | null | undefined
): string[] {
  const platformMediaUrls =
    metadata.mediaUrlsByPlatformId[platform.id] ??
    metadata.mediaUrlsByPlatformType[platform.type] ??
    [];

  if (platformMediaUrls.length > 0) {
    return platformMediaUrls;
  }

  if (metadata.mediaUrls.length > 0) {
    return metadata.mediaUrls;
  }

  const legacyUrl =
    metadata.mediaUrlByPlatformId[platform.id] ??
    metadata.mediaUrlByPlatformType[platform.type] ??
    "";
  if (legacyUrl) {
    return [legacyUrl];
  }

  const fallbackUrl = fallbackMediaUrl?.trim();
  return fallbackUrl ? [fallbackUrl] : [];
}

export function resolvePlatformMediaUrl(
  metadata: PostPublishMetadata,
  platform: PublishPlatformIdentity,
  fallbackMediaUrl: string | null | undefined
): string | undefined {
  return (
    resolvePlatformMediaUrls(metadata, platform, fallbackMediaUrl)[0] ??
    undefined
  );
}

export function resolveInstagramContentType(input: {
  platformType: string;
  format?: string | null;
  contentType: string;
  mediaUrlCount?: number;
}): InstagramPublishContentType | undefined {
  const platformType = input.platformType.toLowerCase();
  if (platformType !== "instagram" && platformType !== "instagram_personal") {
    return undefined;
  }

  const format = input.format?.toLowerCase();
  if (format === "story") return "story";
  if (format === "reel") return "reel";
  if (format === "carousel") return "carousel";
  if (format === "feed") return "feed";
  if ((input.mediaUrlCount ?? 0) > 1) return "carousel";
  if (input.contentType === "video" || input.contentType === "avatar_video") {
    return "reel";
  }

  return "feed";
}

function readOverrideMap(value: unknown): Record<string, StoredPlatformOverride> {
  if (!isRecord(value)) return {};
  const output: Record<string, StoredPlatformOverride> = {};

  for (const [key, item] of Object.entries(value)) {
    if (!isRecord(item)) continue;
    const override: StoredPlatformOverride = {};
    if (typeof item.caption === "string") override.caption = item.caption;
    if (typeof item.firstComment === "string") override.firstComment = item.firstComment;
    if (typeof item.format === "string") override.format = item.format;
    if (typeof item.quoteUrl === "string" && item.quoteUrl.trim()) {
      override.quoteUrl = item.quoteUrl.trim();
    }
    if (Array.isArray(item.collaborators)) {
      override.collaborators = item.collaborators.filter(
        (entry): entry is string => typeof entry === "string" && entry.trim().length > 0
      );
    }
    output[key] = override;
  }

  return output;
}

function readPreviewSpecMap(value: unknown): Record<string, ImageSpec> {
  if (!isRecord(value)) return {};
  const output: Record<string, ImageSpec> = {};

  for (const [key, item] of Object.entries(value)) {
    if (!isRecord(item)) continue;
    if (typeof item.width !== "number" || typeof item.height !== "number") continue;
    output[key] = {
      label: typeof item.label === "string" ? item.label : "Post",
      width: item.width,
      height: item.height,
      aspect: typeof item.aspect === "string" ? item.aspect : `${item.width}:${item.height}`,
      minWidth: typeof item.minWidth === "number" ? item.minWidth : undefined,
      minHeight: typeof item.minHeight === "number" ? item.minHeight : undefined,
      maxSizeMb: typeof item.maxSizeMb === "number" ? item.maxSizeMb : undefined,
    };
  }

  return output;
}

function readStringMap(value: unknown): Record<string, string> {
  if (!isRecord(value)) return {};
  const output: Record<string, string> = {};

  for (const [key, item] of Object.entries(value)) {
    if (typeof item === "string" && item.trim()) {
      output[key] = item.trim();
    }
  }

  return output;
}

export function readStringArrayMap(value: unknown): Record<string, string[]> {
  if (!isRecord(value)) return {};
  const output: Record<string, string[]> = {};

  for (const [key, item] of Object.entries(value)) {
    const normalized = readStringArray(item);
    if (normalized.length > 0) {
      output[key] = normalized;
    }
  }

  return output;
}

export function readStringArray(value: unknown): string[] {
  if (typeof value === "string") {
    const trimmed = value.trim();
    return trimmed ? [trimmed] : [];
  }

  if (!Array.isArray(value)) return [];

  return value
    .filter((entry): entry is string => typeof entry === "string")
    .map((entry) => entry.trim())
    .filter((entry) => entry.length > 0);
}

function mediaUrlsToStringMap(
  primary: Record<string, string[]>,
  fallback: Record<string, string>
): Record<string, string> {
  const output: Record<string, string> = { ...fallback };

  for (const [key, urls] of Object.entries(primary)) {
    if (urls.length > 0) {
      output[key] = urls[0];
    }
  }

  return output;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}
