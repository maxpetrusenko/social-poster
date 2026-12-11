read_when: running or extending the personal Medium article stage runner (slice 1)

# article_orchestrator

Stage runner for the personal Medium create path. Python 3.9, standard library only. The agent no longer decides the stage order: `stages.json` does. Independent stages run in parallel, every stage has a hard timeout, and `evals/stage-log.jsonl` records one row per attempt, with tokens.

Slice 1 fills `pick`, `pre_review_gate`, `package_gate`, `preview`, `write_v1`, `strategy_brief`, `gate_fix`, `hero_brief`, `hero_image` and `hero_gate`. The feedback round (below) fills `feedback`, `revise`, `links_retained`, `link_fix`, `rubric_before`, `judge`, `pairwise_ab`, `pairwise_ba` and `judge_round`. `intake`, `research` and `verify_score` fail with `not_configured` in a real run; later slices fill them. Nothing here touches the live cron, `~/.hermes` or a mini checkout.

## Run

```
# whole graph offline: fake providers, no network, package under a temp shadow root
python3 scripts/run-article-orchestrator.py --article-id demo --dry-run

# choose where the package goes (never inside data/article-workspace)
python3 scripts/run-article-orchestrator.py --article-id demo --dry-run --shadow-root /tmp/orch-shadow

# other flags: --resume  --only <stage>  --with-preview  --allow-degraded-independence  --graph FILE  --roles FILE
```

Exit 0 ok, 1 failed, 3 `needs_human` (the gate still failed after 2 `gate_fix` runs; the summary names `evals/pre-review-gate.json`), 2 usage. The run summary is `evals/orchestrator-run.json`.

`--shadow-root` (or `--dry-run`, which makes a temp root) is required; writing the live workspace needs an explicit `--live`. The article id must match `[A-Za-z0-9][A-Za-z0-9._-]*` (one segment). The package's real path must sit strictly inside the real shadow root and outside the live workspace; a symlinked root, a symlinked package dir and a root that equals, contains or sits inside the live workspace are refused. Under a shadow root, `preview` is off unless `--with-preview`, and the picker runs with `--no-record`.

## Rules the code enforces

