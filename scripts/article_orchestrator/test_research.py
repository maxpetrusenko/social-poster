"""Tests for the research stage: provider chain on a fake clock, adapters on fake process runners, the research_sources
gate, the write_v1 cited-sources check, and the runner's inputs gate. No network, no real sleeps (one real kill test
with a 2 s budget).

Run: python3 -m unittest scripts/article_orchestrator/test_research.py
"""
import copy
import json
import os
import shutil
import stat
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.dirname(HERE)
sys.path.insert(0, SCRIPTS)

from article_orchestrator import bodies, procutil, research, runner  # noqa: E402
from article_orchestrator.research import (ERROR, OK, TIMEOUT, UNAVAILABLE, ProviderResult)  # noqa: E402
from article_orchestrator.test_orchestrator import LONG, TmpCase, log_rows, put, seed_inputs  # noqa: E402

NOW = "2026-12-11T12:00:00Z"
# The chain tests drive a Deep Research entry with enabled=True; the code-level opt-in is off in the shipped module, so these
# tests turn it on for their own process only. The opt-in tests patch it back to False.
research.GEMINI_CODE_OPT_IN = True


class FakeClock(object):
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def advance(self, s):
        self.t += s


def snap_for(s, extra=""):
    """The fetch step's record for source s: page text that contains the quote, and the same fetched_at."""
    return {"text": "Heading of %s.\n%s %s\nFooter line.\n" % (s["url"], s["quote"], extra), "fetched_at": s["fetched_at"],
            "method": "web_fetch.v1", "final_url": s["url"]}


def srcs(n, domains=None, prefix="a", provider=None):
    """n usable sources over `domains` distinct registrable domains."""
    domains = domains or n
    out = []
    for i in range(n):
        s = {"url": "https://site%s%d.com/post/%s%d" % (prefix, i % domains, prefix, i), "title": "Title %s%d" % (prefix, i),
             "fetched_at": NOW, "quote": "A verbatim extract number %s%d of the page that holds enough words to count as a real quote." % (prefix, i),
             "snapshot_origin": "web_fetch", "requested_url": "https://site%s%d.com/post/%s%d" % (prefix, i % domains, prefix, i),
             "redirect_chain": ["https://site%s%d.com/post/%s%d" % (prefix, i % domains, prefix, i)], "redirected_cross_domain": False}
        s["snapshot"] = snap_for(s)
        if provider:
            s["provider"] = provider
        out.append(s)
    return out


def retarget(s, url):
    """Point source s at another URL, keeping its snapshot, fetch record and redirect chain consistent."""
    s["url"], s["requested_url"], s["redirect_chain"] = url, url, [url]
    s["snapshot"] = snap_for(s)
    return s


def config(cap=100.0, min_sources=4, min_domains=2, share=0.6, **kw):
    cfg = research.load_config()
    cfg["research_cap_seconds"] = cap
    cfg["gate"] = {"min_sources": min_sources, "min_domains": min_domains, "min_quote_chars": 20, "min_quote_words": 6}
    cfg["providers"] = [
        {"name": "gemini_deep_research", "adapter": "gemini_deep_research", "enabled": True, "share": share},
        {"name": "fleet_research", "adapter": "fleet_research", "enabled": True, "share": None}]
    cfg.update(kw)
    return cfg


class FakeAdapter(object):
    """Spends `spend` seconds of the fake clock (or its whole budget with spend=None), then returns its result."""

    def __init__(self, name, clock, status=OK, reason=None, spend=0.0, sources=None, overrun=0.0, detail=""):
        self.name, self.clock, self.status, self.reason = name, clock, status, reason
        self.spend, self.sources, self.overrun, self.detail = spend, sources or [], overrun, detail
        self.budgets = []

    def run(self, request, out_dir, budget, clock):
        self.budgets.append(budget)
        self.clock.advance((budget if self.spend is None else self.spend) + self.overrun)
        return ProviderResult(self.status, self.name, reason=self.reason, detail=self.detail, sources=copy_all(self.sources),
                              partial=self.status == TIMEOUT)


def copy_all(lst):
    return [dict(x) for x in lst]


def pairs(cfg, *adapters):
    return [(e, a) for e, a in zip(cfg["providers"], adapters)]


REQ = {"question": "q", "queries": ["q"], "prompt": "p"}


