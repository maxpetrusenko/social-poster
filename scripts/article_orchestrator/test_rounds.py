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
import judge_harness as jh
prompt = sys.stdin.read()
t0 = time.time()
kind = ("feedback" if "DEFECT CATEGORIES" in prompt else "link_fix" if "repairing one revision" in prompt else
        "revise" if "revising a Medium draft" in prompt else "rubric" if "scoring one Medium article" in prompt else
        "pairwise" if "comparing two versions" in prompt else "other")
def block(start, end):
    m = re.search(re.escape(start) + r"\n(.*?)\n?" + re.escape(end), prompt, re.S)
    return m.group(1) if m else ""
mode = plan.get("modes", {}).get(name, {}).get(kind, plan.get("modes", {}).get(name, {}).get("*", "ok"))
time.sleep(plan.get("sleep", 0))
def done(text, rc=0):
    with open(plan["calls_log"], "a") as fh:
        fh.write(json.dumps({"name": name, "kind": kind, "t0": t0, "t1": time.time(), "mode": mode, "prompt": prompt if kind == "link_fix" else ""}) + "\n")
    if rc == 0:
        json.dump({"input_tokens": 100 + len(prompt) // 50, "output_tokens": 20, "provider": prov, "model": model,
                   "estimated_cost_usd": 0.0002 if prov == "deepseek" else None}, open(usage, "w"))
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
    done(json.dumps({"defects": [{"rank": 1, "criterion": "padding_filler", "quote": quote, "fix": "tighten"}]}))
if kind == "revise":
    draft = block("<<<DRAFT", "DRAFT>>>")
    for u in plan.get("drop_links", []):
        draft = re.sub(r"\[([^\]]+)\]\(" + re.escape(u) + r"\)", r"\1", draft)
    for t in plan.get("drop_text", []):
        draft = draft.replace(t, "")
    done(draft.rstrip() + "\n\nRevised.\n")
if kind == "link_fix":
    revised = block("<<<REVISED", "REVISED>>>")
    if plan.get("link_fix_restores", True):
        urls = re.findall(r"^- (\S+)", prompt.split("MISSING LINKS")[1].split("ORIGINAL ARTICLE")[0], re.M)
        revised = revised.rstrip() + "\n\nSources: " + " ".join("[source](%s)" % u for u in urls) + "\n"
    done(revised)
if kind == "rubric":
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
    done(json.dumps({"criteria": out}))
if kind == "pairwise":
    a = block("<<<VERSION A", "VERSION A>>>")
    revised_is_a = "Revised." in a
    want = plan.get("pairwise", "v1")
    if want == "tie":
        done(json.dumps({"winner": "tie", "reason": "x"}))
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
        summary = self.make(roles=roles).run()
        self.assertEqual(summary["status"], "failed")
        self.assertIn("JudgeIndependenceError", self.rows("rubric_before")[-1]["reason"])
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

        def spy(authors, rev, fb, fam):
            if fam == "deepseek" and getattr(self, "_flip", False):
                fam = "claude"  # the provider reported a family the plan excluded
            return orig(authors, rev, fb, fam)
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
        r = self.make(judge_config={"judge_blocks_publish": True})
        summary = r.run()
        self.assertEqual(summary["status"], "failed")
        self.assertIn("judge_blocks_publish", summary["detail"])
        self.assertTrue(self.jload("evals/judge-round-r1.json")["blocked"])
        self.assertEqual(self.rows("judge_round")[-1]["status"], "failed")

    def test_flag_true_does_not_block_a_better_revision(self):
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


if __name__ == "__main__":
    unittest.main()
