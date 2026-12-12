"""Unit tests for stage-report.py. Run: python3 -m unittest scripts/test_stage_report.py"""
import importlib.util
import json
import os
import sqlite3
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("stage_report", os.path.join(HERE, "stage-report.py"))
sr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sr)

T0 = 1_800_000_000.0  # session start; every other time is an offset
MARKERS = os.path.join(HERE, "stage-report.markers.json")


def touch(root, rel, offset):
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        fh.write("x")
    os.utime(path, (T0 + offset, T0 + offset))


# (relative path, offset seconds). Mirrors the marker table; review v3 optional.
FILES = [("sources/supplied-video/metadata.json", 100), ("research/batch1.json", 300), ("research/batch2.json", 400),
         ("research/access-evidence/video-download.stdout", 350), ("assets/hero.jpg", 430), ("claim-ledger.yaml", 470),
         ("article-v1.md", 500), ("evals/review-v1-raw.txt", 600), ("article-v2.md", 630), ("evals/review-v2-raw.txt", 720),
         ("article-v3.md", 740), ("evals/rating-v3.json", 780), ("evals/gate-pass.json", 800), ("version.json", 1000)]


def make_db(path, parent_in=1000, child_in=(300, 400), token_count=None):
    c = sqlite3.connect(path)
    c.executescript("""CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT, model TEXT, parent_session_id TEXT,
        started_at REAL, ended_at REAL, input_tokens INT, output_tokens INT, cache_read_tokens INT, cache_write_tokens INT,
        reasoning_tokens INT, api_call_count INT, tool_call_count INT, estimated_cost_usd REAL, cost_status TEXT);
        CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, timestamp REAL, token_count INT);""")
    c.execute("INSERT INTO sessions VALUES ('P1','cron','m-parent',NULL,?,?,?,?,?,?,?,?,?,?,?)",
              (T0, T0 + 1100, parent_in, 500, 9000, 0, 10, 4, 6, 0.5, "estimated"))
    for i, cin in enumerate(child_in):  # children run 120..280s and 150..290s, both inside "research"
        c.execute("INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  ("C%d" % i, "subagent", "m-child", "P1", T0 + 120 + 30 * i, T0 + 280 + 10 * i, cin, 50, 100, 0, 0, 3, 3, 0.0, "unknown"))
    for off in (10, 150, 450, 550, 900):
        c.execute("INSERT INTO messages (session_id, role, timestamp, token_count) VALUES ('P1','assistant',?,?)",
                  (T0 + off, token_count))
    c.commit()
    c.close()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.pkg = os.path.join(self.tmp.name, "articles", "pkg-one")
        for rel, off in FILES:
            touch(self.pkg, rel, off)
        self.db = os.path.join(self.tmp.name, "state.db")
        self.projects = os.path.join(self.tmp.name, "claude-projects")
        os.makedirs(self.projects)

    def tearDown(self):
        self.tmp.cleanup()

    def report(self, **kw):
        return sr.build_report(self.pkg, self.db, self.projects, markers_path=MARKERS, **kw)


class BoundaryTests(Base):
    def test_boundaries_and_exclusive_sum(self):
        make_db(self.db)
        rep = self.report()
        st = {r["id"]: r for r in rep["stages"]}
        self.assertEqual(st["intake"]["end"], sr.iso(T0 + 100))
        self.assertEqual(st["research"]["end"], sr.iso(T0 + 400))
        self.assertEqual(st["pick"]["end"], sr.iso(T0 + 120))  # first child start
        self.assertEqual(st["review_v1"]["exclusive_s"], 100.0)
        self.assertEqual(st["review_v3"]["status"], "not_run")
        self.assertIsNone(st["review_v3"]["wall_s"])
        self.assertEqual(st["closeout"]["end"], sr.iso(T0 + 1100))
        self.assertEqual(rep["totals"]["stage_exclusive_sum_s"], 1100.0)

    def test_declared_start_gives_overlapping_wall(self):
        make_db(self.db)
        st = {r["id"]: r for r in self.report()["stages"]}
        self.assertEqual(st["video_hero"]["start"], sr.iso(T0 + 350))
        self.assertEqual(st["video_hero"]["wall_s"], 80.0)
        self.assertEqual(st["video_hero"]["exclusive_s"], 30.0)  # 400 -> 430 not claimed by research

    def test_out_of_order_marker_gets_zero_exclusive(self):
        touch(self.pkg, "article-v2.md", 550)  # before review_v1 end (600)
        make_db(self.db)
        st = {r["id"]: r for r in self.report()["stages"]}
        self.assertEqual(st["revise_v2"]["exclusive_s"], 0.0)
        self.assertTrue(any("out_of_order" in n for n in st["revise_v2"]["notes"]))

    def test_missing_required_marker_fails_with_listing(self):
        os.remove(os.path.join(self.pkg, "article-v1.md"))
        make_db(self.db)
        with self.assertRaises(sr.MissingMarker) as cm:
            self.report()
        self.assertEqual([m[0] for m in cm.exception.missing], ["write_v1"])
        self.assertIn("article-v1.md", str(cm.exception))
        self.assertEqual(cm.exception.exit_code, 2)

    def test_cli_exit_code_on_missing_marker(self):
        os.remove(os.path.join(self.pkg, "assets/hero.jpg"))
        make_db(self.db)
        rc = sr.main([self.pkg, "--state-db", self.db, "--claude-projects", self.projects, "--out-dir", self.tmp.name])
        self.assertEqual(rc, 2)
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "stage-times.json")))