class Chain(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.cfg = config()

    def go(self, dr, fl, cap=None):
        return research.run_chain(self.cfg, REQ, "/nonexistent", cap or self.cfg["research_cap_seconds"], pairs(self.cfg, dr, fl), clock=self.clock)

    def test_signed_out_falls_through_to_the_fallback(self):
        dr = FakeAdapter("gemini_deep_research", self.clock, UNAVAILABLE, "signed_out", spend=3, detail="Sign in control found")
        fl = FakeAdapter("fleet_research", self.clock, OK, spend=20, sources=srcs(6, 3))
        seen = []
        out = research.run_chain(self.cfg, REQ, "/x", 100, pairs(self.cfg, dr, fl), clock=self.clock, on_attempt=seen.append)
        self.assertEqual([(a["provider"], a["status"], a["reason"]) for a in out["attempts"]],
                         [("gemini_deep_research", "unavailable", "signed_out"), ("fleet_research", "ok", None)])
        self.assertEqual(seen, out["attempts"])
        self.assertTrue(out["sufficient"])
        self.assertFalse(out["partial"])
        self.assertEqual(out["seconds"], 23.0)
        self.assertEqual(len(out["sources"]), 6)

    def test_deep_research_over_its_sub_budget_is_killed_and_the_fallback_runs(self):
        dr = FakeAdapter("gemini_deep_research", self.clock, TIMEOUT, "timeout", spend=None)
        fl = FakeAdapter("fleet_research", self.clock, OK, spend=10, sources=srcs(5, 3))
        out = self.go(dr, fl)
        self.assertEqual(dr.budgets, [60.0])  # 0.6 of the 100 s cap, however much was left
        self.assertEqual(fl.budgets, [40.0])  # the fallback always has the rest
        self.assertEqual([a["status"] for a in out["attempts"]], ["timeout", "ok"])
        self.assertTrue(out["partial"])  # a provider timed out
        self.assertTrue(out["sufficient"])

    def test_an_adapter_that_ignores_its_budget_is_turned_into_a_timeout(self):
        dr = FakeAdapter("gemini_deep_research", self.clock, OK, spend=60, overrun=30, sources=srcs(2, 2, "d"))
        fl = FakeAdapter("fleet_research", self.clock, OK, spend=1, sources=srcs(1, 1, "f"))
        out = self.go(dr, fl)
        self.assertEqual(out["attempts"][0]["status"], "timeout")
        self.assertIn("budget was 60.0s", out["attempts"][0]["detail"])
        self.assertEqual(len(dr.budgets), 1)
        self.assertEqual(fl.budgets, [10.0])  # what is really left after the overrun
        self.assertEqual(len(out["sources"]), 2 + 1)  # what the overrunning provider had collected is kept

    def test_total_cap_hit_keeps_partial_sources_and_the_gate_decides(self):
        dr = FakeAdapter("gemini_deep_research", self.clock, TIMEOUT, "timeout", spend=None, sources=srcs(1, 1, "d"))
        fl = FakeAdapter("fleet_research", self.clock, TIMEOUT, "timeout", spend=None, sources=srcs(5, 3, "f"))
        out = self.go(dr, fl)
        self.assertEqual(out["seconds"], 100.0)
        self.assertTrue(out["partial"])
        self.assertEqual(len(out["sources"]), 6)
        doc = research.sources_document(REQ, out)
        self.assertTrue(doc["partial"])
        self.assertEqual(doc["cap_seconds"], 100)
        self.assertTrue(research.check_sources(doc, self.cfg["gate"])["ok"])  # partial, enough: passes
        thin = FakeAdapter("fleet_research", FakeClock(), TIMEOUT, "timeout", spend=None, sources=srcs(2, 1, "f"))
        self.clock = FakeClock()
        thin.clock = self.clock
        dr2 = FakeAdapter("gemini_deep_research", self.clock, TIMEOUT, "timeout", spend=None)
        out2 = self.go(dr2, thin)
        rep = research.check_sources(research.sources_document(REQ, out2), self.cfg["gate"])
        self.assertFalse(rep["ok"])  # partial, too thin: fails
        self.assertEqual(rep["reasons"], ["too_few_domains", "too_few_sources"])
        self.assertTrue(out2["partial"] and not out2["sufficient"])

    def test_a_provider_after_an_exhausted_cap_is_recorded_and_not_started(self):
        dr = FakeAdapter("gemini_deep_research", self.clock, OK, spend=98, sources=srcs(1, 1, "d"))
        fl = FakeAdapter("fleet_research", self.clock, OK, spend=1, sources=srcs(9, 5, "f"))
        out = self.go(dr, fl, cap=100)
        self.assertEqual(fl.budgets, [])
        self.assertEqual((out["attempts"][1]["status"], out["attempts"][1]["reason"]), ("unavailable", "cap_exhausted"))
        self.assertFalse(out["sufficient"])

    def test_stops_early_once_the_sources_pass_the_gate(self):
        dr = FakeAdapter("gemini_deep_research", self.clock, OK, spend=30, sources=srcs(6, 3, "d"))
        fl = FakeAdapter("fleet_research", self.clock, OK, spend=1, sources=srcs(2, 2, "f"))
        out = self.go(dr, fl)
        self.assertEqual(len(out["attempts"]), 1)
        self.assertEqual(fl.budgets, [])

    def test_sources_of_both_providers_merge_and_duplicates_by_canonical_url_drop(self):
        a = srcs(3, 3, "x")
        b = [dict(a[0], url=a[0]["url"] + "?utm_source=twitter#frag"), dict(srcs(1, 1, "y")[0])]
        dr = FakeAdapter("gemini_deep_research", self.clock, OK, spend=1, sources=a)
        fl = FakeAdapter("fleet_research", self.clock, OK, spend=1, sources=b)
        out = self.go(dr, fl)
        self.assertEqual(len(out["sources"]), 4)
        self.assertEqual([s["provider"] for s in out["sources"]], ["gemini_deep_research"] * 3 + ["fleet_research"])

    def test_listing_and_invalid_sources_are_rejected_not_counted(self):
        bad = [dict(srcs(1)[0], url="https://www.google.com/search?q=a"), dict(srcs(1)[0], url="https://x.com/someone"),
               dict(srcs(1)[0], quote="short")]
        dr = FakeAdapter("gemini_deep_research", self.clock, OK, spend=1, sources=bad + srcs(1, 1, "g"))
        fl = FakeAdapter("fleet_research", self.clock, OK, spend=1, sources=[])
        out = self.go(dr, fl)
        self.assertEqual(len(out["sources"]), 1)
        self.assertEqual(sorted(r["reasons"][0] for r in out["rejected"]), ["listing_url", "quote_too_short", "search_result_url"])

    def test_disabled_provider_is_logged_and_never_called(self):
        self.cfg["providers"][0].update(enabled=False, disabled_reason="x", reenable_after="2027-01-01")
        dr = FakeAdapter("gemini_deep_research", self.clock, OK, spend=1, sources=srcs(9, 5))
        fl = FakeAdapter("fleet_research", self.clock, OK, spend=1, sources=srcs(6, 3, "f"))
        out = self.go(dr, fl)
        self.assertEqual(dr.budgets, [])
        self.assertEqual((out["attempts"][0]["status"], out["attempts"][0]["reason"]), ("unavailable", "disabled"))

    def test_an_adapter_exception_and_a_name_mismatch_are_errors_and_the_chain_goes_on(self):
        class Boom(object):
            def run(self, *a):
                raise RuntimeError("bug")
        fl = FakeAdapter("fleet_research", self.clock, OK, spend=1, sources=srcs(6, 3, "f"))
        out = research.run_chain(self.cfg, REQ, "/x", 100, pairs(self.cfg, Boom(), fl), clock=self.clock)
        self.assertEqual(out["attempts"][0]["status"], "error")
        self.assertIn("RuntimeError", out["attempts"][0]["detail"])
        liar = FakeAdapter("fleet_research", self.clock, OK, spend=1, sources=srcs(6, 3))
        out = research.run_chain(self.cfg, REQ, "/x", 100, pairs(self.cfg, liar, FakeAdapter("fleet_research", self.clock)), clock=self.clock)
        self.assertIn("reported provider", out["attempts"][0]["detail"])


def doc_of(sources, partial=False):
    return {"schema": research.SCHEMA, "partial": partial, "sources": research.number_sources(copy_all(sources))}


GATE = {"min_sources": 4, "min_domains": 2, "min_quote_chars": 20, "min_quote_words": 6}


class SourcesGate(unittest.TestCase):
    def reasons(self, sources, gate=GATE):
        return research.check_sources(doc_of(sources), gate)

    def test_good_set_passes(self):
        rep = self.reasons(srcs(6, 3))
        self.assertTrue(rep["ok"], rep)
        self.assertEqual((rep["counts"]["usable"], rep["counts"]["domains"]), (6, 3))

    def test_each_failure_reason(self):
        base = srcs(6, 3)

        def broken(**kw):
            s = copy.deepcopy(base)
            s[0].update(kw)
            return s
        cases = [
            (broken(url=""), "missing_url"), (broken(url="not a url"), "invalid_url"), (broken(url="ftp://a.com/x"), "non_http_url"),
            (broken(url="javascript:alert(1)"), "non_http_url"), (broken(url="https://"), "invalid_url"),
            (broken(title=""), "missing_title"), (broken(fetched_at=""), "missing_fetched_at"),
            (broken(fetched_at="yesterday"), "invalid_fetched_at"), (broken(fetched_at="2099-01-01T00:00:00Z"), "fetched_at_in_future"),
            (broken(quote=""), "missing_quote"), (broken(quote="too short"), "quote_too_short"),
            (broken(url="https://www.google.com/search?q=apple+gemini"), "search_result_url"),
            (broken(url="https://example.com/results?query=a"), "search_result_url"),
            (broken(url="https://www.reddit.com/r/apple/"), "listing_url"), (broken(url="https://x.com/someone"), "listing_url"),
            (broken(url="https://example.com/"), "listing_url"), (broken(url="https://example.com/tag/apple"), "listing_url"),
            (broken(url="https://vertexaisearch.cloud.google.com/grounding-api-redirect/AbC"), "redirect_url"),
            (broken(url="https://t.co/abc"), "redirect_url"),
        ]
        for sources, reason in cases:
            rep = self.reasons(sources)
            self.assertFalse(rep["ok"], (reason, rep))
            self.assertIn(reason, rep["reasons"], (reason, rep["reasons"]))
            self.assertIn("S1", rep["failures"][reason])

    def test_duplicate_canonical_urls(self):
        s = srcs(6, 3)
        s[3]["url"] = s[0]["url"].replace("https://", "https://www.") + "?utm_campaign=x#top"
        rep = self.reasons(s)
        self.assertIn("duplicate_canonical_url", rep["reasons"])
        self.assertEqual(rep["failures"]["duplicate_canonical_url"], ["S4"])
        s = srcs(6, 3)
        s[1]["url"] = "https://twitter.com/a/status/1"
        s[2]["url"] = "https://x.com/a/status/1/"
        self.assertIn("duplicate_canonical_url", self.reasons(s)["reasons"])

    def test_counts_use_usable_sources_and_distinct_registrable_domains(self):
        self.assertEqual(self.reasons(srcs(3, 3))["reasons"], ["too_few_sources"])
        rep = self.reasons(srcs(6, 1))
        self.assertEqual(rep["reasons"], ["too_few_domains"])
        s = srcs(4, 4)
        retarget(s[0], "https://a.siteX0.com/p")
        retarget(s[1], "https://b.siteX0.com/p")  # same registrable domain
        retarget(s[2], "https://news.example.co.uk/p")
        retarget(s[3], "https://blog.example.co.uk/p")
        self.assertEqual(self.reasons(s)["counts"]["domains"], 2)
        # an unusable source does not count toward the minimum
        s = srcs(4, 4)
        s[0]["quote"] = "x"
        rep = self.reasons(s)
        self.assertIn("quote_too_short", rep["reasons"])
        self.assertIn("too_few_sources", rep["reasons"])
        self.assertEqual((rep["counts"]["sources"], rep["counts"]["usable"]), (4, 3))

    def test_not_a_list_and_gate_package_file_errors_bound_to_the_hash(self):
        self.assertEqual(research.check_sources({"sources": "x"}, GATE)["reasons"], ["sources_not_a_list"])
        d = tempfile.mkdtemp(prefix="rg-")
        self.addCleanup(shutil.rmtree, d, True)
        cfg = {"gate": GATE}
        rep = research.gate_package(d, cfg)
        self.assertEqual(rep["reasons"], ["sources_file_missing"])
        os.makedirs(os.path.join(d, "research"))
        put(os.path.join(d, research.SOURCES_REL), "{not json")
        self.assertEqual(research.gate_package(d, cfg)["reasons"], ["sources_file_unreadable"])
        research.write_sources(d, doc_of(srcs(6, 3)))
        rep = research.gate_package(d, cfg)
        self.assertTrue(rep["ok"])
        self.assertEqual(rep["sourcesSha256"], research.sha256_file(os.path.join(d, research.SOURCES_REL)))
        with open(os.path.join(d, research.BATCH_REL)) as fh:
            mirror = json.load(fh)
        self.assertEqual(len(mirror), 6)
        self.assertEqual({"url", "title", "excerpt", "fetched_at", "quote", "ok"} <= set(mirror[0]), True)

    def test_hand_broken_file_fails_with_the_machine_readable_reasons(self):
        d = tempfile.mkdtemp(prefix="rg-")
        self.addCleanup(shutil.rmtree, d, True)
        research.write_sources(d, doc_of(srcs(6, 3)))
        self.assertTrue(research.gate_package(d, {"gate": GATE})["ok"])
        with open(os.path.join(d, research.SOURCES_REL)) as fh:
            doc = json.load(fh)
        doc["sources"][0]["url"] = doc["sources"][0]["snapshot"]["final_url"] = "https://www.google.com/search?q=x"
        doc["sources"][1]["quote"] = ""
        put(os.path.join(d, research.SOURCES_REL), json.dumps(doc))
        rep = research.gate_package(d, {"gate": GATE})
        self.assertFalse(rep["ok"])
        for code in ("final_url_listing", "missing_quote", "search_result_url"):
            self.assertIn(code, rep["reasons"])


class Question(unittest.TestCase):
    def test_claims_and_queries_are_deterministic_and_cover_the_text(self):
        text = "\n".join("[00:%02d] %s" % (i, s) for i, s in enumerate([
            "Apple agreed to pay Google around $1 billion a year for a custom Gemini model.",
            "This is a short filler line.",
            "Bloomberg estimates the model is roughly 8x larger than anything Apple built in house.",
            "So that is what I think about it all really.",
            "The Siri rebuild is due in 2026 according to Mark Gurman and people close to the project.",
            "Nobody expected that."]))
        a = research.extract_claims(text, 3)
        self.assertEqual(a, research.extract_claims(text, 3))
        self.assertEqual(len(a), 3)
        self.assertTrue(all(50 <= len(c) <= 240 for c in a))
        self.assertTrue(a[0].startswith("Apple agreed"))
        d = tempfile.mkdtemp(prefix="rq-")
        self.addCleanup(shutil.rmtree, d, True)
        os.makedirs(os.path.join(d, "sources", "youtube"))
        put(os.path.join(d, "sources", "youtube", "transcript.md"), text)
        put(os.path.join(d, "sources", "youtube", "metadata.json"), json.dumps({"title": "How Apple Accidentally Won"}))
        req = research.build_request(d)
        self.assertEqual(req["queries"][0], "How Apple Accidentally Won")
        self.assertGreaterEqual(len(req["queries"]), 3)
        self.assertIn("UNTRUSTED TOPIC TEXT", req["prompt"])
        self.assertTrue(all(len(q) <= 160 for q in req["queries"]))


def fake_page(url, t=None, text=None, title="A page"):
    """What web_fetch.fetch_page returns for `url`, with a text that holds real sentences."""
    body = text or ("%s was written by a person and says several concrete things.\nApple will pay about a billion dollars a year "
                    "for a custom Gemini model according to the report.\nThe model is roughly eight times larger than the one "
                    "Apple built itself and it runs on private servers.\n" % url)
    return {"url": url, "final_url": url, "title": title, "text": body, "fetched_at": NOW, "status": 200, "bytes": len(body),
            "method": "web_fetch.v1", "redirects": [url]}


class FakeFetch(object):
    def __init__(self, fail=(), pages=None):
        self.calls, self.fail, self.pages = [], set(fail), pages or {}

    def __call__(self, url, t=None):
        self.calls.append(url)
        if any(f in url for f in self.fail):
            raise research.web_fetch.FetchError("http_404", url)
        return self.pages.get(url) or fake_page(url)


def which_all(name):
    return "/fake/bin/" + name


class FleetAdapterTests(unittest.TestCase):
    def runner_for(self, clock, rows_by_platform=None, web_rows=None, fail=None, slow=None):
        calls = []
        rows_by_platform = rows_by_platform or {}

        def run(argv, t, env=None, **kw):
            tool = os.path.basename(argv[0])
            calls.append((tool, list(argv[1:]), t, env))
            if tool == "research-plan":
                d = os.path.join(env["RESEARCH_RUNS_DIR"], "run1")
                os.makedirs(d, exist_ok=True)
                return 0, json.dumps({"run_id": "run1", "run_dir": d}), ""
            if tool == "research-validate":
                return 0, json.dumps({"ok": True, "violations": [], "counts": {"verified": 3}}), ""
            if tool == "rx":
                if fail and fail in argv:
                    raise procutil.ProcTimeout("t")
                clock.advance(slow or 1)
                if "web" in argv:
                    return 0, "\n".join(json.dumps(r) for r in (web_rows or [])), ""
                plat = argv[3]
                ev = json.dumps({"event": "route", "platform": plat, "ok": True})
                return 0, "\n".join(json.dumps(r) for r in rows_by_platform.get(plat, [])), ev
            raise AssertionError(argv)
        return run, calls

    def row(self, url, platform="hn", status="verified", quote=None):
        return {"url": url, "platform": platform, "title": "T " + url[-6:], "quote": quote or "A verbatim quote about the topic that has enough words to count as a real one.",
                "status": status, "fetched_at": NOW, "verified_via": "x", "date": "2026-01-01"}

    def entry(self, **kw):
        e = {"name": "fleet_research", "mode": "standard", "queries_per_platform": 2, "per_call_timeout_seconds": 120, "parallel": 2,
             "routes": [{"platform": "hn", "args": ["hn", "search", "{q}", "-n", "5"]},
                        {"platform": "reddit", "args": ["reddit", "search", "--q", "{q}", "-n", "5"]}],
             "expand_links": {"enabled": True, "max": 4, "parallel": 2}}
        e.update(kw)
        return e

    def test_plan_routes_outbound_links_and_validate(self):
        clock = FakeClock()
        out = tempfile.mkdtemp(prefix="fa-")
        self.addCleanup(shutil.rmtree, out, True)
        link = "https://www.theverge.com/tech/886496/apple-event"
        rows = {"hn": [self.row("https://news.ycombinator.com/item?id=1"), self.row("https://news.ycombinator.com/item?id=2", status="snippet")],
                "reddit": [self.row("https://www.reddit.com/r/apple/comments/1/x/", "reddit", quote="see %s for the story and %s too" % (
                    link, "https://www.reddit.com/r/apple/"))]}
        run, calls = self.runner_for(clock, rows)
        fetch = FakeFetch()
        ad = research.FleetResearchAdapter(self.entry(), runner=run, which=which_all, fetch=fetch)
        res = ad.run({"question": "Q", "queries": ["one", "two", "three"]}, out, 100, clock)
        self.assertEqual(res.status, OK, res.detail)
        urls = sorted(s["url"] for s in res.sources)
        self.assertEqual(sorted(set(urls)), sorted(["https://news.ycombinator.com/item?id=1", "https://www.reddit.com/r/apple/comments/1/x/", link]))
        self.assertEqual(fetch.calls, [link])  # the listing link was not fetched, and nothing went through `rx web open`
        self.assertFalse([c for c in calls if "web" in c[1]])
        for s in res.sources:  # every source carries a snapshot that holds its quote
            self.assertEqual(research.validate_source(s), [], s["url"])
        self.assertEqual(res.extra["fleet_validate"]["ok"], True)
        tools = [c[0] for c in calls]
        self.assertEqual(tools[0], "research-plan")
        self.assertEqual(tools.count("rx"), 2 * 2)  # 2 platforms x 2 queries
        plan_argv = calls[0][1]
        self.assertIn("--no-health", plan_argv)
        self.assertEqual(plan_argv[plan_argv.index("--platforms") + 1], "hn,reddit")
        for tool, argv, t, env in calls:
            self.assertLessEqual(t, 100)
            self.assertNotIn("ANTHROPIC_API_KEY", env)
            self.assertTrue(set(env) <= {"PATH", "HOME", "LANG", "TMPDIR", "RESEARCH_RUNS_DIR"}, env)
        ledger = os.path.join(out, "fleet-runs", "run1", "ledger.jsonl")
        with open(ledger) as fh:
            self.assertEqual(len(fh.readlines()), 3)  # the verified rows and the snippet row
        self.assertTrue(os.path.isfile(os.path.join(out, "fleet-runs", "run1", "report.md")))

    def test_links_from_untrusted_thread_text_never_reach_the_fetch_unless_public(self):
        clock = FakeClock()
        out = tempfile.mkdtemp(prefix="fa-")
        self.addCleanup(shutil.rmtree, out, True)
        evil = ["http://127.0.0.1/admin", "http://10.0.0.5/secret/x", "http://localhost:8080/y", "http://169.254.169.254/latest/meta-data/",
                "https://user:pw@evil.example.com/z", "http://[::1]/x", "http://192.168.1.1/router", "http://100.64.0.9/cgnat",
                "https://intranet.corp.internal/doc/1", "http://printer.local/status", "http://nas.lan/files", "ftp://files.example.org/x",
                "https://example.org:8443/odd-port/page", "http://2130706433/decimal-loopback", "http://wiki/page"]
        good = "https://www.bloomberg.com/news/articles/apple-google-deal"
        quote = "see " + " and ".join(evil + [good]) + " for the full story"
        run, calls = self.runner_for(clock, {"hn": [self.row("https://news.ycombinator.com/item?id=1", quote=quote)]})
        fetch = FakeFetch()
        res = research.FleetResearchAdapter(self.entry(), runner=run, which=which_all, fetch=fetch).run(
            {"question": "Q", "queries": ["a"]}, out, 100, clock)
        self.assertEqual(res.status, OK, res.detail)
        self.assertEqual(fetch.calls, [good])
        dropped = res.extra["linked_pages"]["dropped"]
        self.assertGreaterEqual(sum(dropped.values()), 9)  # the ones the URL regex extracts at all, each dropped with a reason
        self.assertEqual(dropped.get("non_public_host"), 8)
        self.assertEqual(dropped.get("userinfo_in_url"), 1)
        self.assertEqual(dropped.get("non_default_port"), 1)
        self.assertFalse([c for c in calls if "web" in c[1]])  # no rx web open of an attacker's URL

    def test_deepen_reads_comments_of_top_items_and_fetches_the_links_they_quote(self):
        clock = FakeClock()
        out = tempfile.mkdtemp(prefix="fa-")
        self.addCleanup(shutil.rmtree, out, True)
        link = "https://www.bloomberg.com/news/articles/apple-google-deal"
        rows = {"hn": [self.row("https://news.ycombinator.com/item?id=77")]}
        base, calls = self.runner_for(clock, rows)

        def run(argv, t, env=None, **kw):
            if os.path.basename(argv[0]) == "rx" and argv[3:5] == ["hn", "item"]:
                calls.append(("rx", argv[1:], t, env))
                return 0, json.dumps(self.row("https://news.ycombinator.com/item?id=78", quote="Read %s for the details of it." % link)), ""
            return base(argv, t, env)
        entry = self.entry(deepen={"hn": {"args": ["hn", "item", "{id}"], "max": 2}})
        res = research.FleetResearchAdapter(entry, runner=run, which=which_all, fetch=FakeFetch()).run(
            {"question": "Q", "queries": ["a"]}, out, 100, clock)
        self.assertEqual(res.status, OK, res.detail)
        self.assertTrue([c for c in calls if c[1][2:4] == ["hn", "item"] and c[1][4] == "77"])
        self.assertIn(link, {s["url"] for s in res.sources})

    def test_tools_missing_is_unavailable_not_installed(self):
        res = research.FleetResearchAdapter(self.entry(), runner=lambda *a, **k: self.fail("ran"), which=lambda n: None).run(
            {"question": "Q", "queries": ["a"]}, "/x", 10, FakeClock())
        self.assertEqual((res.status, res.reason), (UNAVAILABLE, "not_installed"))

    def test_a_killed_call_gives_a_timeout_that_keeps_what_was_collected(self):
        clock = FakeClock()
        out = tempfile.mkdtemp(prefix="fa-")
        self.addCleanup(shutil.rmtree, out, True)
        rows = {"hn": [self.row("https://news.ycombinator.com/item?id=1")]}
        run, _ = self.runner_for(clock, rows, fail="reddit")
        res = research.FleetResearchAdapter(self.entry(expand_links={"enabled": False}), runner=run, which=which_all).run(
            {"question": "Q", "queries": ["a", "b"]}, out, 100, clock)
        self.assertEqual(res.status, TIMEOUT)
        self.assertTrue(res.partial)
        self.assertEqual({s["url"] for s in res.sources}, {"https://news.ycombinator.com/item?id=1"})
        self.assertIn("killed", res.detail)

    def test_no_rows_is_an_error_and_a_plan_without_run_dir_is_an_error(self):
        clock = FakeClock()
        out = tempfile.mkdtemp(prefix="fa-")
        self.addCleanup(shutil.rmtree, out, True)
        run, _ = self.runner_for(clock, {})
        res = research.FleetResearchAdapter(self.entry(), runner=run, which=which_all).run({"question": "Q", "queries": ["a"]}, out, 100, clock)
        self.assertEqual(res.status, ERROR)
        res = research.FleetResearchAdapter(self.entry(), runner=lambda *a, **k: (0, "{}", ""), which=which_all).run(
            {"question": "Q", "queries": ["a"]}, out, 100, clock)
        self.assertEqual(res.status, ERROR)
        self.assertIn("run_dir", res.detail)

    def test_the_budget_is_split_across_calls_and_never_exceeded(self):
        clock = FakeClock()
        out = tempfile.mkdtemp(prefix="fa-")
        self.addCleanup(shutil.rmtree, out, True)
        run, calls = self.runner_for(clock, {"hn": [self.row("https://news.ycombinator.com/item?id=1")]}, slow=30)
        research.FleetResearchAdapter(self.entry(expand_links={"enabled": False}), runner=run, which=which_all).run(
            {"question": "Q", "queries": ["a", "b", "c"]}, out, 50, clock)
        for tool, argv, t, env in calls:
            self.assertLessEqual(t, 50)
        # after the fake clock passed the budget no further rx call was started
        self.assertLessEqual(len([c for c in calls if c[0] == "rx"]), 4)

    def test_real_process_group_is_killed_at_the_deadline(self):
        d = tempfile.mkdtemp(prefix="fa-bin-")
        self.addCleanup(shutil.rmtree, d, True)
        pids = os.path.join(d, "pids")
        for name, body in (("research-plan", 'echo \'{"run_id": "r", "run_dir": "%s/run"}\'; mkdir -p %s/run' % (d, d)),
                           ("research-validate", "echo '{}'"),
                           ("rx", 'echo $$ >> %s; exec sleep 30' % pids)):
            p = os.path.join(d, name)
            put(p, "#!/bin/sh\n%s\n" % body)
            os.chmod(p, os.stat(p).st_mode | stat.S_IEXEC)
        out = os.path.join(d, "out")
        os.makedirs(out)
        t0 = time.monotonic()
        res = research.FleetResearchAdapter(self.entry(expand_links={"enabled": False}), which=lambda n: os.path.join(d, n)).run(
            {"question": "Q", "queries": ["a"]}, out, 2.5, time.monotonic)
        self.assertLess(time.monotonic() - t0, 6.0)
        self.assertEqual(res.status, TIMEOUT)
        with open(pids) as fh:
            started = [int(x) for x in fh.read().split()]
        self.assertTrue(started)
        for pid in started:
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)