- Graph errors (cycle, unknown dependency, missing or non-positive `timeout_s`, `max_runs` above 2) stop the run before any stage starts.
- A timeout kills the stage's whole process group (including when the leader already exited and a grandchild holds the pipes; a descendant that calls `setsid` escapes), at most `KILL_GRACE_S + PIPE_GRACE_S` (2 s) past the deadline. A pure-Python body runs in a worker thread and is abandoned 2 s after its deadline; one that returns late is logged `timeout`, never `ok`. A hung Python thread cannot be killed, so long work belongs in `ctx.run`.
- A timed-out stage logs a `timeout` row, then applies `on_timeout`: `fail`, or `fallback`. A provider-list fallback re-runs the stage on those providers; a stage-id fallback runs that stage's body in place. The fallback attempt gets one fresh `timeout_s`.
- Default-deny: every model stage and every model call is gated, except stages on the pre-gate allowlist in `runner.py` (`strategy_brief`, `write_v1`, `gate_fix`, `hero_brief`, `intake`, `research`, writer role only). Unknown roles and unknown stage ids are gated. No gated stage starts unless the newest `pre_review_gate` row for the current article sha256 is `ok`, and, once a hero exists (the graph has `hero_image` or `hero_gate`, or the package holds `assets/hero.json` or an `assets/hero.*` image), the newest `hero_gate` row for that hash is `ok` and its recorded hero binding equals the image and sidecar on disk. A graph without a `hero_gate` stage therefore cannot reach a gated stage with a hero present: no row can satisfy the rule, so it is refused. The check sits in the runner (`assert_review_allowed`, also inside `StageCtx.call_model`), so editing the graph does not remove it. Renaming a stage or adding a role in `roles.json` does not get around it.
- `pre_review_gate` runs `node scripts/verify-article-package.mjs --phase pre-review` (six text-only checks, writes `evals/pre-review-gate.json`). On failure the runner runs `gate_fix` and re-gates. `gate_fix` runs at most 2 times, counted from the log (also under `--only`), then the run ends `needs_human`. `revise` re-runs the gate on its new text. `gate_fix` edits the article in place and saves the old text to `evals/gate-fix/<n>-before.md`, so it does not use up a version number.
- Independence: a judge or verifier role must have at least one enabled provider outside the first enabled writer provider's family, or the run fails before any model call. At call time every family that wrote or revised the text is skipped for judge and verifier calls. `--allow-degraded-independence` logs `independence: degraded` with the reason on every row. At call time a judge or verifier provider whose family equals the family that actually wrote the text is skipped.
- A provider call refuses to run if `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY`, `GOOGLE_API_KEY` or `GOOGLE_GENERATIVE_AI_API_KEY` is set. The child env is an allowlist built from nothing: `PATH`, `HOME`, `LANG`, `TMPDIR` plus the provider's `allow_env` (claude: `CLAUDE_CODE_OAUTH_TOKEN` and `USER`, because on the pro machine `claude -p` reads its subscription login from the macOS keychain and answers "Not logged in" without `USER`; Hermes: `HERMES_HOME`; `DEEPSEEK_API_KEY` only on `hermes_deepseek`, the one `billing: api_backup` provider). `FOO_TOKEN`, `AWS_*` and every other `*_API_KEY` stay behind. Code stages get the same base plus the picker and gate variables listed in `CODE_STAGE_ENV`. Names grant nothing.
- Served-provider check: each provider declares `expect_provider`; the Hermes usage file (`provider`, `model`) and the claude `modelUsage` are compared with the request. A different provider or model is `ProviderMismatch` (reply discarded, requested and reported values on the stage-log row, next provider). A provider that reports nothing is `unverified_provider` and is refused for judge, taste and verifier. `hermes_gpt` ships `enabled: false`: `--provider openai-codex` has been answered by deepseek-flash silently, and a real call with `--ignore-user-config` failed.
- Roles are subscription-first: every provider carries `billing` and `billing_evidence`, the first enabled provider of each role must be `subscription`, DeepSeek (`api_backup`) goes last, and each stage-log row records `billing`. Prompts go to providers by file or stdin, never argv. The Hermes route is `hermes --ignore-user-config --ignore-rules --usage-file F chat --oneshot -Q --query-file P --provider X -m M` (stdout is the reply, the session line goes to stderr, the usage file carries tokens, provider and model).
- Provider text is redacted (sk-, ghp_, xox, AKIA, Bearer, private keys, `*_KEY=`/`*_TOKEN=`) before it reaches the stage log, stderr tails, `orchestrator-run.json` or an exception.
- Failure classification looks only at provider stderr, at stdout when it is 300 chars or less, and at the claude `is_error` field, with line-anchored patterns, so article text never classifies. A provider that exits 0 with an error as its whole output is treated as that error. `min_chars` in `stages.json` fails a stage whose model text is too short.
- `QuotaExceeded`, `AuthRequired` or a missing binary moves to the next provider and logs `fallback_used`. `Timeout`, `Malformed` and an unclassified non-zero exit stop the call. Nothing retries the same provider.

## Hero image stage

`hero_brief` (writer role, runs after `write_v1`) asks for one JSON object: headline, sub, image_prompt, caption (`prompts/hero_brief.txt`, output `assets/hero-brief.json`). `hero_image` then runs the provider chain from `hero_providers.json`, in file order:

| order | provider | state today | why |
|---|---|---|---|
| 1 | `gemini_antigravity` | disabled until 2026-12-15 | Antigravity image generation is reachable only through Orca on the pro machine (no CLI), and its quota is out. Proven once by hand (1376x768 JPEG, C2PA intact). Not wired to the pipeline host; set `cmd` once an Orca invocation path exists. |
| 2 | `gpt_codex_imagegen` | disabled until 2027-01-09 | Codex is usage-limited and the image route through the Codex CLI was never verified. The Hermes `openai-codex` route falls back to DeepSeek silently and is not used as GPT. |
| 3 | `claude_post_media` | enabled | `claude -p` writes the brief, `post-media` (HyperFrames) renders a 1600x900 PNG still. This is a typographic card from the brief headline, not a generative image model. |

