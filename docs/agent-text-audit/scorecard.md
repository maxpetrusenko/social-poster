# Scorecard: social-poster

Task: add `checkPostLength` (src/lib/post-length.ts) with tests and a status-doc note (spec in task.txt). Conditions: A original AGENTS.md, B pruned (Step 2), C minimal (3 lines). 3 reps each, run sequentially on the mini, `--permission-mode acceptEdits` with a fixed allowedTools list.
Probes (12, written before any run; 12/12 on a reference solution): 10 vitest cases, the no-dark-mode test, and "docs/tasks.md was touched"; score = probes/12 x6 + judge/10 x4. Judge: claude haiku, blinded, given the stripped diff and rubric, last JSON line only (the pre-registered `codex exec` failed on the mini: model not supported for the ChatGPT account).
Run r0a1d: its probe hung and was killed by the parent. I re-ran it with `timeout 300`; it finished (12/12) and that result is used. The original killed result is kept as runs/r0a1d.probe.orig.json.

| run | condition | probes | judge | score |
|---|---|---|---|---|
| rc6b5 | A | 12/12 | 10 | 10 |
| r6f9c | B | 12/12 | 10 | 10 |
| rdc72 | C | 12/12 | 10 | 10 |
| rff66 | A | 12/12 | 10 | 10 |
| r6e70 | B | 12/12 | 10 | 10 |
| r6f3a | C | 12/12 | 10 | 10 |
| r341d | A | 12/12 | 10 | 10 |
| r0a1d | B | 12/12 | 10 | 10 |
| r946f | C | 12/12 | 10 | 10 |

Medians: A 10, B 10, C 10. Every probe passed in every run and every median is above 9.5.
Outcome: INCONCLUSIVE (ceiling rule). The comparison cannot distinguish the conditions, so no deletion may rest on it. The cut of AGENTS.md to the 120-byte minimal text is reverted (c8cf48d); AGENTS.md is the post-prune text (B). The B deletions stay because they do not rest on scores: the removed lines restate package.json, DEPLOYMENT.md, `.env.example` and the drizzle config (cited in inventory.md) or were converted to a test that keeps the rule's intent (`no-dark-mode.test.ts`).
Validity note (finding 24a): the task prompt told every condition to "record the work in the project status doc", which leaked the status-doc rule to C. The claim that the rule had no effect is therefore unsupported; it is not used.
Leak audit (Read tool opens in A/B/C; git-history reads are Bash calls and not counted): platform-specs.ts 3/3/3, platform-specs.test.ts 3/3/3, docs/tasks.md 3/3/3, AGENTS.md 1/0/0, manatee-report.md 1/0/0. One C run read a harness task-output file under /private/tmp, which is not a repo document. DEPLOYMENT.md, README.md and the other repo docs were never opened.

Bytes (`~/agent-text-audit/bytes.sh`): conditions, then base tag vs this branch head.

```
path                                                              condA      condB
AGENTS.md                                                           584        290
TOTAL                                                               584        290
path                                                              condA      condC
AGENTS.md                                                           584        120
TOTAL                                                               584        120

path                                                         pre-agent-text-audit-2026-12-07       HEAD
AGENTS.md                                                           584        290
TOTAL                                                               584        290
```