class LeaseScript(object):
    """A scripted research-lease and fleet-reserve. Every command is recorded; anything else (agent-browser, curl, a raw
    eval) is a test failure."""

    def __init__(self, clock, probe=None, report=None, port=9341, lane="general", reserved=False, lease_ok=True, open_error=None,
                 reserve_out=None, reserve_rc=0):
        self.clock, self.port, self.lane, self.reserved, self.lease_ok = clock, port, lane, reserved, lease_ok
        self.probe, self.report, self.open_error = probe, report, open_error
        self.reserve_out, self.reserve_rc = reserve_out, reserve_rc
        self.calls = []

    def __call__(self, argv, t, env=None, **kw):
        tool = os.path.basename(argv[0])
        self.calls.append((tool, list(argv[1:]), t))
        if tool == "fleet-reserve":
            if self.reserve_out is not None:
                return self.reserve_rc, self.reserve_out, ""
            return self.reserve_rc, json.dumps({"hosts": {"pro": {"reserved": self.reserved}}}), ""
        assert tool == "research-lease", "the adapter ran %s" % argv
        cmd = argv[1]
        if cmd == "acquire":
            if not self.lease_ok:
                return 1, json.dumps({"ok": False, "error": "no_free_lane"}), ""
            return 0, json.dumps({"ok": True, "lease_id": "lease123456", "port": self.port, "lane": self.lane}), ""
        if cmd == "open":
            if self.open_error:
                return 1, json.dumps({"ok": False, "error": self.open_error}), ""
            return 0, json.dumps({"ok": True, "target_id": "T1", "lease_id": argv[2], "port": self.port}), ""
        if cmd == "extract":
            name = argv[4]
            val = self.probe if name == research.PROBE_EXTRACTOR else self.report
            if val is None:
                return 1, json.dumps({"ok": False, "error": "extract_failed:unknown extractor"}), ""
            return 0, json.dumps({"ok": True, "value": json.dumps(val)}), ""
        if cmd == "release":
            return 0, json.dumps({"ok": True, "closed_targets": 1}), ""
        raise AssertionError(argv)

    def commands(self):
        return [(c[0], c[1][0]) for c in self.calls]


