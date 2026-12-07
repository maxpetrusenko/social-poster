let logged = false;

/** Log once at startup when no Hermes ledger is configured: the gate then counts SMM history only. Never throws. */
export function logLedgerNoticeOnce(): void {
  if (logged) return;
  logged = true;
  if (!process.env.X_POST_GATE_LEDGER) {
    console.warn(
      "[x-post-gate] X_POST_GATE_LEDGER is unset: the gate counts SMM history only; Hermes posts are gated by the mini twin (x_post_gate.py)."
    );
  }
}

/** Test hook. */
export function resetLedgerNotice(): void {
  logged = false;
}
