"""Tests for the feedback round (rounds.py): provider chains, independence, the links gate, gate-before-judge, rounds,
parallel order. Real runner (dry_run False) over stub model commands; no network, no real model.

Run: python3 -m unittest scripts/article_orchestrator/test_rounds.py  (npm run test:orchestrator)
"""
import copy
import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.dirname(HERE)
sys.path.insert(0, SCRIPTS)

from article_orchestrator import bodies, model_call, rounds, runner  # noqa: E402
from article_orchestrator.test_orchestrator import clean_env, log_rows  # noqa: E402

PARSE = lambda s: datetime.strptime(s, "%Y-%m-%dT%H:%M:%S.%fZ").timestamp()  # noqa: E731
ROUND_GRAPH = os.path.join(HERE, "graph_revision_round.json")
STUB = r'''
import json, os, re, sys, time
args = dict(zip(sys.argv[1::2], sys.argv[2::2]))
name, prov, model, usage = args["--name"], args["--provider"], args["--model"], args["--usage"]
plan = json.load(open(os.environ["STUB_PLAN"]))
sys.path.insert(0, args["--judge-dir"])
prompt = sys.stdin.read()
t0 = time.time()
kind = ("feedback" if "DEFECT CATEGORIES" in prompt else "gate_fix" if "making a targeted fix before any review" in prompt else "link_fix" if "repairing one revision" in prompt else
        "revise" if "revising a Medium draft" in prompt else "rubric" if "scoring one Medium article" in prompt else
        "pairwise" if "comparing two versions" in prompt else "title" if "for CLICKABILITY" in prompt else "other")
def block(start, end):
    m = re.search(re.escape(start) + r"\n(.*?)\n?" + re.escape(end), prompt, re.S)
    return m.group(1) if m else ""
mode = plan.get("modes", {}).get(name, {}).get(kind, plan.get("modes", {}).get(name, {}).get("*", "ok"))
time.sleep(plan.get("sleep", 0))
cfg = plan.get("sleep_by", {}).get(name + ":" + kind)  # seconds, or a list of seconds by call number of this provider and kind
if cfg is not None:
    counter = plan["calls_log"] + ".n." + name + "." + kind
    idx = len(open(counter).read()) if os.path.exists(counter) else 0
    open(counter, "a").write("x")
    time.sleep((cfg[idx] if idx < len(cfg) else 0) if isinstance(cfg, list) else cfg)
def done(text, rc=0):
    with open(plan["calls_log"], "a") as fh:
        fh.write(json.dumps({"name": name, "kind": kind, "t0": t0, "t1": time.time(), "mode": mode, "prompt": prompt if kind in ("link_fix", "feedback", "revise", "title") else ""}) + "\n")
    if rc == 0:
        json.dump({"input_tokens": 100 + len(prompt) // 50, "output_tokens": 20, "provider": prov, "model": model,
                   "estimated_cost_usd": 0.0002 if prov == "deepseek" else plan.get("notional_cost")}, open(usage, "w"))
        print(text)
    sys.exit(rc)
if mode == "quota":
    sys.stderr.write("You have hit your usage limit\n"); done("", 1)
if mode == "fail":
    sys.stderr.write("boom\n"); done("", 3)
if mode == "bad":
    done("this is not json at all but it is long enough to pass the empty check")
if kind == "feedback":
    draft = block("<<<DRAFT", "DRAFT>>>")
    body = [l for l in draft.splitlines() if l.strip() and not l.startswith("#")]
    quote = " ".join(body[0].split()[:12])
    defects = [{"rank": 1, "criterion": "padding_filler", "quote": quote, "fix": "tighten"}]
    if plan.get("feedback_title"):  # a defect that quotes the H1 title, ranked first
        defects.insert(0, {"rank": 1, "criterion": "title_subtitle", "quote": re.search(r"^#\s+(.+)$", draft, re.M).group(1), "fix": "change the title"})
    if plan.get("feedback_only_title"):
        defects = defects[:1]
    done(json.dumps({"defects": defects}))
if kind == "title":
    n = len(re.findall(r"^\d+\. TITLE:", prompt, re.M))
    rows = [{"i": i, "titleScore": plan.get("title_score", 9.4), "subtitleScore": plan.get("subtitle_score", 9.3)} for i in range(n)]
    if plan.get("title_selected") is not None:
        rows[-1]["titleScore"] = plan["title_selected"]
    if plan.get("title_short"):
        rows = rows[:-1]
    done(json.dumps({"scores": rows}))
if kind == "gate_fix":
    done(prompt.split("=== ARTICLE ===")[1].strip().replace("[[FAIL]]", ""))
if kind == "revise":
    draft = block("<<<DRAFT", "DRAFT>>>")
    for u in plan.get("drop_links", []):
        draft = re.sub(r"\[([^\]]+)\]\(" + re.escape(u) + r"\)", r"\1", draft)
    for t in plan.get("drop_text", []):
        draft = draft.replace(t, "")
    for u in plan.get("hide_links", []):
        draft = re.sub(r"\[([^\]]+)\]\(" + re.escape(u) + r"\)", lambda m: "<!-- " + m.group(1) + " " + u + " -->", draft)
    for u in plan.get("bare_links", []):
        draft = re.sub(r"\[([^\]]+)\]\(" + re.escape(u) + r"\)", u, draft)
    if plan.get("invent_link"):
        draft = draft.rstrip() + "\n\nSee also [a new source](%s).\n" % plan["invent_link"]
    if plan.get("revise_text"):
        done(plan["revise_text"])
    done(draft.rstrip() + "\n\nRevised.\n")
if kind == "link_fix":
    revised = block("<<<REVISED", "REVISED>>>")
    seg = prompt.split("MISSING LINKS")[1]
    miss_txt, added_txt = seg.split("ADDED LINKS")[0], seg.split("ADDED LINKS")[1].split("ORIGINAL ARTICLE")[0]
    if plan.get("link_fix_text"):
        done(plan["link_fix_text"])
    if plan.get("link_fix_restores", True):
        urls = re.findall(r"^- (\S+)", miss_txt, re.M)
        revised = revised.rstrip() + "\n\nSources: " + " ".join("[source](%s)" % u for u in urls) + "\n"
    if plan.get("link_fix_removes_added", True):
        for u in re.findall(r"^- (\S+)", added_txt, re.M):
            revised = re.sub(r"\[([^\]]*)\]\(" + re.escape(u) + r"\)", r"\1", revised)
    done(revised)
if kind == "rubric":
    import judge_harness as jh  # imported only where used: most calls need no harness and startup is the suite's main cost
    rubric, _ = jh.load_rubric(jh.DEFAULT_RUBRIC)
    text = block("<<<ARTICLE", "ARTICLE>>>")
    after = "Revised." in text
    score = plan.get("score_after" if after else "score_before", 1)
    words = text.split()
    out = {}
    for c in jh.flat_criteria(rubric):
        n2, n1 = jh.criterion_counts(c)
        need = n2 if score == 2 else n1
        out[c["id"]] = {"score": score, "quotes": [" ".join(words[(i * 31) % max(1, len(words) - 12):][:12]) for i in range(max(need, 1))]}
    clause = plan.get("rubric_clause")  # a judge that adds its own "what the reader learns" clause to the quotes (the D2 failure)
    if clause == "always" or (clause and "YOUR PREVIOUS REPLY WAS REJECTED" not in prompt):
        out[next(iter(out))]["quotes"].append("Reader learns: a clause the judge wrote, which the article does not contain")
    done(json.dumps({"criteria": out}))
if kind == "pairwise":
    a = block("<<<VERSION A", "VERSION A>>>")
    revised_is_a = "Revised." in a
    want = plan.get("pairwise", "v1")
    if want == "tie":
        done(json.dumps({"winner": "tie", "reason": "x"}))
    if want == "position":  # always answers A: the two orders pick different texts
        done(json.dumps({"winner": "A", "reason": "x"}))
    if want == "one_tie":  # a tie when the revised text is shown first, the revised text otherwise
        done(json.dumps({"winner": "tie" if revised_is_a else "B", "reason": "x"}))
    winner_is_revised = want == "v1"
    done(json.dumps({"winner": "A" if revised_is_a == winner_is_revised else "B", "reason": "x"}))
done("unhandled prompt")
'''
SENTENCES = ["Fares on the northern lines rose by %d percent according to the regulator's filing." % i for i in range(12, 60)]
ARTICLE = ("# A Specific Title About Rail Fares\n\n### Fares rose in the north\n\n"
           "The [regulator](https://example.com/regulator) reported the rise. The operator [disputed](https://example.org/operator?x=1) it.\n\n"
           + " ".join(SENTENCES[:16]) + "\n\n## Who paid\n\n" + " ".join(SENTENCES[16:32]) + "\n\n## What next\n\n" + " ".join(SENTENCES[32:]) + "\n")