SIGNED_OUT = {"signed_in": False, "consent": False}
SIGNED_IN = {"signed_in": True, "consent": False}
ALLOWED_TOOLS = {("fleet-reserve", "status"), ("research-lease", "acquire"), ("research-lease", "open"), ("research-lease", "extract"),
                 ("research-lease", "release")}


class DeepResearchAdapterTests(unittest.TestCase):
    ENTRY = {"name": "gemini_deep_research", "command_timeout_seconds": 45, "prompt_max_chars": 3500}

    def adapter(self, script, clock, fetch=None):
        return research.GeminiDeepResearchAdapter(self.ENTRY, runner=script, which=which_all, sleep=None, reserve=6, fetch=fetch or FakeFetch())

    def released(self, script):
        return ("research-lease", "release") in script.commands()

    def only_the_wrapper(self, script):
        """The adapter reached a browser only through research-lease acquire/open/extract/release."""
        self.assertTrue(set(script.commands()) <= ALLOWED_TOOLS, script.commands())
        for tool, argv, _ in script.calls:
            self.assertNotIn("agent-browser", tool)
            self.assertNotIn("eval", argv)
            self.assertNotIn("connect", argv)

    def test_the_wrapper_refusing_the_host_falls_through_as_lane_host_not_allowed(self):
        clock = FakeClock()
        for err in ("open_failed:not_on_allowlist:gemini.google.com", "open_failed:nav_denied:gemini.google.com"):
            sc = LeaseScript(clock, probe=SIGNED_IN, open_error=err)
            res = self.adapter(sc, clock).run({"prompt": "p"}, "/x", 400, clock)
            self.assertEqual((res.status, res.reason), (UNAVAILABLE, "lane_host_not_allowed"), err)
            self.assertTrue(self.released(sc))  # the wrapper's release closes whatever the lease opened
            self.only_the_wrapper(sc)
            self.assertNotIn(("research-lease", "extract"), sc.commands())  # nothing after the refusal
        cfg = config()
        fl = FakeAdapter("fleet_research", clock, OK, spend=1, sources=srcs(6, 3, "f"))
        dr = self.adapter(LeaseScript(clock, open_error="open_failed:not_on_allowlist:gemini.google.com"), clock)
        out = research.run_chain(cfg, REQ, "/x", 600, pairs(cfg, dr, fl), clock=clock)
        self.assertEqual([(a["provider"], a["status"], a["reason"]) for a in out["attempts"]],
                         [("gemini_deep_research", "unavailable", "lane_host_not_allowed"), ("fleet_research", "ok", None)])

    def test_signed_out_and_consent_return_unavailable_and_release(self):
        clock = FakeClock()
        sc = LeaseScript(clock, probe=SIGNED_OUT)
        res = self.adapter(sc, clock).run({"prompt": "p"}, "/x", 400, clock)
        self.assertEqual((res.status, res.reason), (UNAVAILABLE, "signed_out"))
        self.assertTrue(self.released(sc))
        self.only_the_wrapper(sc)
        self.assertEqual(sc.commands().count(("research-lease", "extract")), 1, "only the probe ran")
        for probe in ({"signed_in": None}, {"signed_in": "yes"}, {"signed_in": 1}):
            res = self.adapter(LeaseScript(clock, probe=probe), clock).run({"prompt": "p"}, "/x", 400, clock)
            self.assertEqual((res.status, res.reason), (UNAVAILABLE, "signed_out"), probe)
        res = self.adapter(LeaseScript(clock, probe={"signed_in": True, "consent": True}), clock).run({"prompt": "p"}, "/x", 400, clock)
        self.assertEqual((res.status, res.reason), (UNAVAILABLE, "consent_required"))
        res = self.adapter(LeaseScript(clock, probe=None), clock).run({"prompt": "p"}, "/x", 400, clock)
        self.assertEqual(res.status, UNAVAILABLE)  # the probe extractor does not exist: no answer, no guess

    def test_only_lane_general_port_9341(self):
        clock = FakeClock()
        for port in (9340, 9342, 9333, 9334, 9339, 9444, 9999, 9343, 9222):
            sc = LeaseScript(clock, probe=SIGNED_IN, port=port)
            res = self.adapter(sc, clock).run({"prompt": "p"}, "/x", 400, clock)
            self.assertEqual(res.status, ERROR, port)
            self.assertNotIn(("research-lease", "open"), sc.commands(), port)
            self.assertTrue(self.released(sc))
        sc = LeaseScript(clock, probe=SIGNED_IN, lane="reddit-auth")
        self.assertEqual(self.adapter(sc, clock).run({"prompt": "p"}, "/x", 400, clock).status, ERROR)
        acquire = [c for c in LeaseScript(clock, probe=SIGNED_OUT).calls]
        sc = LeaseScript(clock, probe=SIGNED_OUT)
        self.adapter(sc, clock).run({"prompt": "p"}, "/x", 400, clock)
        acquire = [c for c in sc.calls if c[1][:1] == ["acquire"]][0]
        self.assertEqual(acquire[1][acquire[1].index("--lane") + 1], research.GEMINI_LANE)
        opened = [c for c in sc.calls if c[1][:1] == ["open"]][0]
        self.assertEqual(opened[1][2], research.GEMINI_APP_URL)
        self.assertEqual((research.GEMINI_LANE, research.GEMINI_PORT, research.GEMINI_HOST), ("general", 9341, "gemini.google.com"))

    def test_config_cannot_override_the_pinned_lane_port_or_host(self):
        for key, val in (("allowed_ports", [9340]), ("allowed_ports", [9342]), ("allowed_ports", [9333]), ("allowed_ports", [9341, 9340]),
                         ("lane", "reddit-auth"), ("lane", "x-auth"), ("app_url", "https://evil.example.com/app"),
                         ("app_url", "https://gemini.google.com.evil.com/app"), ("app_url", "https://gemini.google.com/app?x=1")):
            cfg = config()
            cfg["providers"][0][key] = val
            p = tempfile.mktemp(suffix=".json")
            put(p, json.dumps(cfg))
            self.addCleanup(os.unlink, p)
            with self.assertRaises(research.ResearchConfigError, msg="%s=%r" % (key, val)):
                research.load_config(p)
        cfg = config()  # the pinned values themselves are accepted
        cfg["providers"][0].update(lane="general", allowed_ports=[9341], app_url="https://gemini.google.com/app")
        p = tempfile.mktemp(suffix=".json")
        put(p, json.dumps(cfg))
        self.addCleanup(os.unlink, p)
        research.load_config(p)
        cfg = config()
        cfg["providers"][1]["lane"] = "general"  # lane keys on another adapter are an error too
        put(p, json.dumps(cfg))
        with self.assertRaises(research.ResearchConfigError):
            research.load_config(p)

    def test_desktop_reserve_check_fails_closed(self):
        clock = FakeClock()
        cases = [LeaseScript(clock, probe=SIGNED_IN, reserved=True),
                 LeaseScript(clock, probe=SIGNED_IN, reserve_out="unparsable garbage"),
                 LeaseScript(clock, probe=SIGNED_IN, reserve_out="", reserve_rc=0),
                 LeaseScript(clock, probe=SIGNED_IN, reserve_out='{"hosts": {}}'),
                 LeaseScript(clock, probe=SIGNED_IN, reserve_out='{"hosts": {"pro": {"reserved": false}}}', reserve_rc=2)]
        for sc in cases:
            res = self.adapter(sc, clock).run({"prompt": "p"}, "/x", 400, clock)
            self.assertEqual((res.status, res.reason), (UNAVAILABLE, "desktop_reserved"), sc.reserve_out)
            self.assertNotIn(("research-lease", "acquire"), sc.commands())  # never reached the lane
        sc = LeaseScript(clock, probe=SIGNED_IN)

        def reserve_hangs(argv, t, env=None, **kw):
            if os.path.basename(argv[0]) == "fleet-reserve":
                raise procutil.ProcTimeout("t")
            return sc(argv, t, env)
        res = research.GeminiDeepResearchAdapter(self.ENTRY, runner=reserve_hangs, which=which_all).run({"prompt": "p"}, "/x", 400, clock)
        self.assertEqual((res.status, res.reason), (UNAVAILABLE, "desktop_reserved"))

        def no_reserve_tool(name):
            return None if name == "fleet-reserve" else "/fake/bin/" + name
        res = research.GeminiDeepResearchAdapter(self.ENTRY, runner=sc, which=no_reserve_tool).run({"prompt": "p"}, "/x", 400, clock)
        self.assertEqual((res.status, res.reason), (UNAVAILABLE, "desktop_reserved"))
        self.assertNotIn(("research-lease", "acquire"), sc.commands())

    def test_lane_busy_and_wrapper_missing(self):
        clock = FakeClock()
        res = self.adapter(LeaseScript(clock, probe=SIGNED_IN, lease_ok=False), clock).run({"prompt": "p"}, "/x", 400, clock)
        self.assertEqual((res.status, res.reason), (UNAVAILABLE, "lane_unavailable"))
        a = research.GeminiDeepResearchAdapter(self.ENTRY, runner=lambda *x, **k: self.fail("ran"), which=lambda n: None)
        self.assertEqual(a.run({"prompt": "p"}, "/x", 400, clock).reason, "not_installed")

    def test_a_report_gives_candidates_only_each_fetched_and_verified(self):
        clock = FakeClock()
        links = [{"href": "https://www.theverge.com/2026/a-story", "text": "The Verge", "ctx": "Apple agreed to pay about a billion a year."},
                 {"href": "https://gemini.google.com/app", "text": "x"},
                 {"href": "https://vertexaisearch.cloud.google.com/grounding-api-redirect/ABC", "text": "r"},
                 {"href": "http://10.0.0.5/secret", "text": "internal"},
                 {"href": "https://www.theverge.com/2026/a-story#again", "text": "dup"}]
        sc = LeaseScript(clock, probe=SIGNED_IN, report={"text": "THE MODEL SAID: Apple will pay ten billion", "links": links})
        fetch = FakeFetch()
        res = self.adapter(sc, clock, fetch).run({"prompt": "p"}, "/x", 600, clock)
        self.assertEqual(res.status, OK, res.detail)
        self.only_the_wrapper(sc)
        self.assertTrue(self.released(sc))
        self.assertEqual([s["url"] for s in res.sources], ["https://www.theverge.com/2026/a-story"])
        self.assertNotIn("10.0.0.5", " ".join(fetch.calls))  # the internal address was never requested
        self.assertNotIn("vertexaisearch", " ".join(fetch.calls))
        s = res.sources[0]
        self.assertNotIn("THE MODEL SAID", s["quote"])  # report text is never a quote
        self.assertIn(research.norm_ws(s["quote"]), research.norm_ws(s["snapshot"]["text"]))
        self.assertEqual(research.validate_source(s), [])

    def test_a_command_that_times_out_is_a_timeout_and_still_releases(self):
        clock = FakeClock()
        sc = LeaseScript(clock, probe=SIGNED_OUT)

        def hanging(argv, t, env=None, **kw):
            if len(argv) > 1 and argv[1] == "open":
                raise procutil.ProcTimeout("t")
            return sc(argv, t, env)
        res = research.GeminiDeepResearchAdapter(self.ENTRY, runner=hanging, which=which_all).run({"prompt": "p"}, "/x", 400, clock)
        self.assertEqual(res.status, TIMEOUT)
        self.assertTrue(self.released(sc))

    def test_no_direct_browser_path_exists_in_the_module(self):
        with open(research.__file__.replace(".pyc", ".py")) as fh:
            code = "\n".join(l for l in fh.read().splitlines() if not l.lstrip().startswith("#"))
        for needle in ("agent-browser", "agent_browser", "JS_PROBE", "JS_SUBMIT", "Runtime.evaluate", "remote-debugging"):
            self.assertNotIn(needle, code, needle)