class SessionTests(Base):
    def test_autodetect_picks_parentless_overlapping_session(self):
        make_db(self.db)
        self.assertEqual(self.report()["session"]["id"], "P1")

    def test_autodetect_ambiguous_fails(self):
        make_db(self.db)
        c = sqlite3.connect(self.db)
        c.execute("INSERT INTO sessions VALUES ('P2','cron','m',NULL,?,?,1,1,1,1,1,1,1,0,'x')", (T0, T0 + 1100))
        c.commit()
        with self.assertRaises(sr.SessionNotFound):
            self.report()

    def test_db_opened_read_only(self):
        make_db(self.db)
        conn = sr.open_ro(self.db)
        with self.assertRaises(sqlite3.OperationalError):
            conn.execute("DELETE FROM messages")
        conn.close()


class DoubleCountTests(Base):
    def test_disjoint_when_parent_smaller_than_children_sum(self):
        make_db(self.db, parent_in=500, child_in=(300, 400))
        rep = self.report()
        self.assertEqual(rep["double_count"]["verdict"], "disjoint")
        self.assertEqual(rep["totals"]["hermes_totals_used"]["input"], 1200)

    def test_unproven_reports_both_and_no_used_total(self):
        make_db(self.db, parent_in=5000, child_in=(300, 400))
        rep = self.report()
        self.assertEqual(rep["double_count"]["verdict"], "unproven")
        self.assertIsNone(rep["totals"]["hermes_totals_used"])
        self.assertEqual(rep["totals"]["hermes_parent_only"]["input"], 5000)
        self.assertEqual(rep["totals"]["hermes_parent_plus_children"]["input"], 5700)
        child_models = [m for m in rep["totals"]["by_model"] if m["model"] == "m-child"]
        self.assertEqual(child_models, [])  # children not added to by_model while unproven

    def test_null_parent_tokens_are_unproven_and_never_summed(self):
        make_db(self.db, parent_in=None, child_in=(300, 400))
        c = sqlite3.connect(self.db)
        c.execute("UPDATE sessions SET output_tokens=NULL WHERE id='P1'")
        c.commit()
        c.close()
        rep = self.report()
        self.assertEqual(rep["double_count"]["verdict"], "unproven")
        self.assertIn("parent input_tokens is NULL", rep["double_count"]["proof"])
        t = rep["totals"]
        self.assertIsNone(t["hermes_totals_used"])
        self.assertEqual(t["hermes_parent_only"], {"input": None, "output": None})
        self.assertEqual(t["hermes_parent_plus_children"], {"input": None, "output": None})
        parent_row = [m for m in t["by_model"] if m["model"] == "m-parent"][0]
        self.assertIsNone(parent_row["input"])

    def test_null_child_tokens_make_sum_null_but_lower_bound_can_still_prove(self):
        make_db(self.db, parent_in=500, child_in=(300, 400))
        c = sqlite3.connect(self.db)
        c.execute("UPDATE sessions SET input_tokens=NULL WHERE id='C1'")
        c.commit()
        c.close()
        rep = self.report()
        self.assertEqual(rep["double_count"]["verdict"], "unproven")  # parent 500 >= known child 300; output proof also absent
        self.assertIsNone(rep["totals"]["hermes_parent_plus_children"]["input"])

    def test_grandchild_sessions_are_counted_at_any_depth(self):
        make_db(self.db, parent_in=500, child_in=(300, 400))
        c = sqlite3.connect(self.db)
        c.execute("INSERT INTO sessions VALUES ('G1','subagent','m-child','C0',?,?,777,5,5,0,0,1,1,0.0,'x')", (T0 + 130, T0 + 140))
        c.commit()
        c.close()
        rep = self.report()
        self.assertIn("G1", [x["id"] for x in rep["children"]])
        self.assertEqual([x["depth"] for x in rep["children"] if x["id"] == "G1"], [2])
        self.assertEqual(rep["totals"]["hermes_totals_used"]["input"], 500 + 300 + 400 + 777)
        self.assertTrue(any("deeper than 1" in w for w in rep["warnings"]))

    def test_rule_without_children(self):
        self.assertEqual(sr.double_count_rule({"input_tokens": 1, "output_tokens": 1}, [])["verdict"], "no_children")


