import fs from "node:fs";
import bundled from "../../../config/x-post-rules.json";
import type { XGateConfig } from "./types";

/** X_POST_GATE_RULES points at an alternate rules file (the mini mirror, tests). Otherwise the bundled config. */
export function loadXGateConfig(): XGateConfig {
  const override = process.env.X_POST_GATE_RULES;
  const config = (override ? JSON.parse(fs.readFileSync(override, "utf8")) : bundled) as XGateConfig;
  if (!config || !Array.isArray(config.rules) || typeof config.timezone !== "string") {
    throw new Error("x-post-rules config is malformed");
  }
  return config;
}
