# Revert guide: agent-text audit

- Base SHA: 0a137f74c8e83f6be7356631cb7243a751b05495
- Tag: pre-agent-text-audit-2026-12-07

Commits on chore/agent-text-audit, each revertable alone:
1. 74a9774 test: enforce no dark mode with a unit test
2. 4c37344 docs: trim AGENTS.md
3. docs: inventory, scorecard, this file (no behavior)

Undo one: `git revert <sha>`.
Restore all prior text: `git checkout pre-agent-text-audit-2026-12-07 -- AGENTS.md`.
