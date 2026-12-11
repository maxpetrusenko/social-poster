#!/usr/bin/env python3
"""python3 test_x_post_gate_evals.py : rule telemetry counters, evals file, report, never-fires rule, verdict unchanged."""
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
CONFIG_DIR = Path(os.environ.get("X_POST_GATE_CONFIG_DIR", Path.home() / ".hermes/config"))
os.environ["X_POST_GATE_RULES"] = str(CONFIG_DIR / "x-post-rules.json")
import x_post_gate as G  # noqa: E402
import x_post_gate_evals as E  # noqa: E402

NOW = G.parse_iso_ms("2026-12-07T19:00:00Z")
CFG = {"version": 1, "timezone": "UTC", "rules": [
    {"id": "always_passes", "type": "max_length", "limit": 10_000},
    {"id": "too_short", "type": "min_text_chars", "limit": 20},
    {"id": "soft_short", "type": "min_text_chars", "limit": 30, "severity": "warn"},
    {"id": "never_runs", "type": "max_length", "limit": 5, "kinds": ["quote"]},
    {"id": "weird", "type": "no_such_type"},
    {"id": "other_runtime", "type": "max_length", "limit": 5, "runtimes": ["ts"]},
    {"id": "sched_only", "type": "max_length", "limit": 5, "phases": ["schedule"]},
]}


def run(text, kind="reply", **kw):
    trace = []
    v = G.evaluate(dict({"kind": kind, "text": text}, **kw), CFG, [], NOW, trace=trace)
    return v, {rid: (out, why) for rid, out, why in trace}


class Trace(unittest.TestCase):
    def test_outcomes_and_skip_reasons(self):
        _, t = run("x" * 25)  # long enough for too_short, short for soft_short
        self.assertEqual(t["always_passes"], ("pass", None))
        self.assertEqual(t["too_short"], ("pass", None))
        self.assertEqual(t["soft_short"], ("warn", None))
        self.assertEqual(t["never_runs"], ("skipped", "kind"))
        self.assertEqual(t["weird"], ("skipped", "unknown_type"))
        self.assertEqual(t["other_runtime"], ("skipped", "runtime"))
        self.assertEqual(t["sched_only"], ("skipped", "phase"))
        _, t2 = run("hi")
        self.assertEqual(t2["too_short"][0], "block")

    def test_trace_does_not_change_verdict(self):
        for text in ("hi", "x" * 25, "x" * 40):
            plain = G.evaluate({"kind": "reply", "text": text}, CFG, [], NOW)
            traced = G.evaluate({"kind": "reply", "text": text}, CFG, [], NOW, trace=[])
            self.assertEqual(plain, traced)

    def test_other_account_marks_every_rule_skipped(self):
        cfg = dict(CFG, handle="petrusenko_max")
        trace = []
        v = G.evaluate({"kind": "reply", "text": "hi", "account": {"handle": "someone_else"}}, cfg, [], NOW, trace=trace)
        self.assertEqual(v["verdict"], "pass")
        self.assertEqual({o for _, o, _ in trace}, {"skipped"})
        self.assertEqual(len(trace), len(CFG["rules"]))


