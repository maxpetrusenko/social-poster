# Revert guide: agent-text audit

- Base SHA: 0a137f74c8e83f6be7356631cb7243a751b05495
- Tag: pre-agent-text-audit-2026-12-07

Commits on chore/agent-text-audit, each revertable alone:
1. 74a9774 test: enforce no dark mode (checks only)
2. 4c37344 docs: trim AGENTS.md to the post-prune text (restates and converted rules)
3. 190e599 test: status-doc and dashboard-first checks (superseded by commit 8)
4. e88940e docs: cut AGENTS.md to the minimal condition (ceiling-bound, reverted by commit 5)
5. c8cf48d Revert of e88940e: AGENTS.md is the post-prune text again
6. 2c7f8cf and earlier docs commits (superseded by commit 9)
7. a5e7f6e fix: advisory status-doc gate, hardened dark-mode and redirect tests
8. 3793a70 test: explicit module mocks in agent-rules
9. b6d3613 fix: require the status-doc date to advance
10. docs commits: scorecard, rules-to-checks, gemini-response and this file (no behavior)

Undo one: `git revert <sha>`.
Restore the original AGENTS.md: `git checkout pre-agent-text-audit-2026-12-07 -- AGENTS.md`.

Tested on the mini in a throwaway worktree at the PR head: the restore command reproduces AGENTS.md byte-identical to the tag, and `git revert --no-commit` of every commit from the tag to HEAD, newest first, applies cleanly.