Each adapter returns a typed result: `ok`, `unavailable` (reason `quota`, `not_installed`, `not_reachable_from_host` or `disabled`) or `error`. The chain moves on after unavailable and after error, writes one stage-log row per provider tried (provider, status, reason), and records the provider that really produced the file. An adapter that reports a different provider name than its config entry becomes an error, so one provider's name never stands in for another. A config-disabled entry is never invoked; it logs `unavailable:disabled` with its reason and re-enable date. No paid image API and no API key is used; the child env is allowlisted like the model providers.

Output beside the article: `assets/hero.png` (or `.jpg`) and the sidecar `assets/hero.json` (file, provider, model, route, prompt, headline, created_at, sha256, width, height, caption, `ai_generated: true`, rights_basis, c2pa true/false/unknown). The caption is the model's sentence plus a code-owned suffix, `Image made with AI (<provider label>).`, which the repo reads Medium's AI-image policy as asking for (UNVERIFIED: the policy date 2026-12-02 and its wording are not sourced in this repo). The gate accepts only that exact suffix for the sidecar's provider (so "Image not made with AI." fails). It judges the suffix alone; the text before it, including a title-card headline such as "Do not trust AI agents", is never scanned for negations. The model's headline and caption are stripped of markdown characters (`[]()*_` backticks, angle brackets) before they reach the article. `hero_image` inserts `![alt](assets/hero.png)` and the italic caption under the title and subtitle, so it regates `pre_review_gate`.

`hero_gate` runs `node scripts/verify-article-package.mjs --phase hero` (check `hero_caption_rights`, report `evals/hero-gate.json` with machine-readable `reasons`). The runner refuses any gated model stage (judge, verifier) unless the newest `hero_gate` row for the current article hash is ok, in addition to `pre_review_gate`; `judge` and `package_gate` also depend on it in the graph, and `revise` regates both. The same check runs inside the full package gate whenever a sidecar exists. The orchestrator's `package_gate` passes `--require-hero --stage-log`, and any standalone full-gate run on a package that carries an orchestrator stage log with a `hero_image` row also fails `sidecar_missing`; a package from the older flow (no stage log, no flag) is judged as before.

Hero binding. `hero_gate` writes `heroImageSha256`, `heroSidecarSha256` and `articleHash` into `evals/hero-gate.json` from the bytes it checked, and the runner logs the same image/sidecar hashes on the `hero_gate` row (`hero_binding`). `assert_review_allowed` recomputes them from disk before any judge or verifier stage and treats a mismatch, a missing binding (older row) or a `dry_run` row in a real run as not ok. `hero_gate`'s input hash includes the binding, so `--resume` re-runs the gate after an image swap instead of skipping it. The gate refuses symlinks (image, sidecar, assets dir) and any real path outside `assets/`, and it checks PNG chunk CRCs, the inflated pixel size and IEND (JPEG: marker structure and EOI; the scan data is not decoded).

Provenance limit. The provider in `assets/hero.json` is self-attested. The gate cross-checks it, and the image sha256, against the newest ok `hero_image` row in `evals/stage-log.jsonl` (written by the runner, with the image hash, after the files are written). That ties the sidecar to what the orchestrator logged; it cannot prove who made the image, and anyone who can write the package directory can edit the stage log as well.

Time budget. The provider chain shares one budget (stage deadline minus a 5 s write reserve); each provider gets the time left, runs in its own process group and is killed with its children on timeout (`procutil.run_group`), and a provider is not started when under 1 s is left. `hero_image` builds the image, sidecar and new article text as temp files in `assets/.hero-work` and renames them over the earlier hero only when everything is ready and the deadline has not passed; on a deadline trip only its own temp files go and an earlier hero, sidecar and article reference stay as they were.

## Feedback round (feedback, revise, links gate, independent judge)

Code: `rounds.py`; settings: `judge_stage.json` (`--judge-config FILE`); the judge harness in `scripts/judge` supplies the prompts, validators, rubric, link retention and the family check by import. Stage graph per round (round 2, `feedback_rounds: 2`, clones the group as `<id>_r2`):

```
pre_review_gate + hero_gate (ok for this article hash)
   -> rubric_before  ||  feedback            (parallel; neither changes the article)
   -> revise                                  (waits for both; Claude Sonnet via claude -p, role reviser)
   -> links_retained -> pre_review_gate -> hero_gate     (regate, in this order, on the revised text)
   -> judge (rubric after) || pairwise_ab || pairwise_ba (parallel) -> judge_round
```