class NullAndUsageTests(Base):
    def write_review(self, name, start_off, end_off, in_tok, out_tok, dup=True):
        rows = [{"type": "queue-operation", "timestamp": sr.iso(T0 + start_off).replace("Z", ".500Z")}]
        usage = {"input_tokens": in_tok, "output_tokens": out_tok, "cache_read_input_tokens": 7, "cache_creation_input_tokens": 3}
        for _ in range(2 if dup else 1):  # claude streams the same message id twice
            rows.append({"type": "assistant", "timestamp": sr.iso(T0 + end_off), "message": {"id": "msg_1", "model": "opus-x", "usage": usage}})
        d = sr.jsonl_dir_for(self.projects, self.pkg)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, name), "w") as fh:
            fh.write("\n".join(json.dumps(r) for r in rows))

    def test_tokens_null_with_reason_when_no_source(self):
        make_db(self.db)
        st = {r["id"]: r for r in self.report()["stages"]}
        r = st["write_v1"]
        self.assertIsNone(r["input_tokens"])
        self.assertEqual(r["token_source"], "none")
        self.assertIn("messages.token_count is NULL", r["null_reason"])
        self.assertIsNone(st["review_v3"]["input_tokens"])

    def test_claude_jsonl_deduped_and_assigned_to_review_stage(self):
        make_db(self.db)
        self.write_review("a.jsonl", 510, 598, 100, 40)
        st = {r["id"]: r for r in self.report()["stages"]}
        r = st["review_v1"]
        self.assertEqual((r["input_tokens"], r["output_tokens"], r["cache_read_tokens"]), (100, 40, 7))  # not doubled
        self.assertEqual(r["token_source"], "claude_jsonl")
        self.assertEqual(r["model"], "opus-x")

    def test_jsonl_outside_session_window_is_listed_apart_and_not_in_totals(self):
        make_db(self.db)
        self.write_review("late.jsonl", 5000, 5100, 1000, 1)
        rep = self.report()
        self.assertEqual([u["ref"] for u in rep["out_of_window_usage"]], ["late.jsonl"])
        self.assertEqual(rep["unassigned_usage"], [])
        self.assertEqual([m for m in rep["totals"]["by_model"] if m["model"] == "opus-x"], [])

    def test_in_window_jsonl_still_counts_in_totals(self):
        make_db(self.db)
        self.write_review("a.jsonl", 510, 598, 100, 40)
        opus = [m for m in self.report()["totals"]["by_model"] if m["model"] == "opus-x"][0]
        self.assertEqual((opus["input"], opus["output"]), (100, 40))

    def test_jsonl_on_stage_boundary_is_unassigned_not_first_match(self):
        make_db(self.db)
        # starts at the review_v1/revise_v2 boundary (600) and ends at the revise_v2/review_v2 boundary (630..720):
        # one instant at 630 sits exactly between revise_v2 [600,630] and review_v2 [630,720]
        d = sr.jsonl_dir_for(self.projects, self.pkg)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "edge.jsonl"), "w") as fh:  # a single message stamped exactly at the boundary
            fh.write(json.dumps({"type": "assistant", "timestamp": sr.iso(T0 + 630), "message": {
                "id": "m", "model": "opus-x", "usage": {"input_tokens": 5, "output_tokens": 5}}}))
        rep = self.report()
        self.assertEqual([u["ref"] for u in rep["unassigned_usage"]], ["edge.jsonl"])
        self.assertIn("about equally", rep["unassigned_usage"][0]["reason"])
        st = {r["id"]: r for r in rep["stages"]}
        self.assertIsNone(st["revise_v2"]["input_tokens"])
        self.assertIsNone(st["review_v2"]["input_tokens"])

    def test_partial_flag_on_cells_with_token_data(self):
        make_db(self.db)
        self.write_review("a.jsonl", 510, 598, 100, 40)
        st = {r["id"]: r for r in self.report()["stages"]}
        self.assertTrue(st["review_v1"]["partial"])
        self.assertIn("not measured", st["review_v1"]["partial_reason"])
        self.assertIsNone(st["write_v1"]["partial"])

    def test_cost_unknown_is_null_not_zero(self):
        make_db(self.db)
        self.write_review("a.jsonl", 510, 598, 100, 40)
        rep = self.report()
        opus = [m for m in rep["totals"]["by_model"] if m["model"] == "opus-x"][0]
        self.assertIsNone(opus["est_cost_usd"])
        self.assertIn("no cost field", opus["est_cost_note"])
        self.assertIn("claude -p cost: null", sr.render_markdown(rep))

    def test_all_costs_null_gives_null_total(self):
        make_db(self.db)
        c = sqlite3.connect(self.db)
        c.execute("UPDATE sessions SET estimated_cost_usd=NULL")
        c.commit()
        c.close()
        rep = self.report()
        self.assertIsNone(rep["totals"]["hermes_estimated_cost_usd"])
        self.assertIsNone([m for m in rep["totals"]["by_model"] if m["model"] == "m-parent"][0]["est_cost_usd"])

    def test_included_child_cost_is_annotated_not_summed(self):
        make_db(self.db, parent_in=500, child_in=(300, 400))
        c = sqlite3.connect(self.db)
        c.execute("UPDATE sessions SET estimated_cost_usd=9.0, cost_status='included' WHERE id='C0'")
        c.commit()
        c.close()
        t = self.report()["totals"]
        self.assertEqual(t["hermes_estimated_cost_usd"], 0.5)
        self.assertIn("C0 cost_status=included", t["estimated_cost_note"])

    def test_markdown_states_wall_overlaps_and_only_exclusive_sums(self):
        make_db(self.db)
        md = sr.render_markdown(self.report())
        self.assertIn("overlaps", md)
        self.assertIn("Only `excl s` sums to the session wall time", md)
        self.assertIn("| partial |", md)

    def test_ambiguous_child_is_unassigned(self):
        make_db(self.db)
        c = sqlite3.connect(self.db)  # child straddling two stages equally
        c.execute("INSERT INTO sessions VALUES ('CX','subagent','m-child','P1',?,?,9,9,9,0,0,1,1,0,'x')", (T0 + 780, T0 + 820))
        c.commit()
        rep = self.report()
        self.assertIn("CX", [u["ref"] for u in rep["unassigned_usage"]])

    def test_markdown_renders_null_literally(self):
        make_db(self.db)
        md = sr.render_markdown(self.report())
        self.assertIn("| review_v3 | null | null | null | null |", md)


