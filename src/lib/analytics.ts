import posthog from "posthog-js";

/** Capture a conversion event. No-op until PostHog has initialised (no key, no network). */
export function track(event: string, props?: Record<string, unknown>): void {
  if (typeof window === "undefined" || !posthog.__loaded) return;
  posthog.capture(event, props);
}
