# Revert guide: agent-text audit

- Base SHA: 0a137f74c8e83f6be7356631cb7243a751b05495
- Tag: pre-agent-text-audit-2026-12-07

Commits on chore/agent-text-audit, each revertable alone:
1. 74a9774 test: enforce no dark mode with a unit test (checks only)
2. 4c37344 docs: trim AGENTS.md
3. 190e599 test: status doc and dashboard-first checks (checks only, plus a docs/tasks.md date)
4. e88940e docs: cut AGENTS.md to the minimal condition (ablation rule)
5. docs commits with inventory, rules-to-checks, scorecard and this file (no behavior)

Undo one: `git revert <sha>`.
Restore all prior text: `git checkout pre-agent-text-audit-2026-12-07 -- AGENTS.md`.
