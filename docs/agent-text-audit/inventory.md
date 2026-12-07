# Agent text inventory: social-poster

Base: 0a137f74c8e83f6be7356631cb7243a751b05495 (tag pre-agent-text-audit-2026-12-07).
Scope: AGENTS.md, the only agent-facing file (584 bytes). `article-agent/` holds runtime prompts for the product's own writing agents, not instructions for coding agents, so it is out of scope.

| Claim | Class | Disposition |
|---|---|---|
| Pointer to ~/Desktop/AGENTS.MD | JUDGMENT | keep |
| "Dashboard first, agent second" | JUDGMENT | keep |
| Stack: Next.js 15, Tailwind 4, Drizzle, SQLite, TypeScript | RESTATES (package.json) | delete |
| Domain: smmagent.app | RESTATES (DEPLOYMENT.md) | delete |
| Deploy: Contabo VPS via Coolify | RESTATES (DEPLOYMENT.md, workflows) | delete |
| Status doc: docs/tasks.md (keep updated) | JUDGMENT | keep |
| Schema: src/db/schema.ts is the source of truth | RESTATES (drizzle config imports it) | delete |
| No dark mode | ENFORCEABLE | test `src/lib/__tests__/no-dark-mode.test.ts`, delete prose |
| "Every task: improve correctness, taste, ..." | JUDGMENT | keep |
| Simli Face ID | RESTATES (DEPLOYMENT.md, docs/tasks.md) | delete |
| Cartesia Voice ID | RESTATES (.env.example CARTESIA_VOICE_ID) | delete |

Bytes by class (of 584): see scorecard.md after the edit; RESTATES lines are the large majority, ENFORCEABLE is one short line.
