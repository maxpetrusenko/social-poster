read_when: measuring whether one feedback round improves a Medium draft, or choosing which model should give feedback

# Judge harness

`scripts/judge/judge_harness.py` measures how much one feedback round improves a Medium draft, using an independent verifier model and a frozen rubric. Standard library only, Python 3.9 or newer. Run it where the models are logged in (the Mac mini); it reads drafts in place and writes only to `--out`.

REUSE-DECISION
- Need: repeats, shuffled criterion order, blind order-swapped A/B, per-criterion scores with quotes, a feedback then revise then re-score loop, role independence checks, one rubric hash per experiment.
- Candidates: promptfoo (MIT, https://github.com/promptfoo/promptfoo), DeepEval G-Eval, Inspect.
- Tested: promptfoo 0.127.0 through `npx` on the mini with an `exec:` provider wrapping `claude -p` as both generator and `llm-rubric` grader. It ran with no API key and passed a one-case eval in 8 s. So it works as a single-prompt runner and grader.
- Choice: build this script. promptfoo has no place for the multi-step loop (feedback, revise, re-score), the per-run criterion shuffle, the order-swapped pairwise agreement rule, the role-family check, the rubric-hash refusal, or per-call rows with token usage from the Hermes and Claude CLIs. Writing those as exec wrappers would be the same code with a heavier runner around it.
- Swap point: `Provider` in `judge_harness.py`. A promptfoo `exec:` target can be wrapped as a `Provider` later without touching the protocol.

## Protocol

1. Gates on v0 (deterministic, no model): V6 format checker, em dashes, banned V6 patterns, numbers without a nearby link or attribution, link status (must be 200, cached), duplicate paragraphs. Report stored per version and fed to the feedback giver.
2. Feedback giver F returns a ranked defect list: criterion id, verbatim quoted span, concrete fix.
3. Reviser R makes one round of edits, only on cited spans plus gate-flagged spans, and returns the full v1. The harness writes a unified diff and counts changed blocks outside the cited scope.
4. Gates on v1.
5. Verifier V scores v0 and v1 with the rubric N times each (default 3). Each run shows the criteria in a different order, derived from `sha256(seed|draft|version|run)`. Median and range are reported for the total (scaled to 10) and for each category.
6. Blind pairwise v0 vs v1, once with each order. The result counts only when both orders pick the same underlying version; otherwise `inconclusive`.

The judge prompt never states a target score, never shows earlier rounds or scores, never includes the writer's claim ledger, and judges format-stripped text (`strip_format`).

## Rubric

`rubric.v1.json`: 7 categories (thesis and hook, structure, evidence and attribution, specificity and original reporting, V6 prose bans and AI tells, title and subtitle, ending and reader value), 25 criteria, each scored 0, 1 or 2 with written anchors. Any score below 2 needs a verbatim quote; the harness checks the quote against the judged text and counts `quotes_unverified`. Total = sum / 50 * 10. Editing the file changes its sha256; `results.jsonl` stores the hash in every row and `ExperimentStore` refuses to open a results file holding a different hash. Start a new `--out` directory for a new rubric version.

## Roles and independence

Families must differ pairwise between reviser, feedback giver and verifier. `check_roles` raises `RoleViolation` when an available verifier family would fix the clash, or when a feedback giver shares the reviser family without an explicit `,degraded` opt-in. Opt-in and unavoidable cases are recorded as `independence: degraded` with the reasons. The writer family of the existing drafts is not recorded in the packages, so it is passed as `--writer-family` (default `unknown`).

## Budget and failure handling

`--max-calls` (default 80) and `--max-wall-minutes` (default 45) stop the run; stopped arms are recorded as `budget_stop`. A malformed or failed model call is retried once; if it fails again the row is `status: error` and nothing is guessed. Each attempt is one row and counts toward the cap.

## Run

```
python3 scripts/judge/judge_harness.py gates <article.md> [--no-net]
python3 scripts/judge/judge_harness.py run --out DIR \
  --draft name=path --draft name2=path2 \
  --reviser sonnet=claude:sonnet --verifier ds=hermes:deepseek:deepseek-flash \
  --feedback opus=claude:opus,degraded --feedback gemini=hermes:google-ai-ultra:gemini-4-hydrogen \
  --feedback self=SELF
```

Route specs: `claude:<model>` runs `claude -p` with tools, skills and settings off (no `ANTHROPIC_API_KEY`); `hermes:<provider>:<model>` runs `hermes -z`. Outputs in `--out`: `results.jsonl` (one row per model call, gate and arm), `raw/` (raw model output per call), `<draft>.v1-<F>.md|.diff|.gates.json`, `summary.json`.

## Limits

- The feedback giver sees the same rubric the verifier uses, so gains measure fit to this rubric. Use the outside reviewers as the external check.
- Link gate counts 401, 403 and 429 as non-200 (listed in `bot_blocked_subset`); sites such as medium.com and reuters.com block scripted requests.
- Number-attribution and banned-pattern gates are regex heuristics and over- and under-report; the V6 format checker is the authority for structure.
- Tests: `npm run test:judge-harness` (also run by `npm run test:unit` through `src/lib/__tests__/judge-harness.test.ts`). No model calls.
