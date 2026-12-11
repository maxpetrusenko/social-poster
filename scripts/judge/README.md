read_when: measuring whether one feedback round improves a Medium draft, or choosing which model should give feedback

# Judge harness

`scripts/judge/judge_harness.py` measures how much one feedback round improves a Medium draft, using an independent verifier model and a frozen rubric. Standard library only, Python 3.9 or newer. Run it where the models are logged in (the Mac mini); it reads drafts in place and writes only to `--out`.

REUSE-DECISION
- Need: repeats, shuffled criterion order, blind order-swapped A/B, per-criterion scores with quotes, a feedback then revise then re-score loop, role independence checks, one rubric hash per experiment.
- Candidates: promptfoo (MIT, https://github.com/promptfoo/promptfoo), DeepEval G-Eval, Inspect.
- Tested: promptfoo 0.127.0 through `npx` on the mini with an `exec:` provider wrapping `claude -p` as both generator and `llm-rubric` grader. It ran with no API key and passed a one-case eval in 8 s. So it works as a single-prompt runner and grader.
- Choice: build this script. promptfoo has no place for the multi-step loop (feedback, revise, re-score), the per-run criterion shuffle, the order-swapped pairwise agreement rule, the role-family check, the rubric-hash refusal, or per-call rows with token usage from the Hermes and Claude CLIs. Writing those as exec wrappers would be the same code with a heavier runner around it.
- Swap point: `Provider` in `judge_harness.py`. A promptfoo `exec:` target can be wrapped as a `Provider` later without touching the protocol.

## Protocol (rubric v2)

1. Gates on v0 (deterministic, no model): V6 format checker, em dashes, banned V6 patterns, numbers without a link in the paragraph or an attribution in the sentence, link status, duplicate paragraphs. Only definite link failures (404, 410, 5xx, no response) fail the gate; 401/403/429 are `blocked` and redirects are `redirect`, neither fails the gate nor reaches the reviser. Timeouts, DNS failures and 5xx are never cached. The prose bans are also reported as a deterministic sub-score (`prose_bans`: hits, hits per 1000 words, score10 = 10 - 2 x hits per 1000 words) beside the judge score.
2. Feedback giver F returns a ranked defect list: criterion id, verbatim quoted span, concrete fix.
3. Reviser R makes one round of edits (cited spans plus gate-flagged spans). The harness writes a unified diff and counts changed blocks outside the cited scope.
4. Gates on v1, then `check_links_kept`: every source link of v0 must stay in v1 unless a feedback item cites that span (URL or anchor text). A removed link is a hard failure of the arm (`hard_fail: links_removed`).
5. Each verifier V scores v0 and v1 N times (default 3). The criterion order depends on `seed|draft|run` only, so v0 and v1 see the same order within a run index. Every criterion needs verbatim quotes (at least 20 characters, whitespace-normalized match against the judged text). A missing or unverified quote makes the call invalid; one retry, then the run is `error`. The score is capped in code by the number of distinct quotes the criterion anchor requires (`counts` in the rubric).
6. Gain is computed inside one verifier: its v1 median minus its own v0 median. A cell with fewer than N ok runs is `insufficient` and yields no gain. A verifier of the same family as the feedback giver is marked `same_family` and left out of that arm's headline (the mean over the other verifiers).
7. Blind pairwise v0 vs v1 per verifier, once per order; counted only when both orders pick the same version.

The judge prompt never states a target score, never shows earlier rounds or scores or version labels, never includes feedback text or the writer's claim ledger, and judges format-stripped text (`strip_format`).

## Rubric

`rubric.v2.json`: 6 categories (thesis and hook, structure, evidence and attribution, specificity and original reporting, title and subtitle, ending and reader value), 19 criteria, each scored 0, 1 or 2. Anchors are counted statements ("at least N quoted instances"), derived from FRAMEWORK V6 and the outside editor rubric, not from the pilot drafts. No criterion awards 2 for the absence of a fault; the V6 prose bans are counted by code. `rubric.v1.json` stays for the record. The sha256 of the rubric file is stored in every `results.jsonl` row and `ExperimentStore` refuses to open a results file holding a different hash; it also pins seed, verifiers, runs, reviser and arms in a header row.

## Roles and independence

The reviser, feedback giver and verifiers must differ in family. Feedback sharing the reviser family needs a `,degraded` opt-in (or `SELF`). A verifier sharing the reviser family is refused. Independence is `full` only when the writer family is given with `--writer-family`; the default `unknown` records `independence: unknown`. Hermes calls pass `--ignore-user-config`, which removes the config fallback chain; the harness also reads the usage file and fails a call whose served provider differs from the requested one (a rate-limited openai-codex route was observed to be answered by deepseek-flash). A route used because a subscription route failed is marked `,fallback` and logged `route_kind: fallback`.

## Budget and failure handling

`--max-calls` (default 130) and `--max-wall-minutes` (default 60) stop the run; stopped arms are recorded as `budget_stop`. A malformed, invalid or failed model call is retried once; if it fails again the row is `status: error` and nothing is guessed. Each attempt is one row and counts toward the cap.

## Run

```
python3 scripts/judge/judge_harness.py gates <article.md> [--no-net]
python3 scripts/judge/judge_harness.py run --out DIR \
  --draft name=path --draft name2=path2 \
  --reviser sonnet=claude:sonnet --verifier gem=hermes:google-ai-ultra:gemini-4-hydrogen --verifier ds=hermes:deepseek:deepseek-flash,fallback \
  --feedback opus=claude:opus,degraded --feedback gemini=hermes:google-ai-ultra:gemini-4-hydrogen \
  --feedback self=SELF
```

Route specs: `claude:<model>` runs `claude -p` with tools, skills and settings off (no `ANTHROPIC_API_KEY`); `hermes:<provider>:<model>` runs `hermes -z`. Outputs in `--out`: `results.jsonl` (one row per model call, gate and arm), `raw/` (raw model output per call), `<draft>.v1-<F>.md|.diff|.gates.json`, `summary.json`.

## Limits

- The feedback giver sees the same rubric the verifier uses, so gains measure fit to this rubric. Use the outside reviewers as the external check.
- Quote counts are audited for existence, not relevance: a verifier can pad quotes to reach a count. Pilot v2 smoke scores (9.2 and 9.5 for a draft the outside reviewers rated 5 and 6) show the counted anchors alone do not remove leniency; outside-anchored calibration is still needed.
- GPT via Hermes is unavailable while the ChatGPT account is rate-limited (calls fall back silently to deepseek-flash unless `--ignore-user-config` is used, which then fails them honestly).
- Link gate: 401/403/429 are reported as `blocked`, not failures; medium.com and reuters.com block scripted requests, so those sources are not verified for existence.
- Number-attribution and banned-pattern gates are regex heuristics and over- and under-report; the V6 format checker is the authority for structure.
- Tests: `npm run test:judge-harness` (also run by `npm run test:unit` through `src/lib/__tests__/judge-harness.test.ts`). No model calls.
