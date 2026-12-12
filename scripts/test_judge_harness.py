"""Unit tests for scripts/judge/judge_harness.py. No model calls: fake providers and patched subprocess only."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent / "judge"))
import judge_harness as jh  # noqa: E402

RUBRIC, RHASH = jh.load_rubric()
IDS = [c["id"] for c in jh.flat_criteria(RUBRIC)]

ARTICLE = """# A Specific Title About Rail Fares In 2025

### Fares rose 12 percent in 2025 according to the regulator

The regulator [reported](https://example.com/report) that fares rose 12 percent in 2025. Operators said costs drove the rise.

## What changed

Season tickets cost 4,200 dollars in March, the regulator said. Nobody at the operator explained the gap between the two figures.

## Who paid

Commuters on the northern lines paid the most, according to the regulator. The ministry has not published a breakdown by line.

## What is unresolved

The filing does not show how much of the rise came from fuel. Nothing in the regulator report covers the second half of the year.

> A quoted line.
"""
STRIPPED = jh.strip_format(ARTICLE)
PASSAGES = [p.strip() for p in STRIPPED.replace("\n", " ").split(". ") if len(p.strip()) >= 25][:8]
assert len(PASSAGES) >= 6, PASSAGES


def scores_json(score=2, quotes=None, n=6):
    q = quotes if quotes is not None else PASSAGES[:n]
    return json.dumps({"criteria": {i: {"score": score, "quotes": list(q)} for i in IDS}})


class QuoteLinkUrlTests(unittest.TestCase):
    T = "See the [report](https://a.com/real-path?x=1) for details. Latency fell from 400ms to 120ms after the change."

    def test_a_quoted_link_must_keep_its_full_url(self):
        self.assertTrue(jh.quote_in_text("See the [report](https://a.com/real-path?x=1) for details.", self.T))
        self.assertFalse(jh.quote_in_text("See the [report](https://a.com/FAKE?x=999) for details.", self.T))
        self.assertFalse(jh.quote_in_text("See the [report](https://b.com/real-path?x=1) for details.", self.T))
        self.assertFalse(jh.verify_quote("See the [report](https://a.com/FAKE?x=999) for details.", self.T))
        # the format-stripped article carries only the host: the host form still matches there
        self.assertTrue(jh.quote_in_text("See the report [source: a.com] for details.", jh.strip_format(self.T)))


class RubricTests(unittest.TestCase):
    def test_rubric_v2_shape_and_hash(self):
        cats = RUBRIC["categories"]
        self.assertEqual(RUBRIC["version"], "v2")
        self.assertTrue(6 <= len(cats) <= 8)
        for c in cats:
            self.assertTrue(3 <= len(c["criteria"]) <= 5)
            for crit in c["criteria"]:
                self.assertEqual(set(crit["anchors"]), {"0", "1", "2"})
                n2, n1 = jh.criterion_counts(crit)
                self.assertTrue(n2 > n1 >= 1, crit["id"])
        self.assertEqual(len(IDS), len(set(IDS)))
        self.assertNotIn("prose", " ".join(c["name"].lower() for c in cats))
        self.assertEqual(len(RHASH), 64)
        _, h1 = jh.load_rubric(jh.HERE / "rubric.v1.json")
        self.assertNotEqual(h1, RHASH)

    def test_no_absence_anchors(self):
        for c in jh.flat_criteria(RUBRIC):
            a2 = c["anchors"]["2"].lower()
            self.assertNotIn("none", a2.split(".")[0].split()[:1], c["id"])
            self.assertNotIn("no ", a2[:3], c["id"])

    def test_scaling(self):
        self.assertEqual(jh.scale_scores({i: 2 for i in IDS}, RUBRIC)["total10"], 10.0)
        self.assertEqual(jh.scale_scores({i: 0 for i in IDS}, RUBRIC)["total10"], 0.0)
        half = jh.scale_scores({i: 1 for i in IDS}, RUBRIC)
        self.assertEqual(half["total10"], 5.0)

    def test_prompt_has_no_target_prior_scores_or_version_labels(self):
        p = jh.score_prompt(RUBRIC, IDS, STRIPPED).lower()
        for banned in ("target", "prior score", "earlier score", "earlier round", "previous round", "claim ledger", "9.5", "revis", " v0", " v1", "feedback"):
            self.assertNotIn(banned, p)


class HashAndHeaderTests(unittest.TestCase):
    def test_refuses_mixed_hashes(self):
        with tempfile.TemporaryDirectory() as d:
            s1 = jh.ExperimentStore(Path(d), "hash-a")
            s1.append({"kind": "model_call", "role": "x"})
            with self.assertRaises(jh.RubricHashMismatch):
                jh.ExperimentStore(Path(d), "hash-b")
            with self.assertRaises(jh.RubricHashMismatch):
                s1.append({"kind": "model_call", "rubric_hash": "hash-b"})

    def test_header_guard(self):
        with tempfile.TemporaryDirectory() as d:
            s1 = jh.ExperimentStore(Path(d), RHASH)
            s1.ensure_header({"seed": "a", "runs": 3})
            s2 = jh.ExperimentStore(Path(d), RHASH)
            s2.ensure_header({"seed": "a", "runs": 3})
            s3 = jh.ExperimentStore(Path(d), RHASH)
            with self.assertRaises(jh.HeaderMismatch):
                s3.ensure_header({"seed": "b", "runs": 3})

    def test_budget_cap(self):
        with tempfile.TemporaryDirectory() as d:
            s = jh.ExperimentStore(Path(d), RHASH, max_calls=2)
            s.reserve_call()
            s.reserve_call()
            with self.assertRaises(jh.BudgetExceeded):
                s.reserve_call()


class RoleTests(unittest.TestCase):
    def test_unknown_writer_is_never_full(self):
        r = jh.check_roles("claude", "gemini", "deepseek", ["claude", "gemini", "deepseek"], writer="unknown")
        self.assertEqual(r["independence"], "unknown")
        self.assertEqual(jh.check_roles("claude", "gemini", "deepseek", [], writer=None)["independence"], "unknown")

    def test_known_writer_full(self):
        self.assertEqual(jh.check_roles("claude", "gemini", "deepseek", ["deepseek"], writer="gpt")["independence"], "full")

    def test_avoidable_verifier_violation_raises(self):
        with self.assertRaises(jh.RoleViolation):
            jh.check_roles("claude", "gemini", "gemini", ["claude", "gemini", "deepseek"], allow_degraded=True)

    def test_unavoidable_verifier_violation_degrades(self):
        r = jh.check_roles("claude", "gemini", "gemini", ["claude", "gemini"], allow_degraded=False)
        self.assertEqual(r["independence"], "degraded")

    def test_feedback_equals_reviser_needs_opt_in(self):
        with self.assertRaises(jh.RoleViolation):
            jh.check_roles("claude", "claude", "deepseek", ["claude", "deepseek"])
        self.assertEqual(jh.check_roles("claude", "claude", "deepseek", ["claude", "deepseek"], allow_degraded=True)["independence"], "degraded")

    def test_writer_equals_verifier_raises_when_avoidable(self):
        with self.assertRaises(jh.RoleViolation):
            jh.check_roles("claude", "gemini", "deepseek", ["claude", "gemini", "gpt", "deepseek"], writer="deepseek")

    def test_arm_independence_cells(self):
        r = jh.arm_independence("unknown", "claude", "gemini", {"g": "gemini", "d": "deepseek"}, False)
        self.assertEqual(r["cells"], {"g": "same_family", "d": "ok"})
        self.assertEqual(r["independence"], "unknown")
        r2 = jh.arm_independence("unknown", "claude", "claude", {"g": "gemini"}, True)
        self.assertEqual(r2["independence"], "degraded")
        with self.assertRaises(jh.RoleViolation):
            jh.arm_independence("unknown", "claude", "claude", {"g": "gemini"}, False)
        with self.assertRaises(jh.RoleViolation):
            jh.arm_independence("unknown", "claude", "gemini", {"c": "claude"}, False)

    def test_parse_route(self):
        self.assertEqual(jh.parse_route("o", "claude:opus").family, "claude")
        self.assertEqual(jh.parse_route("g", "hermes:google-ai-ultra:gemini-4-hydrogen").family, "gemini")
        r = jh.parse_route("d", "hermes:deepseek:deepseek-flash,fallback")
        self.assertTrue(r.fallback)
        self.assertEqual(r.spec, "hermes:deepseek:deepseek-flash")
        with self.assertRaises(ValueError):
            jh.parse_route("x", "hermes:unknown:m")


class ShuffleTests(unittest.TestCase):
    def test_order_independent_of_version_but_not_run(self):
        a = jh.seeded_order(IDS, jh.score_order_seed("s", "draft", 1))
        self.assertEqual(a, jh.seeded_order(IDS, jh.score_order_seed("s", "draft", 1)))
        self.assertNotEqual(a, jh.seeded_order(IDS, jh.score_order_seed("s", "draft", 2)))
        self.assertEqual(sorted(a), sorted(IDS))
        self.assertNotIn("version", jh.score_order_seed.__code__.co_varnames)

    def test_v0_and_v1_share_order_within_run(self):
        with tempfile.TemporaryDirectory() as d:
            store = jh.ExperimentStore(Path(d), RHASH)
            routes = {"v": jh.Route("v", "claude:x", "deepseek", "fake")}
            caller = jh.Caller(store, {"v": jh.FakeProvider(lambda p, n: scores_json())}, routes)
            for ver in ("v0", "v1-opus", "v1-gemini"):
                jh.score_version(caller, RUBRIC, "v", "draft", ver, ARTICLE, 3, "seed")
            rows = [r for r in store.rows() if r.get("role") == "verifier_score"]
            by = {}
            for r in rows:
                by.setdefault((r["version"], r["run"]), r["criterion_order"])
            for run in (1, 2, 3):
                self.assertEqual(by[("v0", run)], by[("v1-opus", run)])
                self.assertEqual(by[("v0", run)], by[("v1-gemini", run)])
            self.assertNotEqual(by[("v0", 1)], by[("v0", 2)])


class PairwiseTests(unittest.TestCase):
    def test_agreement_rule(self):
        self.assertEqual(jh.pairwise_verdict("B", "A"), "v1_wins")
        self.assertEqual(jh.pairwise_verdict("A", "B"), "v0_wins")
        self.assertEqual(jh.pairwise_verdict("A", "A"), "inconclusive")
        self.assertEqual(jh.pairwise_verdict("B", "B"), "inconclusive")
        self.assertEqual(jh.pairwise_verdict("tie", "tie"), "tie")
        self.assertEqual(jh.pairwise_verdict("B", "tie"), "inconclusive")
        self.assertEqual(jh.pairwise_verdict(None, "A"), "error")


class EvidenceTests(unittest.TestCase):
    def _caller(self, responder):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        store = jh.ExperimentStore(Path(d.name), RHASH)
        routes = {"v": jh.Route("v", "claude:x", "deepseek", "fake")}
        return jh.Caller(store, {"v": jh.FakeProvider(responder)}, routes), store

    def _score(self, caller):
        return caller.call_json("verifier_score", "v", "p", jh.make_score_validator(RUBRIC, STRIPPED), draft="d", version="v0", run=1)

    def test_verbatim_quotes_ok_and_total(self):
        caller, store = self._caller(lambda p, n: scores_json(2))
        parsed, row = self._score(caller)
        self.assertEqual(parsed["total10"], 10.0)

    def test_fabricated_quote_is_invalid_then_error(self):
        caller, store = self._caller(lambda p, n: scores_json(2, ["totally invented sentence that is not in the article at all"]))
        parsed, row = self._score(caller)
        self.assertIsNone(parsed)
        self.assertEqual(row["status"], "error")
        self.assertIn("unverified_quote", row["error"])
        self.assertEqual(sum(1 for r in store.rows() if r["status"] == "error"), 2)  # one retry

    def test_short_quote_rejected(self):
        caller, _ = self._caller(lambda p, n: scores_json(1, ["Fares rose"]))
        parsed, row = self._score(caller)
        self.assertIsNone(parsed)

    def test_score_two_needs_quotes_too(self):
        bad = json.loads(scores_json(2))
        bad["criteria"]["A1"]["quotes"] = []
        caller, _ = self._caller(lambda p, n: json.dumps(bad))
        parsed, row = self._score(caller)
        self.assertIsNone(parsed)
        self.assertIn("A1:no_quote", row["error"])

    def test_retry_once_then_ok(self):
        caller, store = self._caller(lambda p, n: "not json" if n == 1 else scores_json(2))
        parsed, row = self._score(caller)
        self.assertEqual(parsed["total10"], 10.0)
        self.assertEqual([r["status"] for r in store.rows()], ["error", "ok"])

    def test_quote_count_caps_claimed_score(self):
        caller, _ = self._caller(lambda p, n: scores_json(2, PASSAGES[:1]))
        parsed, _ = self._score(caller)
        self.assertEqual(parsed["total10"], jh.scale_scores({c["id"]: (1 if jh.criterion_counts(c)[1] <= 1 else 0) for c in jh.flat_criteria(RUBRIC)}, RUBRIC)["total10"])
        self.assertTrue(parsed["capped_by_quote_count"] > 0)

    def test_provider_error_logged(self):
        def boom(p, n):
            raise RuntimeError("boom")

        caller, store = self._caller(boom)
        parsed, row = caller.call_json("verifier_pairwise", "v", "p", jh.validate_pairwise, draft="d", version="v1", run=1)
        self.assertIsNone(parsed)
        self.assertIn("boom", row["error"])

    def test_json_extraction(self):
        self.assertEqual(jh.extract_json('Sure!\n```json\n{"a": {"b": "}"}}\n```\nbye'), {"a": {"b": "}"}})
        self.assertIsNone(jh.extract_json("no braces"))


class QuoteNormalisationTests(unittest.TestCase):
    """Only typographic and markup differences are folded; an invented clause still fails."""
    TEXT = ("The regulator said \u201cfares rose 12 percent\u201d in 2025, per the [filing](https://example.com/a) \u2014 and operators "
            "blamed costs. Season tickets cost 4,200 dollars in March.")

    def test_curly_quotes_dashes_markup_and_links_fold(self):
        for q in ('The regulator said "fares rose 12 percent" in 2025',
                  "The regulator said \u201cfares rose 12 percent\u201d in 2025, per the filing",
                  "per the [filing](https://example.com/a) - and operators blamed costs",
                  "**Season tickets** cost 4,200 dollars in March",
                  "The regulator\u00a0said \"fares rose 12 percent\" in\u200b 2025"):
            self.assertTrue(jh.quote_in_text(q, self.TEXT), q)

    def test_an_invented_or_altered_quote_still_fails(self):
        for q in ("Season tickets cost 4,500 dollars in March",  # another number
                  "Reader learns: why season tickets cost 4,200 dollars in March",  # a clause the article does not contain
                  "Operators blamed fuel costs and the regulator agreed"):
            self.assertFalse(jh.quote_in_text(q, self.TEXT), q)

    def test_the_labels_of_the_stripped_text_are_folded(self):
        stripped = jh.strip_format(ARTICLE)
        self.assertTrue(jh.quote_in_text("Fares rose 12 percent in 2025 according to the regulator", stripped))

    def test_quote_error_carries_the_failing_quotes(self):
        validate = jh.make_score_validator(RUBRIC, STRIPPED)
        bad = json.loads(scores_json(2))
        bad["criteria"]["A1"]["quotes"] = PASSAGES[:3] + ["Reader learns: an invented clause that is nowhere in the article"]
        with self.assertRaises(jh.QuoteError) as cm:
            validate(bad, json.dumps(bad))
        self.assertEqual(cm.exception.bad, [("A1", "Reader learns: an invented clause that is nowhere in the article")])
        self.assertIn("unverified_quote", str(cm.exception))
        self.assertIsInstance(cm.exception, ValueError)

    def test_the_score_prompt_keeps_clauses_out_of_the_quotes(self):
        p = jh.score_prompt(RUBRIC, IDS, STRIPPED)
        self.assertIn('"note" string next to "quotes", never inside "quotes"', p)


class SummaryTests(unittest.TestCase):
    def _runs(self, n, total=10.0):
        return [{"total10": total, "categories": {c["id"]: total for c in RUBRIC["categories"]}, "scores": {i: 2 for i in IDS}} for _ in range(n)]

    def test_insufficient_runs_no_gain(self):
        v0 = jh.summarise_scores(self._runs(3, 6.0), RUBRIC, 3)
        v1 = jh.summarise_scores(self._runs(2, 10.0), RUBRIC, 3, errors=1)
        self.assertEqual(v1["status"], "insufficient")
        self.assertEqual(v1["n_ok"], 2)
        g = jh._gain(v0, v1)
        self.assertIsNone(g["total"])
        self.assertEqual(g["status"], "insufficient")
        self.assertEqual(jh._gain(v0, jh.summarise_scores(self._runs(3, 8.0), RUBRIC, 3))["total"], 2.0)
        self.assertIn("insufficient (2/3 ok)", jh._cell(v1))
        self.assertIn("3/3 ok", jh._cell(v0))

    def test_headroom_listed(self):
        s = jh.summarise_scores(self._runs(3), RUBRIC, 3)
        self.assertEqual(len(s["criteria_at_max_all_runs"]), len(IDS))

    def test_headline_excludes_same_family(self):
        cells = {"g": {"same_family": True, "gain": {"total": 5.0}}, "d": {"same_family": False, "gain": {"total": 1.0}},
                 "x": {"same_family": False, "gain": {"total": None}}}
        h = jh.headline_gain(cells)
        self.assertEqual(h, {"value": 1.0, "verifiers": ["d"]})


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

    def test_banned_patterns_hit(self):
        txt = "This is not about price; it is about dough. Here's the twist: nobody cared. Why did it fail? It was cheap.\n"
        names = {h["pattern"] for h in jh.check_banned(txt)["hits"]}
        self.assertEqual(names, {"corrective_contrast", "announcing_phrase", "rhetorical_question_answered", "fragment_stack"})

    def test_banned_patterns_no_false_positive_on_correct_prose(self):
        for ok in ("The real problem with the cache was stale keys.", "What matters is the rate.",
                   "The file isn't about the config; it is generated by the build.", "Fares rose 12 percent, the regulator said.",
                   '"Gradually, then suddenly," he says.'):
            self.assertEqual(jh.check_banned(ok + "\n")["count"], 0, ok)

    def test_fragment_stack_and_table(self):
        self.assertTrue(any(h["pattern"] == "fragment_stack" for h in jh.check_banned("It broke. It stayed broken. Nobody came. Then silence.\n")["hits"]))
        self.assertTrue(any(h["pattern"] == "table" for h in jh.check_banned("| a | b |\n|---|---|\n| 1 | 2 |\n")["hits"]))

    def test_numbers_gate_same_sentence_or_paragraph_link(self):
        self.assertEqual(jh.check_numbers_attributed("The regulator reported that fares rose 12 percent in 2025.\n")["count"], 0)
        self.assertEqual(jh.check_numbers_attributed("Fares rose 12 percent, per [the report](https://example.com/r).\n")["count"], 0)
        self.assertEqual(jh.check_numbers_attributed("See [the report](https://example.com/r). Fares rose 12 percent.\n")["count"], 0)
        self.assertEqual(jh.check_numbers_attributed("Fares rose 12 percent. Prices hit 4,200 dollars.\n\nAnother paragraph.")["count"], 2)

    def test_numbers_gate_no_neighbour_leak(self):
        md = "Revenue was $9 billion. He wrote that costs fell.\n"
        self.assertEqual(jh.check_numbers_attributed(md)["count"], 1)
        md2 = "The release notes say it works. A $40 bill arrived. It took 45 minutes. Nothing else happened here today.\n"
        self.assertEqual(jh.check_numbers_attributed(md2)["count"], 2)

    def test_numbers_gate_first_person_and_versions_exempt(self):
        md = "I rewrote the loader in 12 lines. It dropped latency to 340 ms on my laptop. Run it with Python 3.9.\n"
        self.assertEqual(jh.check_numbers_attributed(md)["count"], 0)

    def test_years_are_not_numbers(self):
        self.assertEqual(jh.check_numbers_attributed("It happened in 2011 and again in 1999.\n")["count"], 0)

    def test_duplicates(self):
        p = "This paragraph has more than eight words so it counts as a duplicate candidate."
        self.assertEqual(jh.check_duplicates(f"{p}\n\nOther text here entirely different from before.\n\n{p}\n")["count"], 1)
        self.assertEqual(jh.check_duplicates("Short.\n\nShort.\n")["count"], 0)


class LinkTests(unittest.TestCase):
    def test_blocked_and_redirect_do_not_fail_gate(self):
        res = {"https://a.example/ok": {"status": 200, "redirected": False}, "https://b.example/blocked": {"status": 403},
               "https://c.example/moved": {"status": 200, "redirected": True}, "https://d.example/gone": {"status": 404}}
        md = "\n".join(f"[x]({u})" for u in res) + "\n"
        r = jh.check_links(md, None, lambda u: res[u])
        self.assertEqual(r["count"], 1)
        self.assertEqual(r["failed"], {"https://d.example/gone": 404})
        self.assertEqual(r["blocked"], ["https://b.example/blocked"])
        self.assertEqual(r["redirect"], {"https://c.example/moved": 200})
        only_blocked = jh.check_links("[x](https://b.example/blocked)\n", None, lambda u: 403)
        self.assertEqual(only_blocked["count"], 0)
        rep = jh.run_gates("[x](https://b.example/blocked)\n\nShort text.\n", None, None, lambda u: 403, None)
        self.assertNotIn("links_200", rep["failed_gates"])
        self.assertNotIn("403", jh.gate_summary_for_prompt(rep))

    def test_transient_failures_not_cached(self):
        calls = []

        def fetch(u):
            calls.append(u)
            return 0 if len(calls) == 1 else 200

        md = "[a](https://flaky.example/x) [b](https://down.example/y)\n"
        with tempfile.TemporaryDirectory() as d:
            cache = Path(d) / "c.json"
            first = jh.check_links(md, cache, lambda u: 0 if "flaky" in u else 503)
            self.assertEqual(first["count"], 2)
            self.assertEqual(json.loads(cache.read_text()), {})
            second = jh.check_links(md, cache, lambda u: 200)
            self.assertEqual(second["count"], 0)
            n = len(calls)
            jh.check_links(md, cache, fetch)
            self.assertEqual(len(calls), n)  # 200s are cached

    def test_fetch_follows_308_by_hand(self):
        import urllib.error

        class H:
            def get(self, k):
                return "/final" if k == "Location" else None

        class Resp:
            def __init__(self, url):
                self.url = url

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def getcode(self):
                return 200

            def geturl(self):
                return self.url

        def fake_open(req, timeout=10):
            if req.full_url.endswith("/start"):
                raise urllib.error.HTTPError(req.full_url, 308, "perm", H(), None)
            return Resp(req.full_url)

        with mock.patch.object(jh.urllib.request, "urlopen", fake_open):
            r = jh.fetch_link("https://x.example/start")
        self.assertEqual(r, {"status": 200, "redirected": True})

    def test_links_kept(self):
        md0 = "A [first](https://one.example/a) and [second](https://two.example/b) source.\n"
        self.assertEqual(jh.check_links_kept(md0, md0, [])["count"], 0)
        md1 = "A first and second source.\n"
        res = jh.check_links_kept(md0, md1, [])
        self.assertEqual(res["count"], 2)
        cited = jh.check_links_kept(md0, md1, [{"quote": "A [first](https://one.example/a) and"}])
        self.assertEqual(cited["count"], 1)
        by_anchor = jh.check_links_kept(md0, md1, [{"quote": "second source"}])
        self.assertEqual(by_anchor["count"], 1)

    BASE = "A [r](https://Example.com/Reg?id=ABC) and [o](https://example.org/op#s1) and [w](https://en.wikipedia.org/wiki/X_(y)).\n"

    def retained(self, md1, allowed=()):
        return jh.check_links_retained(self.BASE, md1, allowed)

    def test_links_retained_same_text_and_host_case_pass(self):
        self.assertEqual(self.retained(self.BASE)["missing"], [])
        self.assertEqual(self.retained(self.BASE.replace("Example.com", "example.COM"))["missing"], [])  # host is case-insensitive
        self.assertEqual(self.retained(self.BASE.replace("/op#s1", "/op/#s1"))["missing"], [])  # a trailing slash is not a difference

    def test_links_retained_hidden_in_a_comment_fence_or_code_span_is_missing(self):
        gone = "[r](https://Example.com/Reg?id=ABC)"
        for hide in ("<!-- https://Example.com/Reg?id=ABC -->", "\n```\n" + gone + "\n```\n", "`https://Example.com/Reg?id=ABC`",
                     "\n~~~\nhttps://Example.com/Reg?id=ABC\n~~~\n"):
            res = self.retained(self.BASE.replace(gone, "") + hide + "\n")
            self.assertEqual([m["reason"] for m in res["missing"]], ["hidden"], hide)

    def test_links_retained_bare_url_after_a_markdown_link_is_not_clickable(self):
        res = self.retained(self.BASE.replace("[r](https://Example.com/Reg?id=ABC)", "https://Example.com/Reg?id=ABC"))
        self.assertEqual([(m["url"], m["reason"]) for m in res["missing"]], [("https://Example.com/Reg?id=ABC", "not_clickable")])
        bare0 = "see https://one.example/a here\n"
        self.assertEqual(jh.check_links_retained(bare0, bare0)["missing"], [])  # a bare URL that stays bare is fine
        self.assertEqual(jh.check_links_retained(bare0, "see [a](https://one.example/a) here\n")["missing"], [])  # upgraded

    def test_links_retained_path_query_and_fragment_are_case_and_value_sensitive(self):
        for new in (self.BASE.replace("id=ABC", "id=abc"), self.BASE.replace("/Reg", "/reg"), self.BASE.replace("#s1", "#other")):
            res = self.retained(new)
            self.assertEqual(len(res["missing"]), 1, new)
            self.assertEqual(len(res["added"]), 1, new)  # the changed URL is a new link too

    def test_links_retained_added_links_are_listed_unless_the_package_lists_them(self):
        new = self.BASE + "See [more](https://new.example/x) and https://bare.example/y.\n"
        res = self.retained(new)
        self.assertEqual([(a["url"], a["kind"]) for a in res["added"]], [("https://new.example/x", "markdown"), ("https://bare.example/y", "bare")])
        self.assertEqual(self.retained(new, ["https://NEW.example/x", "https://bare.example/y"])["added"], [])
        self.assertEqual(self.retained(self.BASE + "<!-- https://c.example/z -->\n")["added"], [])  # hidden text is not a link a reader sees

    def test_links_retained_tracks_the_target_of_a_linked_image_not_the_image(self):
        md0 = "Intro [![chart](https://img.example/c.png)](https://target.example/t) end.\n"
        self.assertEqual([x["url"] for x in jh.visible_links(md0)], ["https://target.example/t"])
        self.assertEqual(jh.check_links_retained(md0, md0)["missing"], [])
        dropped = jh.check_links_retained(md0, "Intro [![chart](https://img.example/c.png)] end.\n")
        self.assertEqual([m["url"] for m in dropped["missing"]], ["https://target.example/t"])
        unlinked = jh.check_links_retained(md0, "Intro ![chart](https://img.example/c.png) end.\n")  # image kept, link gone
        self.assertEqual([(m["url"], m["reason"]) for m in unlinked["missing"]], [("https://target.example/t", "removed")])
        self.assertEqual(unlinked["added"], [])  # the image URL is not reported as an added link either
        hidden = jh.check_links_retained(md0, "Intro ![chart](https://img.example/c.png) <!-- https://target.example/t -->\n")
        self.assertEqual([m["reason"] for m in hidden["missing"]], ["hidden"])

    def test_links_retained_images_and_old_check_are_not_confused(self):
        md = "![hero](https://img.example/h.png)\nA [r](https://one.example/a).\n"
        self.assertEqual([x["url"] for x in jh.visible_links(md)], ["https://one.example/a"])
        old = "A [first](https://one.example/a?Q=1) end.\n"
        self.assertEqual(jh.check_links_kept(old, old.replace("Q=1", "q=1"), [])["count"], 0)  # old behaviour kept for old run data
        self.assertEqual(len(jh.check_links_retained(old, old.replace("Q=1", "q=1"))["missing"]), 1)

    def test_run_gates_flags_failures(self):
        md = "# T\n\n### S\n\nFares rose 12 percent. It was — odd.\n"
        rep = jh.run_gates(md, None, None, lambda u: 200, None, check_net=False)
        self.assertFalse(rep["hard_pass"])
        self.assertIn("em_dash", rep["failed_gates"])
        self.assertIn("numbers_attributed", rep["failed_gates"])
        self.assertGreaterEqual(rep["prose_bans"]["hits"], 1)
        self.assertLess(rep["prose_bans"]["score10"], 10)


class DiffTests(unittest.TestCase):
    def test_scope_detection(self):
        old = "Line one is fine and stays.\nThis is not about price; it is about the dough.\nMiddle line stays.\nLine four stays the same.\n"
        new = "Line one is fine and stays.\nThe dough is the cause.\nMiddle line stays.\nLine four changed without being cited.\n"
        defects = [{"quote": "This is not about price; it is about the dough.", "criterion": "A1", "fix": "x"}]
        rep = jh.run_gates(old, None, None, lambda u: 200, None, check_net=False)
        d = jh.diff_report(old, new, defects, rep)
        self.assertEqual(d["blocks"], 2)
        self.assertEqual(d["out_of_scope_blocks"], 1)


class ProviderTests(unittest.TestCase):
    def _run_hermes(self, usage):
        with tempfile.TemporaryDirectory() as d:
            prov = jh.HermesCli("openai-codex", "gpt-5.6-terra", Path(d))

            def fake_run(cmd, **kw):
                Path(cmd[cmd.index("--usage-file") + 1]).write_text(json.dumps(usage))
                self.cmd = cmd
                return mock.Mock(returncode=0, stdout="ok\n", stderr="")

            with mock.patch.object(jh.subprocess, "run", fake_run):
                return prov.call("hi")

    def test_hermes_fallback_is_an_error(self):
        res = self._run_hermes({"provider": "deepseek", "model": "deepseek-flash", "failed": False, "input_tokens": 5, "output_tokens": 1})
        self.assertIn("fallback", res.error)
        self.assertEqual(res.usage["served_provider"], "deepseek")
        self.assertIn("--ignore-user-config", self.cmd)

    def test_hermes_served_by_requested_provider_ok(self):
        res = self._run_hermes({"provider": "openai-codex", "model": "gpt-5.6-terra", "failed": False, "input_tokens": 5, "output_tokens": 1})
        self.assertIsNone(res.error)
        self.assertEqual(res.text, "ok")

    def test_hermes_same_provider_other_model_is_an_error(self):
        res = self._run_hermes({"provider": "openai-codex", "model": "gpt-5.5", "failed": False, "input_tokens": 5, "output_tokens": 1})
        self.assertIn("served model", res.error)
        self.assertEqual(res.usage["served_model"], "gpt-5.5")

    def test_claude_served_model_must_match_requested(self):
        with tempfile.TemporaryDirectory() as d:
            for served, bad in (("claude-opus-4-8", True), ("claude-sonnet-5-5", False)):
                run = lambda cmd, **kw: mock.Mock(returncode=0, stdout=json.dumps({"result": "ok", "usage": {}, "modelUsage": {served: {}}}), stderr="")  # noqa: E731
                with mock.patch.object(jh.subprocess, "run", run):
                    res = jh.ClaudeCli("sonnet", Path(d)).call("hi")
                self.assertEqual(res.error is not None, bad, served)

    def test_hermes_failed_flag_is_an_error(self):
        res = self._run_hermes({"provider": None, "model": None, "failed": True})
        self.assertIsNotNone(res.error)

    def test_claude_cmd_has_no_tools_and_env_has_no_api_key(self):
        cmd = jh.claude_cmd("sonnet")
        self.assertEqual(cmd[cmd.index("--tools") + 1], "")
        with tempfile.TemporaryDirectory() as d:
            seen = {}

            def fake_run(cmd, **kw):
                seen["env"] = kw["env"]
                return mock.Mock(returncode=0, stdout=json.dumps({"result": "ok", "usage": {}, "modelUsage": {"claude-sonnet-x": {}}}), stderr="")

            with mock.patch.dict(jh.os.environ, {"ANTHROPIC_API_KEY": "x"}), mock.patch.object(jh.subprocess, "run", fake_run):
                jh.ClaudeCli("sonnet", Path(d)).call("hi")
            self.assertNotIn("ANTHROPIC_API_KEY", seen["env"])


def fake_world(d, verifier_fn=None, fb_fn=None, reviser_fn=None, max_calls=130, verifiers=("g", "d"), feedback_family="gemini"):
    art = d / "a.md"
    art.write_text(ARTICLE)

    def default_verifier(prompt, n):
        if "VERSION A" in prompt:
            a_part = prompt.split("<<<VERSION A")[1].split("VERSION A>>>")[0]
            return json.dumps({"winner": "A" if "REVISED" in a_part else "B", "reason": "r"})
        if "REVISED" in prompt:
            return scores_json(2, PASSAGES[:6])
        return scores_json(1, PASSAGES[:2])

    ver = verifier_fn or default_verifier
    fb = fb_fn or (lambda p, n: json.dumps({"defects": [{"rank": 1, "criterion": "C1", "quote": "Season tickets cost 4,200 dollars in March, the regulator said.", "fix": "add source"}]}))
    rev = reviser_fn or (lambda p, n: ARTICLE + "\nREVISED The operator later published a breakdown by line.\n")
    routes = {"rev": jh.Route("rev", "claude:s", "claude", "s"), "g": jh.Route("g", "hermes:google-ai-ultra:g", "gemini", "g"),
              "d": jh.Route("d", "hermes:deepseek:d", "deepseek", "d", fallback=True), "fbm": jh.Route("fbm", "hermes:google-ai-ultra:g", feedback_family, "g")}
    provs = {"rev": jh.FakeProvider(rev), "g": jh.FakeProvider(ver), "d": jh.FakeProvider(ver), "fbm": jh.FakeProvider(fb)}
    store = jh.ExperimentStore(d / "out", RHASH, max_calls=max_calls)
    caller = jh.Caller(store, provs, routes)
    cfg = {"reviser": "rev", "verifiers": list(verifiers), "runs": 3, "seed": "t", "writer_family": "unknown",
           "fetch": lambda u: 200, "checker": None, "check_net": False}
    return cfg, caller, store, art


class ExperimentTests(unittest.TestCase):
    def test_end_to_end_two_verifiers_same_family_cell(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            cfg, caller, store, art = fake_world(d)
            summ = jh.run_experiment(cfg, RUBRIC, caller, [jh.DraftSpec("a", art)], [{"name": "fbm", "route": "fbm"}], workers=3)
            arm = summ["arms"][0]
            self.assertEqual(arm["status"], "done", arm)
            self.assertEqual(arm["independence"]["independence"], "unknown")
            self.assertEqual(arm["independence"]["cells"], {"g": "same_family", "d": "ok"})
            self.assertEqual(arm["headline"]["verifiers"], ["d"])
            self.assertEqual(arm["verifiers"]["d"]["pairwise"]["verdict"], "v1_wins")
            self.assertGreater(arm["verifiers"]["g"]["gain"]["total"], 0)
            # v0: 2 verifiers x 3, feedback 1, revise 1, v1: 2 x 3, pairwise 2 x 2
            self.assertEqual(summ["calls"], 6 + 1 + 1 + 6 + 4)
            rows = store.rows()
            self.assertTrue(all(r["rubric_hash"] == RHASH for r in rows))
            self.assertTrue(any(r.get("route_kind") == "fallback" for r in rows))
            self.assertTrue((d / "out" / "a.v1-fbm.diff").exists())
            report = jh.build_report(d / "out")
            self.assertIn("same_family", report)
            self.assertIn("3/3 ok", report)
            self.assertIn("criteria at max", report)

    def test_removed_link_is_hard_fail(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            rev = lambda p, n: ARTICLE.replace("[reported](https://example.com/report)", "reported")  # noqa: E731
            cfg, caller, store, art = fake_world(d, reviser_fn=rev)
            summ = jh.run_experiment(cfg, RUBRIC, caller, [jh.DraftSpec("a", art)], [{"name": "fbm", "route": "fbm"}], workers=2)
            arm = summ["arms"][0]
            self.assertEqual(arm["hard_fail"], ["links_removed"])
            self.assertEqual(arm["links_removed"]["count"], 1)

    def test_failed_job_keeps_summary(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            cfg, caller, store, art = fake_world(d)
            with mock.patch.object(jh, "check_links_kept", side_effect=OSError("disk")):
                summ = jh.run_experiment(cfg, RUBRIC, caller, [jh.DraftSpec("a", art)], [{"name": "fbm", "route": "fbm"}], workers=2)
            self.assertEqual(summ["arms"][0]["status"], "error")
            self.assertTrue((d / "out" / "summary.json").exists())
            self.assertIn("OSError", summ["arms"][0]["error"])

    def test_v0_failure_leaves_summary_and_skips_arms(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            cfg, caller, store, art = fake_world(d, verifier_fn=lambda p, n: "garbage")
            summ = jh.run_experiment(cfg, RUBRIC, caller, [jh.DraftSpec("a", art)], [{"name": "fbm", "route": "fbm"}], workers=2)
            self.assertEqual(summ["arms"][0]["status"], "skipped_v0_missing")
            self.assertTrue((d / "out" / "summary.json").exists())
            self.assertTrue(summ["errors"])

    def test_cap_stops_run(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            cfg, caller, store, art = fake_world(d, max_calls=9)
            summ = jh.run_experiment(cfg, RUBRIC, caller, [jh.DraftSpec("a", art)], [{"name": "fbm", "route": "fbm"}], workers=2)
            self.assertLessEqual(summ["calls"], 9)
            self.assertTrue((d / "out" / "summary.json").exists())
            self.assertTrue(summ["stopped"] or summ["errors"] or summ["arms"][0]["status"] != "done")

    def test_gain_uses_each_verifiers_own_v0(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)

            def ver(prompt, n):
                if "VERSION A" in prompt:
                    return json.dumps({"winner": "tie", "reason": "r"})
                return scores_json(2 if "REVISED" in prompt else 1, PASSAGES[:6])

            cfg, caller, store, art = fake_world(d, verifier_fn=ver)
            summ = jh.run_experiment(cfg, RUBRIC, caller, [jh.DraftSpec("a", art)], [{"name": "fbm", "route": "fbm"}], workers=2)
            arm = summ["arms"][0]
            v0 = summ["drafts"]["a"]["v0"]
            for v in ("g", "d"):
                c = arm["verifiers"][v]
                self.assertEqual(c["v0"], v0[v])
                self.assertEqual(c["gain"]["total"], round(c["v1"]["total"]["median"] - v0[v]["total"]["median"], 3))
            self.assertEqual(arm["verifiers"]["d"]["pairwise"]["verdict"], "tie")


if __name__ == "__main__":
    unittest.main()
