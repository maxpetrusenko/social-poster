read_when: running or extending the personal Medium article stage runner (slice 1)

# article_orchestrator

Stage runner for the personal Medium create path. Python 3.9, standard library only. The agent no longer decides the stage order: `stages.json` does. Independent stages run in parallel, every stage has a hard timeout, and `evals/stage-log.jsonl` records one row per attempt, with tokens.

Slice 1 fills `pick`, `pre_review_gate`, `package_gate`, `preview`, `write_v1`, `strategy_brief` and `gate_fix`. `intake`, `research`, `hero_brief`, `hero_image`, `judge`, `revise` and `verify_score` fail with `not_configured` in a real run; later slices fill them. Nothing here touches the live cron, `~/.hermes` or a mini checkout.

## Run

```
# whole graph offline: fake providers, no network, package under a temp shadow root
python3 scripts/run-article-orchestrator.py --article-id demo --dry-run

# choose where the package goes (never inside data/article-workspace)
python3 scripts/run-article-orchestrator.py --article-id demo --dry-run --shadow-root /tmp/orch-shadow

# other flags: --resume  --only <stage>  --with-preview  --allow-degraded-independence  --graph FILE  --roles FILE
```

Exit 0 ok, 1 failed, 3 `needs_human` (the gate still failed after 2 `gate_fix` runs; the summary names `evals/pre-review-gate.json`), 2 usage. The run summary is `evals/orchestrator-run.json`.

`--shadow-root` writes the package under that root and refuses a root inside the live article workspace. Under it, `preview` is off unless `--with-preview`, and the picker runs with `--no-record`.

## Rules the code enforces

- Graph errors (cycle, unknown dependency, missing or non-positive `timeout_s`, `max_runs` above 2) stop the run before any stage starts.
- A timeout kills the stage's whole process group, logs a `timeout` row, then applies `on_timeout`: `fail`, or `fallback`. A provider-list fallback re-runs the stage on those providers; a stage-id fallback runs that stage's body in place. The fallback attempt gets one fresh `timeout_s`.
- No `judge`, `taste` or `verifier` model stage starts unless the newest `pre_review_gate` row for the current article sha256 is `ok`. The check sits in the runner (`assert_review_allowed`, also inside `StageCtx.call_model`), so editing the graph does not remove it. The stage ids `judge` and `verify_score` stay gated even if their role is edited.
- `pre_review_gate` runs `node scripts/verify-article-package.mjs --phase pre-review` (six text-only checks, writes `evals/pre-review-gate.json`). On failure the runner runs `gate_fix` and re-gates. `gate_fix` runs at most 2 times, counted from the log, then the run ends `needs_human`. `revise` re-runs the gate on its new text. `gate_fix` edits the article in place and saves the old text to `evals/gate-fix/<n>-before.md`, so it does not use up a version number.
- Independence: the first enabled writer provider's family must differ from the judge and verifier families, or the run fails before any model call. `--allow-degraded-independence` logs `independence: degraded` with the reason on every row. At call time a judge or verifier provider whose family equals the family that actually wrote the text is skipped.
- A provider call refuses to run if `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY`, `GOOGLE_API_KEY` or `GOOGLE_GENERATIVE_AI_API_KEY` is set. `DEEPSEEK_API_KEY` is passed only to a provider named exactly `deepseek` and stripped for every other provider.
- `QuotaExceeded`, `AuthRequired` or a missing binary moves to the next provider and logs `fallback_used`. `Timeout`, `Malformed` and an unclassified non-zero exit stop the call. Nothing retries the same provider.

## Stage log row

`run_id, stage, invocation, attempt, start, end, seconds, status, provider, model, family, usage, usage_reason, exit_code, stderr_tail_path, input_hash, article_hash, reason, independence`.

- `status` is one of `ok`, `failed`, `timeout`, `skipped_resume`, `fallback_used`.
- `usage` is `{input, output, cache_read, cache_creation}` or null, and null always comes with `usage_reason`.

`scripts/stage-report.py <package>` reads this file first (`token_source: stage_log`) and needs no state.db for such a package.

`--resume` skips a stage when its outputs exist and its `input_hash` equals the newest logged one. The hash covers the stage definition, prompt file, role order and the output files of its dependencies. A skipped stage logs `skipped_resume`.

## Add a provider by data

Edit `roles.json` only. Add an entry under `providers`, then put its name in a role list.

```
"my_route": {"kind": "exec", "model": "some-model", "family": "somefamily", "enabled": true,
             "prompt_via": "stdin",
             "cmd": ["my-cli", "--model", "{model}", "-"]}
```

`cmd` placeholders: `{prompt_file}`, `{prompt}` (use with `"prompt_via": "arg"`), `{model}`, `{usage_file}` (a JSON file the command may write with `input_tokens` and `output_tokens`; Hermes `--usage-file` does). The command prints the answer on stdout. `kind: claude_cli` runs `claude -p --output-format json --model <model>`. Keep `enabled: false` until the route is proven; the default file marks codex, agy and the Gemini CLI that way (route probe 2026-12-11).

New quota or login wording goes in `failure_patterns.json` (one case-insensitive regex per line).

## Add a stage body

A stage id with a function in `bodies.py` (`REAL` table) runs it. A `"cmd": [...]` field on a stage in `stages.json` runs that command instead (`{pkg}` is the package dir), no code needed. Prompts live in `prompts/`; they carry the V6 rules lifted from `docs/hermes/youtube-medium-cron.prompt.txt` and the article-writer skill, and FRAMEWORK V6 stays the authority.

## Tests

`npm run test:orchestrator`, also run by `npm run test:unit` through `src/lib/__tests__/article-orchestrator.test.ts`. No model calls, no network.
