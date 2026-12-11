"""Unit tests for scripts/judge/defects_harness.py. No model calls: fake providers only."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "judge"))
import defects_harness as dh  # noqa: E402
import judge_harness as jh  # noqa: E402

DATA, DHASH = dh.load_defects()
CATS = dh.category_ids(DATA)

S = [
    "The regulator reported that fares rose twelve percent across the northern lines last year.",
    "Operators said fuel costs and wage agreements drove the rise in every region they serve.",
    "Season tickets cost four thousand two hundred dollars in March according to the filing.",
    "Nobody at the operator explained the gap between the two published figures in the filing.",
    "In the end the best railway is the one that you never have to wait for at all.",
    "The ministry has not published a breakdown by line or by region for the second half.",
    "Commuters on the northern lines paid the most while southern commuters paid the least.",
    "Everything about the timetable is a little different in every town along the route.",
]
ARTICLE = "# A Specific Title About Rail Fares\n\n### Fares rose in the north\n\n" + " ".join(S[:3]) + "\n\n## Who paid\n\n" + " ".join(S[3:6]) + "\n\n## What next\n\n" + " ".join(S[6:]) + "\n"
STRIPPED = jh.strip_format(ARTICLE)
NORM = jh.norm_for_quote(STRIPPED)


def d(i, cat="unsupported_claim", sev="major", reason="Reason."):
    return {"category": cat, "severity": sev, "quote": S[i], "reason": reason}


def reply(*items):
    return json.dumps({"defects": list(items)})


def verified(*items, text=STRIPPED):
    return dh.verify_defects({"defects": list(items)}, text, DATA)


class DataTests(unittest.TestCase):
    def test_shape_and_hash_guard(self):
        self.assertTrue(6 <= len(CATS) <= 8)
        self.assertEqual(set(DATA["severity"]), {"major", "minor"})
        self.assertGreater(DATA["severity"]["major"]["weight"], DATA["severity"]["minor"]["weight"])
        self.assertTrue(DATA["weights_rationale"])
        self.assertEqual(DHASH, dh.DEFECTS_V1_SHA256)
        text = json.dumps(DATA["categories"])
        self.assertNotIn("Israel", text)
        self.assertNotIn("Panera", text)

    def test_hash_mismatch_refused(self):
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "x.json"
            p.write_text(json.dumps(dict(DATA, k=0.7)))
            with self.assertRaises(jh.RubricHashMismatch):
                dh.load_defects(p)
            self.assertEqual(dh.load_defects(p, expected_sha=None)[0]["k"], 0.7)

    def test_store_refuses_mixed_hashes(self):
        with tempfile.TemporaryDirectory() as t:
            s = dh.DStore(Path(t), DHASH)
            s.append({"kind": "x"})
            with self.assertRaises(jh.RubricHashMismatch):
                dh.DStore(Path(t), "0" * 64)

    def test_prompt_is_blind_single_text(self):
        p = dh.defect_prompt(DATA, CATS, STRIPPED)
        low = p.lower()
        for bad in ("v0", "v1", "score of", "target", "previous", "feedback", "weight"):
            self.assertNotIn(bad, low)
        self.assertEqual(p.count("<<<ARTICLE"), 1)


class VerifyTests(unittest.TestCase):
    def test_verbatim_accepted_with_span(self):
        v = verified(d(0), d(2))
        self.assertEqual(len(v["items"]), 2)
        it = v["items"][0]
        self.assertEqual(NORM[it["start"]:it["end"]], it["quote"])

    def test_whitespace_normalized(self):
        item = d(0)
        item["quote"] = "  " + S[0].replace(" ", "  \n ") + " "
        self.assertEqual(len(verified(item, d(1), d(2), d(3))["items"]), 4)

    def test_unverified_dropped_and_counted(self):
        bad = dict(d(1), quote="A paraphrase that never appears in the article text at all, honestly.")
        v = verified(d(0), d(2), d(3), d(4), bad)
        self.assertEqual((len(v["items"]), v["n_unverified"]), (4, 1))

    def test_short_quote_unverified(self):
        v = verified(d(0), d(2), d(3), d(4), dict(d(1), quote="The regulator reported"))
        self.assertEqual((len(v["items"]), v["n_unverified"]), (4, 1))

    def test_bad_category_or_severity_unverified(self):
        v = verified(d(0), d(2), d(3), d(4), dict(d(1), category="nope"))
        self.assertEqual(v["n_unverified"], 1)
        v = verified(d(0), d(2), d(3), d(4), dict(d(1), severity="critical"))
        self.assertEqual(v["n_unverified"], 1)

    def test_reuse_rejected_by_overlap(self):
        part = dict(d(0), category="padding_filler", quote=S[0][10:70])
        v = verified(d(0), part, d(2), d(3), d(5), d(6), d(7))
        self.assertEqual(v["n_reuse_rejected"], 1)
        self.assertEqual(len(v["items"]), 6)
        v2 = verified(d(0), d(0, cat="padding_filler"), d(2), d(3), d(5), d(6), d(7))
        self.assertEqual(v2["n_reuse_rejected"], 1)

    def test_cap_of_40(self):
        items = [d(i % 8) for i in range(45)]
        v = verified(*items)
        self.assertEqual(v["n_truncated"], 5)
        self.assertLessEqual(len(v["items"]), 8)

    def test_over_30_percent_unverified_raises(self):
        bad = lambda: dict(d(1), quote="Completely invented sentence that the article never contained anywhere inside.")  # noqa: E731
        with self.assertRaises(ValueError):
            verified(d(0), bad(), bad())
        verified(d(0), d(2), d(3), bad())  # 25 percent is tolerated

    def test_empty_list_ok_and_shape_errors(self):
        self.assertEqual(verified()["items"], [])
        with self.assertRaises(ValueError):
            dh.verify_defects({"nope": 1}, STRIPPED, DATA)
        with self.assertRaises(ValueError):
            dh.verify_defects(None, STRIPPED, DATA)

    def test_call_retried_once_then_error(self):
        with tempfile.TemporaryDirectory() as t:
            store = dh.DStore(Path(t), DHASH)
            routes = {"j": jh.Route("j", "claude:x", "gemini", "fake")}
            bad = reply(*[dict(d(1), quote="Invented text that is not in the article, number %d, at all." % i) for i in range(3)])
            caller = dh.DefectCaller(store, {"j": jh.FakeProvider(lambda p, n: bad)}, routes, sleep=lambda s: None)
            out = dh.detect_one(caller, DATA, "j", "dr", "v0", STRIPPED, 1, "s")
            self.assertEqual(out["status"], "error")
            self.assertEqual(store.calls, 2)
            ok = reply(d(0), d(2))
            caller2 = dh.DefectCaller(dh.DStore(Path(t) / "b", DHASH), {"j": jh.FakeProvider(lambda p, n: bad if n == 1 else ok)}, routes, sleep=lambda s: None)
            out = dh.detect_one(caller2, DATA, "j", "dr", "v0", STRIPPED, 1, "s")
            self.assertEqual((out["status"], len(out["result"]["items"])), ("ok", 2))


def item(start, end, cat="unsupported_claim", sev="major", q=None):
    return {"category": cat, "severity": sev, "quote": q or ("x" * (end - start)), "reason": "r", "start": start, "end": end}


class ClusterTests(unittest.TestCase):
    def test_two_of_three_rule(self):
        runs = {1: [item(0, 100), item(500, 600)], 2: [item(10, 110)], 3: [item(900, 1000, cat="padding_filler")]}
        cl = dh.cluster_defects(runs)
        self.assertEqual(len(cl), 3)
        stable = dh.stable_clusters(cl)
        self.assertEqual(len(stable), 1)
        self.assertEqual(stable[0]["runs"], [1, 2])
        self.assertEqual(sum(1 for c in cl if c["n_runs"] == 1), 2)

    def test_overlap_threshold_is_half_of_shorter(self):
        # 100 vs 40 chars: overlap 20 of the shorter 40 -> exactly 50 percent joins
        self.assertEqual(len(dh.cluster_defects({1: [item(0, 100)], 2: [item(80, 120)]})), 1)
        self.assertEqual(len(dh.cluster_defects({1: [item(0, 100)], 2: [item(81, 121)]})), 2)

    def test_different_category_never_joins(self):
        cl = dh.cluster_defects({1: [item(0, 100)], 2: [item(0, 100, cat="padding_filler")]})
        self.assertEqual(len(cl), 2)

    def test_three_runs_one_cluster(self):
        cl = dh.cluster_defects({1: [item(0, 100)], 2: [item(5, 105)], 3: [item(0, 90)]})
        self.assertEqual((len(cl), cl[0]["n_runs"]), (1, 3))

    def test_severity_majority(self):
        cl = dh.cluster_defects({1: [item(0, 100, sev="major")], 2: [item(0, 100, sev="minor")], 3: [item(0, 100, sev="minor")]})
        self.assertEqual(cl[0]["severity"], "minor")
        cl = dh.cluster_defects({1: [item(0, 100, sev="major")], 2: [item(0, 100, sev="major")], 3: [item(0, 100, sev="minor")]})
        self.assertEqual(cl[0]["severity"], "major")

    def test_summarise_cell(self):
        def run(*its):
            return {"items": list(its), "n_reported": len(its), "n_unverified": 0, "n_reuse_rejected": 0, "n_truncated": 0}
        a, b = item(0, 100), item(500, 600, sev="minor")
        cell = dh.summarise_cell({1: run(a, b), 2: run(item(5, 105)), 3: run(item(900, 1000))}, DATA, 3)
        self.assertEqual((cell["status"], cell["n_clusters"], cell["n_stable"], cell["n_single_run_only"]), ("ok", 3, 1, 2))
        self.assertAlmostEqual(cell["single_run_share"], 0.667, places=3)
        self.assertEqual(cell["score"]["score10"], round(10 - 1.0 * 0.6, 3))
        part = dh.summarise_cell({1: run(a), 2: run(item(5, 105)), 3: None}, DATA, 3)
        self.assertEqual((part["status"], part["n_stable"]), ("partial", 1))
        self.assertEqual(dh.summarise_cell({1: run(a), 2: None, 3: None}, DATA, 3)["status"], "insufficient")


class ScoreTests(unittest.TestCase):
    def test_arithmetic(self):
        st = [item(0, 50), item(60, 110, sev="minor"), item(120, 170, sev="minor", cat="padding_filler")]
        sc = dh.defect_score(st, DATA)
        self.assertEqual(sc["weight_sum"], 1.8)
        self.assertEqual(sc["score10"], round(10 - 1.8 * DATA["k"], 3))
        self.assertEqual(sc["per_category"]["unsupported_claim"], 2)
        self.assertEqual(sc["per_category"]["padding_filler"], 1)

    def test_floor_and_empty(self):
        sc = dh.defect_score([item(i * 10, i * 10 + 5) for i in range(40)], DATA)
        self.assertEqual(sc["score10"], 0.0)
        self.assertEqual(sc["score_unfloored"], round(10 - 40 * 0.6, 3))
        self.assertEqual(dh.defect_score([], DATA)["score10"], 10.0)

    def test_weights_in_data_not_code(self):
        data2 = json.loads(json.dumps(DATA))
        data2["severity"]["major"]["weight"] = 2.0
        data2["k"] = 1.0
        self.assertEqual(dh.defect_score([item(0, 50)], data2)["score10"], 8.0)


def stable(quote, cat="unsupported_claim", sev="major"):
    return {"category": cat, "severity": sev, "quote": quote, "start": 0, "end": len(quote), "reason": "r", "runs": [1, 2], "n_runs": 2}


V0_Q = ["alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu",
        "one two three four five six seven eight nine ten eleven twelve thirteen",
        "red orange yellow green blue indigo violet black white grey brown pink",
        "cat dog bird fish horse sheep goat cow pig duck hen fox wolf bear deer"]


class GainTests(unittest.TestCase):
    def test_fixed_new_accounting(self):
        v0 = [stable(V0_Q[0]), stable(V0_Q[1], sev="minor"), stable(V0_Q[2]), stable(V0_Q[3], cat="padding_filler", sev="minor")]
        norm0 = " ".join(V0_Q)
        # q0 gone and not re-flagged -> fixed; q1 gone but re-flagged in rewritten form -> kept; q2 persists -> kept; q3 changed, not re-flagged -> fixed
        new_text = "completely rewritten opening " + V0_Q[2] + " plus ten eleven twelve thirteen 14 and a brand new weak sentence appears here"
        v1 = [stable("one two three four five six seven eight nine ten eleven twelve thirteen", sev="minor"), stable(V0_Q[2]),
              stable("a brand new weak sentence appears here with unrelated words entirely", cat="padding_filler", sev="minor")]
        res = dh.compare_versions(v0, v1, norm0, jh.norm_for_quote(new_text), DATA)
        self.assertEqual((res["fixed"], res["new"], res["kept"]), (2, 1, 2))
        self.assertEqual(res["fixed_weight"], 1.4)  # q0 major + q3 minor
        self.assertEqual(res["new_weight"], 0.4)
        self.assertEqual(res["gain"], 1.0)
        self.assertAlmostEqual(res["score_delta"], round(res["gain"] * DATA["k"], 3), places=3)
        self.assertEqual(res["new_in_unchanged_text"], 0)

    def test_persisting_span_not_fixed_even_if_unflagged(self):
        v0 = [stable(V0_Q[0])]
        res = dh.compare_versions(v0, [], " ".join(V0_Q), " ".join(V0_Q), DATA)
        self.assertEqual((res["fixed"], res["kept"], res["gain"]), (0, 1, 0))

    def test_new_defect_on_text_already_in_v0_marked(self):
        v1 = [stable(V0_Q[1])]
        res = dh.compare_versions([], v1, " ".join(V0_Q), " ".join(V0_Q), DATA)
        self.assertEqual((res["new"], res["new_in_unchanged_text"], res["gain"]), (1, 1, -1.0))

    def test_quote_overlap(self):
        self.assertEqual(dh.quote_overlap("abcdefghij", "abcdefghij"), 1.0)
        self.assertGreaterEqual(dh.quote_overlap("xx" + V0_Q[0], V0_Q[0] + "yy"), 0.9)
        self.assertLess(dh.quote_overlap(V0_Q[0], V0_Q[3]), 0.3)


class RecallTests(unittest.TestCase):
    def test_recall_share(self):
        its = verified(d(0), d(2), d(3), d(4))["items"]
        outside = [S[0] + " " + S[1][:20], S[7], "Quote that does not exist anywhere in the article text whatsoever, truly."]
        r = dh.outside_recall(outside, its, NORM)
        self.assertEqual((r["n_quotes"], r["n_located"], r["n_covered"]), (3, 2, 1))
        self.assertAlmostEqual(r["recall"], 0.333, places=3)

    def test_locate_tolerates_markup_difference(self):
        md = "The [regulator](https://example.com/r) reported that fares rose twelve percent across the northern lines last year."
        norm = jh.norm_for_quote(jh.strip_format(md))
        self.assertIn("[source: example.com]", norm)
        span = dh.locate_quote("The [regulator](https://example.com/r) reported that fares rose twelve percent", norm)
        self.assertEqual(span[0], 0)

    def test_all_covered_and_none(self):
        its = verified(d(0), d(2))["items"]
        self.assertEqual(dh.outside_recall([S[0], S[2]], its, NORM)["recall"], 1.0)
        self.assertEqual(dh.outside_recall([S[5]], its, NORM)["recall"], 0.0)
        self.assertIsNone(dh.outside_recall([], its, NORM)["recall"])


class TransientTests(unittest.TestCase):
    def _caller(self, responder, t, backoffs=dh.BACKOFF_SECONDS, cap=130):
        store = dh.DStore(Path(t), DHASH, max_calls=cap)
        routes = {"j": jh.Route("j", "claude:x", "gemini", "fake")}
        sleeps = []
        return dh.DefectCaller(store, {"j": jh.FakeProvider(responder)}, routes, sleep=sleeps.append, backoffs=backoffs), store, sleeps

    def test_classification(self):
        for m in ("rc=1 failed=None Error: Gateway draining: not_ready", "Gateway shutting down", "Gateway inaccessible: incomplete_control_response",
                  "curl: (7) Connection refused", "not_ready"):
            self.assertTrue(dh.is_transient(m), m)
        for m in ("invalid: unverified quotes 3/4", "rc=1 auth failed", "timeout 600s", "", None):
            self.assertFalse(dh.is_transient(m), m)

    def test_backoff_without_cap_burn(self):
        def responder(p, n):
            if n <= 2:
                raise RuntimeError("Gateway draining: not_ready")
            return reply(d(0))
        with tempfile.TemporaryDirectory() as t:
            caller, store, sleeps = self._caller(responder, t, cap=3)
            out = dh.detect_one(caller, DATA, "j", "dr", "v0", STRIPPED, 1, "s")
            self.assertEqual(out["status"], "ok")
            self.assertEqual(sleeps, [30, 60])
            self.assertEqual(store.calls, 1)  # two transient errors refunded, one real call counted
            rows = store.rows()
            self.assertEqual(sum(1 for r in rows if r["kind"] == "transient_call"), 2)
            self.assertEqual(sum(1 for r in rows if r["kind"] == "model_call"), 1)
            nums = [r["call_no"] for r in rows if r["kind"] in ("transient_call", "model_call")]
            self.assertEqual(len(nums), len(set(nums)))

    def test_route_down_after_backoff_is_not_a_model_error(self):
        def responder(p, n):
            raise RuntimeError("Gateway shutting down")
        with tempfile.TemporaryDirectory() as t:
            caller, store, sleeps = self._caller(responder, t)
            out = dh.detect_one(caller, DATA, "j", "dr", "v0", STRIPPED, 1, "s")
            self.assertEqual(out["status"], "route_down")
            self.assertEqual(sleeps, [30, 60, 120])
            self.assertEqual(store.calls, 0)
            self.assertEqual(caller.health.down(), ["j"])
            # later calls on the down route fail fast without any provider call
            n_before = caller.providers["j"].n
            self.assertEqual(dh.detect_one(caller, DATA, "j", "dr", "v0", STRIPPED, 2, "s")["status"], "route_down")
            self.assertEqual(caller.providers["j"].n, n_before)
            self.assertFalse([r for r in store.rows() if r["kind"] == "model_call"])

    def test_cell_route_down_and_no_error_rows(self):
        def responder(p, n):
            raise RuntimeError("Gateway draining: not_ready")
        with tempfile.TemporaryDirectory() as t:
            caller, store, _ = self._caller(responder, t)
            cells = dh.run_detect_batch(caller, DATA, {("dr", "v0"): ARTICLE}, {("dr", "v0"): ["j"]}, 3, "s", 2)
            self.assertEqual(cells[("dr", "v0", "j")]["status"], "route_down")

    def test_content_errors_still_count(self):
        with tempfile.TemporaryDirectory() as t:
            caller, store, sleeps = self._caller(lambda p, n: "not json at all", t)
            out = dh.detect_one(caller, DATA, "j", "dr", "v0", STRIPPED, 1, "s")
            self.assertEqual((out["status"], store.calls, sleeps), ("error", 2, []))

    def test_probe_pauses_then_passes(self):
        def responder(p, n):
            if n <= 1:
                raise RuntimeError("Gateway draining: not_ready")
            return "ok"
        with tempfile.TemporaryDirectory() as t:
            caller, store, sleeps = self._caller(responder, t)
            self.assertEqual(caller.probe(["j"], "b1"), {"j": "ok"})
            self.assertEqual(sleeps, [30])
            self.assertEqual(store.calls, 0)
            self.assertEqual([r["status"] for r in store.rows() if r["kind"] == "probe"], ["error", "ok"])

    def test_probe_down_blocks_batch_without_calls(self):
        with tempfile.TemporaryDirectory() as t:
            caller, store, sleeps = self._caller(lambda p, n: (_ for _ in ()).throw(RuntimeError("Gateway inaccessible")), t)
            self.assertEqual(caller.probe(["j"], "b1"), {"j": "down"})
            self.assertEqual(sleeps, [30, 60, 120])
            n = caller.providers["j"].n
            self.assertEqual(dh.detect_one(caller, DATA, "j", "dr", "v0", STRIPPED, 1, "s")["status"], "route_down")
            self.assertEqual(caller.providers["j"].n, n)

    def test_probe_hard_failure_does_not_wait(self):
        with tempfile.TemporaryDirectory() as t:
            caller, store, sleeps = self._caller(lambda p, n: (_ for _ in ()).throw(RuntimeError("rc=1 auth expired")), t)
            self.assertEqual(caller.probe(["j"], "b1"), {"j": "down"})
            self.assertEqual(sleeps, [])


class PlanTests(unittest.TestCase):
    def test_pilot3_plan_fits(self):
        p = dh.plan_calls(2, 4, ["gem", "ds"], ["ds"], 3, 150)
        self.assertEqual(p["counts"]["total"], 108)
        self.assertTrue(p["fits"])
        self.assertEqual(p["dropped_on_v1"], [])

    def test_drops_fallback_judge_on_v1_first(self):
        p = dh.plan_calls(2, 4, ["gem", "ds"], ["ds"], 3, 100)
        self.assertEqual(p["dropped_on_v1"], ["ds"])
        self.assertEqual(p["judges_v1"], ["gem"])
        self.assertEqual(p["counts"]["detect_v1"], 24)
        self.assertEqual(p["counts"]["total"], 12 + 8 + 8 + 24 + 16)


class ExperimentTests(unittest.TestCase):
    def test_end_to_end_fake(self):
        revised = ARTICLE.replace(S[0], "The regulator reported that fares rose twelve percent, per its annual report.")

        def judge(prompt, n):
            if "Reply with the single word" in prompt:
                return "ok"
            if "<<<VERSION A" in prompt:
                return json.dumps({"winner": "B", "reason": "x"}) if "per its annual report" in prompt.split("VERSION B>>>")[0].split("<<<VERSION B")[-1] else json.dumps({"winner": "A", "reason": "x"})
            has_fix = "per its annual report" in prompt
            items = [d(2), d(3, "padding_filler", "minor")] + ([] if has_fix else [d(0)])
            return reply(*items)

        def fb(prompt, n):
            if "Reply with the single word" in prompt:
                return "ok"
            return json.dumps({"defects": [{"rank": 1, "criterion": "unsupported_claim", "quote": S[0], "fix": "add the source"}]})

        def rev(prompt, n):
            return "ok" if "Reply with the single word" in prompt else revised

        with tempfile.TemporaryDirectory() as t:
            t = Path(t)
            (t / "d.md").write_text(ARTICLE)
            store = dh.DStore(t / "out", DHASH, max_calls=150)
            routes = {"gem": jh.Route("gem", "hermes:google-ai-ultra:g", "gemini", "g"), "ds": jh.Route("ds", "hermes:deepseek:d", "deepseek", "d", True),
                      "sonnet": jh.Route("sonnet", "claude:sonnet", "claude", "sonnet"), "gemf": jh.Route("gemf", "hermes:google-ai-ultra:g", "gemini", "g")}
            provs = {"gem": jh.FakeProvider(judge), "ds": jh.FakeProvider(judge), "sonnet": jh.FakeProvider(lambda p, n: rev(p, n) if "revising a Medium draft" in p or "single word" in p else fb(p, n)),
                     "gemf": jh.FakeProvider(fb)}
            caller = dh.DefectCaller(store, provs, routes, sleep=lambda s: None)
            cfg = {"reviser": "sonnet", "judges": ["gem", "ds"], "runs": 3, "seed": "s", "writer_family": "unknown", "check_net": False, "checker": None}
            arms = [{"name": "self", "route": "sonnet", "expected_degraded": True}, {"name": "gemini", "route": "gemf"}]
            outside = {"dr": {"scores": {"a": 6}, "weakness_quotes": [S[0], S[2]]}}
            summ = dh.run_defect_experiment(cfg, DATA, caller, [jh.DraftSpec("dr", t / "d.md")], arms, 4, outside)
            self.assertEqual(summ["errors"], [])
            v0 = summ["drafts"]["dr"]["v0"]["gem"]
            self.assertEqual((v0["n_stable"], v0["score"]["score10"]), (3, round(10 - (1.0 + 1.0 + 0.4) * DATA["k"], 3)))
            cal = summ["drafts"]["dr"]["calibration"]["judges"]["gem"]
            self.assertEqual(cal["recall_stable"]["n_covered"], 2)
            by = {a["feedback"]: a for a in summ["arms"]}
            self.assertEqual(by["self"]["status"], "done")
            g = by["self"]["judges"]["gem"]["compare"]
            self.assertEqual((g["fixed"], g["new"], g["gain"]), (1, 0, 1.0))
            self.assertEqual(by["self"]["judges"]["gem"]["pairwise"]["verdict"], "v1_wins")
            self.assertTrue(by["gemini"]["judges"]["gem"]["same_family"])
            self.assertFalse(by["gemini"]["judges"]["ds"]["same_family"])
            self.assertEqual(by["gemini"]["headline"]["judges"], ["ds"])
            self.assertEqual(by["self"]["headline"]["judges"], ["ds", "gem"])
            self.assertTrue(all(r.get("route_kind") == "fallback" for r in store.rows() if r.get("kind") == "model_call" and r.get("route") == "ds"))
            self.assertIn("Per arm and judge", dh.build_defect_report(t / "out"))

    def test_revise_only_runs_feedback_and_revise_with_no_judge_calls(self):
        revised = ARTICLE.replace(S[0], "The regulator reported that fares rose twelve percent, per its annual report.")

        def sonnet(p, n):
            if "single word" in p:
                return "ok"
            if "revising a Medium draft" in p:
                return revised
            return json.dumps({"defects": [{"rank": 1, "criterion": "unsupported_claim", "quote": S[0], "fix": "add the source"}]})

        with tempfile.TemporaryDirectory() as t:
            t = Path(t)
            (t / "d.md").write_text(ARTICLE)
            store = dh.DStore(t / "out", DHASH, max_calls=20)
            routes = {"sonnet": jh.Route("sonnet", "claude:sonnet", "claude", "sonnet")}
            judge = jh.FakeProvider(lambda p, n: (_ for _ in ()).throw(AssertionError("revise-only must make no judge call")))
            caller = dh.DefectCaller(store, {"sonnet": jh.FakeProvider(sonnet)}, routes, sleep=lambda s: None)
            cfg = {"reviser": "sonnet", "judges": [], "runs": 0, "seed": "s", "writer_family": "unknown", "check_net": False, "checker": None}
            arms = [{"name": "self", "route": "sonnet", "expected_degraded": True}]
            summ = dh.run_revise_only(cfg, DATA, caller, [jh.DraftSpec("dr", t / "d.md")], arms, 2)
            self.assertEqual(judge.n, 0)
            self.assertEqual(summ["errors"], [])
            self.assertEqual(summ["protocol"], "defects.v1-revise-only")
            self.assertNotIn("judges", summ)
            self.assertEqual([(a["draft"], a["feedback"], a["status"]) for a in summ["arms"]], [("dr", "self", "revised")])
            self.assertNotIn("md1", summ["arms"][0])
            self.assertTrue((t / "out" / "dr.v1-self.md").exists())
            self.assertEqual(json.loads((t / "out" / "summary.json").read_text())["protocol"], "defects.v1-revise-only")
            kinds = {r.get("role") for r in store.rows() if r.get("kind") == "model_call"}
            self.assertEqual(kinds, {"feedback", "revise"})

    def test_revise_cli_subcommand_needs_no_judge(self):
        revised = ARTICLE.replace(S[0], "The regulator reported that fares rose twelve percent, per its annual report.")

        def sonnet(p, n):
            if "single word" in p:
                return "ok"
            if "revising a Medium draft" in p:
                return revised
            return json.dumps({"defects": [{"rank": 1, "criterion": "unsupported_claim", "quote": S[0], "fix": "add the source"}]})

        with tempfile.TemporaryDirectory() as t:
            t = Path(t)
            (t / "d.md").write_text(ARTICLE)
            from unittest import mock
            orig_gates = jh.run_gates
            with mock.patch.object(jh, "make_provider", lambda route, work: jh.FakeProvider(sonnet)), \
                    mock.patch.object(jh, "run_gates", lambda md, path, cache, fetch, checker, net: orig_gates(md, None, None, lambda u: 200, None, False)), \
                    mock.patch("builtins.print"):
                rc = dh.main(["revise", "--out", str(t / "out"), "--draft", f"dr={t / 'd.md'}", "--feedback", "self=SELF", "--workers", "1"])
            self.assertEqual(rc, 0)
            self.assertTrue((t / "out" / "dr.v1-self.md").exists())
            summ = json.loads((t / "out" / "summary.json").read_text())
            self.assertEqual(summ["arms"][0]["status"], "revised")

    def test_removed_link_is_hard_fail(self):
        md0 = ARTICLE.replace(S[0], "The [regulator](https://example.com/report) reported that fares rose twelve percent across the northern lines last year.")
        no_link = md0.replace("[regulator](https://example.com/report)", "regulator")
        with tempfile.TemporaryDirectory() as t:
            t = Path(t)
            (t / "d.md").write_text(md0)
            store = dh.DStore(t / "out", DHASH)
            routes = {"gem": jh.Route("gem", "hermes:google-ai-ultra:g", "gemini", "g"), "sonnet": jh.Route("sonnet", "claude:sonnet", "claude", "sonnet")}

            def sonnet(p, n):
                if "single word" in p:
                    return "ok"
                if "revising a Medium draft" in p:
                    return no_link
                return json.dumps({"defects": [{"rank": 1, "criterion": "padding_filler", "quote": S[5], "fix": "cut"}]})

            caller = dh.DefectCaller(store, {"gem": jh.FakeProvider(lambda p, n: "ok" if "single word" in p else reply(d(2))), "sonnet": jh.FakeProvider(sonnet)}, routes, sleep=lambda s: None)
            cfg = {"reviser": "sonnet", "judges": ["gem"], "runs": 3, "seed": "s", "check_net": False, "checker": None}
            summ = dh.run_defect_experiment(cfg, DATA, caller, [jh.DraftSpec("dr", t / "d.md")], [{"name": "self", "route": "sonnet", "expected_degraded": True}], 2)
            self.assertIn("links_removed", summ["arms"][0]["hard_fail"])

    def test_route_down_judge_leaves_cell_not_error(self):
        with tempfile.TemporaryDirectory() as t:
            t = Path(t)
            (t / "d.md").write_text(ARTICLE)
            store = dh.DStore(t / "out", DHASH)
            routes = {"gem": jh.Route("gem", "hermes:google-ai-ultra:g", "gemini", "g"), "sonnet": jh.Route("sonnet", "claude:sonnet", "claude", "sonnet")}

            def down(p, n):
                raise RuntimeError("Gateway draining: not_ready")

            caller = dh.DefectCaller(store, {"gem": jh.FakeProvider(down), "sonnet": jh.FakeProvider(lambda p, n: "ok")}, routes, sleep=lambda s: None)
            cfg = {"reviser": "sonnet", "judges": ["gem"], "runs": 3, "seed": "s", "check_net": False, "checker": None}
            summ = dh.run_defect_experiment(cfg, DATA, caller, [jh.DraftSpec("dr", t / "d.md")], [{"name": "self", "route": "sonnet", "expected_degraded": True}], 2)
            self.assertEqual(summ["drafts"]["dr"]["v0"]["gem"]["status"], "route_down")
            self.assertEqual(summ["arms"][0]["status"], "skipped_v0_missing")
            self.assertEqual(store.calls, 0)
            self.assertEqual(summ["route_down"], ["gem"])


if __name__ == "__main__":
    unittest.main()