class FileAndReport(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.old = (G.LEDGER, G.STATE_DIR, G.MODE_FILE, G.DECISIONS)
        G.LEDGER, G.STATE_DIR = self.dir / "ledger.jsonl", self.dir
        G.MODE_FILE, G.DECISIONS = self.dir / "mode", self.dir / "decisions.jsonl"
        os.environ.pop("X_POST_GATE_MODE", None)

    def tearDown(self):
        G.LEDGER, G.STATE_DIR, G.MODE_FILE, G.DECISIONS = self.old
        self.tmp.cleanup()

    def test_guard_writes_one_compact_row_without_text(self):
        text = "retries are cheap until the queue backs up, then the budget decides it"
        os.environ["X_POST_GATE_MODE"] = "warn"  # never raise: the xr lint modules only exist on the mini
        try:
            G.guard("reply", text)
        finally:
            os.environ.pop("X_POST_GATE_MODE", None)
        rows = [json.loads(line) for line in (self.dir / "rule_evals.jsonl").read_text().splitlines()]
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual((row["kind"], row["phase"], row["mode"]), ("reply", "publish", "warn"))
        self.assertNotIn("retries", json.dumps(row))
        self.assertTrue(all(r[1] in E.OUTCOMES for r in row["rules"]))
        self.assertGreater(len(row["rules"]), 5)

    def test_decisions_format_unchanged_on_block(self):
        for i in range(15):
            G.append_ledger("reply", f"filler{i}a filler{i}b filler{i}c filler{i}d", path=G.LEDGER)
        with self.assertRaises(G.GateBlocked):
            G.guard("reply", "retries are cheap until the queue backs up, then the budget decides it")
        d = json.loads(G.DECISIONS.read_text().splitlines()[0])
        self.assertEqual(sorted(d), ["at", "failures", "kind", "lane", "mode", "text"])
        ev = json.loads((self.dir / "rule_evals.jsonl").read_text().splitlines()[0])
        self.assertEqual(ev["verdict"], "block")
        self.assertIn(["reply_hourly_cap", "block"], ev["rules"])

    def test_off_mode_writes_nothing(self):
        os.environ["X_POST_GATE_MODE"] = "off"
        try:
            G.guard("reply", "anything at all here")
        finally:
            os.environ.pop("X_POST_GATE_MODE", None)
        self.assertFalse((self.dir / "rule_evals.jsonl").exists())

    def test_append_never_raises_and_skips_empty_trace(self):
        E.append_row(Path("/proc/nope/rule_evals.jsonl"), {"kind": "reply"}, "pass", "enforce", [("a", "pass", None)])
        E.append_row(self.dir / "x.jsonl", {"kind": "reply"}, "pass", "enforce", [])
        self.assertFalse((self.dir / "x.jsonl").exists())

    def _seed(self):
        f = self.dir / "rule_evals.jsonl"
        for ts, text in (("2026-11-01T10:00:00+00:00", "hi"), ("2026-12-05T10:00:00+00:00", "x" * 25),
                         ("2026-12-06T10:00:00+00:00", "x" * 40)):
            trace = []
            v = G.evaluate({"kind": "reply", "text": text}, CFG, [], NOW, trace=trace)
            E.append_row(f, {"kind": "reply"}, v["verdict"], "enforce", trace, now=datetime.fromisoformat(ts))
        with f.open("a") as fh:
            fh.write("{broken\n")
        rules = self.dir / "rules.json"
        rules.write_text(json.dumps(CFG))
        return f, rules

    def test_report_counts_window_and_never_fires(self):
        f, rules = self._seed()
        rows = list(E.read_rows(f, datetime(2026, 12, 7, tzinfo=timezone.utc) - __import__("datetime").timedelta(days=30)))
        self.assertEqual(len(rows), 2)  # the 2026-11-01 row is outside 30 days, the broken line is dropped
        stats = {r["rule_id"]: r for r in E.aggregate(rows, E.known_rule_ids(rules))}
        self.assertEqual((stats["always_passes"]["evaluations"], stats["always_passes"]["passes"]), (2, 2))
        self.assertIsNone(stats["always_passes"]["last_fired"])  # evaluated, always passes
        self.assertEqual(stats["soft_short"]["warns"], 1)
        self.assertEqual(stats["soft_short"]["last_fired"], "2026-12-05")
        self.assertEqual(stats["too_short"]["blocks"], 0)
        # never_runs: kind-skipped every time -> zero evaluations, 2 skips; present because the rules file lists it
        self.assertEqual((stats["never_runs"]["evaluations"], stats["never_runs"]["skipped"]), (0, 2))
        self.assertIsNone(stats["never_runs"]["last_fired"])

    def test_report_cli_table_and_json(self):
        f, rules = self._seed()
        base = ["report", "--file", str(f), "--rules", str(rules), "--now", "2026-12-07T00:00:00Z"]
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(E.main(base + ["--days", "30"]), 0)
        out = buf.getvalue()
        self.assertIn("never_runs", out)
        self.assertIn("never", out)
        self.assertIn("2 gate run(s) in window", out)
        buf = io.StringIO()
        with redirect_stdout(buf):
            E.main(base + ["--days", "90", "--json"])
        data = json.loads(buf.getvalue())
        self.assertEqual(data["runs"], 3)
        by = {r["rule_id"]: r for r in data["rules"]}
        self.assertEqual(by["too_short"]["blocks"], 1)
        self.assertEqual(by["too_short"]["last_fired"], "2026-11-01")
        self.assertEqual(E.main(["report", "--days", "0"]), 2)


if __name__ == "__main__":
    unittest.main()
