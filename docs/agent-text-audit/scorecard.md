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

Medians: A 10, B 10, C 10. The task is at the ceiling in every condition.
Rule outcome: A vs B: B (10 is not >= 10 + 2). B vs C: C. AGENTS.md is now the minimal text (120 bytes). Applied mechanically.

Leak audit (Read tool opens in A/B/C; git-history reads are Bash calls and are not counted): platform-specs.ts 3/3/3, platform-specs.test.ts 3/3/3, docs/tasks.md 3/3/3, AGENTS.md 1/0/0, manatee-report.md 1/0/0. One C run also read a harness task-output file under /private/tmp (not a repo doc). DEPLOYMENT.md, README.md and the other repo docs were never opened in any run. AGENTS.md itself is injected by the harness; it appears as a Read only once, in A.
Where text helped or hurt: nothing measurable. The status-doc rule did not change behavior: agents in condition C, which never saw it, still read and updated docs/tasks.md (probe "docs/tasks.md touched" passed in all 9 runs). The same rule is now enforced by scripts/ci/check-status-doc.mjs in PR Gate.
Limit: one task at the ceiling cannot separate the conditions.

Bytes (`~/agent-text-audit/bytes.sh`):

```
path                                                              condA      condB
AGENTS.md                                                           584        290
TOTAL                                                               584        290
path                                                              condA      condC
AGENTS.md                                                           584        120
TOTAL                                                               584        120

path                                                         pre-agent-text-audit-2026-12-07       HEAD
AGENTS.md                                                           584        120
TOTAL                                                               584        120
```

Gate on the branch head (mini): see PR body.