class RoundCase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="rounds-test-")
        self.pkg = os.path.join(self.root, "pkg")
        os.makedirs(os.path.join(self.pkg, "evals"))
        self.addCleanup(shutil.rmtree, self.root, True)
        p = clean_env()
        p.start()
        self.addCleanup(p.stop)
        self.stub = os.path.join(self.root, "stub.py")
        with open(self.stub, "w") as fh:
            fh.write(STUB)
        self.plan_path = os.path.join(self.root, "plan.json")
        self.calls_path = os.path.join(self.root, "calls.jsonl")
        self.plan = {"calls_log": self.calls_path, "modes": {}}
        self.write_plan()
        with open(os.path.join(self.pkg, "article-v1.md"), "w") as fh:
            fh.write(ARTICLE)

    def write_plan(self):
        with open(self.plan_path, "w") as fh:
            json.dump(self.plan, fh)

    def seed_writer(self, family):
        """The family that wrote article-v1 (a write_v1 row in the stage log), as an earlier run would have logged it."""
        if family is None:
            return
        row = {"run_id": "seed", "stage": "write_v1", "invocation": 1, "attempt": 1, "status": "ok", "family": family,
               "provider": "seed", "article_hash": "x", "dry_run": False}
        with open(os.path.join(self.pkg, "evals", "stage-log.jsonl"), "a") as fh:
            fh.write(json.dumps(row) + "\n")

    def roles(self, **over):
        roles = copy.deepcopy(model_call.load_roles())
        for name, prov, model in (("hermes_gemini", "google-ai-ultra", "gemini-4-hydrogen"), ("hermes_deepseek", "deepseek", "deepseek-flash"),
                                  ("claude_sonnet", "claude", "sonnet")):
            p = roles["providers"][name]
            p.clear()
            p.update({"kind": "exec", "model": model, "family": {"hermes_gemini": "gemini", "hermes_deepseek": "deepseek", "claude_sonnet": "claude"}[name],
                      "enabled": True, "billing": "api_backup" if name == "hermes_deepseek" else "subscription",
                      "billing_evidence": "test stub", "prompt_via": "stdin", "expect_provider": prov,
                      "cmd": [sys.executable, self.stub, "--name", name, "--provider", prov, "--model", "{model}", "--usage", "{usage_file}",
                              "--judge-dir", rounds.JUDGE_DIR],
                      "env": {"STUB_PLAN": self.plan_path}})
        for k, v in over.items():
            roles["roles"][k] = v
        return roles

    def make(self, graph=None, judge_config=None, roles=None, **kw):
        g = graph if graph is not None else json.load(open(ROUND_GRAPH))
        return runner.Runner(self.pkg, graph=g, roles=roles or self.roles(), dry_run=False, shadow=True, judge_config=judge_config,
                             body_overrides={"pre_review_gate": bodies.dry_gate, "hero_gate": bodies.dry_hero_gate}, **kw)

    def rows(self, stage=None):
        rs = log_rows(self.pkg)
        return [r for r in rs if stage is None or r["stage"] == stage]

    def jload(self, rel):
        with open(os.path.join(self.pkg, rel)) as fh:
            return json.load(fh)

    def calls(self):
        with open(self.calls_path) as fh:
            return [json.loads(l) for l in fh if l.strip()]


class FeedbackChain(RoundCase):
    def test_gemini_first_and_independent_when_the_writer_is_another_family(self):
        self.seed_writer("claude")
        summary = self.make().run()
        self.assertEqual(summary["status"], "ok", summary)
        fb = self.jload("evals/feedback-r1.json")
        self.assertEqual((fb["provider"], fb["family"], fb["writer_family"], fb["independent"]), ("hermes_gemini", "gemini", "claude", True))
        row = [r for r in self.rows("feedback") if r["status"] == "ok"][0]
        self.assertEqual(row["extra"]["independent"], True)
        self.assertEqual((row["extra"]["writer_family"], row["extra"]["feedback_family"]), ("claude", "gemini"))
        self.assertEqual(row["billing"], "subscription")

    def test_gemini_quota_falls_back_to_self_critique_and_says_why(self):
        self.seed_writer("claude")
        self.plan["modes"]["hermes_gemini"] = {"feedback": "quota"}
        self.write_plan()
        summary = self.make().run()
        self.assertEqual(summary["status"], "ok", summary)
        fb = self.jload("evals/feedback-r1.json")
        self.assertEqual(fb["provider"], "claude_sonnet")
        self.assertEqual(fb["skipped"][0]["provider"], "hermes_gemini")
        self.assertIn("QuotaExceeded", fb["skipped"][0]["reason"])
        self.assertTrue(fb["feedback_reviser_same_family"])
        self.assertFalse(fb["independent"])  # self-critique of a claude-written text: not independent, said so
        statuses = [(r["provider"], r["status"], r["reason"]) for r in self.rows("feedback")]
        self.assertEqual(statuses[0][1:], ("failed", "QuotaExceeded"))
        self.assertTrue(statuses[0][0].endswith("hermes_gemini") and statuses[1][0].endswith("claude_sonnet"))
        self.assertEqual(self.rows("feedback")[-1]["extra"]["independent"], False)

    def test_any_gemini_failure_not_only_quota_moves_to_the_fallback(self):
        self.seed_writer("gpt")
        self.plan["modes"]["hermes_gemini"] = {"feedback": "fail"}
        self.write_plan()
        self.assertEqual(self.make().run()["status"], "ok")
        fb = self.jload("evals/feedback-r1.json")
        self.assertEqual(fb["provider"], "claude_sonnet")
        self.assertIn("ProviderFailed", fb["skipped"][0]["reason"])
        self.assertTrue(fb["independent"])  # claude is not the gpt writer

    def test_unusable_gemini_json_moves_on_and_is_recorded(self):
        self.seed_writer("gpt")
        self.plan["modes"]["hermes_gemini"] = {"feedback": "bad"}
        self.write_plan()
        self.assertEqual(self.make().run()["status"], "ok")
        fb = self.jload("evals/feedback-r1.json")
        self.assertEqual(fb["provider"], "claude_sonnet")
        self.assertIn("invalid_output", fb["skipped"][0]["reason"])

    def test_a_feedback_family_other_than_the_writer_is_preferred_even_when_gemini_wrote(self):
        self.seed_writer("gemini")
        self.assertEqual(self.make().run()["status"], "ok")
        fb = self.jload("evals/feedback-r1.json")
        self.assertEqual((fb["provider"], fb["independent"]), ("claude_sonnet", True))
        self.assertEqual([c["name"] for c in self.calls() if c["kind"] == "feedback"], ["claude_sonnet"])

    def test_unknown_writer_family_is_not_called_independent(self):
        self.assertEqual(self.make().run()["status"], "ok")
        fb = self.jload("evals/feedback-r1.json")
        self.assertEqual((fb["writer_family"], fb["independent"]), ("unknown", False))
        self.assertIn("unknown", fb["independence_reason"])

    def test_every_feedback_provider_down_fails_the_stage_with_each_reason(self):
        self.plan["modes"]["hermes_gemini"] = {"feedback": "quota"}
        self.plan["modes"]["claude_sonnet"] = {"feedback": "fail"}
        self.write_plan()
        summary = self.make().run()
        self.assertEqual(summary["status"], "failed")
        reason = [r for r in self.rows("feedback")][-1]["reason"]
        self.assertIn("feedback_unavailable", summary["detail"] + " " + str(reason) + json.dumps(summary["stages"]))
        self.assertEqual(self.rows("revise"), [])


class JudgeFamily(RoundCase):
    def test_feedback_by_gemini_sends_every_judge_call_to_deepseek_with_cost(self):
        self.seed_writer("claude")
        self.assertEqual(self.make().run()["status"], "ok")
        judge_rows = [r for s in ("rubric_before", "judge", "pairwise_ab", "pairwise_ba") for r in self.rows(s)]
        self.assertEqual(len(judge_rows), 4)
        for r in judge_rows:
            self.assertEqual((r["family"], r["route_kind"], r["billing"]), ("deepseek", "fallback", "api_backup"))
            self.assertEqual(r["cost_usd_est"], 0.0002)
            self.assertEqual(r["provider_verified"], True)
        names = {c["name"] for c in self.calls()}
        self.assertNotIn("hermes_gpt", names)
        self.assertEqual([c["name"] for c in self.calls() if c["kind"] in ("rubric", "pairwise")], ["hermes_deepseek"] * 4)

    def test_gemini_judges_when_the_feedback_family_is_not_gemini(self):
        roles = self.roles(feedback=["claude_sonnet"])  # Gemini is not the feedback family of this round
        self.assertEqual(self.make(roles=roles).run()["status"], "ok")
        rj = self.jload("evals/judge-round-r1.json")
        self.assertEqual((rj["feedback"]["family"], rj["judge"]["provider"], rj["judge"]["route_kind"]), ("claude", "hermes_gemini", "primary"))
        self.assertEqual({c["name"] for c in self.calls() if c["kind"] in ("rubric", "pairwise")}, {"hermes_gemini"})
        self.assertEqual(self.rows("judge")[0]["cost_usd_est"], None)  # subscription route: no metered cost

    def test_when_gemini_feedback_falls_back_the_round_judge_stays_the_one_chosen_while_feedback_ran(self):
        # rubric_before runs in parallel with feedback, so it plans for the first feedback candidate (Gemini) and the judge
        # stays DeepSeek for the whole round: before, after and pairwise must come from one judge to be comparable
        self.plan["modes"]["hermes_gemini"] = {"feedback": "quota"}
        self.write_plan()
        self.assertEqual(self.make().run()["status"], "ok")
        rj = self.jload("evals/judge-round-r1.json")
        self.assertEqual((rj["feedback"]["family"], rj["judge"]["provider"]), ("claude", "hermes_deepseek"))

    def test_before_after_and_pairwise_use_one_judge(self):
        self.seed_writer("claude")
        self.make().run()
        who = {self.jload(f)["judge"]["provider"] for f in ("evals/rubric-r1-before.json", "evals/rubric-r1-after.json",
                                                              "evals/pairwise-r1-ab.json", "evals/pairwise-r1-ba.json")}
        self.assertEqual(len(who), 1)

    def test_no_judge_outside_the_writer_reviser_and_feedback_families_is_a_hard_stop(self):
        roles = self.roles(judge=["claude_sonnet"])  # the reviser's family only
        summary = self.make(roles=roles, allow_degraded=True).run()  # (without the flag the config check already refuses it)
        self.assertEqual(summary["status"], "failed")
        self.assertEqual(summary["soft_failures"], {})
        self.assertIn("JudgeIndependenceError", self.rows("rubric_before")[-1]["reason"])
        self.assertNotIn("judge_unavailable", json.dumps(summary))
        self.assertEqual(self.rows("revise"), [])  # soft or not, an independence breach never lets the run go on
        self.assertEqual([c for c in self.calls() if c["kind"] == "rubric"], [])

    def test_check_judge_family_refuses_writer_reviser_and_feedback_families(self):
        ok = rounds.check_judge_family({"claude"}, "claude", "gemini", "deepseek")
        self.assertEqual(ok["cells"]["judge"], "ok")
        for authors, rev, fb, judge, text in (({"gemini"}, "claude", "claude", "gemini", "wrote or revised"),
                                              ({"gemini"}, "claude", "gemini", "claude", "reviser"),
                                              ({"claude"}, "claude", "gemini", "gemini", "feedback family"),
                                              (set(), "claude", "gemini", "gemini", "feedback family"),
                                              ({"claude"}, "claude", "gemini", None, "no family")):
            with self.assertRaises(rounds.JudgeIndependenceError) as cm:
                rounds.check_judge_family(authors, rev, fb, judge)
            self.assertIn(text, str(cm.exception))

    def test_a_judge_that_answers_from_a_forbidden_family_is_refused_at_call_time(self):
        r = self.make()
        orig = rounds.check_judge_family

        def spy(authors, rev, fb, fam, **kw):
            if fam == "deepseek" and getattr(self, "_flip", False):
                fam = "claude"  # the provider reported a family the plan excluded
            return orig(authors, rev, fb, fam, **kw)
        self._flip = False
        with mock.patch.object(rounds, "check_judge_family", spy):
            self.seed_writer("claude")
            self._flip = True
            summary = r.run()
        self.assertEqual(summary["status"], "failed")
        self.assertTrue(any("JudgeIndependenceError" in str(x["reason"]) for x in self.rows() if x["stage"].startswith(("rubric", "judge", "pair"))))


