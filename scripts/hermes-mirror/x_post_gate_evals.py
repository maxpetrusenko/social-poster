#!/usr/bin/env python3
"""x-post-gate rule telemetry: per-rule evaluation counters and the report.

Writer: x_post_gate.guard() calls append_row() once per gate run. One JSONL row per decision in
~/.hermes/state/x_post_gate/rule_evals.jsonl (next to decisions.jsonl, whose format is unchanged):

  {"ts": ISO-8601 UTC, "kind": "reply|original|quote", "phase": "publish|schedule", "mode": "enforce|warn",
   "verdict": "pass|block", "rules": [["near_duplicate", "pass"], ["style_lowercase", "skipped", "kind"], ...]}

Rotation: when the file reaches 8 MB (about 40 days at 150 runs a day) it is renamed to
rule_evals.<UTC stamp>.jsonl next to it and rotated files older than 120 days are deleted, so a 90-day report always
has its data; the report reads the live file plus every rotated file that can hold rows inside the window. Env
X_POST_GATE_EVALS_MAX_BYTES overrides the size (tests). Every filesystem step is best effort: telemetry never changes
or delays a gate decision.

Outcomes: pass | warn | block (the rule ran) and skipped (+ reason: runtime, kind, phase, lane, account,
unknown_type, slot_approved, error). Rule ids and outcomes only, never post text.

Report:  python3 x_post_gate_evals.py report [--days 30] [--json] [--file PATH] [--rules PATH]
Per rule: evaluations (pass+warn+block), passes, warns, blocks, skipped, last fired (last warn or block).
With --rules (default: the gate's rules file when readable) rules that never appear in the window are listed
with zero evaluations, so "never runs" and "runs and always passes" are distinguishable.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Optional

FILENAME = "rule_evals.jsonl"
OUTCOMES = ("pass", "warn", "block", "skipped")
KEEP_DAYS = 120
DEFAULT_MAX_BYTES = 8 * 1024 * 1024


def _max_bytes() -> int:
    try:
        n = int(os.environ.get("X_POST_GATE_EVALS_MAX_BYTES", ""))
    except ValueError:
        return DEFAULT_MAX_BYTES
    return n if n > 0 else DEFAULT_MAX_BYTES


def _stem(path: Path) -> str:
    return path.name[:-6] if path.name.endswith(".jsonl") else path.name


def rotated_files(path: Path) -> list:
    """Rotated siblings: <stem>.<stamp>.jsonl."""
    try:
        return sorted(p for p in path.parent.iterdir()
                      if p.name.startswith(_stem(path) + ".") and p.name.endswith(".jsonl") and p.name != path.name)
    except OSError:
        return []


def _rotate_if_needed(path: Path) -> None:
    try:
        if path.stat().st_size < _max_bytes():
            return
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        target = path.with_name(f"{_stem(path)}.{stamp}.jsonl")
        if target.exists():
            return
        os.replace(path, target)
        cutoff = datetime.now(timezone.utc).timestamp() - KEEP_DAYS * 86400
        for old in rotated_files(path):
            if old.stat().st_mtime < cutoff:
                old.unlink()
    except OSError:
        pass  # keep appending to the live file


def _ends_mid_line(path: Path) -> bool:
    """True when the file ends without a newline (crash mid-write): the next row must start on a new line."""
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                return False
            fh.seek(-1, os.SEEK_END)
            return fh.read(1) != b"\n"
    except OSError:
        return False


def append_row(path: Path, inp: dict, verdict: str, mode: str, trace: list, now: Optional[datetime] = None) -> None:
    """Best effort append. An empty trace (gate infra error) writes nothing."""
    if not trace:
        return
    try:
        row = {
            "ts": (now or datetime.now(timezone.utc)).isoformat(timespec="seconds"),
            "kind": inp.get("kind"),
            "phase": inp.get("phase") or "publish",
            "mode": mode,
            "verdict": verdict,
            "rules": [list(t) if t[2] else [t[0], t[1]] for t in trace],
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        _rotate_if_needed(path)
        lead = "\n" if _ends_mid_line(path) else ""
        with path.open("a", encoding="utf-8") as fh:
            fh.write(lead + json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
    except (OSError, ValueError, TypeError, IndexError):
        pass


def _parse_ts(value: object) -> Optional[datetime]:
    try:
        ts = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def read_rows(path: Path, since: Optional[datetime] = None) -> Iterable[dict]:
    files = [path]
    for rotated in rotated_files(path):
        try:
            # a rotated file's mtime is its last write: older than the window means no row inside it
            if since is None or datetime.fromtimestamp(rotated.stat().st_mtime, timezone.utc) >= since:
                files.append(rotated)
        except OSError:
            continue
    for f in files:
        try:
            lines = f.read_text(encoding="utf-8").split("\n")
        except OSError:
            continue
        for line in lines:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict) or not isinstance(row.get("rules"), list):
                continue
            ts = _parse_ts(row.get("ts"))
            if ts is None or (since is not None and ts < since):
                continue
            row["_ts"] = ts
            yield row


def aggregate(rows: Iterable[dict], known_rule_ids: Optional[list] = None) -> list:
    """Counters per rule id. known_rule_ids seeds zero rows for rules that never show up."""
    stats: dict = {}

    def slot(rule_id: str) -> dict:
        return stats.setdefault(rule_id, {"rule_id": rule_id, "evaluations": 0, "passes": 0, "warns": 0, "blocks": 0,
                                          "skipped": 0, "last_fired": None, "last_evaluated": None})

    for rid in known_rule_ids or []:
        slot(rid)
    for row in rows:
        ts = row["_ts"]
        for item in row["rules"]:
            if not isinstance(item, list) or len(item) < 2 or item[1] not in OUTCOMES:
                continue
            s = slot(str(item[0]))
            outcome = item[1]
            if outcome == "skipped":
                s["skipped"] += 1
                continue
            s["evaluations"] += 1
            s[{"pass": "passes", "warn": "warns", "block": "blocks"}[outcome]] += 1
            if s["last_evaluated"] is None or ts > s["last_evaluated"]:
                s["last_evaluated"] = ts
            if outcome != "pass" and (s["last_fired"] is None or ts > s["last_fired"]):
                s["last_fired"] = ts
    out = sorted(stats.values(), key=lambda r: (-r["evaluations"], r["rule_id"]))
    for r in out:
        r["last_fired"] = r["last_fired"].date().isoformat() if r["last_fired"] else None
        r["last_evaluated"] = r["last_evaluated"].date().isoformat() if r["last_evaluated"] else None
    return out


def render_table(rows: list, days: int) -> str:
    head = ["rule", "evals", "pass", "warn", "block", "skipped", "last_fired"]
    body = [[r["rule_id"], r["evaluations"], r["passes"], r["warns"], r["blocks"], r["skipped"], r["last_fired"] or "never"]
            for r in rows]
    table = [head] + [[str(c) for c in line] for line in body]
    widths = [max(len(line[i]) for line in table) for i in range(len(head))]
    lines = [f"x-post-gate rule telemetry, last {days} day(s), {len(rows)} rule(s)"]
    for n, line in enumerate(table):
        lines.append("  ".join(c.ljust(widths[i]) if i == 0 else c.rjust(widths[i]) for i, c in enumerate(line)))
        if n == 0:
            lines.append("  ".join("-" * w for w in widths))
    return "\n".join(lines)


def _default_paths() -> tuple:
    state = Path(os.environ.get("X_POST_GATE_STATE_DIR", Path.home() / ".hermes/state/x_post_gate"))
    rules = Path(os.environ.get("X_POST_GATE_RULES", Path.home() / ".hermes/config/x-post-rules.json"))
    return state / FILENAME, rules


def known_rule_ids(rules_path: Path) -> list:
    try:
        data = json.loads(rules_path.read_text(encoding="utf-8"))
        return [r["id"] for r in data["rules"] if isinstance(r, dict) and "id" in r]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return []


def main(argv: Optional[list] = None) -> int:
    default_file, default_rules = _default_paths()
    ap = argparse.ArgumentParser(prog="x-post-gate-evals")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("report", help="per-rule evaluation counts over a window")
    r.add_argument("--days", type=int, default=30)
    r.add_argument("--json", action="store_true")
    r.add_argument("--file", default=str(default_file))
    r.add_argument("--rules", default=str(default_rules), help="rules file, to list rules that never ran")
    r.add_argument("--now", help="ISO time to measure the window from (tests)")
    args = ap.parse_args(argv)
    if args.days < 1:
        print("x-post-gate-evals: --days must be >= 1", file=sys.stderr)
        return 2
    now = _parse_ts(args.now) if args.now else datetime.now(timezone.utc)
    if now is None:
        print("x-post-gate-evals: --now is not an ISO time", file=sys.stderr)
        return 2
    rows = list(read_rows(Path(args.file), now - timedelta(days=args.days)))
    stats = aggregate(rows, known_rule_ids(Path(args.rules)))
    if args.json:
        print(json.dumps({"days": args.days, "runs": len(rows), "rules": stats}, indent=2))
    else:
        print(render_table(stats, args.days))
        print(f"{len(rows)} gate run(s) in window")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