class RoundsFromStageLog(unittest.TestCase):
    def row(self, stage, rnd, **extra):
        return {"stage": stage, "status": "ok", "start": "2026-12-11T10:00:00.000Z", "end": "2026-12-11T10:01:00.000Z",
                "extra": dict({"round": rnd}, **extra), "usage": None, "usage_reason": "x", "provider": None}

    def test_rounds_table_and_markdown(self):
        ex = {"minutes": 2.5, "tokens": {"input": 900, "output": 120}, "cost_usd_est": 0.0004, "providers": ["hermes_gemini"],
              "judge": {"provider": "hermes_deepseek", "route_kind": "fallback"},
              "feedback": {"provider": "hermes_gemini", "family": "gemini", "writer_family": "claude", "independent": True},
              "rubric": {"before": 6.1, "after": 7.4, "delta_total10": 1.3}, "pairwise": {"verdict": "v1_wins"}, "blocked": False}
        rows = [self.row("judge_round", 1, **ex), self.row("judge_round_r2", 2, **dict(ex, rubric={"before": 7.4, "after": 7.4, "delta_total10": 0.0}))]
        rounds = sr.rounds_from_log(rows)
        self.assertEqual([r["round"] for r in rounds], [1, 2])
        r1 = rounds[0]
        self.assertEqual((r1["minutes"], r1["input_tokens"], r1["output_tokens"], r1["rubric_before"], r1["rubric_after"], r1["pairwise_verdict"]),
                         (2.5, 900, 120, 6.1, 7.4, "v1_wins"))
        self.assertEqual((r1["feedback_provider"], r1["independent"], r1["judge"], r1["judge_route_kind"]),
                         ("hermes_gemini", True, "hermes_deepseek", "fallback"))
        with tempfile.TemporaryDirectory() as t:
            os.makedirs(os.path.join(t, "evals"))
            with open(os.path.join(t, "evals", "stage-log.jsonl"), "w") as fh:
                for r in rows:
                    fh.write(json.dumps(r) + "\n")
            rep = sr.build_report(t, None, None)
            md = sr.render_markdown(rep)
        self.assertEqual(len(rep["rounds"]), 2)
        self.assertIn("## Feedback rounds", md)
        self.assertIn("v1_wins", md)
        self.assertIn("hermes_deepseek (fallback)", md)

    def test_a_log_without_rounds_has_an_empty_rounds_list_and_no_section(self):
        self.assertEqual(sr.rounds_from_log([{"stage": "write_v1", "status": "ok"}]), [])
        with tempfile.TemporaryDirectory() as t:
            os.makedirs(os.path.join(t, "evals"))
            with open(os.path.join(t, "evals", "stage-log.jsonl"), "w") as fh:
                fh.write(json.dumps({"stage": "write_v1", "status": "ok", "start": "2026-12-11T10:00:00.000Z",
                                     "end": "2026-12-11T10:00:10.000Z", "usage": None, "usage_reason": "x"}) + "\n")
            self.assertNotIn("Feedback rounds", sr.render_markdown(sr.build_report(t, None, None)))