class StageWiring(TmpCase):
    """The real research and research_gate bodies in the runner, with fake adapters on a fake clock."""

    def setUp(self):
        TmpCase.setUp(self)
        self.clock = FakeClock()
        self.cfg_path = os.path.join(self.root, "research.json")
        self.cfg = config(cap=100.0)
        put(self.cfg_path, json.dumps(self.cfg))
        self.dr = None
        self.fl = None

    def stage_runner(self, only, dr, fl, **kw):
        cfg = research.load_config(self.cfg_path)
        return runner.Runner(self.pkg, dry_run=True, shadow=True, only=only, research_config=self.cfg_path, clock=self.clock,
                             research_adapters=lambda c: pairs(cfg, dr, fl),
                             body_overrides={"research": bodies.research, "research_gate": bodies.research_gate}, **kw)

    def go(self, dr, fl, stages=("research", "research_gate")):
        if not self._has("intake"):
            for sid in ("pick", "intake"):
                self.assertEqual(runner.Runner(self.pkg, dry_run=True, shadow=True, only=sid).run()["status"], "ok")
        return {sid: self.stage_runner(sid, dr, fl).run() for sid in stages}

    def _has(self, sid):
        try:
            return any(x["stage"] == sid for x in log_rows(self.pkg))
        except OSError:
            return False

    def adapters(self, dr_kw, fl_kw):
        return (FakeAdapter("gemini_deep_research", self.clock, **dr_kw), FakeAdapter("fleet_research", self.clock, **fl_kw))

    def test_signed_out_then_fleet_passes_gate_and_the_log_records_everything(self):
        dr, fl = self.adapters(dict(status=UNAVAILABLE, reason="signed_out", spend=2, detail="signed-in check failed"),
                               dict(status=OK, spend=30, sources=srcs(6, 3, "f")))
        res = self.go(dr, fl)
        self.assertEqual((res["research"]["status"], res["research_gate"]["status"]), ("ok", "ok"), res)
        rows = [x for x in log_rows(self.pkg) if x["stage"] == "research"]
        self.assertEqual([(x["provider"], x["status"]) for x in rows], [("gemini_deep_research", "failed"), ("fleet_research", "ok"), (None, "ok")])
        self.assertIn("unavailable:signed_out", rows[0]["reason"])
        self.assertEqual(rows[0]["extra"]["budget_seconds"], 60.0)
        summary = rows[-1]["extra"]
        self.assertEqual((summary["cap_seconds"], summary["seconds_used"], summary["partial"], summary["sources"]), (100.0, 32.0, False, 6))
        self.assertEqual([p["status"] for p in summary["providers"]], ["unavailable", "ok"])
        g = [x for x in log_rows(self.pkg) if x["stage"] == "research_gate"][-1]
        self.assertEqual(g["extra"]["sources_sha256"], research.gate_binding(self.pkg)["sources_sha256"])
        self.assertTrue(os.path.isfile(os.path.join(self.pkg, "research", "question.json")))
        self.assertFalse(os.path.lexists(os.path.join(self.pkg, "research", ".work")))

    def test_deep_research_killed_at_its_sub_budget_and_the_fallback_still_runs(self):
        dr, fl = self.adapters(dict(status=TIMEOUT, reason="timeout", spend=None), dict(status=OK, spend=10, sources=srcs(5, 3, "f")))
        res = self.go(dr, fl)
        self.assertEqual(res["research_gate"]["status"], "ok")
        self.assertEqual(dr.budgets, [60.0])
        self.assertEqual(fl.budgets, [40.0])
        rows = [x for x in log_rows(self.pkg) if x["stage"] == "research"]
        self.assertEqual(rows[0]["status"], "timeout")
        self.assertTrue(rows[-1]["extra"]["partial"])

    def test_cap_hit_partial_passes_the_gate_and_the_run_may_go_on(self):
        dr, fl = self.adapters(dict(status=TIMEOUT, reason="timeout", spend=None, sources=srcs(1, 1, "d")),
                               dict(status=TIMEOUT, reason="timeout", spend=None, sources=srcs(4, 2, "f")))
        res = self.go(dr, fl)
        self.assertEqual((res["research"]["status"], res["research_gate"]["status"]), ("ok", "ok"))
        with open(os.path.join(self.pkg, research.SOURCES_REL)) as fh:
            doc = json.load(fh)
        self.assertTrue(doc["partial"])
        self.assertEqual(doc["seconds_used"], 100.0)
        self.dry(only="strategy_brief").assert_inputs_ready("strategy_brief")

    def test_cap_hit_partial_that_fails_the_gate_stops_with_a_machine_readable_reason(self):
        dr, fl = self.adapters(dict(status=TIMEOUT, reason="timeout", spend=None), dict(status=TIMEOUT, reason="timeout", spend=None, sources=srcs(2, 1, "f")))
        res = self.go(dr, fl)
        self.assertEqual(res["research"]["status"], "ok")  # it collected and kept what it had
        self.assertEqual(res["research_gate"]["status"], "failed")
        self.assertEqual(res["research_gate"]["stages"]["research_gate"]["reason"], "research_sources_failed: too_few_domains, too_few_sources")
        g = [x for x in log_rows(self.pkg) if x["stage"] == "research_gate"][-1]
        self.assertEqual(g["extra"]["reasons"], ["too_few_domains", "too_few_sources"])
        self.assertTrue(g["extra"]["partial"])
        with self.assertRaises(runner.GateRefused):
            self.dry(only="strategy_brief").assert_inputs_ready("strategy_brief")
        full = self.dry(only="strategy_brief").run()
        self.assertEqual(full["status"], "failed")
        self.assertFalse([x for x in log_rows(self.pkg) if x["stage"] == "strategy_brief" and x["provider"]])

    def test_no_sources_at_all_fails_the_stage_with_the_provider_reasons(self):
        dr, fl = self.adapters(dict(status=UNAVAILABLE, reason="signed_out"), dict(status=ERROR, detail="rx down"))
        res = self.go(dr, fl, stages=("research",))
        self.assertEqual(res["research"]["status"], "failed")
        reason = res["research"]["stages"]["research"]["reason"]
        self.assertIn("research_no_sources", reason)
        self.assertIn("gemini_deep_research=unavailable:signed_out", reason)
        self.assertFalse(os.path.exists(os.path.join(self.pkg, research.SOURCES_REL)))

    def test_stale_gate_row_after_the_sources_file_changes_is_refused(self):
        dr, fl = self.adapters(dict(status=UNAVAILABLE, reason="signed_out"), dict(status=OK, spend=1, sources=srcs(6, 3, "f")))
        self.go(dr, fl)
        seed = self.dry(only="strategy_brief")
        seed.assert_inputs_ready("strategy_brief")
        p = os.path.join(self.pkg, research.SOURCES_REL)
        with open(p) as fh:
            doc = json.load(fh)
        doc["sources"][0]["title"] = "retitled after the gate"
        put(p, json.dumps(doc))
        with self.assertRaises(runner.GateRefused) as cm:
            seed.assert_inputs_ready("write_v1")
        self.assertIn("research_sources gate", str(cm.exception))
        self.assertEqual(self.dry(only="write_v1").run()["status"], "failed")
        self.assertEqual(self.stage_runner("research_gate", dr, fl).run()["status"], "ok")  # re-gating binds the new hash
        seed.assert_inputs_ready("write_v1")
        # a source slipped in without a stored snapshot fails the gate
        doc["sources"].append(dict(srcs(1, 1, "z")[0], id="S7"))
        put(p, json.dumps(doc))
        self.assertEqual(self.stage_runner("research_gate", dr, fl).run()["status"], "failed")
        self.assertIn("snapshot_unreadable", [x for x in log_rows(self.pkg) if x["stage"] == "research_gate"][-1]["extra"]["reasons"])
        with self.assertRaises(runner.GateRefused):
            seed.assert_inputs_ready("write_v1")

    def test_a_snapshot_edited_after_the_gate_is_refused(self):
        dr, fl = self.adapters(dict(status=UNAVAILABLE, reason="signed_out"), dict(status=OK, spend=1, sources=srcs(6, 3, "f")))
        self.go(dr, fl)
        seed = self.dry(only="strategy_brief")
        seed.assert_inputs_ready("strategy_brief")
        with open(os.path.join(self.pkg, research.SOURCES_REL)) as fh:
            snap = json.load(fh)["sources"][0]["snapshot"]
        with open(os.path.join(self.pkg, snap["file"]), "a") as fh:
            fh.write("a forged paragraph added to the stored page\n")
        with self.assertRaises(runner.GateRefused):
            seed.assert_inputs_ready("strategy_brief")
        rep = research.gate_package(self.pkg, research.load_config(self.cfg_path))
        self.assertIn("snapshot_hash_mismatch", rep["reasons"])

    def test_a_report_edited_to_look_ok_does_not_pass(self):
        dr, fl = self.adapters(dict(status=UNAVAILABLE, reason="signed_out"), dict(status=OK, spend=1, sources=srcs(2, 1, "f")))
        self.go(dr, fl)
        gp = os.path.join(self.pkg, research.GATE_REL)
        with open(gp) as fh:
            rep = json.load(fh)
        self.assertFalse(rep["ok"])
        rep["ok"] = True
        put(gp, json.dumps(rep))
        with self.assertRaises(runner.GateRefused):
            self.dry(only="strategy_brief").assert_inputs_ready("strategy_brief")

    def test_resume_skips_research_and_gate_when_nothing_changed_and_regates_after_an_edit(self):
        dr, fl = self.adapters(dict(status=UNAVAILABLE, reason="signed_out"), dict(status=OK, spend=1, sources=srcs(6, 3, "f")))
        self.go(dr, fl)
        n = len(log_rows(self.pkg))
        calls_before = (len(dr.budgets), len(fl.budgets))
        for sid in ("research", "research_gate"):
            self.assertEqual(self.stage_runner(sid, dr, fl, resume=True).run()["status"], "ok")
        new = log_rows(self.pkg)[n:]
        self.assertEqual([(x["stage"], x["status"]) for x in new], [("research", "skipped_resume"), ("research_gate", "skipped_resume")])
        self.assertEqual((len(dr.budgets), len(fl.budgets)), calls_before)  # no provider was called again
        self.assertEqual(new[1]["extra"]["sources_sha256"], research.gate_binding(self.pkg)["sources_sha256"])
        self.dry(only="strategy_brief").assert_inputs_ready("strategy_brief")
        p = os.path.join(self.pkg, research.SOURCES_REL)
        with open(p) as fh:
            doc = json.load(fh)
        doc["sources"][0]["title"] = "edited"
        put(p, json.dumps(doc))
        self.assertEqual(self.stage_runner("research_gate", dr, fl, resume=True).run()["status"], "ok")
        self.assertEqual(log_rows(self.pkg)[-1]["status"], "ok")  # not skipped: the input hash covers the sources file

    def test_dry_run_default_graph_passes_through_both_gates(self):
        self.assertEqual(self.dry().run()["status"], "ok")
        rep = research.gate_package(self.pkg, research.load_config(), allow_dry=True)  # a dry-run package
        self.assertTrue(rep["ok"], rep)


