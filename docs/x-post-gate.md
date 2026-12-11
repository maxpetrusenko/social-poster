# X post gate

One deterministic pre-publish check for every X post from @petrusenko_max. No LLM, no network: the same text and history give the same verdict.

Rules live in `config/x-post-rules.json`. Each rule has an `id`, a `type`, the post `kinds` it covers (`original`, `reply`, `quote`), a `severity` (`block` by default, or `warn`) and `phases` (`publish`, `schedule`). Thresholds sit in the rule, so changing a limit or adding a rule of an existing type needs no code. An unknown rule type or unknown lint name warns (`gate_error`) and never blocks. Rule types: `max_per_day` (optional `hours`), `max_per_rolling`, `max_per_author_per_day`, `min_gap_minutes`, `exact_duplicate`, `near_duplicate`, `canned_reply`, `regex_block`, `regex_per_day`, `min_text_chars`, `link_relay_shape`, `max_links`, `quiet_hours`, `max_length`, `builtin_lint` (reuses `no-ai-slop.ts`, `x-voice-lint.ts`, `human-post-quality.ts`; on the mini `xr_voice.lint` and `x_reply_core.lint_reply`).

Output: `{"verdict":"pass|block","failures":[{"rule_id","detail"}],"warnings":[...]}`. Exit 0 pass, 1 block, 2 error.

## Failure policy

- Content rules (duplicates, lints, bait, caps over history) stay fail-closed: they block.
- Infra and config errors fail open, with a loud `console.error` and a `gate_error` warning in the verdict: history/DB errors (the content rules still run without SMM history), a throwing rule, or a failure of the gate itself. A malformed or unreadable rules file falls back to the last config that parsed, then to the bundled defaults.

## Scope

- The rules are Max-specific. `evaluateXPost` applies them only when the target account handle matches config `handle` (or `handle_aliases`); other accounts pass untouched. An unknown account handle keeps the rules on. If the platform row's handle differs from `petrusenko_max`, add it to `handle_aliases`.
- App history is filtered by workspace + X account (platform id, account id or handle), so another workspace's or account's posts never count.

## Publish phase

- quiet_hours is judged against the post's `scheduled_at` when present, and skipped when the slot already passed the schedule-phase gate (`slotApproved`). A late cron or a retry does not fail. Every other rule uses the real publish time.
- Due and near-term (next 24h) scheduled posts of other posts count toward caps and spacing. `scheduled`/`publishing` rows older than 24h are stale and ignored.

## Ledger

The prod SMM gate counts SMM history only. Posts made by Hermes (replies, quotes, news posts) are gated by the mini twin (`x_post_gate.py`), which reads the Hermes ledger. Set `X_POST_GATE_LEDGER` to a ledger file reachable by the app to merge it in; if unset, the app logs a one-time startup warning and carries on.

## CLI

    npm run x-post-gate -- check --kind original --text "..." [--media] [--link] [--self-reply] \
      [--scheduled-at ISO] [--lane NAME] [--author HANDLE] [--account-handle H] [--slot-approved] [--db PATH] [--ledger PATH]

History comes from the SMM SQLite (`--db`, `SMM_DB_PATH`) and the Hermes ledger (`--ledger`, `X_POST_GATE_LEDGER`). The mini has the same CLI as `x-post-gate` (`~/.hermes/scripts/x_post_gate.py`), reading the ledger at `~/.hermes/state/x_post_gate/ledger.jsonl`.

## Where it runs

- `publishPlatformTargets` (publish-service.ts) before each X target, and `publishToBird` for direct callers.
- Schedule time: `POST /api/posts` and `POST /api/posts/[id]` (edit) return 422 when the slot breaks a `schedule` phase rule (caps, spacing, quiet hours).
- Mini: `x_reply_transport.call` (reply and quote), `xr.py` publish, `x_grokbot_fallback_publish.py`, `x_bird_post.py`.

`X_POST_GATE_MODE=enforce|warn|off` (default `enforce` in the app). On the mini the mode file `~/.hermes/state/x_post_gate/mode` is `warn` until someone sets `enforce`; warn logs would-block rows to `decisions.jsonl`.

## Keeping the two engines in sync

`scripts/sync-x-post-rules.sh` copies the rules and `config/x-post-gate-vectors.json` to `~/.hermes/config/` on the mini and checks the hashes. The vectors run in vitest and in `test_x_post_gate.py`; both engines must give the same pass or block and the same rule ids.

## Rule telemetry

`decisions.jsonl` only holds blocks and warns, so a rule that always passes looks the same as one that never runs. Every gate run now also appends one row to `rule_evals.jsonl` (next to `decisions.jsonl` on the mini; for the app set `X_POST_GATE_EVALS=/path/rule_evals.jsonl`, unset means off):

    {"ts":"2026-12-11T18:00:00+00:00","kind":"reply","phase":"publish","mode":"enforce","verdict":"pass",
     "rules":[["near_duplicate","pass"],["style_lowercase","skipped","kind"],["reply_hourly_cap","block"]]}

Outcomes: `pass`, `warn`, `block` (the rule ran) and `skipped` with a reason (`runtime`, `kind`, `phase`, `lane`, `account`, `unknown_type`, `slot_approved`, `error`). Rule ids and outcomes only, no post text. Telemetry is best effort and never changes a verdict; the `decisions.jsonl` format is unchanged.

Rotation: at 8 MB (about 40 days at 150 runs a day) the file is renamed to `rule_evals.<UTC stamp>.jsonl` beside it; rotated files older than 120 days are deleted, so a 90-day report always has its data. The report reads the live file plus every rotated file that can hold rows in the window. `X_POST_GATE_EVALS_MAX_BYTES` overrides the cap. All of it is best effort: any filesystem error is swallowed and never changes or delays a decision. If `x_post_gate_evals.py` is missing next to `x_post_gate.py` on the mini, the gate prints one stderr line per process and carries on.

Parity: `config/x-post-gate-trace-vectors.json` pins the per-rule outcomes both engines must record for the same input (TS: `rule-evals.test.ts`, Python: `test_x_post_gate_evals.py`; `sync-x-post-rules.sh` copies the file to the mini).

Report (evaluations = pass + warn + block; skipped is shown separately; rules in the rules file that never appear show 0):

    python3 x_post_gate_evals.py report [--days 30] [--json] [--file PATH] [--rules PATH]     # mini
    npm run x-post-gate-report -- --file PATH [--days 30] [--json] [--rules PATH]             # app

Pruning hint: `evals > 0, warns = 0, blocks = 0` over a long window = runs and always passes; `evals = 0` = never runs (check its `kinds`, `phases`, `lanes`).

The Python gate is not in git on the mini. The patched `x_post_gate.py`, the new `x_post_gate_evals.py` and their tests live in `scripts/hermes-mirror/` with `x_post_gate.py.diff` against the file on the mini as of 2026-12-11; copy them to `~/.hermes/scripts/` to deploy.
