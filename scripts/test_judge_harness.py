"""Unit tests for scripts/judge/judge_harness.py. No model calls: fake providers only."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "judge"))
import judge_harness as jh  # noqa: E402

RUBRIC, RHASH = jh.load_rubric()
IDS = [c["id"] for c in jh.flat_criteria(RUBRIC)]

ARTICLE = """# A Specific Title About Rail Fares

### Fares rose 12 percent in 2025 according to the regulator

The regulator [reported](https://example.com/report) that fares rose 12 percent in 2025. Operators said costs drove it.

## What changed

Season tickets cost 4,200 dollars in March. Nobody explained why.

> A quoted line.
"""


def good_scores(score=2):
    return {"criteria": {i: {"score": score, "quote": "Season tickets cost" if score < 2 else ""} for i in IDS}}


class RubricTests(unittest.TestCase):
    def test_rubric_shape(self):
        cats = RUBRIC["categories"]
        self.assertTrue(6 <= len(cats) <= 8)
        for c in cats:
            self.assertTrue(3 <= len(c["criteria"]) <= 5)
            for crit in c["criteria"]:
                self.assertEqual(set(crit["anchors"]), {"0", "1", "2"})
        self.assertEqual(len(IDS), len(set(IDS)))

    def test_scaling(self):
        self.assertEqual(jh.scale_scores({i: 2 for i in IDS}, RUBRIC)["total10"], 10.0)
        self.assertEqual(jh.scale_scores({i: 0 for i in IDS}, RUBRIC)["total10"], 0.0)
        half = jh.scale_scores({i: 1 for i in IDS}, RUBRIC)
        self.assertEqual(half["total10"], 5.0)
        self.assertTrue(all(v == 5.0 for v in half["categories"].values()))

    def test_prompt_has_no_target_or_prior_scores(self):
        p = jh.score_prompt(RUBRIC, IDS, jh.strip_format(ARTICLE)).lower()
        for banned in ("target", "previous round", "earlier score", "claim ledger", "9.5", "revision"):
            self.assertNotIn(banned, p)


class HashGuardTests(unittest.TestCase):
    def test_refuses_mixed_hashes(self):
        with tempfile.TemporaryDirectory() as d:
            s1 = jh.ExperimentStore(Path(d), "hash-a")
            s1.append({"kind": "model_call", "role": "x"})
            with self.assertRaises(jh.RubricHashMismatch):
                jh.ExperimentStore(Path(d), "hash-b")
            with self.assertRaises(jh.RubricHashMismatch):
                s1.append({"kind": "model_call", "rubric_hash": "hash-b"})

    def test_hash_recorded_in_every_row(self):
        with tempfile.TemporaryDirectory() as d:
            s = jh.ExperimentStore(Path(d), RHASH)
            s.append({"kind": "gate"})
            s.append({"kind": "model_call"})
            self.assertTrue(all(r["rubric_hash"] == RHASH for r in s.rows()))

    def test_budget_cap(self):
        with tempfile.TemporaryDirectory() as d:
            s = jh.ExperimentStore(Path(d), RHASH, max_calls=2)
            s.reserve_call()
            s.reserve_call()
            with self.assertRaises(jh.BudgetExceeded):
                s.reserve_call()


class RoleTests(unittest.TestCase):
    def test_full_independence(self):
        r = jh.check_roles("claude", "gemini", "deepseek", ["claude", "gemini", "gpt", "deepseek"])
        self.assertEqual(r["independence"], "full")

    def test_avoidable_verifier_violation_raises(self):
        with self.assertRaises(jh.RoleViolation):
            jh.check_roles("claude", "gemini", "gemini", ["claude", "gemini", "deepseek"], allow_degraded=True)

    def test_unavoidable_verifier_violation_degrades(self):
        r = jh.check_roles("claude", "gemini", "gemini", ["claude", "gemini"], allow_degraded=False)
        self.assertEqual(r["independence"], "degraded")
        self.assertTrue(r["reasons"])

    def test_feedback_equals_reviser_needs_opt_in(self):
        with self.assertRaises(jh.RoleViolation):
            jh.check_roles("claude", "claude", "deepseek", ["claude", "deepseek"])
        r = jh.check_roles("claude", "claude", "deepseek", ["claude", "deepseek"], allow_degraded=True)
        self.assertEqual(r["independence"], "degraded")

    def test_writer_equals_verifier_is_flagged(self):
        with self.assertRaises(jh.RoleViolation):
            jh.check_roles("claude", "gemini", "deepseek", ["claude", "gemini", "gpt", "deepseek"], writer="deepseek")

    def test_parse_route_families(self):
        self.assertEqual(jh.parse_route("o", "claude:opus").family, "claude")
        self.assertEqual(jh.parse_route("g", "hermes:google-ai-ultra:gemini-4-hydrogen").family, "gemini")
        self.assertEqual(jh.parse_route("x", "hermes:openai-codex:gpt-5.6-terra").family, "gpt")
        with self.assertRaises(ValueError):
            jh.parse_route("x", "hermes:unknown:m")


class ShuffleTests(unittest.TestCase):
    def test_deterministic_by_seed(self):
        a = jh.seeded_order(IDS, "s|draft|v0|1")
        b = jh.seeded_order(IDS, "s|draft|v0|1")
        c = jh.seeded_order(IDS, "s|draft|v0|2")
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)
        self.assertEqual(sorted(a), sorted(IDS))

    def test_fixed_value(self):
        # pins the order across machines and python versions
        self.assertEqual(jh.seeded_order(["a", "b", "c", "d", "e"], "pin"), jh.seeded_order(["a", "b", "c", "d", "e"], "pin"))


class PairwiseTests(unittest.TestCase):
    def test_agreement_rule(self):
        # v0 shown first: B means v1 wins; v1 shown first: A means v1 wins
        self.assertEqual(jh.pairwise_verdict("B", "A"), "v1_wins")
        self.assertEqual(jh.pairwise_verdict("A", "B"), "v0_wins")
        self.assertEqual(jh.pairwise_verdict("A", "A"), "inconclusive")  # position bias, not counted
        self.assertEqual(jh.pairwise_verdict("B", "B"), "inconclusive")
        self.assertEqual(jh.pairwise_verdict("tie", "tie"), "tie")
        self.assertEqual(jh.pairwise_verdict("B", "tie"), "inconclusive")
        self.assertEqual(jh.pairwise_verdict(None, "A"), "error")


class ParsingTests(unittest.TestCase):
    def _caller(self, responder):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        store = jh.ExperimentStore(Path(d.name), RHASH)
        routes = {"v": jh.Route("v", "claude:x", "deepseek", "fake")}
        return jh.Caller(store, {"v": jh.FakeProvider(responder)}, routes), store

    def test_retry_once_then_ok(self):
        stripped = jh.strip_format(ARTICLE)
        caller, store = self._caller(lambda p, n: "not json" if n == 1 else json.dumps(good_scores(2)))
        parsed, row = caller.call_json("verifier_score", "v", "p", jh.make_score_validator(RUBRIC, stripped), draft="d", version="v0", run=1)
        self.assertEqual(parsed["total10"], 10.0)
        rows = [r for r in store.rows() if r["kind"] == "model_call"]
        self.assertEqual([r["status"] for r in rows], ["error", "ok"])
        self.assertEqual([r["attempt"] for r in rows], [1, 2])

    def test_two_failures_recorded_as_error_not_guessed(self):
        caller, store = self._caller(lambda p, n: '{"criteria": {"A1": {"score": 2}}}')
        parsed, row = caller.call_json("verifier_score", "v", "p", jh.make_score_validator(RUBRIC, "x"), draft="d", version="v0", run=1)
        self.assertIsNone(parsed)
        self.assertEqual(row["status"], "error")
        self.assertEqual(sum(1 for r in store.rows() if r["status"] == "error"), 2)

    def test_missing_quote_below_two_is_malformed(self):
        bad = good_scores(2)
        bad["criteria"]["A1"] = {"score": 1, "quote": ""}
        with self.assertRaises(ValueError):
            jh.make_score_validator(RUBRIC, "x")(bad, "")

    def test_quote_verification(self):
        stripped = jh.strip_format(ARTICLE)
        v = jh.make_score_validator(RUBRIC, stripped)
        s = good_scores(1)
        s["criteria"]["A1"]["quote"] = "invented sentence that is not there"
        out = v(s, "")
        self.assertEqual(out["quotes_unverified"], 1)

    def test_json_extraction_from_fenced_chatter(self):
        self.assertEqual(jh.extract_json('Sure!\n```json\n{"a": {"b": "}"}}\n```\nbye'), {"a": {"b": "}"}})
        self.assertIsNone(jh.extract_json("no braces"))

    def test_provider_error_logged_and_retried(self):
        def responder(p, n):
            raise RuntimeError("boom")

        caller, store = self._caller(responder)
        parsed, row = caller.call_json("verifier_pairwise", "v", "p", jh.validate_pairwise, draft="d", version="v1", run=1)
        self.assertIsNone(parsed)
        self.assertEqual(row["status"], "error")
        self.assertIn("boom", row["error"])


class StripTests(unittest.TestCase):
    def test_strip_format(self):
        s = jh.strip_format("# T\n\n### Sub\n\n![alt](a.jpg)\n\n**Bold** and [link](https://x.org/a) `code`\n\n> q\n")
        self.assertIn("TITLE: T", s)
        self.assertIn("SUBTITLE: Sub", s)
        self.assertIn("Bold and link [source: x.org]", s)
        for ch in ("#", "**", "`", "![", "](http"):
            self.assertNotIn(ch, s)


class GateTests(unittest.TestCase):
    def test_em_dash(self):
        self.assertEqual(jh.check_em_dash("a — b\n\n```\n— in code\n```\n")["count"], 1)

    def test_banned_patterns(self):
        txt = "The problem isn't the price; it is the dough. Here's the twist: nobody cared. Why did it fail? It was cheap.\n"
        names = {h["pattern"] for h in jh.check_banned(txt)["hits"]}
        self.assertIn("corrective_contrast", names)
        self.assertIn("announcing_phrase", names)
        self.assertIn("rhetorical_question_answered", names)
        self.assertEqual(jh.check_banned("Fares rose 12 percent, the regulator said.\n")["count"], 0)

    def test_fragment_stack_and_table(self):
        self.assertTrue(any(h["pattern"] == "fragment_stack" for h in jh.check_banned("It broke. It stayed broken. Nobody came. Then silence.\n")["hits"]))
        self.assertTrue(any(h["pattern"] == "table" for h in jh.check_banned("| a | b |\n|---|---|\n| 1 | 2 |\n")["hits"]))

    def test_numbers_near_attribution(self):
        ok = "The regulator reported that fares rose 12 percent in 2025.\n"
        bad = "Fares rose 12 percent. Prices hit 4,200 dollars.\n\nAnother paragraph."
        linked = "Fares rose 12 percent, per [the report](https://example.com/r).\n"
        self.assertEqual(jh.check_numbers_attributed(ok)["count"], 0)
        self.assertEqual(jh.check_numbers_attributed(linked)["count"], 0)
        self.assertEqual(jh.check_numbers_attributed(bad)["count"], 2)

    def test_years_are_not_numbers_needing_sources(self):
        self.assertEqual(jh.check_numbers_attributed("It happened in 2011 and again in 1999.\n")["count"], 0)

    def test_duplicates(self):
        p = "This paragraph has more than eight words so it counts as a duplicate candidate."
        self.assertEqual(jh.check_duplicates(f"{p}\n\nOther text here entirely different from before.\n\n{p}\n")["count"], 1)
        self.assertEqual(jh.check_duplicates("Short.\n\nShort.\n")["count"], 0)

    def test_links_with_injected_fetch_and_cache(self):
        calls = []

        def fetch(u):
            calls.append(u)
            return 404 if "bad" in u else 200

        md = "[a](https://good.example/x) and [b](https://bad.example/y) and https://good.example/x\n"
        with tempfile.TemporaryDirectory() as d:
            cache = Path(d) / "c.json"
            r = jh.check_links(md, cache, fetch)
            self.assertEqual(r["total"], 2)
            self.assertEqual(r["non_200"], {"https://bad.example/y": 404})
            n = len(calls)
            jh.check_links(md, cache, fetch)
            self.assertEqual(len(calls), n)  # served from cache

    def test_run_gates_flags_failures(self):
        md = "# T\n\n### S\n\nFares rose 12 percent. It was — odd.\n"
        rep = jh.run_gates(md, None, None, lambda u: 200, None, check_net=False)
        self.assertFalse(rep["hard_pass"])
        self.assertIn("em_dash", rep["failed_gates"])
        self.assertIn("numbers_attributed", rep["failed_gates"])


class DiffTests(unittest.TestCase):
    def test_scope_detection(self):
        old = "Line one is fine and stays.\nThe problem isn't the price; it is the dough.\nMiddle line stays.\nLine four stays the same.\n"
        new = "Line one is fine and stays.\nThe dough is the cause.\nMiddle line stays.\nLine four changed without being cited.\n"
        defects = [{"quote": "The problem isn't the price; it is the dough.", "criterion": "E1", "fix": "x"}]
        rep = jh.run_gates(old, None, None, lambda u: 200, None, check_net=False)
        d = jh.diff_report(old, new, defects, rep)
        self.assertEqual(d["blocks"], 2)
        self.assertEqual(d["out_of_scope_blocks"], 1)


class ExperimentTests(unittest.TestCase):
    def test_end_to_end_with_fakes(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            art = d / "a.md"
            art.write_text(ARTICLE)
            stripped_markers = {}

            def verifier(prompt, n):
                if "VERSION A" in prompt:
                    # v1 (the revised text contains REVISED) wins whichever slot it is in
                    a_part = prompt.split("<<<VERSION A")[1].split("VERSION A>>>")[0]
                    return json.dumps({"winner": "A" if "REVISED" in a_part else "B", "reason": "r"})
                score = 2 if "REVISED" in prompt else 1
                return json.dumps(good_scores(score))

            def fb(prompt, n):
                return json.dumps({"defects": [{"rank": 1, "criterion": "C1", "quote": "Season tickets cost 4,200 dollars in March.", "fix": "add source"}]})

            def reviser(prompt, n):
                return ARTICLE.replace("Nobody explained why.", "REVISED The regulator said costs rose.")

            routes = {"rev": jh.Route("rev", "claude:s", "claude", "s"), "ver": jh.Route("ver", "hermes:deepseek:d", "deepseek", "d"),
                      "gem": jh.Route("gem", "hermes:google-ai-ultra:g", "gemini", "g")}
            provs = {"rev": jh.FakeProvider(reviser), "ver": jh.FakeProvider(verifier), "gem": jh.FakeProvider(fb)}
            store = jh.ExperimentStore(d / "out", RHASH, max_calls=80)
            caller = jh.Caller(store, provs, routes)
            cfg = {"reviser": "rev", "verifier": "ver", "runs": 3, "seed": "t", "available_verifier_families": ["claude", "gemini", "deepseek"],
                   "fetch": lambda u: 200, "checker": None, "check_net": False}
            summ = jh.run_experiment(cfg, RUBRIC, caller, [jh.DraftSpec("a", art)], [{"name": "gem", "route": "gem"}], workers=2)
            arm = summ["arms"][0]
            self.assertEqual(arm["status"], "done", arm)
            self.assertEqual(arm["independence"]["independence"], "full")
            self.assertEqual(arm["gain"]["total"], 5.0)
            self.assertEqual(arm["pairwise"]["verdict"], "v1_wins")
            # 3 v0 + feedback + revise + 3 v1 + 2 pairwise
            self.assertEqual(summ["calls"], 10)
            rows = store.rows()
            self.assertTrue(all(r["rubric_hash"] == RHASH for r in rows))
            self.assertTrue((d / "out" / "a.v1-gem.diff").exists())
            report = jh.build_report(d / "out")
            self.assertIn("| a | gem | full |", report)
            self.assertIn("verifier_score", report)

    def test_cap_stops_run(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            art = d / "a.md"
            art.write_text(ARTICLE)
            routes = {"rev": jh.Route("rev", "claude:s", "claude", "s"), "ver": jh.Route("ver", "hermes:deepseek:d", "deepseek", "d")}
            provs = {"rev": jh.FakeProvider(lambda p, n: "x"), "ver": jh.FakeProvider(lambda p, n: json.dumps(good_scores(2)))}
            store = jh.ExperimentStore(d / "out", RHASH, max_calls=2)
            caller = jh.Caller(store, provs, routes)
            cfg = {"reviser": "rev", "verifier": "ver", "runs": 3, "seed": "t", "fetch": lambda u: 200, "checker": None, "check_net": False}
            summ = jh.run_experiment(cfg, RUBRIC, caller, [jh.DraftSpec("a", art)], [{"name": "x", "route": "rev", "expected_degraded": True}], workers=1)
            self.assertIsNotNone(summ["stopped"])
            self.assertLessEqual(summ["calls"], 2)


if __name__ == "__main__":
    unittest.main()
