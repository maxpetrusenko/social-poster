read_when: measuring minutes or tokens per stage of a personal Medium article run

# stage-report

`scripts/stage-report.py` turns one finished article run into `stage-times.json` and a markdown table (stage start, end, wall seconds, model, input, output and cache-read tokens, api calls, `token_source`). It is read-only and uses the Python 3 standard library.

```
python3 scripts/stage-report.py <package dir> --state-db ~/.hermes/state.db \
  --claude-projects ~/.claude/projects [--session <hermes session id>] [--out-dir DIR]
```

Run it where the data lives (the Mac mini), from a copy of the script outside the repo checkout.

## Inputs and rules

- Stage boundaries come from file mtimes in the package, declared in `scripts/stage-report.markers.json`. If a required stage has no marker file the script exits 2 and lists the stage and the patterns it tried. Optional stages report `not_run`.
- `workflow.json` timestamps are written by the model and are never used.
- The Hermes session is auto-detected by time overlap with the package files. Ambiguity exits 3; pass `--session`.
- Hermes keeps tokens per session, not per message (`messages.token_count` is NULL), so the parent session cannot be split per stage. Per-stage tokens come from claude -p jsonl files (deduped by message id) and from subagent sessions matched to a stage by time overlap. Everything else is `null` with a reason.
- Subagent sessions are linked through `sessions.parent_session_id`. Parent totals do not include them when the parent is smaller than the sum of its children in any dimension (checked on Dec 7 and Nov 23 runs); otherwise both totals are reported as unproven.

Tests: `npm run test:stage-report`, also run by `npm run test:unit` through `src/lib/__tests__/stage-report.test.ts`.
