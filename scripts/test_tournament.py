"""Unit tests for scripts/judge/tournament.py. Fake providers only."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent / "judge"))
import defects_harness as dh  # noqa: E402
import judge_harness as jh  # noqa: E402
import tournament as tn  # noqa: E402

FAM = {"opus": "claude", "sonnetF": "claude", "gemini": "gemini", "self": "claude"}
BASE = ["The regulator reported that fares rose twelve percent across the northern lines last year.",
        "Operators said fuel costs and wage agreements drove the rise in every region they serve.",
        "Season tickets cost four thousand two hundred dollars in March according to the filing."]
TAGS = {"zero": "v0", "one": "opus", "two": "sonnetF", "three": "gemini", "four": "self"}


def unique(tag):
    return f"Extra sentence number {tag} adds a distinct fact about the timetable in the north."


def article(tag):
    return "# Title\n\n### Sub\n\n" + " ".join(BASE) + " " + unique(tag) + "\n"


TEXTS = {"v0": article("zero"), "opus": article("one"), "sonnetF": article("two"), "gemini": article("three"), "self": article("four")}


def slots(prompt):
    a = prompt.split("<<<DRAFT A")[1].split("DRAFT A>>>")[0]
    b = prompt.split("<<<DRAFT B")[1].split("DRAFT B>>>")[0]
    ta = next(k for k in TAGS if f"number {k} " in a)
    tb = next(k for k in TAGS if f"number {k} " in b)
    return ta, tb


def answer(prompt, winner):
    ta, tb = slots(prompt)
    return json.dumps({"winner": winner, "reason": "r", "quote_a": unique(ta), "quote_b": unique(tb)})


def fake_judge(prefer):
    def resp(prompt, n):
        if "single word" in prompt:
            return "ok"
        ta, tb = slots(prompt)
        return answer(prompt, "A" if prefer.index(TAGS[ta]) < prefer.index(TAGS[tb]) else "B")
    return resp


def always_a(prompt, n):
    return "ok" if "single word" in prompt else answer(prompt, "A")


class PromptTests(unittest.TestCase):
    def test_prompt_is_blind(self):
        p = tn.tournament_prompt(jh.strip_format(TEXTS["v0"]), jh.strip_format(TEXTS["opus"])).lower()
        for bad in ("v0", "v1", "version", "opus", "sonnet", "gemini", "self", "score", "feedback", "revis", "original", "control", "arm"):
            self.assertNotIn(bad, p.replace("sentence", ""), bad)
        self.assertEqual(p.count("<<<draft a"), 1)

    def test_assembled_prompt_in_run_is_blind(self):
        seen = []
        with tempfile.TemporaryDirectory() as t:
            store = dh.DStore(Path(t), tn.PROTOCOL_HASH)
            routes = {"j": jh.Route("j", "hermes:google-ai-ultra:g", "gemini", "g")}

            def resp(prompt, n):
                if "single word" in prompt:
                    return "ok"
                seen.append(prompt)
                return answer(prompt, "A")

            caller = dh.DefectCaller(store, {"j": jh.FakeProvider(resp)}, routes, sleep=lambda s: None)
            tn.run_tournament(caller, {"d": TEXTS}, ["j"], FAM, 2, reviser_family="claude")
            self.assertEqual(len(seen), 20)
            for p in seen:
                low = p.lower().replace("sentence", "")
                for bad in ("opus", "sonnet", "gemini", "self", "v1", "version", "feedback", "score"):
                    self.assertNotIn(bad, low)


class ValidatorTests(unittest.TestCase):
    def setUp(self):
        self.a, self.b = jh.strip_format(TEXTS["v0"]), jh.strip_format(TEXTS["opus"])
        self.v = tn.make_validator(self.a, self.b)
        self.ok = {"winner": "B", "reason": "x.", "quote_a": unique("zero"), "quote_b": unique("one")}

    def test_ok(self):
        self.assertEqual(self.v(self.ok, "")["winner"], "B")

    def test_invalid_fields(self):
        for key, val in (("quote_a", "invented sentence that never appears anywhere in the draft at all"), ("quote_b", "short quote"), ("winner", "C"), ("reason", "")):
            with self.assertRaises(ValueError):
                self.v(dict(self.ok, **{key: val}), "")

    def test_shared_line_for_both_sides_rejected(self):
        with self.assertRaises(ValueError):
            self.v(dict(self.ok, quote_a=BASE[0], quote_b=BASE[0]), "")  # accepted by 32d2130
        with self.assertRaises(ValueError):
            self.v(dict(self.ok, quote_a=BASE[1]), "")  # one shared side is enough to reject

    def test_quote_from_the_other_text_rejected(self):
        with self.assertRaises(ValueError):
            self.v(dict(self.ok, quote_a=unique("one")), "")
        with self.assertRaises(ValueError):
            self.v(dict(self.ok, quote_b=unique("zero")), "")

    def test_retry_once_then_error(self):
        with tempfile.TemporaryDirectory() as t:
            store = dh.DStore(Path(t), tn.PROTOCOL_HASH)
            routes = {"j": jh.Route("j", "claude:x", "deepseek", "d")}
            bad = json.dumps({"winner": "A", "reason": "r", "quote_a": BASE[0], "quote_b": BASE[0]})
            caller = dh.DefectCaller(store, {"j": jh.FakeProvider(lambda p, n: "ok" if "single word" in p else bad)}, routes, sleep=lambda s: None)
            res = tn.run_tournament(caller, {"d": {"v0": TEXTS["v0"], "opus": TEXTS["opus"]}}, ["j"], FAM, 1)
            self.assertEqual(res["per"]["d"]["j"]["results"][("v0", "opus")], "error")
            self.assertEqual(store.calls, 4)


class NearIdenticalTests(unittest.TestCase):
    def test_classes(self):
        a = jh.strip_format(TEXTS["v0"])
        self.assertEqual(tn.pair_class(a, a), "identical")
        self.assertEqual(tn.pair_class(a, "  " + a.replace(" ", "  ")), "identical")
        # b is a plus a short tail with no unique 40-character passage, and a lacks nothing b has
        self.assertEqual(tn.pair_class(a, a + "\nShort tail.\n"), "identical_or_near")
        self.assertEqual(tn.pair_class(a, jh.strip_format(TEXTS["opus"])), "judge")

    def test_near_identical_pair_skipped_without_calls(self):
        texts = dict(TEXTS, self=TEXTS["opus"] + "\nA short tail line.\n")
        with tempfile.TemporaryDirectory() as t:
            store = dh.DStore(Path(t), tn.PROTOCOL_HASH)
            routes = {"j": jh.Route("j", "hermes:deepseek:d", "deepseek", "d")}
            caller = dh.DefectCaller(store, {"j": jh.FakeProvider(fake_judge(["opus", "v0", "sonnetF", "gemini", "self"]))}, routes, sleep=lambda s: None)
            res = tn.run_tournament(caller, {"d": texts}, ["j"], FAM, 2)
            self.assertEqual(res["per"]["d"]["j"]["results"][("opus", "self")], "identical_or_near")
            self.assertEqual(store.calls, 18)  # 9 judged pairs x 2 orders


class OutcomeTests(unittest.TestCase):
    def test_agreement_rule(self):
        o = tn.pair_outcome
        self.assertEqual(o("A", "B", "x", "y"), "x")
        self.assertEqual(o("B", "A", "x", "y"), "y")
        self.assertEqual(o("A", "A", "x", "y"), "tie_position")
        self.assertEqual(o("tie", "tie", "x", "y"), "tie")
        self.assertEqual(o("A", "tie", "x", "y"), "tie_position")
        self.assertEqual(o(None, "A", "x", "y"), "error")

    def test_same_family(self):
        self.assertTrue(tn.is_same_family("gemini", "gemini", "v0", FAM))
        self.assertTrue(tn.is_same_family("gemini", "opus", "gemini", FAM))
        self.assertFalse(tn.is_same_family("gemini", "opus", "self", FAM))
        self.assertFalse(tn.is_same_family("deepseek", "gemini", "opus", FAM))
        self.assertFalse(tn.is_same_family("gemini", "v0", "opus", FAM))

    def test_reviser_family_marks_same_family(self):
        # every arm text was revised by claude: a claude judge is same_family on every arm text, a gemini judge is not
        self.assertFalse(tn.is_same_family("claude", "v0", "gemini", {"gemini": "gemini"}))  # 32d2130 behaviour without reviser
        self.assertTrue(tn.is_same_family("claude", "v0", "gemini", {"gemini": "gemini"}, "claude"))
        self.assertTrue(tn.is_same_family("claude", "opus", "self", FAM, "claude"))
        self.assertFalse(tn.is_same_family("gemini", "v0", "opus", FAM, "claude"))
        self.assertFalse(tn.is_same_family("claude", "v0", "v0", FAM, "claude"))

    def test_claude_judge_has_no_headline_games(self):
        with tempfile.TemporaryDirectory() as t:
            store = dh.DStore(Path(t), tn.PROTOCOL_HASH)
            routes = {"c": jh.Route("c", "claude:opus", "claude", "opus")}
            caller = dh.DefectCaller(store, {"c": jh.FakeProvider(fake_judge(list(TAGS.values())))}, routes, sleep=lambda s: None)
            res = tn.run_tournament(caller, {"d": TEXTS}, ["c"], {"gemini": "gemini", "opus": "gemini", "sonnetF": "gemini", "self": "gemini"}, 2, reviser_family="claude")
            st = res["per"]["d"]["c"]["stats"]
            self.assertEqual(sum(st["games"].values()), 0)
            self.assertTrue(all(v for v in res["per"]["d"]["c"]["same"].values()))

    def test_unknown_arm_family_rejected(self):
        for bad in ("google", "Gemini", ""):
            with self.assertRaises(ValueError):
                tn.validate_arm_families({"a": bad})
        tn.validate_arm_families(FAM)


class WilsonTests(unittest.TestCase):
    def test_interval(self):
        lo, hi = tn.wilson(7, 7)
        self.assertAlmostEqual(lo, 0.646, places=2)
        self.assertEqual(hi, 1.0)
        self.assertEqual(tn.wilson(0, 0), (None, None))
        lo, hi = tn.wilson(1, 2)
        self.assertLess(lo, 0.5)
        self.assertGreater(hi, 0.5)


class TournamentTests(unittest.TestCase):
    def _run(self, texts, resp_gem, resp_ds, flags=None, **kw):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        store = dh.DStore(Path(t.name), tn.PROTOCOL_HASH, **kw)
        routes = {"gem": jh.Route("gem", "hermes:google-ai-ultra:g", "gemini", "g"), "ds": jh.Route("ds", "hermes:deepseek:d", "deepseek", "d", True)}
        caller = dh.DefectCaller(store, {"gem": jh.FakeProvider(resp_gem), "ds": jh.FakeProvider(resp_ds)}, routes, sleep=lambda s: None)
        return tn.run_tournament(caller, {"d1": texts, "d2": texts}, ["gem", "ds"], FAM, 4, reviser_family="claude", flags=flags,
                                 allow_partial=kw.get("max_calls", 150) < 80), store

    def test_matrix_arithmetic_rank_and_agreement(self):
        order = ["self", "opus", "v0", "sonnetF", "gemini"]
        res, store = self._run(TEXTS, fake_judge(order), fake_judge(order))
        self.assertEqual(store.calls, 80)
        ds = res["per"]["d1"]["ds"]["stats"]
        self.assertEqual(ds["rank"], order)
        self.assertEqual([ds["wins"][t] for t in order], [4, 3, 2, 1, 0])
        self.assertEqual([ds["losses"][t] for t in order], [0, 1, 2, 3, 4])
        self.assertEqual(ds["matrix"]["self"]["v0"], "W")
        gm = res["per"]["d1"]["gem"]["stats"]
        self.assertEqual(gm["games"]["gemini"], 0)  # gemini arm pairs are same_family for the gemini judge
        self.assertEqual(gm["matrix"]["gemini"]["self"], "L")
        agg = res["aggregate"]
        self.assertEqual((agg["summed"]["ds"]["self"]["wins"], agg["summed"]["ds"]["self"]["losses"]), (8, 0))
        self.assertEqual(agg["summed"]["ds"]["self"]["win_rate"], 1.0)
        self.assertEqual(agg["summed"]["ds"]["self"]["decided"], 8)
        self.assertEqual(agg["summed"]["ds"]["opus"]["win_rate"], round(6 / 8, 3))
        self.assertIsNotNone(agg["summed"]["ds"]["opus"]["wilson95"][0])
        self.assertEqual(agg["judge_agreement"]["share_of_decisive"], 1.0)
        self.assertEqual(agg["rank"]["gem"], ["self", "opus", "v0", "sonnetF"])
        self.assertFalse(res["budget_hit"])
        self.assertIn(agg["separation"]["ds"]["top_vs_next_overlap"], (True, False))

    def test_position_bias_counted(self):
        res, _ = self._run(TEXTS, always_a, fake_judge(["self", "opus", "v0", "sonnetF", "gemini"]))
        agg = res["aggregate"]
        self.assertEqual((agg["position_bias"]["gem"]["tie_position"], agg["position_bias"]["gem"]["pairs"]), (20, 20))
        self.assertEqual(agg["position_bias"]["ds"]["share"], 0.0)
        self.assertEqual(agg["judge_agreement"]["both_decisive"], 0)

    def test_identical_text_skipped(self):
        texts = dict(TEXTS, self=TEXTS["opus"])
        res, store = self._run(texts, fake_judge(["opus", "v0", "sonnetF", "gemini", "self"]), fake_judge(["opus", "v0", "sonnetF", "gemini", "self"]))
        self.assertEqual(res["per"]["d1"]["ds"]["results"][("opus", "self")], "identical")
        self.assertEqual(store.calls, 72)

    def test_flagged_text_in_matrix_but_never_best_arm(self):
        order = ["opus", "self", "v0", "sonnetF", "gemini"]
        res, _ = self._run(TEXTS, fake_judge(order), fake_judge(order), flags={("d1", "opus"): ["links_removed"]})
        st = res["per"]["d1"]["ds"]["stats"]
        self.assertEqual(st["rank"][0], "opus")          # still ranked and in the matrix
        self.assertEqual(st["best_arm"], "self")          # but never named best arm for d1
        self.assertEqual(res["per"]["d2"]["ds"]["stats"]["best_arm"], "opus")  # other draft unaffected
        summary = tn.jsonable(res)
        summary.update(calls=80, wall_seconds=60, model_seconds_sum=1)
        with tempfile.TemporaryDirectory() as t:
            (Path(t) / "results.jsonl").write_text("")
            rep = tn.build_report(summary, None, Path(t))
        self.assertIn("opus!", rep)
        self.assertIn("never named best arm", rep)

    def test_budget_cut_withholds_rank(self):
        res, store = self._run(TEXTS, fake_judge(list(TAGS.values())), fake_judge(list(TAGS.values())), max_calls=30)
        self.assertTrue(res["budget_hit"])
        self.assertLessEqual(store.calls, 30)
        self.assertTrue(any(v["stats"]["incomplete"] for d in res["per"].values() for v in d.values()))
        for j, r in res["aggregate"]["rank"].items():
            if res["aggregate"]["incomplete"][j]:
                self.assertIsNone(r)
        incomplete = [v["stats"] for d in res["per"].values() for v in d.values() if v["stats"]["incomplete"]]
        self.assertTrue(all(s["rank"] is None and s["best_arm"] is None for s in incomplete))
        self.assertIn("budget_stop", {o for d in res["per"].values() for v in d.values() for o in v["results"].values()})
        summary = tn.jsonable(res)
        summary.update(calls=30, wall_seconds=1, model_seconds_sum=1)
        with tempfile.TemporaryDirectory() as t:
            (Path(t) / "results.jsonl").write_text("")
            self.assertIn("INCOMPLETE", tn.build_report(summary, None, Path(t)))

    def test_plan_over_cap_refuses_without_allow_partial(self):
        with tempfile.TemporaryDirectory() as t:
            store = dh.DStore(Path(t), tn.PROTOCOL_HASH, max_calls=100)
            routes = {"j": jh.Route("j", "hermes:deepseek:d", "deepseek", "d")}
            prov = jh.FakeProvider(fake_judge(list(TAGS.values())))
            caller = dh.DefectCaller(store, {"j": prov}, routes, sleep=lambda s: None)
            many = {f"d{i}": TEXTS for i in range(6)}  # 6 x 10 pairs x 2 orders = 120 calls
            with self.assertRaises(tn.PlanExceedsCap):
                tn.run_tournament(caller, many, ["j"], FAM, 2)
            self.assertEqual(prov.n, 0)
            self.assertEqual(tn.plan_summary(many, ["j"], store)["calls_needed"], 120)


class CliTests(unittest.TestCase):
    def _setup(self, t):
        t = Path(t)
        run = t / "run"
        run.mkdir()
        (t / "d1.md").write_text(TEXTS["v0"])
        for a in ("opus", "sonnetF", "gemini", "self"):
            (run / f"d1.v1-{a}.md").write_text(TEXTS[a])
        (run / "summary.json").write_text(json.dumps({"judges": {"gem": {}, "ds": {}}, "arms": [{"draft": "d1", "feedback": "opus", "hard_fail": ["links_removed"], "judges": {}}]}))
        return t, run

    def _args(self, t, run, out, **over):
        base = ["run", "--from-run", str(run), "--out", str(out), "--draft", f"d1={t / 'd1.md'}", "--arm", "opus=claude", "--arm", "sonnetF=claude",
                "--arm", "gemini=gemini", "--arm", "self=claude", "--reviser-family", "claude", "--judge", "gem=hermes:google-ai-ultra:g",
                "--judge", "ds=hermes:deepseek:d,fallback", "--max-calls", "100", "--workers", "2"]
        return base

    def test_unknown_arm_family_exits_before_any_work(self):
        with tempfile.TemporaryDirectory() as t:
            t, run = self._setup(t)
            args = self._args(t, run, t / "out")
            args[args.index("gemini=gemini")] = "gemini=google"
            with mock.patch.object(jh, "make_provider", side_effect=AssertionError("must not build providers")):
                self.assertEqual(tn.main(args), 2)
            self.assertFalse((t / "out" / "summary.json").exists())

    def test_from_run_summary_without_judges_key_still_reports(self):
        """A revise-only from-run summary (defects_harness revise) has no `judges` key; build_report used to die with KeyError."""
        order = ["opus", "self", "v0", "sonnetF", "gemini"]
        provs = {}

        def make(route, work):
            provs[route.name] = provs.get(route.name) or jh.FakeProvider(fake_judge(order))
            return provs[route.name]

        with tempfile.TemporaryDirectory() as t:
            t, run = self._setup(t)
            (run / "summary.json").write_text(json.dumps({"protocol": "defects.v1-revise-only", "arms": [
                {"draft": "d1", "feedback": "opus", "hard_fail": ["links_removed"]}]}))
            args = self._args(t, run, t / "out")
            with mock.patch.object(jh, "make_provider", make), mock.patch("builtins.print"), mock.patch.object(dh.time, "sleep", lambda s: None):
                self.assertEqual(tn.main(args), 0)
            report = (t / "out" / "report.md").read_text()
            self.assertIn("no judged gains", report)
            self.assertIn("d1 opus: links_removed", report)
            self.assertEqual(json.loads((t / "out" / "summary.json").read_text())["errors"], [])

    def test_cap_below_plan_refuses_then_header_and_resume(self):
        order = ["opus", "self", "v0", "sonnetF", "gemini"]
        provs = {}

        def make(route, work):
            provs[route.name] = provs.get(route.name) or jh.FakeProvider(fake_judge(order))
            return provs[route.name]

        with tempfile.TemporaryDirectory() as t:
            t, run = self._setup(t)
            args = self._args(t, run, t / "out")
            low = args[:]
            low[low.index("100")] = "10"
            with mock.patch.object(jh, "make_provider", make), mock.patch("builtins.print"), mock.patch.object(dh.time, "sleep", lambda s: None):
                self.assertEqual(tn.main(low), 2)
                self.assertEqual(sum(p.n for p in provs.values()), 0)  # refused before any model or probe call
                self.assertEqual(tn.main(args), 0)
            calls1 = sum(p.n for p in provs.values())
            out = t / "out"
            rows = [json.loads(l) for l in (out / "results.jsonl").read_text().splitlines()]
            hdr = next(r for r in rows if r["kind"] == "header")["header"]
            self.assertEqual(hdr["arms"]["gemini"], "gemini")
            self.assertEqual(hdr["reviser_family"], "claude")
            self.assertEqual(hdr["judges"]["gem"]["family"], "gemini")
            self.assertEqual(len(hdr["text_sha256"]["d1"]["opus"]), 64)
            info = next(r for r in rows if r["kind"] == "run_info")
            self.assertTrue(info["commit"])
            self.assertEqual(info["same_family_pairs_per_judge"], {"gem": 4, "ds": 0})  # the four pairs with the gemini arm, gemini judge only
            summ = json.loads((out / "summary.json").read_text())
            self.assertEqual(summ["flags"], {"d1|opus": ["links_removed"]})
            self.assertEqual(summ["per"]["d1"]["ds"]["stats"]["best_arm"], "self")
            n_model = sum(1 for r in rows if r["kind"] == "model_call")
            self.assertEqual(n_model, 40)
            # resume: same --out, no new calls, same results
            with mock.patch.object(jh, "make_provider", make), mock.patch("builtins.print"):
                self.assertEqual(tn.main(args), 0)
            rows2 = [json.loads(l) for l in (out / "results.jsonl").read_text().splitlines()]
            self.assertEqual(sum(1 for r in rows2 if r["kind"] == "model_call"), 40)
            self.assertEqual(sum(p.n for p in provs.values()), calls1)
            self.assertEqual(json.loads((out / "summary.json").read_text())["per"]["d1"]["ds"]["stats"]["rank"], summ["per"]["d1"]["ds"]["stats"]["rank"])

    def test_partial_resume_only_missing_orders(self):
        with tempfile.TemporaryDirectory() as t:
            store = dh.DStore(Path(t), tn.PROTOCOL_HASH)
            routes = {"j": jh.Route("j", "hermes:deepseek:d", "deepseek", "d")}
            prov = jh.FakeProvider(fake_judge(list(TAGS.values())))
            caller = dh.DefectCaller(store, {"j": prov}, routes, sleep=lambda s: None)
            two = {"v0": TEXTS["v0"], "opus": TEXTS["opus"]}
            tn.run_tournament(caller, {"d": two}, ["j"], FAM, 1)
            self.assertEqual(prov.n, 3)  # probe + 2 orders
            # drop the second order row to simulate an interrupted run
            rows = store.rows()
            keep = [r for r in rows if not (r.get("kind") == "model_call" and r.get("order") == "y_first")]
            (Path(t) / "results.jsonl").write_text("".join(json.dumps(r) + "\n" for r in keep))
            store2 = dh.DStore(Path(t), tn.PROTOCOL_HASH)
            prov2 = jh.FakeProvider(fake_judge(list(TAGS.values())))
            caller2 = dh.DefectCaller(store2, {"j": prov2}, routes, sleep=lambda s: None)
            res = tn.run_tournament(caller2, {"d": two}, ["j"], FAM, 1)
            self.assertEqual(prov2.n, 2)  # probe + the one missing order
            self.assertEqual(res["per"]["d"]["j"]["results"][("v0", "opus")], "v0")


if __name__ == "__main__":
    unittest.main()
