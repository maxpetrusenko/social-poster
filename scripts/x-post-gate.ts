#!/usr/bin/env -S npx tsx
/**
 * x-post-gate check --kind original|reply|quote --text "..." [--text-file F] [--media] [--link]
 *                   [--scheduled-at ISO] [--lane NAME] [--author HANDLE] [--self-reply] [--phase publish|schedule]
 *                   [--account-handle H] [--slot-approved] [--db PATH] [--ledger PATH] [--rules PATH] [--now ISO] [--exclude-post-id ID]
 * Prints {verdict, failures, warnings} JSON. Exit 0 pass, 1 block, 2 usage or runtime error.
 * Rules: config/x-post-rules.json (or --rules / X_POST_GATE_RULES). Deterministic: no network, no LLM.
 * History: SMM SQLite (--db / SMM_DB_PATH / DATABASE_PATH, read-only) + Hermes ledger (--ledger / X_POST_GATE_LEDGER).
 * The mini has its own Python implementation of the same rules (~/.hermes/scripts/x_post_gate.py).
 */
import fs from "node:fs";
import Database from "better-sqlite3";
import { accountHandles } from "../src/lib/x-post-gate/engine";
import { buildSmmHistorySql, smmRowsToHistory, type SmmHistoryRow } from "../src/lib/x-post-gate/history";
import { checkXPostWithHistory, historyWindowMs } from "../src/lib/x-post-gate/index";
import { loadXGateConfig } from "../src/lib/x-post-gate/rules-config";
import type { XGatePhase, XHistoryEntry, XPostKind } from "../src/lib/x-post-gate/types";

function parseArgs(argv: string[]) {
  const flags = new Set(["media", "link", "self-reply", "slot-approved"]);
  const out: Record<string, string | boolean> = {};
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (!arg.startsWith("--")) continue;
    const key = arg.slice(2);
    if (flags.has(key)) out[key] = true;
    else out[key] = argv[++i] ?? "";
  }
  return out;
}

function fail(message: string): never {
  process.stderr.write(`x-post-gate: ${message}\n`);
  process.exit(2);
}

function main() {
  const [command, ...rest] = process.argv.slice(2);
  if (command !== "check") fail("usage: x-post-gate check --kind original|reply|quote --text ...");
  const args = parseArgs(rest);
  const kind = args.kind as XPostKind;
  if (!["original", "reply", "quote"].includes(kind)) fail("--kind must be original|reply|quote");
  const text = typeof args.text === "string" ? args.text : typeof args["text-file"] === "string" ? fs.readFileSync(args["text-file"], "utf8") : null;
  if (text === null) fail("--text or --text-file required");
  const phase = (args.phase as XGatePhase | undefined) ?? (args["scheduled-at"] ? "schedule" : "publish");
  if (!["publish", "schedule"].includes(phase)) fail("--phase must be publish|schedule");
  if (typeof args.rules === "string") process.env.X_POST_GATE_RULES = args.rules;

  const config = loadXGateConfig();
  const now = typeof args.now === "string" ? Date.parse(args.now) : Date.now();
  if (!Number.isFinite(now)) fail("--now is not an ISO time");

  let smmHistory: XHistoryEntry[] = [];
  const dbPath = (args.db as string) || process.env.SMM_DB_PATH || process.env.DATABASE_PATH;
  if (dbPath && fs.existsSync(dbPath)) {
    const db = new Database(dbPath, { readonly: true, fileMustExist: true });
    try {
      const sql = buildSmmHistorySql((now - historyWindowMs(config)) / 1000, {
        includeScheduled: true,
        nowSeconds: Math.floor(now / 1000),
        nearTermOnly: phase === "publish",
        scope: { handle: (args["account-handle"] as string) || null },
        handles: accountHandles(config, { kind, text: "", account: { handle: (args["account-handle"] as string) || null } }),
      });
      smmHistory = smmRowsToHistory(db.prepare(sql).all() as SmmHistoryRow[], (args["exclude-post-id"] as string) || null);
    } finally {
      db.close();
    }
  }

  const verdict = checkXPostWithHistory(
    {
      kind,
      text: text as string,
      media: Boolean(args.media),
      link: Boolean(args.link),
      selfReply: Boolean(args["self-reply"]),
      author: (args.author as string) || null,
      scheduledAt: (args["scheduled-at"] as string) || null,
      lane: (args.lane as string) || null,
      account: { handle: (args["account-handle"] as string) || null },
      slotApproved: Boolean(args["slot-approved"]),
      phase,
    },
    { now, config, smmHistory, ledgerPath: (args.ledger as string) || undefined }
  );
  process.stdout.write(`${JSON.stringify(verdict)}\n`);
  process.exit(verdict.verdict === "block" ? 1 : 0);
}

main();
