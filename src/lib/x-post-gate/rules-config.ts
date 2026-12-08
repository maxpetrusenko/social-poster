import fs from "node:fs";
import bundled from "../../../config/x-post-rules.json";
import type { XGateConfig } from "./types";

function validate(raw: unknown): XGateConfig {
  const config = raw as XGateConfig;
  if (!config || typeof config !== "object" || !Array.isArray(config.rules) || typeof config.timezone !== "string") {
    throw new Error("x-post-rules config is malformed");
  }
  try {
    new Intl.DateTimeFormat("en-US", { timeZone: config.timezone });
  } catch {
    throw new Error(`x-post-rules config has an invalid timezone "${config.timezone}"`);
  }
  if (config.handle !== undefined && typeof config.handle !== "string") {
    throw new Error("x-post-rules config handle must be a string");
  }
  if (
    config.handle_aliases !== undefined &&
    (!Array.isArray(config.handle_aliases) || config.handle_aliases.some((a) => typeof a !== "string"))
  ) {
    throw new Error("x-post-rules config handle_aliases must be an array of strings");
  }
  for (const rule of config.rules) {
    if (!rule || typeof rule !== "object" || typeof rule.id !== "string" || typeof rule.type !== "string") {
      throw new Error("x-post-rules config has a rule without string id and type");
    }
    for (const key of ["runtimes", "kinds", "phases", "lanes"]) {
      const value = (rule as Record<string, unknown>)[key];
      if (value !== undefined && !Array.isArray(value)) {
        throw new Error(`x-post-rules rule ${rule.id} has a non-array ${key}`);
      }
    }
  }
  return config;
}

/** Strict loader (CLI): X_POST_GATE_RULES points at an alternate rules file, otherwise the bundled config. Throws when malformed. */
export function loadXGateConfig(): XGateConfig {
  const override = process.env.X_POST_GATE_RULES;
  return validate(override ? JSON.parse(fs.readFileSync(override, "utf8")) : bundled);
}

let lastKnownGood: XGateConfig | null = null;

/**
 * Fail-open loader (app): a malformed or unreadable config never stops a publish.
 * Falls back to the last config that parsed, then to the bundled defaults. `errors` carries the reason for a gate_error warning.
 */
export function loadXGateConfigSafe(): { config: XGateConfig; errors: string[] } {
  try {
    const config = loadXGateConfig();
    lastKnownGood = config;
    return { config, errors: [] };
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    const fallback = lastKnownGood ?? (bundled as unknown as XGateConfig);
    const from = lastKnownGood ? "last-known-good config" : "built-in defaults";
    console.error(`[x-post-gate] config load failed, using ${from}: ${message}`);
    return { config: fallback, errors: [`config load failed (${message}), using ${from}`] };
  }
}

/** Test hook. */
export function resetLastKnownGood(): void {
  lastKnownGood = null;
}
