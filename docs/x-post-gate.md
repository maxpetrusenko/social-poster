# X post gate

One deterministic pre-publish check for every X post from @petrusenko_max. No LLM, no network: the same text and history give the same verdict.

Rules live in `config/x-post-rules.json`. Each rule has an `id`, a `type`, the post `kinds` it covers (`original`, `reply`, `quote`), a `severity` (`block` by default, or `warn`) and `phases` (`publish`, `schedule`). Thresholds sit in the rule, so changing a limit or adding a rule of an existing type needs no code. An unknown rule type blocks (fail closed). Rule types: `max_per_day` (optional `hours`), `max_per_rolling`, `max_per_author_per_day`, `min_gap_minutes`, `exact_duplicate`, `near_duplicate`, `canned_reply`, `regex_block`, `regex_per_day`, `min_text_chars`, `link_relay_shape`, `max_links`, `quiet_hours`, `max_length`, `builtin_lint` (reuses `no-ai-slop.ts`, `x-voice-lint.ts`, `human-post-quality.ts`; on the mini `xr_voice.lint` and `x_reply_core.lint_reply`).

Output: `{"verdict":"pass|block","failures":[{"rule_id","detail"}],"warnings":[...]}`. Exit 0 pass, 1 block, 2 error.

## CLI

    npm run x-post-gate -- check --kind original --text "..." [--media] [--link] [--self-reply] \
      [--scheduled-at ISO] [--lane NAME] [--author HANDLE] [--db PATH] [--ledger PATH]

History comes from the SMM SQLite (`--db`, `SMM_DB_PATH`) and the Hermes ledger (`--ledger`, `X_POST_GATE_LEDGER`). The mini has the same CLI as `x-post-gate` (`~/.hermes/scripts/x_post_gate.py`), reading the ledger at `~/.hermes/state/x_post_gate/ledger.jsonl`.

## Where it runs

- `publishPlatformTargets` (publish-service.ts) before each X target, and `publishToBird` for direct callers.
- Schedule time: `POST /api/posts` and `POST /api/posts/[id]` (edit) return 422 when the slot breaks a `schedule` phase rule (caps, spacing, quiet hours).
- Mini: `x_reply_transport.call` (reply and quote), `xr.py` publish, `x_grokbot_fallback_publish.py`, `x_bird_post.py`.

`X_POST_GATE_MODE=enforce|warn|off` (default `enforce` in the app). On the mini the mode file `~/.hermes/state/x_post_gate/mode` is `warn` until someone sets `enforce`; warn logs would-block rows to `decisions.jsonl`.

## Keeping the two engines in sync

`scripts/sync-x-post-rules.sh` copies the rules and `config/x-post-gate-vectors.json` to `~/.hermes/config/` on the mini and checks the hashes. The vectors run in vitest and in `test_x_post_gate.py`; both engines must give the same pass or block and the same rule ids.