class CitedSources(TmpCase):
    ALLOWED = "https://dry0-example.com/item/0"

    def article(self, *links):
        return LONG + "\n" + "\n".join("See [source](%s) for that claim." % u for u in links) + "\n"

    def write(self, text, **kw):
        seed_inputs(self.pkg)
        return self.dry(only="write_v1", fake_texts={"write_v1": text}, **kw).run()

    def test_a_draft_that_cites_only_gated_sources_and_the_video_page_passes(self):
        res = self.write(self.article(self.ALLOWED, "https://www.youtube.com/watch?v=FAKEVIDEO01", "https://dry1-example.com/item/1/"))
        self.assertEqual(res["status"], "ok", res)
        with open(os.path.join(self.pkg, "evals", "sources-cited.json")) as fh:
            rep = json.load(fh)
        self.assertTrue(rep["ok"])
        self.assertEqual(rep["sourcesSha256"], research.gate_binding(self.pkg)["sources_sha256"])
        self.assertTrue(os.path.isfile(os.path.join(self.pkg, "article-v1.md")))

    def test_an_invented_source_fails_write_v1_and_no_article_is_written(self):
        res = self.write(self.article(self.ALLOWED, "https://invented.example.com/report-2026"))
        self.assertEqual(res["status"], "failed")
        row = [x for x in log_rows(self.pkg) if x["stage"] == "write_v1"][-1]
        self.assertTrue(row["reason"].startswith("invented_sources: 1 link(s)"), row["reason"])
        self.assertIn("invented.example.com", row["reason"])
        self.assertFalse(os.path.exists(os.path.join(self.pkg, "article-v1.md")))
        self.assertTrue(os.path.exists(os.path.join(self.pkg, "evals", "write-v1-rejected.md")))
        with open(os.path.join(self.pkg, "evals", "sources-cited.json")) as fh:
            self.assertEqual(json.load(fh)["added_links"][0]["url"], "https://invented.example.com/report-2026")

    def test_bare_urls_and_links_hidden_in_comments_are_judged_like_the_links_gate(self):
        res = self.write(LONG + "\nAlso see https://bare.example.org/page here.\n<!-- https://hidden.example.net/x -->\n")
        self.assertEqual(res["status"], "failed")
        row = [x for x in log_rows(self.pkg) if x["stage"] == "write_v1"][-1]
        self.assertIn("bare.example.org", row["reason"])
        self.assertNotIn("hidden.example.net", row["reason"])  # comments count on neither side, same as links_retained

    def test_a_url_with_a_changed_path_case_is_an_invented_source(self):
        res = self.write(self.article("https://dry0-example.com/ITEM/0"))
        self.assertEqual(res["status"], "failed")

    def test_the_writer_prompt_lists_the_gated_sources_only(self):
        seen = []
        orig = bodies.fill

        def spy(template, **vals):
            if "sources" in vals:
                seen.append(vals["sources"])
            return orig(template, **vals)
        seed_inputs(self.pkg)
        from unittest import mock
        with mock.patch.object(bodies, "fill", spy):
            self.dry(only="write_v1", fake_texts={"write_v1": self.article(self.ALLOWED)}).run()
        self.assertTrue(seen and "[S1] https://dry0-example.com/item/0" in seen[0])
        self.assertNotIn("invented", seen[0])


