"""Unit tests for scripts/judge/tournament.py. Fake providers only."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "judge"))
import defects_harness as dh  # noqa: E402
import judge_harness as jh  # noqa: E402
import tournament as tn  # noqa: E402

FAM = {"opus": "claude", "sonnetF": "claude", "gemini": "gemini", "self": "claude"}
ARMS = ["opus", "sonnetF", "gemini", "self"]
BASE = ["The regulator reported that fares rose twelve percent across the northern lines last year.",
        "Operators said fuel costs and wage agreements drove the rise in every region they serve.",
        "Season tickets cost four thousand two hundred dollars in March according to the filing."]


def article(tag):
    return "# Title\n\n### Sub\n\n" + " ".join(BASE) + f" Extra sentence number {tag} adds a distinct fact about the timetable in the north.\n"


TEXTS = {"v0": article("zero"), "opus": article("one"), "sonnetF": article("two"), "gemini": article("three"), "self": article("four")}


class PromptTests(unittest.TestCase):
    def test_prompt_is_blind(self):
        p = tn.tournament_prompt(jh.strip_format(TEXTS["v0"]), jh.strip_format(TEXTS["opus"])).lower()
        for bad in ("v0", "v1", "version", "opus", "sonnet", "gemini", "self", "score", "feedback", "revis", "original", "control", "arm"):
            self.assertNotIn(bad, p.replace("sentence", ""), bad)
        self.assertEqual(p.count("<<<draft a"), 1)
        self.assertEqual(p.count("<<<draft b"), 1)

    def test_assembled_prompt_in_run_is_blind_and_same_stripping(self):
        seen = []
        with tempfile.TemporaryDirectory() as t:
            store = dh.DStore(Path(t), tn.PROTOCOL_HASH)
            routes = {"j": jh.Route("j", "hermes:google-ai-ultra:g", "gemini", "g")}

            def resp(prompt, n):
                if "single word" in prompt:
                    return "ok"
                seen.append(prompt)
                return json.dumps({"winner": "A", "reason": "r", "quote_a": BASE[0], "quote_b": BASE[0]})

            caller = dh.DefectCaller(store, {"j": jh.FakeProvider(resp)}, routes, sleep=lambda s: None)
            tn.run_tournament(caller, {"d": TEXTS}, ["j"], FAM, 2)
            self.assertEqual(len(seen), 20)
            for p in seen:
                low = p.lower().replace("sentence", "")
                for bad in ("opus", "sonnet", "gemini", "self", "v1", "version", "feedback", "score"):
                    self.assertNotIn(bad, low)


class ValidatorTests(unittest.TestCase):
    def setUp(self):
        self.a, self.b = jh.strip_format(TEXTS["v0"]), jh.strip_format(TEXTS["opus"])
        self.v = tn.make_validator(self.a, self.b)

    def test_ok_and_unverified(self):
        ok = {"winner": "B", "reason": "x.", "quote_a": BASE[0], "quote_b": BASE[1]}
        self.assertEqual(self.v(ok, "")["winner"], "B")
        for key, val in (("quote_a", "invented sentence that never appears anywhere in the draft at all"), ("quote_b", "short quote"), ("winner", "C"), ("reason", "")):
            with self.assertRaises(ValueError):
                self.v(dict(ok, **{key: val}), "")
        with self.assertRaises(ValueError):
            self.v(dict(ok, quote_a="Extra sentence number three adds a distinct fact about the timetable"), "")  # belongs to another text

    def test_retry_once_then_error(self):
        with tempfile.TemporaryDirectory() as t:
            store = dh.DStore(Path(t), tn.PROTOCOL_HASH)
            routes = {"j": jh.Route("j", "claude:x", "deepseek", "d")}
            bad = json.dumps({"winner": "A", "reason": "r", "quote_a": "made up passage that is not in the text, definitely not", "quote_b": BASE[0]})
            caller = dh.DefectCaller(store, {"j": jh.FakeProvider(lambda p, n: "ok" if "single word" in p else bad)}, routes, sleep=lambda s: None)
            res = tn.run_tournament(caller, {"d": {"v0": TEXTS["v0"], "opus": TEXTS["opus"]}}, ["j"], FAM, 1)
            self.assertEqual(res["per"]["d"]["j"]["results"][("v0", "opus")], "error")
            self.assertEqual(store.calls, 4)  # two orders, each tried twice


class OutcomeTests(unittest.TestCase):
    def test_agreement_rule(self):
        o = tn.pair_outcome
        self.assertEqual(o("A", "B", "x", "y"), "x")   # x first wins as A; y first, x is B and wins
        self.assertEqual(o("B", "A", "x", "y"), "y")
        self.assertEqual(o("A", "A", "x", "y"), "tie_position")
        self.assertEqual(o("B", "B", "x", "y"), "tie_position")
        self.assertEqual(o("tie", "tie", "x", "y"), "tie")
        self.assertEqual(o("A", "tie", "x", "y"), "tie_position")
        self.assertEqual(o(None, "A", "x", "y"), "error")

    def test_same_family(self):
        self.assertTrue(tn.is_same_family("gemini", "gemini", "v0", FAM))
        self.assertTrue(tn.is_same_family("gemini", "opus", "gemini", FAM))
        self.assertFalse(tn.is_same_family("gemini", "opus", "self", FAM))
        self.assertFalse(tn.is_same_family("deepseek", "gemini", "opus", FAM))
        self.assertTrue(tn.is_same_family("claude", "opus", "v0", FAM))
        self.assertFalse(tn.is_same_family("gemini", "v0", "opus", FAM))  # control has no family


def fake_judge(prefer):
    """prefer: ordered list of text tags, best first; detects which text sits in slot A or B by its unique sentence."""
    tags = {"zero": "v0", "one": "opus", "two": "sonnetF", "three": "gemini", "four": "self"}

    def resp(prompt, n):
        if "single word" in prompt:
            return "ok"
        a = prompt.split("<<<DRAFT A")[1].split("DRAFT A>>>")[0]
        b = prompt.split("<<<DRAFT B")[1].split("DRAFT B>>>")[0]
        ta = next(v for k, v in tags.items() if f"number {k} " in a)
        tb = next(v for k, v in tags.items() if f"number {k} " in b)
        win = "A" if prefer.index(ta) < prefer.index(tb) else "B"
        return json.dumps({"winner": win, "reason": "r", "quote_a": BASE[0], "quote_b": BASE[1]})

    return resp


class TournamentTests(unittest.TestCase):
    def _run(self, texts, resp_gem, resp_ds, **kw):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        store = dh.DStore(Path(t.name), tn.PROTOCOL_HASH, **kw)
        routes = {"gem": jh.Route("gem", "hermes:google-ai-ultra:g", "gemini", "g"), "ds": jh.Route("ds", "hermes:deepseek:d", "deepseek", "d", True)}
        caller = dh.DefectCaller(store, {"gem": jh.FakeProvider(resp_gem), "ds": jh.FakeProvider(resp_ds)}, routes, sleep=lambda s: None)
        return tn.run_tournament(caller, {"d1": texts, "d2": texts}, ["gem", "ds"], FAM, 4), store

    def test_matrix_arithmetic_rank_and_agreement(self):
        order = ["self", "opus", "v0", "sonnetF", "gemini"]
        res, store = self._run(TEXTS, fake_judge(order), fake_judge(order))
        self.assertEqual(store.calls, 80)  # 2 drafts x 10 pairs x 2 judges x 2 orders
        ds = res["per"]["d1"]["ds"]["stats"]
        self.assertEqual(ds["rank"], order)
        self.assertEqual([ds["wins"][t] for t in order], [4, 3, 2, 1, 0])
        self.assertEqual([ds["losses"][t] for t in order], [0, 1, 2, 3, 4])
        self.assertEqual(ds["matrix"]["self"]["v0"], "W")
        self.assertEqual(ds["matrix"]["v0"]["self"], "L")
        # gemini judge: same_family pairs (any pair with the gemini arm) leave the headline
        gm = res["per"]["d1"]["gem"]["stats"]
        self.assertNotIn("gemini", gm["rank"])
        self.assertEqual(gm["games"]["gemini"], 0)
        self.assertEqual(gm["wins"]["self"], 3)
        self.assertEqual(gm["matrix"]["gemini"]["self"], "L")  # shown, not ranked
        agg = res["aggregate"]
        self.assertEqual(agg["summed"]["ds"]["self"], {"wins": 8, "losses": 0})
        self.assertEqual(agg["position_bias"]["ds"]["tie_position"], 0)
        self.assertEqual(agg["judge_agreement"]["share_of_decisive"], 1.0)
        self.assertEqual(agg["judge_agreement"]["both_decisive"], 20)  # 12 pairs are shared between judges... 10 per draft minus none: all decisive
        self.assertEqual(agg["rank"]["gem"], ["self", "opus", "v0", "sonnetF"])
        self.assertFalse(agg["same_rank_order"])  # gemini arm only ranked by ds

    def test_position_bias_counted(self):
        always_a = lambda p, n: "ok" if "single word" in p else json.dumps({"winner": "A", "reason": "r", "quote_a": BASE[0], "quote_b": BASE[1]})  # noqa: E731
        res, _ = self._run(TEXTS, always_a, fake_judge(["self", "opus", "v0", "sonnetF", "gemini"]))
        agg = res["aggregate"]
        self.assertEqual((agg["position_bias"]["gem"]["tie_position"], agg["position_bias"]["gem"]["pairs"]), (20, 20))
        self.assertEqual(agg["position_bias"]["gem"]["share"], 1.0)
        self.assertEqual(agg["position_bias"]["ds"]["share"], 0.0)
        self.assertEqual(agg["judge_agreement"]["both_decisive"], 0)

    def test_identical_text_skipped(self):
        texts = dict(TEXTS, self=TEXTS["opus"])
        res, store = self._run(texts, fake_judge(["opus", "v0", "sonnetF", "gemini", "self"]), fake_judge(["opus", "v0", "sonnetF", "gemini", "self"]))
        self.assertEqual(res["per"]["d1"]["ds"]["results"][("opus", "self")], "identical")
        self.assertEqual(store.calls, 72)  # 18 pairs judged x 2 judges... 2 drafts x 9 pairs x 2 judges x 2 orders
        self.assertEqual(res["aggregate"]["position_bias"]["ds"]["pairs"], 18)

    def test_flags_removed_link_in_report(self):
        res, store = self._run(TEXTS, fake_judge(list(TEXTS)), fake_judge(list(TEXTS)))
        with tempfile.TemporaryDirectory() as t:
            out = Path(t)
            summary = tn.jsonable(res)
            summary.update(calls=80, wall_seconds=60, model_seconds_sum=1)
            (out / "results.jsonl").write_text("")
            p3 = {"judges": {"gem": {}, "ds": {}}, "arms": [{"draft": "d1", "feedback": "opus", "hard_fail": ["links_removed"],
                  "judges": {"gem": {"same_family": False, "compare": {"gain": -0.2}}, "ds": {"same_family": False, "compare": {"gain": 0.6}}}}]}
            rep = tn.build_report(summary, p3, out)
            self.assertIn("d1 opus: links_removed", rep)
            self.assertIn("opus(-0.2)", rep)


if __name__ == "__main__":
    unittest.main()