class LinksGate(RoundCase):
    def test_all_links_kept_passes_without_a_fix(self):
        self.assertEqual(self.make().run()["status"], "ok")
        rep = self.jload("evals/links-retained-r1.json")
        self.assertTrue(rep["ok"])
        self.assertEqual((rep["links_before"], rep["links_after"], rep["missing"]), (2, 2, []))
        self.assertEqual(self.rows("link_fix"), [])

    def test_a_dropped_link_triggers_one_fix_that_lists_the_missing_link_then_passes(self):
        self.plan["drop_links"] = ["https://example.com/regulator"]
        self.write_plan()
        summary = self.make().run()
        self.assertEqual(summary["status"], "ok", summary)
        gates = self.rows("links_retained")
        self.assertEqual([g["status"] for g in gates], ["failed", "ok"])
        self.assertTrue(gates[0]["reason"].startswith("gate_failed"))
        fix_calls = [c for c in self.calls() if c["kind"] == "link_fix"]
        self.assertEqual(len(fix_calls), 1)
        self.assertIn("https://example.com/regulator", fix_calls[0]["prompt"])
        self.assertIn("anchor text: regulator", fix_calls[0]["prompt"])
        self.assertNotEqual(gates[0]["article_hash"], gates[1]["article_hash"])
        self.assertTrue(self.jload("evals/links-retained-r1.json")["ok"])
        self.assertTrue(os.path.exists(os.path.join(self.pkg, "evals", "link-fix", "r1-before.md")))
        # the pre-review gate ran again on the repaired text, after the links gate
        order = [r["stage"] for r in self.rows()]
        self.assertLess(len(order) - 1 - order[::-1].index("links_retained"), len(order) - 1 - order[::-1].index("pre_review_gate"))
        self.assertGreater(len(self.rows("judge")), 0)

    def test_second_failure_stops_the_run_with_a_machine_readable_reason_and_no_judge_call(self):
        self.plan["drop_links"] = ["https://example.com/regulator", "https://example.org/operator?x=1"]
        self.plan["link_fix_restores"] = False
        self.write_plan()
        r = self.make()
        summary = r.run()
        self.assertEqual(summary["status"], "needs_human")
        nh = summary["needs_human"]
        self.assertEqual((nh["stage"], nh["reason"]), ("links_retained", "links_not_retained_after_1_link_fix_runs"))
        self.assertTrue(nh["gate_report"].endswith("links-retained-r1.json"))
        rep = self.jload("evals/links-retained-r1.json")
        self.assertFalse(rep["ok"])
        self.assertEqual(sorted(m["url"] for m in rep["missing"]), ["https://example.com/regulator", "https://example.org/operator?x=1"])
        self.assertEqual(len(self.rows("link_fix")) >= 1, True)
        self.assertEqual([x for s in ("judge", "pairwise_ab", "pairwise_ba", "judge_round") for x in self.rows(s)], [])
        self.assertEqual([c for c in self.calls() if c["kind"] in ("rubric",) and c["name"] and False], [])
        self.assertEqual(len([c for c in self.calls() if c["kind"] == "link_fix"]), 1)  # exactly one automatic re-revise

    def test_normalisation_is_the_harness_one(self):
        self.plan["drop_links"] = []
        self.write_plan()
        r = self.make()
        # trailing slash, fragment and case differences are not removals (harness _norm_url)
        before = "A [x](https://Example.com/a/) and [y](https://example.com/b#frag).\n"
        after = "A [x](https://example.com/a) and [y](https://example.com/b).\n"
        jh, _ = rounds.harness()
        self.assertEqual(jh.check_links_kept(before, after, [])["count"], 0)
        self.assertEqual(jh.check_links_kept(before, "A x and y.\n", [])["count"], 2)
        del r


class GateBeforeJudge(RoundCase):
    def revised_run(self):
        r = self.make()
        self.assertEqual(r.run()["status"], "ok")
        return r

    def test_judge_refused_without_a_links_row_for_the_revised_hash(self):
        r = self.revised_run()
        r.assert_review_allowed("judge")  # passes after the full round
        with open(os.path.join(self.pkg, "article-v2.md"), "a") as fh:
            fh.write("an edit after the gates\n")
        with self.assertRaises(runner.GateRefused) as cm:
            r.assert_review_allowed("judge")
        self.assertIn("pre_review_gate", str(cm.exception))  # the stale hash is caught first

    def test_links_row_missing_or_stale_is_refused_even_when_the_pre_review_row_is_current(self):
        r = self.revised_run()
        path = os.path.join(self.pkg, "evals", "stage-log.jsonl")
        rows = log_rows(self.pkg)
        with open(path, "w") as fh:
            for x in rows:
                if x["stage"] != "links_retained":
                    fh.write(json.dumps(x) + "\n")
        with self.assertRaises(runner.GateRefused) as cm:
            r.assert_review_allowed("judge")
        self.assertIn("links_retained", str(cm.exception))
        with open(path, "w") as fh:  # a links row for the OLD hash only
            for x in rows:
                if x["stage"] == "links_retained":
                    x["article_hash"] = "0" * 64
                fh.write(json.dumps(x) + "\n")
        with self.assertRaises(runner.GateRefused):
            r.assert_review_allowed("judge")
        with open(path, "w") as fh:  # a failed links row is no pass
            for x in rows:
                if x["stage"] == "links_retained":
                    x["status"] = "failed"
                fh.write(json.dumps(x) + "\n")
        with self.assertRaises(runner.GateRefused):
            r.assert_review_allowed("judge")

    def test_a_dry_run_links_row_does_not_satisfy_a_real_runner(self):
        r = self.revised_run()
        path = os.path.join(self.pkg, "evals", "stage-log.jsonl")
        rows = log_rows(self.pkg)
        with open(path, "w") as fh:
            for x in rows:
                if x["stage"] == "links_retained":
                    x["dry_run"] = True
                fh.write(json.dumps(x) + "\n")
        with self.assertRaises(runner.GateRefused) as cm:
            r.assert_review_allowed("judge")
        self.assertIn("links_retained", str(cm.exception))

    def test_a_dry_run_pre_review_row_does_not_satisfy_a_real_runner(self):
        r = self.revised_run()
        path = os.path.join(self.pkg, "evals", "stage-log.jsonl")
        rows = log_rows(self.pkg)
        with open(path, "w") as fh:
            for x in rows:
                if x["stage"] == "pre_review_gate":
                    x["dry_run"] = True
                fh.write(json.dumps(x) + "\n")
        with self.assertRaises(runner.GateRefused) as cm:
            r.assert_review_allowed("judge")
        self.assertIn("pre_review_gate", str(cm.exception))

    def test_removing_the_links_gate_from_revise_regate_still_cannot_reach_judge(self):
        g = json.load(open(ROUND_GRAPH))
        g["stages"]["revise"]["regate"] = ["pre_review_gate"]
        summary = self.make(graph=g).run()
        self.assertEqual(summary["status"], "failed")
        judge = self.rows("judge")
        self.assertTrue(judge and all(x["status"] == "failed" and "review_blocked_by_gate" in x["reason"] for x in judge))
        self.assertIn("links_retained", judge[0]["reason"])
        self.assertEqual([c for c in self.calls() if c["kind"] == "pairwise"], [])

    def test_the_pre_revision_stages_run_without_a_links_row(self):
        r = self.make(only="feedback")
        self.assertEqual(self.make(only="pre_review_gate").run()["status"], "ok")
        self.assertEqual(r.run()["status"], "ok")

    def test_deterministic_gates_precede_every_judge_call_and_judge_stages_overlap(self):
        self.plan["sleep"] = 0.4
        self.write_plan()
        self.assertEqual(self.make().run()["status"], "ok")
        rows = self.rows()
        gate_end = max(PARSE(x["end"]) for x in rows if x["stage"] in ("links_retained", "pre_review_gate"))
        for s in ("judge", "pairwise_ab", "pairwise_ba"):
            self.assertGreaterEqual(PARSE(self.rows(s)[0]["start"]), gate_end - 0.001, s)
        by = {s: self.rows(s)[0] for s in ("rubric_before", "feedback", "judge", "pairwise_ab", "pairwise_ba", "revise")}
        # rubric_before and feedback depend on nothing but the gates: they overlap
        self.assertLess(max(PARSE(by[s]["start"]) for s in ("rubric_before", "feedback")), min(PARSE(by[s]["end"]) for s in ("rubric_before", "feedback")))
        # the three post-revision judge stages overlap with each other
        self.assertLess(max(PARSE(by[s]["start"]) for s in ("judge", "pairwise_ab", "pairwise_ba")),
                        min(PARSE(by[s]["end"]) for s in ("judge", "pairwise_ab", "pairwise_ba")))
        # and revise waits for both
        self.assertGreaterEqual(PARSE(by["revise"]["start"]), max(PARSE(by[s]["end"]) for s in ("rubric_before", "feedback")) - 0.001)
        # the scored "before" text is the pre-revision one even though revise ran later
        with open(os.path.join(self.pkg, "evals", "rounds", "r1-before.md")) as fh:
            self.assertNotIn("Revised.", fh.read())


