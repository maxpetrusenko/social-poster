# Rules to checks: social-poster

Every rule that was in AGENTS.md at the base commit. Each check was run against a deliberate violation (fails) and against current code (passes).

| Rule | Check | Status |
|---|---|---|
| No dark mode | `src/lib/__tests__/no-dark-mode.test.ts` (fails on `dark:bg-black`) | CHECKED |
| Status doc: docs/tasks.md (keep updated) | `scripts/ci/check-status-doc.mjs` in pr-gate.yml (fails on a source change without a tasks.md change); `agent-rules.test.ts` (doc exists, valid `Last updated` date) | CHECKED |
| Dashboard first, agent second | `agent-rules.test.ts`: `/` redirects a signed-in user to `/dashboard` (fails when changed to `/login`) | CHECKED (landing route only) |
| Schema: src/db/schema.ts is the source of truth | the drizzle config imports it | RESTATES |
| Stack, domain, deploy host | package.json, DEPLOYMENT.md, workflows | RESTATES |
| Simli face ID, Cartesia voice ID | DEPLOYMENT.md, `.env.example` | RESTATES |
| Pointer to ~/Desktop/AGENTS.MD | points at a file outside the repo | NOT-CHECKABLE |
| "Every task: improve correctness, taste, UX, ..." | needs human taste, no observable artifact | NOT-CHECKABLE |

After the ablation the pointer line and the "every task" line were deleted with the rest of the prose (rule: median A=B=C=10, minimal text wins); no rule text remains beyond the 3-line root note.

NOT-CHECKABLE: 2 of 8 rows (25%) over AGENTS.md as written; counting the 11 original claims in inventory.md, 2 of 11 (18%).