class ResumeAndActiveTime(unittest.TestCase):
    """The stage-log report: skipped_resume rows are not attempts, active and elapsed time are separate, research tokens come
    from the summary row's extra.usage."""

    def rows(self):
        def row(stage, start, end, status="ok", **kw):
            d = {"stage": stage, "status": status, "start": "2026-12-11T10:%s.000Z" % start, "end": "2026-12-11T10:%s.000Z" % end}
            d.update(kw)
            return d
        use = {"input": 100, "output": 10}
        return [row("write_v1", "00:00", "01:00", provider="p", usage=use),
                row("research", "01:00", "03:00", extra={"usage": [{"input": 500, "output": 50},
                                                                   {"input": 250, "output": 25}]}),
                # a pause of an hour, then a resume that only re-reads outputs and re-runs one stage
                row("write_v1", "59:00", "59:00", status="skipped_resume"),
                row("research", "59:01", "59:01", status="skipped_resume"),
                row("feedback", "59:02", "59:32", provider="p", usage=use)]

    def test_skipped_resume_is_not_an_attempt_and_adds_no_time(self):
        rep = sr.report_from_stage_log("/tmp/x", self.rows())
        by = {r["id"]: r for r in rep["stages"]}
        self.assertEqual((by["write_v1"]["attempts"], by["write_v1"]["resumed"]), (1, 1))
        self.assertEqual(by["write_v1"]["wall_s"], 60.0)
        self.assertEqual(by["research"]["attempts"], 1)

    def test_active_and_elapsed_time_are_reported_separately(self):
        t = sr.report_from_stage_log("/tmp/x", self.rows())["totals"]
        self.assertEqual(t["active_s"], 60.0 + 120.0 + 30.0)  # the hour between the runs is not work
        self.assertGreater(t["elapsed_s"], 3500)
        self.assertEqual(t["wall_s"], t["active_s"])

    def test_research_tokens_come_from_the_summary_rows_extra_usage(self):
        by = {r["id"]: r for r in sr.report_from_stage_log("/tmp/x", self.rows())["stages"]}
        self.assertEqual((by["research"]["input_tokens"], by["research"]["output_tokens"]), (750, 75))
        self.assertEqual(by["research"]["token_source"], "stage_log_extra")
        self.assertEqual(by["write_v1"]["token_source"], "stage_log")
        self.assertEqual(sr.report_from_stage_log("/tmp/x", self.rows())["totals"]["input_tokens"], 950)

    def test_the_prepublish_review_is_its_own_row_after_the_title_gate_with_its_tokens(self):
        def row(stage, start, end, **kw):
            d = {"stage": stage, "status": "ok", "start": "2026-12-11T10:%s.000Z" % start, "end": "2026-12-11T10:%s.000Z" % end}
            d.update(kw)
            return d
        rows = [row("title_gate", "00:00", "00:20", provider="v", model="m", usage={"input": 900, "output": 40}),
                row("prepublish", "00:20", "01:10", provider="v", model="m", usage={"input": 21000, "output": 1800, "cache_read": None}),
                row("package_gate", "01:10", "01:12")]
        rep = sr.report_from_stage_log("/tmp/x", rows)
        self.assertEqual([r["id"] for r in rep["stages"]], ["title_gate", "prepublish", "package_gate"])
        pp = rep["stages"][1]
        self.assertEqual((pp["wall_s"], pp["input_tokens"], pp["output_tokens"], pp["api_calls"], pp["model"]), (50.0, 21000, 1800, 1, "m"))
        self.assertEqual(rep["totals"]["input_tokens"], 21900)
        self.assertIn("prepublish", sr.render_markdown(rep))

    def test_markdown_names_active_and_elapsed(self):
        md = sr.render_markdown(sr.report_from_stage_log("/tmp/x", self.rows()))
        self.assertIn("Active ", md)
        self.assertIn("elapsed ", md)


if __name__ == "__main__":
    unittest.main()