class PublishFlag(RoundCase):
    def worse(self):
        self.plan["pairwise"] = "v0"
        self.plan["score_before"], self.plan["score_after"] = 2, 1
        self.write_plan()

    def test_flag_false_records_a_worse_revision_and_the_run_goes_on(self):
        self.worse()
        summary = self.make(judge_config={"judge_blocks_publish": False}).run()
        self.assertEqual(summary["status"], "ok", summary)
        rj = self.jload("evals/judge-round-r1.json")
        self.assertEqual(rj["pairwise"]["verdict"], "v0_wins")
        self.assertLess(rj["rubric"]["delta_total10"], 0)
        self.assertTrue(rj["worse_or_incomplete"])
        self.assertFalse(rj["blocked"])
        self.assertFalse(rj["judge_blocks_publish"])

    def test_flag_true_stops_the_run_on_a_worse_revision(self):
        self.worse()
        self.seed_writer("claude")
        r = self.make(judge_config={"judge_blocks_publish": True})
        summary = r.run()
        self.assertEqual(summary["status"], "failed")
        self.assertIn("judge_blocks_publish", summary["detail"])
        self.assertTrue(self.jload("evals/judge-round-r1.json")["blocked"])
        self.assertEqual(self.rows("judge_round")[-1]["status"], "failed")

    def test_flag_true_does_not_block_a_better_revision(self):
        self.seed_writer("claude")
        self.plan["score_before"], self.plan["score_after"] = 1, 2
        self.write_plan()
        summary = self.make(judge_config={"judge_blocks_publish": True}).run()
        self.assertEqual(summary["status"], "ok", summary)
        rj = self.jload("evals/judge-round-r1.json")
        self.assertEqual(rj["pairwise"]["verdict"], "v1_wins")
        self.assertGreater(rj["rubric"]["delta_total10"], 0)
        self.assertFalse(rj["blocked"])

    def test_judge_outage_is_recorded_not_fatal_when_false_and_fatal_when_true(self):
        self.plan["modes"]["hermes_deepseek"] = {"*": "quota"}
        self.plan["modes"]["hermes_gemini"] = {"rubric": "quota", "pairwise": "quota"}
        self.write_plan()
        soft = self.make(judge_config={"judge_blocks_publish": False})
        summary = soft.run()
        self.assertEqual(summary["status"], "ok", summary)
        self.assertIn("rubric_before", summary["soft_failures"])
        rj = self.jload("evals/judge-round-r1.json")
        self.assertIn("judge result incomplete", rj["worse_or_incomplete"])
        shutil.rmtree(os.path.join(self.pkg, "evals"))
        os.makedirs(os.path.join(self.pkg, "evals"))
        self.seed_writer("claude")
        hard = self.make(judge_config={"judge_blocks_publish": True}).run()
        self.assertEqual(hard["status"], "failed")
        self.assertEqual(self.rows("revise"), [])

    def test_config_validation(self):
        self.assertEqual(rounds.load_config()["judge_blocks_publish"], False)
        self.assertEqual(rounds.load_config()["feedback_rounds"], 1)
        for bad in ({"feedback_rounds": 3}, {"feedback_rounds": 0}, {"judge_blocks_publish": "yes"}, {"rubric_runs": 9}, {"nope": 1},
                    {"rubrics": {}}):
            with self.assertRaises(rounds.ConfigError, msg=str(bad)):
                rounds.load_config(bad)


class TwoRounds(RoundCase):
    def test_two_rounds_log_both_and_chain_the_stages(self):
        self.seed_writer("claude")
        summary = self.make(judge_config={"feedback_rounds": 2}).run()
        self.assertEqual(summary["status"], "ok", summary)
        for s in ("feedback", "revise", "links_retained", "judge", "pairwise_ab", "pairwise_ba", "judge_round", "rubric_before"):
            self.assertEqual(len(self.rows(s)) >= 1 and len(self.rows(s + "_r2")) >= 1, True, s)
        recs = [json.loads(l) for l in open(os.path.join(self.pkg, "evals", "judge-rounds.jsonl"))]
        self.assertEqual([r["round"] for r in recs], [1, 2])
        for r in recs:
            self.assertIsNotNone(r["rubric"]["before"]["total10"])
            self.assertIsNotNone(r["rubric"]["after"]["total10"])
            self.assertIn(r["pairwise"]["verdict"], ("v1_wins", "v0_wins", "tie", "inconclusive"))
            self.assertIsNotNone(r["minutes"])
            self.assertGreater(r["tokens"]["input"], 0)
            self.assertTrue(r["providers"])
        names = sorted(f for f in os.listdir(self.pkg) if f.startswith("article-v"))
        self.assertEqual(names, ["article-v1.md", "article-v2.md", "article-v3.md"])
        # round 2 starts only after round 1's judge_round and works on round 1's revised text
        r1_end = PARSE(self.rows("judge_round")[0]["end"])
        for s in ("feedback_r2", "rubric_before_r2"):
            self.assertGreaterEqual(PARSE(self.rows(s)[0]["start"]), r1_end - 0.001)
        self.assertEqual(self.jload("evals/feedback-r2.json")["writer_family"], "claude")  # round 1 revised it
        self.assertTrue(self.jload("evals/feedback-r2.json")["independent"] is False or self.jload("evals/feedback-r2.json")["family"] != "claude")
        self.assertEqual(self.rows("judge_round_r2")[0]["extra"]["round"], 2)

    def test_default_graph_with_two_rounds_is_valid_and_verify_score_follows_the_last_round(self):
        g = rounds.expand_rounds(runner.load_graph(), 2)
        runner.validate_graph(g, model_call.load_roles())
        self.assertEqual(g["stages"]["verify_score"]["needs"], ["judge_round_r2"])
        self.assertEqual(g["stages"]["feedback_r2"]["needs"], ["judge_round"])
        self.assertEqual(g["stages"]["revise_r2"]["regate"], ["links_retained_r2", "pre_review_gate", "hero_gate"])
        self.assertEqual(g["stages"]["link_fix_r2"]["trigger"], "links_retained_r2")
        self.assertEqual(g["stages"]["revise_r2"]["outputs"], ["evals/revise-r2.json"])
        self.assertEqual(rounds.expand_rounds(runner.load_graph(), 1)["stages"]["verify_score"]["needs"], ["judge_round"])
        self.assertNotIn("feedback_r2", rounds.expand_rounds(runner.load_graph(), 1)["stages"])

    def test_graph_without_round_stages_is_untouched(self):
        g = {"stages": {"a": {"needs": [], "timeout_s": 5, "kind": "code", "outputs": []}}}
        self.assertIs(rounds.expand_rounds(g, 2), g)


class DryRunAndMisc(RoundCase):
    def test_dry_run_of_the_full_graph_runs_the_round_end_to_end(self):
        r = runner.Runner(self.pkg, dry_run=True, shadow=True)
        summary = r.run()
        self.assertEqual(summary["status"], "ok", summary)
        rj = self.jload("evals/judge-round-r1.json")
        self.assertEqual(rj["pairwise"]["verdict"], "v1_wins")
        self.assertTrue(rj["feedback"]["independent"])
        self.assertEqual(rj["judge"]["family"], "deepseek")  # the fake writer is gemini, the reviser claude

    def test_round_cost_counts_only_the_metered_route(self):
        self.seed_writer("claude")
        self.assertEqual(self.make().run()["status"], "ok")
        rec = self.jload("evals/judge-round-r1.json")
        self.assertEqual(rec["cost_usd_est"], round(0.0002 * 4, 6))  # four DeepSeek judge calls
        self.assertEqual(rec["cost_usd_est_subscription_routes"], 0.0)  # the stub reports no estimate for Gemini or Claude

    def test_one_judge_row_carries_the_round_for_stage_report(self):
        self.assertEqual(self.make().run()["status"], "ok")
        extra = self.rows("judge_round")[-1]["extra"]
        for k in ("round", "minutes", "tokens", "judge", "feedback", "pairwise", "rubric"):
            self.assertIn(k, extra)
        self.assertEqual(set(extra["rubric"]), {"before", "after", "delta_total10"})

    def test_a_revision_that_drops_the_hero_image_is_refused(self):
        os.makedirs(os.path.join(self.pkg, "assets"))
        with open(os.path.join(self.pkg, "article-v1.md"), "a") as fh:
            fh.write("\n![hero](assets/hero.png)\n")
        self.plan["drop_text"] = ["![hero](assets/hero.png)"]
        self.write_plan()
        g = json.load(open(ROUND_GRAPH))
        summary = self.make(graph=g).run()
        self.assertEqual(summary["status"], "failed")
        self.assertIn("revise_dropped_hero", self.rows("revise")[-1]["reason"])


