/** X_POST_GATE_MODE: enforce (default) | warn (log, never block) | off (skip; unit tests of other modules). */
export type XGateMode = "enforce" | "warn" | "off";

export function gateMode(): XGateMode {
  const mode = (process.env.X_POST_GATE_MODE ?? "enforce").toLowerCase();
  return mode === "off" || mode === "warn" ? mode : "enforce";
}
