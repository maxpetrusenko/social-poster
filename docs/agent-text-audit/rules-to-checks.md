# Rules to checks: social-poster

Every rule that was in AGENTS.md at the base commit. Each check was run against a deliberate violation (fails) and against current code (passes).

| Rule | Check | Status |
|---|---|---|
| No dark mode | `src/lib/__tests__/no-dark-mode.test.ts` (fails on `dark:bg-black`) | CHECKED |
| Status doc: docs/tasks.md (keep updated) | `scripts/ci/check-status-doc.mjs` (advisory warning by default; fails only on PRs labelled `status-doc`, and then requires the `Last updated:` line to advance) with `check-status-doc.test.ts` (5 cases); `agent-rules.test.ts` (doc exists, valid date not in the future) | CHECKED | kept in AGENTS.md |
| Dashboard first, agent second | `agent-rules.test.ts` renders the home page with a mocked session and host: signed in goes to `/dashboard`, anonymous to `/login` (fails when changed) | CHECKED (landing route only) | kept in AGENTS.md |
| Schema: src/db/schema.ts is the source of truth | the drizzle config imports it | RESTATES |
| Stack, domain, deploy host | package.json, DEPLOYMENT.md, workflows | RESTATES |
| Simli face ID, Cartesia voice ID | DEPLOYMENT.md, `.env.example` | RESTATES |
| Pointer to ~/Desktop/AGENTS.MD | a link to a file outside the repo, not a rule | NOT-A-RULE |
| "Every task: improve correctness, taste, UX, ..." | correctness and safety are covered by PR Gate (lint, typecheck, unit tests on every PR); taste, UX and speed have no observable artifact | NOT-CHECKABLE (taste part only) |

AGENTS.md is the post-prune text (the ablation was at the ceiling, so the cut to the minimal text was reverted). The pointer line is NOT-A-RULE; the "every task" line is NOT-CHECKABLE for its taste part.