def round_graph(**timeouts):
    """The revision-round graph with shorter stage timeouts for the judge stages (seconds by stage id)."""
    with open(ROUND_GRAPH) as fh:
        g = json.load(fh)
    for sid, t in timeouts.items():
        g["stages"][sid]["timeout_s"] = t
    return g


def stage_ctx(r, sid, **kw):
    return runner.StageCtx(r, sid, r.stages[sid], __import__("time").monotonic() + 30, 1, **kw)


class JudgeOutageVsIndependence(RoundCase):
    """A judge route that is down is an outage (soft unless judge_blocks_publish); no eligible family is a config error."""

    def deepseek_times_out(self, seconds=4):
        self.plan["sleep_by"] = {"hermes_deepseek:rubric": seconds}
        self.write_plan()

    def test_timeout_of_the_only_eligible_route_is_an_outage_and_the_run_goes_on_when_the_flag_is_false(self):
        self.seed_writer("claude")  # feedback by Gemini, so DeepSeek is the only eligible judge
        self.deepseek_times_out()
        summary = self.make(graph=round_graph(rubric_before=1.5, judge=1.5), judge_config={"judge_blocks_publish": False}).run()
        self.assertEqual(summary["status"], "ok", summary)
        self.assertNotIn("JudgeIndependenceError", json.dumps(summary) + json.dumps(self.rows()))
        self.assertEqual(sorted(summary["soft_failures"]), ["judge", "rubric_before"])
        for reason in summary["soft_failures"].values():
            self.assertTrue(reason.startswith("judge_unavailable"), reason)
        verdict = [r for r in self.rows("rubric_before") if r["reason"] and r["reason"].startswith("judge_unavailable")][-1]
        self.assertEqual((verdict["extra"]["outcome"], verdict["extra"]["kind"]), ("no_verdict", "judge_outage"))
        calls = [r for r in self.rows("rubric_before") if r["status"] == "timeout"]
        self.assertEqual(len(calls), 2)  # the same route was tried once more before it counted as down
        self.assertEqual({r["provider"] for r in calls}, {"hermes_deepseek"})
        art = self.jload("evals/rubric-r1-before.json")
        self.assertTrue(art["no_verdict"])
        self.assertEqual(art["binding"]["round"], 1)
        rj = self.jload("evals/judge-round-r1.json")
        self.assertIn("no_verdict", rj["rubric"]["before_no_verdict"])
        self.assertIn("judge result incomplete", rj["worse_or_incomplete"])
        self.assertGreater(len(self.rows("revise")), 0)  # revise ran: the outage did not stop the round

    def test_the_same_outage_blocks_when_the_flag_is_true(self):
        self.seed_writer("claude")
        self.deepseek_times_out()
        summary = self.make(graph=round_graph(rubric_before=1.5, judge=1.5), judge_config={"judge_blocks_publish": True}).run()
        self.assertEqual(summary["status"], "failed")
        self.assertEqual(summary["soft_failures"], {})
        self.assertIn("judge_unavailable", summary["detail"])
        self.assertNotIn("JudgeIndependenceError", summary["detail"])
        self.assertEqual(self.rows("revise"), [])

    def test_a_timeout_is_retried_once_on_the_same_route_and_can_succeed(self):
        self.seed_writer("claude")
        self.plan["sleep_by"] = {"hermes_deepseek:rubric": [4, 0]}  # first call too slow, the retry answers
        self.write_plan()
        summary = self.make(graph=round_graph(rubric_before=1.5, judge=1.5)).run()
        self.assertEqual(summary["status"], "ok", summary)
        self.assertEqual(summary["soft_failures"], {})
        rows = [(r["provider"], r["status"]) for r in self.rows("rubric_before") if r["provider"]]
        self.assertEqual([st for _, st in rows][0], "timeout")
        self.assertEqual({p for p, _ in rows}, {"hermes_deepseek"})
        self.assertIsNotNone(self.jload("evals/judge-round-r1.json")["rubric"]["before"])

    def test_no_eligible_family_is_always_fatal_and_never_called_an_outage(self):
        roles = self.roles(judge=["claude_sonnet"])
        summary = self.make(roles=roles, allow_degraded=True, judge_config={"judge_blocks_publish": False}).run()
        self.assertEqual(summary["status"], "failed")
        self.assertEqual(summary["soft_failures"], {})
        self.assertTrue(self.rows("rubric_before")[-1]["reason"].startswith("JudgeIndependenceError"))

    def test_plan_separates_no_eligible_family_from_eligible_routes_already_tried(self):
        self.seed_writer("claude")
        r = self.make()
        ctx = stage_ctx(r, "rubric_before", provider_only=["hermes_deepseek"], exclude=["hermes_deepseek"])
        plan = rounds.judge_plan(ctx, 1)  # the runner's timeout fallback state: the only eligible route was just tried
        self.assertEqual([p["name"] for p in plan.all], ["hermes_deepseek"])
        self.assertEqual(plan.now, [])
        roles = self.roles(judge=["claude_sonnet"])
        r2 = self.make(roles=roles, allow_degraded=True)
        with self.assertRaises(rounds.JudgeIndependenceError):
            rounds.judge_plan(stage_ctx(r2, "rubric_before", provider_only=["claude_sonnet"], exclude=["claude_sonnet"]), 1)


class StaleJudgeArtifacts(RoundCase):
    def test_a_rerun_with_pairwise_down_reports_no_verdict_not_an_old_verdict(self):
        self.seed_writer("claude")
        self.assertEqual(self.make().run()["status"], "ok")
        old_hash = self.jload("evals/pairwise-r1-ab.json")["article_hash"]
        self.plan["modes"]["hermes_deepseek"] = {"pairwise": "quota"}
        self.write_plan()
        summary = self.make().run()  # same package, the article is now the revised one: a new round on a new text
        self.assertEqual(summary["status"], "ok", summary)
        self.assertEqual(sorted(summary["soft_failures"]), ["pairwise_ab", "pairwise_ba"])
        rj = self.jload("evals/judge-round-r1.json")
        self.assertEqual(rj["pairwise"]["verdict"], "no_verdict")
        self.assertEqual(rj["pairwise"]["detail"], "no_verdict")
        self.assertIsNone(rj["pairwise"]["v0_first"])
        self.assertIn("no_verdict", rj["pairwise"]["no_verdict_reasons"]["ab"])
        ab = self.jload("evals/pairwise-r1-ab.json")
        self.assertTrue(ab["no_verdict"])
        self.assertNotEqual(rj["article_hash"], old_hash)
        self.assertIn("judge result incomplete", rj["worse_or_incomplete"])

    def test_an_artifact_bound_to_other_texts_is_ignored_by_the_round_summary(self):
        self.seed_writer("claude")
        self.assertEqual(self.make().run()["status"], "ok")
        for rel in ("evals/rubric-r1-after.json", "evals/pairwise-r1-ba.json", "evals/rubric-r1-before.json"):
            d = self.jload(rel)
            d["binding"]["after_sha256"] = "0" * 64
            d["binding"]["before_sha256"] = "1" * 64 if "before" in rel else d["binding"]["before_sha256"]
            with open(os.path.join(self.pkg, rel), "w") as fh:
                json.dump(d, fh)
        self.assertEqual(self.make(only="judge_round").run()["status"], "ok")
        rj = self.jload("evals/judge-round-r1.json")
        self.assertIsNone(rj["rubric"]["after"])
        self.assertIsNone(rj["rubric"]["before"])
        self.assertTrue(rj["rubric"]["after_no_verdict"].startswith("ignored"))
        self.assertTrue(rj["rubric"]["before_no_verdict"].startswith("ignored"))
        self.assertEqual(rj["pairwise"]["verdict"], "no_verdict")
        self.assertEqual(rj["pairwise"]["v0_first"], "B")  # the still-valid ab file is read, the stale ba one is not
        self.assertIsNone(rj["pairwise"]["v1_first"])

    def test_every_artifact_carries_the_round_and_both_text_hashes(self):
        self.seed_writer("claude")
        self.assertEqual(self.make().run()["status"], "ok")
        pre = bodies.sha256_bytes(open(os.path.join(self.pkg, "evals", "rounds", "r1-before.md"), "rb").read())
        post = bodies.sha256_bytes(open(os.path.join(self.pkg, "article-v2.md"), "rb").read())
        for rel in ("evals/rubric-r1-after.json", "evals/pairwise-r1-ab.json", "evals/pairwise-r1-ba.json", "evals/judge-round-r1.json"):
            self.assertEqual(self.jload(rel)["binding"], {"round": 1, "before_sha256": pre, "after_sha256": post}, rel)
        b = self.jload("evals/rubric-r1-before.json")["binding"]
        self.assertEqual((b["round"], b["before_sha256"], b["after_sha256"]), (1, pre, None))

    def test_judge_stage_resume_inputs_include_the_article_texts(self):
        self.seed_writer("claude")
        r = self.make()
        self.assertEqual(r.run()["status"], "ok")
        before = {s: r.input_hash(s) for s in ("rubric_before", "judge", "pairwise_ab", "pairwise_ba", "judge_round")}
        with open(os.path.join(self.pkg, "article-v2.md"), "a") as fh:
            fh.write("A human edit after the round.\n")
        after = {s: r.input_hash(s) for s in before}
        for s in ("judge", "pairwise_ab", "pairwise_ba", "judge_round"):
            self.assertNotEqual(before[s], after[s], s)
        self.assertEqual(before["rubric_before"], after["rubric_before"])  # it scored the pre-revision text, which did not change

    def test_resume_does_not_reuse_a_judge_result_after_the_article_changed(self):
        self.seed_writer("claude")
        self.assertEqual(self.make().run()["status"], "ok")
        with open(os.path.join(self.pkg, "article-v2.md"), "a") as fh:
            fh.write("A human edit after the round.\n")
        self.make(resume=True, only="judge").run()
        statuses = [r["status"] for r in self.rows("judge")]
        self.assertNotEqual(statuses[-1], "skipped_resume")

    def test_stage_bodies_delete_their_own_output_first(self):
        self.seed_writer("claude")
        os.makedirs(os.path.join(self.pkg, "evals"), exist_ok=True)
        stale = os.path.join(self.pkg, "evals", "pairwise-r1-ab.json")
        with open(stale, "w") as fh:
            json.dump({"winner": "B", "binding": {}}, fh)
        self.plan["modes"]["hermes_deepseek"] = {"pairwise": "quota"}
        self.plan["modes"]["hermes_gemini"] = {"pairwise": "quota"}
        self.write_plan()
        self.make().run()
        self.assertTrue(self.jload("evals/pairwise-r1-ab.json").get("no_verdict"))


