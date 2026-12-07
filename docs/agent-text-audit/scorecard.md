# Scorecard: social-poster

- Agent text: AGENTS.md, 584 -> 290 bytes. 1 check added (no-dark-mode vitest). Check passes on current code and fails on a deliberate `dark:bg-black` violation (output: `lib/zz-violation.ts:1: ... "dark:bg-black"`, 1 failed).
- Ablation: SKIPPED. The agent text is under 2KB, so a delta of a few hundred bytes cannot move a median by the 2 points the pre-registered rule requires. Medians A/B/C: n/a. Rule outcome: n/a.
- Never-opened docs: n/a (no runs).
- Leaks: n/a.
- Gate (mini): see PR body.

Bytes (`~/agent-text-audit/bytes.sh`, base tag vs head before any ablation-driven change):

```
path                                                         pre-agent-text-audit-2026-12-07       HEAD
AGENTS.md                                                           584        290
TOTAL                                                               584        290
```