- `feedback`: chain from the `feedback` role (Gemini `hermes_gemini`, then self-critique by the reviser `claude_sonnet`). Providers of another family than the model that last wrote the text come first; any failure of one (quota, auth, error, unusable JSON) moves to the next and is written to `evals/feedback-r<N>.json` under `skipped` with the reason. The stage-log rows and the json record `writer_family`, `feedback_family` and `independent` (true only when both families are known and differ; an unknown writer family is `independent: false` with the reason). Taxonomy `defects.v1`, same prompt and validator as the 8-draft run.
- `revise`: `claude -p` Sonnet, the harness's revise prompt, writes the next `article-v<N>.md` and the pre-revision text to `evals/rounds/r<N>-before.md`. A revision that is byte-identical or that drops the hero image line is a failed stage.
- `links_retained` (deterministic, runner-enforced): every source link of the pre-revision text must be in the revised text (`judge_harness.check_links_kept(v0, v1, [])`, so no feedback exemption and the harness's URL normalisation). On failure `link_fix` (one run, missing links in the prompt) edits the revision and the gate re-checks; a second failure ends the run `needs_human` with reason `links_not_retained_after_1_link_fix_runs` and the report `evals/links-retained-r<N>.json` (exit 3). The pre-review and hero gates then run on the revised text.
- Refusal rule (in `Runner.assert_review_allowed`, so a hand-edited graph does not remove it): every gated stage except `rubric_before`, `feedback`, `revise` and `link_fix` also needs an ok `links_retained` row whose `article_hash` is the current article's, once the graph has that stage or a revise row exists. Rows stamped `dry_run` count only in a dry run, for this gate and for `pre_review_gate`.
- `judge` family rule, enforced in code (`check_judge_family`, built on the harness's `arm_independence`): the judge is never a family that wrote or revised the text, never the reviser's family, never the round's feedback family. Order: Gemini, then DeepSeek `deepseek-flash` through Hermes (the allowed paid backup; rows carry `route_kind: fallback` and `cost_usd_est`). No GPT route (`hermes_gpt` is disabled; Hermes `openai-codex` falls back to DeepSeek silently). No allowed judge left is a hard stop (`JudgeIndependenceError`), never a downgrade. One judge answers every call of a round (rubric before and after, both pairwise orders) so the scores compare; it is picked in `rubric_before`, which runs in parallel with `feedback`, so it plans for the first feedback candidate. If that candidate (Gemini) fails and the feedback falls back to Claude, the judge stays on the DeepSeek route chosen then.
- `judge_round` writes `evals/judge-round-r<N>.json` (and appends `evals/judge-rounds.jsonl`): rubric before and after total and per category (rubric file by `category:` in `brief.yaml`, else `default` = `rubric.v2.json`, sha256 recorded), the blind order-swapped pairwise verdict (`v1_wins`, `v0_wins`, `tie`, `inconclusive`), minutes, tokens, cost, providers, feedback independence. The same record is the `extra` of its stage-log row, and `scripts/stage-report.py` prints it as a "Feedback rounds" table.
- `judge_blocks_publish` (default false): false = the result is recorded and the run goes on, and a measurement stage (`soft: true`) that cannot run (route down, quota) is a recorded `soft_failures` entry, not a stop. true = `judge_round` fails the run when the pairwise says `v0_wins`, the rubric total fell or the result is incomplete, and a measurement stage failure is fatal. A refused gate, an independence breach or a forbidden credential stop the run in both modes. Whether scores gate publishing is an open owner decision.
- `graph_revision_round.json` is the same round on an existing package with no write, hero or research stages: `--shadow-root DIR --graph scripts/article_orchestrator/graph_revision_round.json` over a package holding `article-v<N>.md`.

## Stage log row

`run_id, stage, invocation, attempt, start, end, seconds, status, provider, model, family, billing, usage, usage_reason, route_kind, cost_usd_est, exit_code, stderr_tail_path, input_hash, article_hash, reason, independence, hero_binding, extra, dry_run` (plus the requested/reported provider fields). `route_kind` is `fallback` for the metered DeepSeek route, `cost_usd_est` is Hermes's estimate; `extra` carries the round data of the feedback, judge and judge_round rows.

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