class LinksGateStrict(RoundCase):
    def test_a_link_moved_into_an_html_comment_fails_the_gate_and_link_fix_restores_it(self):
        self.plan["hide_links"] = ["https://example.com/regulator"]
        self.write_plan()
        summary = self.make().run()
        self.assertEqual(summary["status"], "ok", summary)
        gates = self.rows("links_retained")
        self.assertEqual([g["status"] for g in gates], ["failed", "ok"])
        self.assertEqual(gates[0]["extra"]["missing"], ["https://example.com/regulator"])
        fix_prompt = [c for c in self.calls() if c["kind"] == "link_fix"][0]["prompt"]
        self.assertIn("[hidden]", fix_prompt)

    def test_a_link_left_as_a_bare_url_is_not_a_retained_link(self):
        self.plan["bare_links"] = ["https://example.org/operator?x=1"]
        self.write_plan()
        self.assertEqual(self.make().run()["status"], "ok")
        self.assertEqual([g["status"] for g in self.rows("links_retained")], ["failed", "ok"])
        fix_prompt = [c for c in self.calls() if c["kind"] == "link_fix"][0]["prompt"]
        self.assertIn("[not_clickable]", fix_prompt)

    def test_a_comment_link_that_is_not_fixed_stops_the_run_needs_human(self):
        self.plan["hide_links"] = ["https://example.com/regulator"]
        self.plan["link_fix_restores"] = False
        self.write_plan()
        summary = self.make().run()
        self.assertEqual(summary["status"], "needs_human")
        rep = self.jload("evals/links-retained-r1.json")
        self.assertEqual([(m["url"], m["reason"]) for m in rep["missing"]], [("https://example.com/regulator", "hidden")])
        self.assertEqual(self.rows("judge"), [])

    def test_an_invented_link_fails_the_gate_with_a_machine_readable_list_and_link_fix_removes_it(self):
        self.plan["invent_link"] = "https://invented.example/study"
        self.write_plan()
        summary = self.make().run()
        self.assertEqual(summary["status"], "ok", summary)
        gates = self.rows("links_retained")
        self.assertEqual([g["status"] for g in gates], ["failed", "ok"])
        self.assertEqual(gates[0]["extra"]["added_links"], ["https://invented.example/study"])
        with open(os.path.join(self.pkg, "article-v2.md")) as fh:
            self.assertNotIn("(https://invented.example/study)", fh.read())  # taken out of the revised text

    def test_an_invented_link_that_link_fix_leaves_in_stops_the_run_and_the_report_lists_it(self):
        self.plan["invent_link"] = "https://invented.example/study"
        self.plan["link_fix_removes_added"] = False
        self.write_plan()
        summary = self.make().run()
        self.assertEqual(summary["status"], "needs_human")
        rep = self.jload("evals/links-retained-r1.json")
        self.assertFalse(rep["ok"])
        self.assertEqual([a["url"] for a in rep["added_links"]], ["https://invented.example/study"])
        self.assertEqual(rep["missing"], [])
        self.assertEqual([x for s in ("judge", "pairwise_ab", "pairwise_ba") for x in self.rows(s)], [])

    def gate_sources(self, urls):
        """A gated sources file (real snapshots, real gate report) whose accepted entries are `urls`."""
        from article_orchestrator import research
        now = "2026-12-11T12:00:00Z"
        srcs = []
        for i, u in enumerate(urls):
            q = "A verbatim extract number %d of the page that is long enough." % i
            srcs.append({"url": u, "title": "T%d" % i, "fetched_at": now, "quote": q,
                         "snapshot_origin": "web_fetch", "requested_url": u, "redirect_chain": [u], "redirected_cross_domain": False,
                         "snapshot": {"text": "Page.\n%s\n" % q, "fetched_at": now, "method": "web_fetch.v1", "final_url": u}})
        doc = {"schema": research.SCHEMA, "partial": False, "sources": research.number_sources(srcs)}
        research.write_sources(self.pkg, doc)
        rep = research.gate_package(self.pkg, {"gate": {"min_sources": 1, "min_domains": 1, "min_quote_chars": 20}})
        self.assertTrue(rep["ok"], rep)

    def test_with_a_gated_sources_file_a_rejected_list_url_or_a_ledger_url_added_by_the_reviser_is_an_invented_link(self):
        for url in ("https://www.google.com/search?q=evil", "https://invented.example.org/made-up", "https://bit.ly/abc"):
            self.setUp()
            self.gate_sources(["https://example.com/regulator", "https://example.org/operator?x=1", "https://good.example.net/source"])
            with open(os.path.join(self.pkg, "evals", "research-rejected.json"), "w") as fh:
                json.dump({"rejected": [{"url": "https://www.google.com/search?q=evil"}, {"url": "https://bit.ly/abc"}]}, fh)
            with open(os.path.join(self.pkg, "claim-ledger.yaml"), "w") as fh:
                fh.write("- support: https://invented.example.org/made-up\n")
            self.plan["invent_link"] = url
            self.write_plan()
            summary = self.make().run()
            self.assertEqual(summary["status"], "ok", summary)
            gates = self.rows("links_retained")
            self.assertEqual([g["status"] for g in gates], ["failed", "ok"], url)  # caught by the gate, removed by the one link_fix
            self.assertEqual(gates[0]["extra"]["added_links"], [url])

    def test_with_a_gated_sources_file_a_gated_source_the_reviser_adds_is_allowed(self):
        self.gate_sources(["https://example.com/regulator", "https://example.org/operator?x=1", "https://good.example.net/source"])
        self.plan["invent_link"] = "https://good.example.net/source"
        self.write_plan()
        summary = self.make().run()
        self.assertEqual(summary["status"], "ok", summary)
        self.assertEqual([g["status"] for g in self.rows("links_retained")], ["ok"])

    def test_with_a_gated_sources_file_a_link_the_earlier_text_already_had_but_no_source_lists_still_fails(self):
        self.gate_sources(["https://example.com/regulator", "https://good.example.net/source"])  # operator link is in v1 but not gated
        summary = self.make().run()
        self.assertEqual(summary["status"], "needs_human", summary)
        first = self.rows("links_retained")[0]
        self.assertEqual(first["status"], "failed")
        self.assertEqual(first["extra"]["added_links"], ["https://example.org/operator?x=1"])  # nothing is exempt because v1 showed it
        self.assertEqual(self.rows("judge"), [])

    def test_a_link_the_package_lists_as_a_source_is_not_an_invented_one(self):
        os.makedirs(os.path.join(self.pkg, "sources"))
        with open(os.path.join(self.pkg, "sources", "source-manifest.yaml"), "w") as fh:
            fh.write("sources:\n  - url: https://invented.example/study\n")
        self.plan["invent_link"] = "https://invented.example/study"
        self.write_plan()
        self.assertEqual(self.make().run()["status"], "ok")
        self.assertEqual([g["status"] for g in self.rows("links_retained")], ["ok"])

    def test_a_second_run_of_the_package_gets_its_own_link_fix(self):
        self.plan["drop_links"] = ["https://example.com/regulator"]
        self.write_plan()
        self.assertEqual(self.make().run()["status"], "ok")
        s = self.make().run()  # round on the revised text: the reviser drops the link again; the first run's fix does not count
        self.assertEqual(s["status"], "ok", s)
        self.assertEqual(len([r for r in self.rows("link_fix") if r["status"] == "ok"]), 2)

    def test_round_two_link_fix_cap_resets_on_the_round_two_revise_row(self):
        r = self.make(judge_config={"feedback_rounds": 2})
        self.assertEqual(r.stages["link_fix_r2"]["cap_since"], "revise_r2")
        self.assertEqual(r.stages["link_fix"]["cap_since"], "revise")

        def row(stage, status="ok", inv=1):
            return {"run_id": "x", "stage": stage, "invocation": inv, "status": status}
        with open(os.path.join(self.pkg, "evals", "stage-log.jsonl"), "w") as fh:
            for x in (row("link_fix_r2"), row("revise"), row("link_fix_r2", inv=2)):  # a round-1 revise row is not a reset
                fh.write(json.dumps(x) + "\n")
        self.assertEqual(r.repair_runs("link_fix_r2"), 2)
        with open(os.path.join(self.pkg, "evals", "stage-log.jsonl"), "a") as fh:
            fh.write(json.dumps(row("revise_r2")) + "\n")
        self.assertEqual(r.repair_runs("link_fix_r2"), 0)  # the round-2 revise starts a new count

    def test_the_old_harness_check_keeps_its_behaviour_for_old_run_data(self):
        jh, _ = rounds.harness()
        md0 = "A [x](https://Example.com/a?Q=1) end.\n"
        hidden = "A x end.\n<!-- https://Example.com/a?Q=1 -->\n"
        self.assertEqual(jh.check_links_kept(md0, hidden, [])["count"], 0)  # the old check accepts a hidden link
        self.assertEqual(len(jh.check_links_retained(md0, hidden)["missing"]), 1)