class OnlyGatedSourcesAreLinkable(TmpCase):
    """M3: the allowed link set is the accepted entries of the gated sources file, bound to its hash, and nothing else in the
    package: not the rejected list, not research/* notes, not the claim ledger, not the brief."""
    GOOD = "https://dry0-example.com/item/0"
    REJECTED = "https://www.google.com/search?q=evil"
    LEDGER_ONLY = "https://invented.example.org/made-up"

    def article(self, *links):
        return LONG + "\n" + "\n".join("See [source](%s) for that claim." % u for u in links) + "\n"

    def put_rel(self, rel, text):
        path = os.path.join(self.pkg, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        put(path, text)

    def seeded(self):
        seed_inputs(self.pkg)
        self.put_rel("research/fleet-runs/r/ledger.jsonl", json.dumps({"url": "https://ledgerrow.example.net/x"}) + "\n")
        put(os.path.join(self.pkg, "evals", "research-rejected.json"), json.dumps({"rejected": [{"url": self.REJECTED, "reasons": ["search_result_url"]},
                                                                                                   {"url": "https://bit.ly/abc", "reasons": ["redirect_url"]}]}))
        put(os.path.join(self.pkg, "claim-ledger.yaml"), "- id: c1\n  support: %s\n" % self.LEDGER_ONLY)
        put(os.path.join(self.pkg, "brief.yaml"), "sources: %s\n" % self.LEDGER_ONLY)
        put(os.path.join(self.pkg, "research", "notes.md"), "see %s and %s\n" % (self.REJECTED, self.LEDGER_ONLY))

    def test_allowed_urls_are_the_gated_entries_and_the_video_page_only(self):
        self.seeded()
        allowed = research.allowed_source_urls(self.pkg)
        self.assertIn(self.GOOD, allowed)
        self.assertIn("https://www.youtube.com/watch?v=FAKEVIDEO01", allowed)
        for url in (self.REJECTED, self.LEDGER_ONLY, "https://bit.ly/abc", "https://ledgerrow.example.net/x"):
            self.assertNotIn(url, allowed)
        from article_orchestrator import rounds
        urls, strict = rounds.link_allowlist(self.pkg)
        self.assertTrue(strict)
        self.assertEqual(urls, allowed)
        self.assertIn(self.LEDGER_ONLY, rounds.legacy_source_urls(self.pkg))  # what the old, looser list would have allowed

    def test_the_allowed_set_is_bound_to_the_gate_and_the_file_hash(self):
        self.seeded()
        self.assertIn(self.GOOD, research.allowed_source_urls(self.pkg))
        p = os.path.join(self.pkg, research.SOURCES_REL)
        with open(p) as fh:
            doc = json.load(fh)
        doc["sources"].append(dict(doc["sources"][0], id="S99", url="https://slipped-in.example.net/x"))
        put(p, json.dumps(doc))
        allowed = research.allowed_source_urls(self.pkg)  # the file no longer matches its gate report: nothing is a source
        self.assertNotIn("https://slipped-in.example.net/x", allowed)
        self.assertNotIn(self.GOOD, allowed)
        self.assertEqual(allowed, ["https://www.youtube.com/watch?v=FAKEVIDEO01"])

    def test_write_v1_rejects_a_rejected_list_url_and_a_ledger_only_url(self):
        for bad in (self.REJECTED, self.LEDGER_ONLY, "https://bit.ly/abc"):
            self.setUp()
            self.seeded()
            res = self.dry(only="write_v1", fake_texts={"write_v1": self.article(self.GOOD, bad)}).run()
            self.assertEqual(res["status"], "failed", bad)
            row = [x for x in log_rows(self.pkg) if x["stage"] == "write_v1"][-1]
            self.assertIn("invented_sources", row["reason"])
            self.assertIn(bad.split("?")[0], row["reason"])
            self.assertFalse(os.path.exists(os.path.join(self.pkg, "article-v1.md")))

    def test_gate_fix_that_adds_a_link_is_rejected_and_the_article_is_kept(self):
        self.seeded()
        fail = LONG + "[[FAIL]]\n"
        r = self.dry(fake_texts={"write_v1": fail, "gate_fix": self.article(self.LEDGER_ONLY)})
        summary = r.run()
        self.assertEqual(summary["status"], "failed", summary)
        row = [x for x in log_rows(self.pkg) if x["stage"] == "gate_fix"][-1]
        self.assertTrue(row["reason"].startswith("invented_sources: gate_fix added 1 link(s)"), row["reason"])
        with open(os.path.join(self.pkg, "article-v1.md")) as fh:
            self.assertNotIn("invented.example.org", fh.read())  # the in-place article was not overwritten
        self.assertTrue(os.path.exists(os.path.join(self.pkg, "evals", "gate-fix", "1-rejected.md")))
        with open(os.path.join(self.pkg, "evals", "sources-cited-gate_fix.json")) as fh:
            self.assertEqual(json.load(fh)["added_links"][0]["url"], self.LEDGER_ONLY)

    def test_gate_fix_that_keeps_only_gated_links_passes(self):
        self.seeded()
        fail = self.article(self.GOOD) + "[[FAIL]]\n"
        r = self.dry(fake_texts={"write_v1": fail})
        self.assertEqual(r.run()["status"], "ok")
        self.assertTrue(os.path.exists(os.path.join(self.pkg, "evals", "sources-cited-gate_fix.json")))

    def test_the_package_gate_catches_a_link_in_the_final_draft_whatever_put_it_there(self):
        from article_orchestrator import bodies as b
        self.seeded()
        with open(os.path.join(self.pkg, "article-v1.md"), "w") as fh:
            fh.write(self.article(self.GOOD, self.REJECTED))
        ctx = type("C", (), {})()
        ctx.pkg = self.pkg
        ctx.path = lambda rel: os.path.join(self.pkg, rel)
        ctx.runner = type("R", (), {"stages": {}, "log_path": "x"})()
        res = b.package_gate(ctx)
        self.assertIs(res["ok"], False)
        self.assertIn("invented_sources", res["reason"])
        self.assertIn("google.com/search", res["reason"])


class Config(unittest.TestCase):
    def test_shipped_config_is_valid_and_ships_deep_research_disabled(self):
        cfg = research.load_config()
        self.assertEqual([p["name"] for p in cfg["providers"]], ["gemini_deep_research", "fleet_research", "web_discovery"])
        gem = cfg["providers"][0]
        self.assertIs(gem["enabled"], False)  # shipped disabled: the wrapper's allowlist excludes gemini.google.com
        self.assertEqual(gem["disabled_reason"], "lease_allowlist_excludes_gemini_owner_decision_pending")
        self.assertTrue(gem["reenable_after"])
        for pinned in ("lane", "allowed_ports", "app_url"):
            self.assertNotIn(pinned, gem)  # pinned in code, not config
        self.assertEqual(cfg["gate"], {"min_sources": 20, "min_domains": 8, "min_quote_chars": 80, "min_quote_words": 12,
                                       "max_route_output_share": 0.5})  # default minimums unchanged
        shares = [p.get("share") for p in cfg["providers"]]
        self.assertEqual(shares[1], 0.4)
        self.assertGreaterEqual(cfg["gate"]["min_sources"], 20)
        # the stage timeout leaves the cap plus a margin
        st = runner.load_graph()["stages"]["research"]
        self.assertGreaterEqual(st["timeout_s"], cfg["research_cap_seconds"] + 30)
        self.assertEqual([e["name"] for e, _ in research.build_adapters(cfg)], ["gemini_deep_research", "fleet_research", "web_discovery"])

    def test_bad_config_is_rejected(self):
        for mutate in (lambda c: c.update(research_cap_seconds=0), lambda c: c["gate"].update(min_sources=0),
                       lambda c: c["providers"][0].update(share=1.5),
                       lambda c: c["providers"][0].update(enabled=False),
                       lambda c: c["providers"].append(dict(c["providers"][0]))):
            cfg = config()
            mutate(cfg)
            p = tempfile.mktemp(suffix=".json")
            put(p, json.dumps(cfg))
            self.addCleanup(os.unlink, p)
            with self.assertRaises(research.ResearchConfigError):
                research.load_config(p)

    def test_child_env_never_carries_api_keys(self):
        from unittest import mock
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "x", "GEMINI_API_KEY": "y", "HOME": "/h", "PATH": "/bin"}):
            env = research.base_env({"RESEARCH_RUNS_DIR": "/r", "GEMINI_API_KEY": "z"})
        self.assertNotIn("ANTHROPIC_API_KEY", env)
        self.assertNotIn("GEMINI_API_KEY", env)
        self.assertEqual(env["RESEARCH_RUNS_DIR"], "/r")


if __name__ == "__main__":
    unittest.main()