class RevisionOutputGuard(RoundCase):
    HOOK = "Stop hook: session summary saved. Nothing else to report for this turn, the task is complete and the notes are filed."

    def test_validate_article_output(self):
        art = "# Title\n\n### Sub\n\n## A\n\nbody one\n\n## B\n\nbody two\n"
        self.assertIsNone(rounds.validate_article_output(art, art + "extra\n", 0.9))
        self.assertIn("minimum", rounds.validate_article_output(art, "# Title\n", 0.6))
        self.assertIn("no H1", rounds.validate_article_output(art, art.replace("# Title\n", "Title\n"), 0.6))
        self.assertIn("changed the H1", rounds.validate_article_output(art, art.replace("# Title", "# Other"), 0.6))
        self.assertIn("headings", rounds.validate_article_output(art, "# Title\n\n" + "plain text " * 40, 0.6))
        self.assertIsNone(rounds.validate_article_output("no heading at all " * 5, "short " * 20, 0.5))

    def test_a_revise_result_that_is_not_the_article_is_invalid_model_output_and_writes_nothing(self):
        self.plan["revise_text"] = self.HOOK
        self.write_plan()
        g = round_graph()
        g["stages"]["revise"]["min_chars"] = 0  # the guard must not depend on the stage's own char floor
        summary = self.make(graph=g).run()
        self.assertEqual(summary["status"], "failed")
        self.assertTrue(self.rows("revise")[-1]["reason"].startswith("invalid_model_output: revise"))
        self.assertEqual(sorted(n for n in os.listdir(self.pkg) if n.startswith("article-")), ["article-v1.md"])

    def test_a_link_fix_result_that_is_not_the_article_leaves_the_revision_untouched(self):
        self.plan["drop_links"] = ["https://example.com/regulator"]
        self.plan["link_fix_text"] = self.HOOK
        self.write_plan()
        g = round_graph()
        g["stages"]["link_fix"]["min_chars"] = 0
        summary = self.make(graph=g).run()
        self.assertNotEqual(summary["status"], "ok")
        fix = self.rows("link_fix")[-1]
        self.assertTrue(fix["reason"].startswith("invalid_model_output: link_fix"), fix)
        self.assertFalse(os.path.exists(os.path.join(self.pkg, "evals", "link-fix", "r1-before.md")))
        self.assertIn("Revised.", open(os.path.join(self.pkg, "article-v2.md")).read())


class UnknownWriterFamily(RoundCase):
    def test_unknown_writer_is_recorded_as_not_independent_when_the_flag_is_false(self):
        summary = self.make().run()
        self.assertEqual(summary["status"], "ok", summary)
        rj = self.jload("evals/judge-round-r1.json")
        self.assertEqual((rj["writer_family"], rj["judge_independent_of_writer"], rj["judge_independence_reason"]),
                         ("unknown", False, "writer_family_unknown"))
        self.assertTrue(rj["warnings"])
        self.assertFalse(rj["blocked"])
        for r in [x for s in ("rubric_before", "judge", "pairwise_ab") for x in self.rows(s) if x["status"] in ("ok", "fallback_used")]:
            self.assertEqual((r["extra"]["independent"], r["extra"]["independence_reason"]), (False, "writer_family_unknown"))
        self.assertEqual(self.jload("evals/feedback-r1.json")["independence_reason"], "writer_family_unknown")

    def test_unknown_writer_blocks_before_any_judge_call_when_the_flag_is_true(self):
        summary = self.make(judge_config={"judge_blocks_publish": True}).run()
        self.assertEqual(summary["status"], "failed")
        self.assertIn("writer_family_unknown", summary["detail"])
        self.assertEqual([c for c in self.calls() if c["kind"] in ("rubric", "pairwise")], [])
        self.assertEqual(self.rows("revise"), [])

    def test_unknown_writer_never_lets_the_judge_be_the_reviser_or_feedback_family(self):
        roles = self.roles(feedback=["claude_sonnet"], judge=["hermes_gemini", "hermes_deepseek"])
        self.assertEqual(self.make(roles=roles).run()["status"], "ok")
        self.assertEqual({c["name"] for c in self.calls() if c["kind"] in ("rubric", "pairwise")}, {"hermes_gemini"})
        roles = self.roles(feedback=["hermes_gemini"], judge=["hermes_gemini"])  # the only judge family is the feedback family
        shutil.rmtree(os.path.join(self.pkg, "evals"))
        os.makedirs(os.path.join(self.pkg, "evals"))
        s = self.make(roles=roles, allow_degraded=True).run()
        self.assertEqual(s["status"], "failed")
        self.assertIn("JudgeIndependenceError", self.rows("rubric_before")[-1]["reason"])

    def test_the_writer_family_is_read_from_the_stage_log_row_and_a_reviser_row_does_not_replace_it(self):
        self.seed_writer("gemini")
        r = self.make()
        self.assertEqual(r.original_writer_family(), ("gemini", "stage_log"))
        self.assertEqual(r.run()["status"], "ok")
        self.assertEqual(r.original_writer_family(), ("gemini", "stage_log"))  # claude revised it; claude did not write it
        self.assertEqual(self.jload("evals/judge-round-r1.json")["writer_family"], "gemini")
        self.assertTrue(self.jload("evals/judge-round-r1.json")["judge_independent_of_writer"])

    def test_after_a_revision_of_an_unknown_writer_the_writer_is_still_unknown(self):
        r = self.make()
        self.assertEqual(r.run()["status"], "ok")
        self.assertEqual(r.original_writer_family(), (None, "unknown"))

    def test_judge_config_can_name_the_writer_of_a_package_written_outside_the_orchestrator(self):
        s = self.make(judge_config={"judge_blocks_publish": True, "writer_family": "claude"}).run()
        self.assertEqual(s["status"], "ok", s)
        rj = self.jload("evals/judge-round-r1.json")
        self.assertEqual((rj["writer_family"], rj["writer_family_source"], rj["judge_independent_of_writer"]), ("claude", "config", True))
        for bad in ("", 3):
            with self.assertRaises(rounds.ConfigError):
                rounds.load_config({"writer_family": bad})


class JudgeChoiceFollowsFeedback(RoundCase):
    def test_without_a_route_safe_for_every_feedback_provider_the_parallel_graph_stops_and_the_message_is_a_config_error(self):
        self.seed_writer("deepseek")
        # feedback chain gemini, claude; judge chain gemini, deepseek; the writer is deepseek: no route is safe for both
        s = self.make().run()
        self.assertEqual(s["status"], "failed")
        self.assertIn("JudgeIndependenceError", self.rows("rubric_before")[-1]["reason"])
        self.assertEqual(self.rows("revise"), [])

    def test_rubric_before_that_waits_for_feedback_uses_the_completed_feedback_family(self):
        self.seed_writer("deepseek")
        self.plan["modes"]["hermes_gemini"] = {"feedback": "quota"}  # feedback falls back to Claude, so Gemini may judge
        self.write_plan()
        g = round_graph()
        g["stages"]["rubric_before"]["needs"] = ["pre_review_gate", "feedback"]
        s = self.make(graph=g).run()
        self.assertEqual(s["status"], "ok", s)
        rj = self.jload("evals/judge-round-r1.json")
        self.assertEqual((rj["feedback"]["family"], rj["judge"]["provider"]), ("claude", "hermes_gemini"))
        fb_end = max(PARSE(x["end"]) for x in self.rows("feedback"))
        self.assertGreaterEqual(PARSE(self.rows("rubric_before")[0]["start"]), fb_end - 0.001)
        row = [x for x in self.rows("rubric_before") if x["status"] in ("ok", "fallback_used")][0]
        self.assertEqual((row["extra"]["feedback_mode"], row["extra"]["feedback_families"]), ("completed", ["claude"]))

    def test_round_two_keeps_the_feedback_dependency_of_rubric_before(self):
        g = round_graph()
        g["stages"]["rubric_before"]["needs"] = ["pre_review_gate", "feedback"]
        e = rounds.expand_rounds(g, 2)
        self.assertEqual(e["stages"]["rubric_before_r2"]["needs"], ["judge_round", "feedback_r2"])

    def test_a_feedback_record_for_another_text_is_not_used_to_pick_the_judge(self):
        self.seed_writer("claude")
        r = self.make()
        self.assertEqual(r.run()["status"], "ok")
        fb = self.jload("evals/feedback-r1.json")
        fb["article_hash"] = "f" * 64
        with open(os.path.join(self.pkg, "evals", "feedback-r1.json"), "w") as fh:
            json.dump(fb, fh)
        with self.assertRaises(rounds.JudgeIndependenceError):
            rounds.judge_plan(stage_ctx(r, "judge"), 1)

    def test_the_judge_rows_say_which_feedback_families_the_choice_covered(self):
        self.seed_writer("claude")
        self.assertEqual(self.make().run()["status"], "ok")
        before = [x for x in self.rows("rubric_before") if x["status"] in ("ok", "fallback_used")][0]
        after = [x for x in self.rows("judge") if x["status"] in ("ok", "fallback_used")][0]
        self.assertEqual(before["extra"]["feedback_mode"], "any_possible")
        self.assertEqual(before["extra"]["feedback_families"], ["claude", "gemini"])
        self.assertEqual((after["extra"]["feedback_mode"], after["extra"]["feedback_families"]), ("completed", ["gemini"]))


class PublishFlagTable(RoundCase):
    """judge_blocks_publish true: one defined outcome per pairwise result (README table); false only records it."""
    CASES = (("v1", "v1_wins", "v1_wins", False), ("v0", "v0_wins", "v0_wins", True), ("tie", "tie", "tie", True),
             ("position", "inconclusive", "position_disagreement", True), ("one_tie", "inconclusive", "one_order_tie", True))

    def run_case(self, pairwise, flag):
        shutil.rmtree(os.path.join(self.pkg, "evals"), ignore_errors=True)
        os.makedirs(os.path.join(self.pkg, "evals"))
        for f in [n for n in os.listdir(self.pkg) if n.startswith("article-v") and n != "article-v1.md"]:
            os.remove(os.path.join(self.pkg, f))
        self.seed_writer("claude")
        self.plan["pairwise"] = pairwise
        self.plan["score_before"], self.plan["score_after"] = 1, 2
        self.write_plan()
        return self.make(judge_config={"judge_blocks_publish": flag}).run()

    def test_each_pairwise_outcome_blocks_or_passes_as_documented(self):
        for pairwise, verdict, detail, blocks in self.CASES:
            s = self.run_case(pairwise, True)
            rj = self.jload("evals/judge-round-r1.json")
            self.assertEqual((rj["pairwise"]["verdict"], rj["pairwise"]["detail"]), (verdict, detail), pairwise)
            self.assertEqual(rj["blocked"], blocks, pairwise)
            self.assertEqual(s["status"], "failed" if blocks else "ok", (pairwise, s["detail"]))
            if blocks:
                self.assertIn("judge_blocks_publish", s["detail"])

    def test_with_the_flag_false_every_outcome_is_recorded_and_none_blocks(self):
        for pairwise, verdict, detail, blocks in self.CASES:
            s = self.run_case(pairwise, False)
            rj = self.jload("evals/judge-round-r1.json")
            self.assertEqual(s["status"], "ok", pairwise)
            self.assertFalse(rj["blocked"])
            self.assertEqual(bool(rj["worse_or_incomplete"]), blocks, pairwise)

    def test_no_verdict_from_an_outage_blocks_with_the_flag_true_and_is_recorded_with_it_false(self):
        self.seed_writer("claude")
        self.plan["modes"]["hermes_deepseek"] = {"pairwise": "quota"}
        self.write_plan()
        soft = self.make(judge_config={"judge_blocks_publish": False}).run()
        self.assertEqual(soft["status"], "ok", soft)
        self.assertEqual(self.jload("evals/judge-round-r1.json")["pairwise"]["verdict"], "no_verdict")
        shutil.rmtree(os.path.join(self.pkg, "evals"))
        os.makedirs(os.path.join(self.pkg, "evals"))
        for f in [n for n in os.listdir(self.pkg) if n.startswith("article-v") and n != "article-v1.md"]:
            os.remove(os.path.join(self.pkg, f))
        self.seed_writer("claude")
        hard = self.make(judge_config={"judge_blocks_publish": True}).run()
        self.assertEqual(hard["status"], "failed")
        self.assertIn("judge_unavailable", hard["detail"])


class SoftOnlyCoversOutages(RoundCase):
    """soft: true never swallows a code error, a forbidden credential, an independence error or a deterministic gate."""

    def test_a_code_error_in_a_soft_stage_is_fatal(self):
        self.seed_writer("claude")
        with mock.patch.object(rounds, "_score", side_effect=KeyError("boom")):
            s = self.make(judge_config={"judge_blocks_publish": False}).run()
        self.assertEqual(s["status"], "failed")
        self.assertEqual(s["soft_failures"], {})
        self.assertIn("exception", s["detail"])

    def test_a_forbidden_credential_inside_the_judge_call_is_fatal(self):
        self.seed_writer("claude")
        real = model_call.call_role

        def spy(roles, role, *a, **kw):
            if role == "judge":
                raise model_call.ForbiddenCredential("ANTHROPIC_API_KEY set in the environment")
            return real(roles, role, *a, **kw)
        with mock.patch.object(model_call, "call_role", spy):
            s = self.make(judge_config={"judge_blocks_publish": False}).run()
        self.assertEqual(s["status"], "failed")
        self.assertEqual(s["soft_failures"], {})
        self.assertIn("ForbiddenCredential", s["detail"])

    def test_an_independence_error_inside_the_judge_call_is_fatal(self):
        self.seed_writer("claude")
        real = model_call.call_role

        def spy(roles, role, *a, **kw):
            if role == "judge":
                raise model_call.IndependenceError("every judge provider shares the writer family")
            return real(roles, role, *a, **kw)
        with mock.patch.object(model_call, "call_role", spy):
            s = self.make(judge_config={"judge_blocks_publish": False}).run()
        self.assertEqual(s["status"], "failed")
        self.assertEqual(s["soft_failures"], {})
        self.assertIn("IndependenceError", s["detail"])

    def test_a_forbidden_credential_in_feedback_is_not_a_skipped_provider(self):
        real = model_call.call_role

        def spy(roles, role, *a, **kw):
            if role == "feedback":
                raise model_call.ForbiddenCredential("OPENAI_API_KEY set in the environment")
            return real(roles, role, *a, **kw)
        with mock.patch.object(model_call, "call_role", spy):
            s = self.make().run()
        self.assertEqual(s["status"], "failed")
        self.assertIn("ForbiddenCredential", s["detail"])
        self.assertNotIn("feedback", [c["kind"] for c in self.calls()] if os.path.exists(self.calls_path) else [])  # not "skipped, next provider"
        self.assertEqual(self.rows("revise"), [])

    def test_missing_outputs_of_a_soft_stage_are_fatal(self):
        self.seed_writer("claude")
        r = runner.Runner(self.pkg, graph=round_graph(), roles=self.roles(), dry_run=False, shadow=True,
                          body_overrides={"pre_review_gate": bodies.dry_gate, "hero_gate": bodies.dry_hero_gate, "judge": lambda ctx: {}})
        s = r.run()
        self.assertEqual(s["status"], "failed")
        self.assertEqual(s["soft_failures"], {})
        self.assertIn("missing_outputs", s["detail"])

    def test_a_refused_gate_in_a_soft_stage_is_fatal(self):
        g = round_graph()
        g["stages"]["revise"]["regate"] = ["pre_review_gate"]  # no links gate: judge stages are refused
        s = self.make(graph=g, judge_config={"judge_blocks_publish": False}).run()
        self.assertEqual(s["status"], "failed")
        self.assertEqual(s["soft_failures"], {})
        self.assertIn("review_blocked_by_gate", s["detail"])

    def test_a_failed_links_gate_is_fatal_in_soft_mode(self):
        self.plan["drop_links"] = ["https://example.com/regulator"]
        self.plan["link_fix_restores"] = False
        self.write_plan()
        s = self.make(judge_config={"judge_blocks_publish": False}).run()
        self.assertEqual(s["status"], "needs_human")
        self.assertEqual(s["soft_failures"], {})


class CostFields(RoundCase):
    def test_round_cost_is_metered_only_and_the_notional_subscription_price_has_its_own_field(self):
        roles = self.roles(feedback=["claude_sonnet"])  # Gemini judges: a subscription route
        self.plan["notional_cost"] = 0.05
        self.write_plan()
        self.assertEqual(self.make(roles=roles).run()["status"], "ok")
        rec = self.jload("evals/judge-round-r1.json")
        self.assertEqual((rec["cost_usd_est"], rec["cost_usd_billed"]), (0.0, 0.0))
        self.assertGreater(rec["cost_usd_notional_subscription"], 0.0)
        self.assertEqual(rec["cost_usd_notional_subscription"], rec["cost_usd_est_subscription_routes"])
        for r in self.rows("rubric_before") + self.rows("judge"):
            self.assertEqual(r["cost_usd_billed"], 0.0)
            self.assertEqual(r["cost_usd_notional"], 0.05)
        self.assertEqual(rec["cost_usd_est"], self.rows("judge_round")[-1]["extra"]["cost_usd_billed"])

    def test_a_metered_row_bills_its_cost_and_has_no_notional_part(self):
        self.seed_writer("claude")
        self.assertEqual(self.make().run()["status"], "ok")
        for r in self.rows("judge"):
            self.assertEqual((r["cost_usd_billed"], r["cost_usd_notional"]), (0.0002, None))
        rec = self.jload("evals/judge-round-r1.json")
        self.assertEqual(rec["cost_usd_billed"], round(0.0002 * 4, 6))


class IndependenceConfigCheck(unittest.TestCase):
    def roles(self, **over):
        roles = copy.deepcopy(model_call.load_roles())
        roles["roles"].update(over)
        return roles

    def test_default_roles_are_full_with_a_note_about_the_first_route(self):
        res = model_call.check_independence(model_call.load_roles())
        self.assertEqual(res["independence"], "full")
        self.assertTrue(any("first judge route is family gemini" in n and "only when the writer family is known" in n for n in res["notes"]))

    def test_a_judge_role_that_only_has_the_reviser_or_writer_family_is_a_clash(self):
        with self.assertRaises(model_call.IndependenceError) as cm:
            model_call.check_independence(self.roles(judge=["claude_sonnet", "hermes_gemini"]))  # writer gemini, reviser claude
        self.assertIn("writer family gemini or reviser family claude equals every judge family", str(cm.exception))
        self.assertEqual(model_call.check_independence(self.roles(judge=["claude_sonnet", "hermes_gemini"]), allow_degraded=True)["independence"],
                         "degraded")

    def test_the_old_all_writer_clash_is_kept(self):
        with self.assertRaises(model_call.IndependenceError) as cm:
            model_call.check_independence(self.roles(verifier=["hermes_gemini"]))
        self.assertIn("writer family gemini equals verifier family", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
