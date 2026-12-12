"""Tests for the article orchestrator core. No model calls, no network.

Run: python3 -m unittest scripts/article_orchestrator/test_orchestrator.py  (npm run test:orchestrator)
"""
import copy
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.dirname(HERE)
REPO = os.path.dirname(SCRIPTS)
sys.path.insert(0, SCRIPTS)

from article_orchestrator import bodies, hero, model_call, preflight, runner  # noqa: E402

REAL_PREFLIGHT_CHECK = preflight.check  # tests of the preflight stage itself put this back

PARSE = lambda s: datetime.strptime(s, "%Y-%m-%dT%H:%M:%S.%fZ").timestamp()  # noqa: E731
FORBIDDEN = model_call.FORBIDDEN_ENV + model_call.DEEPSEEK_ENV


def _host_ok_check(runner, cfg=None, locate=None):
    return {"ok": True, "dryRun": False, "tools": {}, "problems": [], "warnings": [], "stages": sorted(runner.stages)}


class _CleanEnv(object):
    """The environment without credentials, and a preflight that passes: a unit test must not depend on which tools the host
    has (hermes, yt-dlp, post-media). The preflight tests restore the real check."""

    def __init__(self):
        self.env = mock.patch.dict(os.environ, {k: v for k, v in os.environ.items() if k not in FORBIDDEN}, clear=True)
        self.pf = mock.patch.object(preflight, "check", _host_ok_check)

    def start(self):
        self.env.start()
        self.pf.start()

    def stop(self):
        self.pf.stop()
        self.env.stop()

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *exc):
        self.stop()
        return False


def clean_env():
    return _CleanEnv()


def default_graph():
    return runner.load_graph()


def stage(needs=(), timeout=5, cmd=None, **kw):
    s = {"needs": list(needs), "timeout_s": timeout, "kind": "code", "outputs": [], "fallback": None,
         "on_timeout": "fail"}
    if cmd is not None:
        s["cmd"] = cmd
    s.update(kw)
    return s


LONG = "# A Fake Title For The Dry Run\n\n### A fake subtitle for the dry run\n\n" + "A sentence about a ledger in a locked drawer. " * 50  # long enough for min_chars checks


def put(path, text):
    with open(path, "w") as fh:
        fh.write(text)


def log_rows(pkg, preflight=False):
    """Rows of the stage log. A real (non-dry) run starts with a preflight row that tests of other stages do not look at."""
    with open(os.path.join(pkg, "evals", "stage-log.jsonl")) as fh:
        rows = [json.loads(l) for l in fh if l.strip()]
    return rows if preflight else [r for r in rows if r.get("stage") != "preflight"]


def seed_inputs(pkg, graph=None, **kw):
    """Run pick, intake, research and research_gate (dry bodies, so the real intake and research_sources gates run on fake
    files) so that a test of a later stage starts from a package whose inputs gates are ok."""
    for sid in ("pick", "intake", "research", "research_gate"):
        r = runner.Runner(pkg, graph=graph or default_graph(), dry_run=True, shadow=True, only=sid, **kw)
        assert r.run()["status"] == "ok", sid


class TmpCase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="orch-test-")
        self.pkg = os.path.join(self.root, "pkg")
        os.makedirs(self.pkg)
        self.addCleanup(shutil.rmtree, self.root, True)
        p = clean_env()
        p.start()
        self.addCleanup(p.stop)

    def dry(self, graph=None, roles=None, **kw):
        kw.setdefault("dry_run", True)
        kw.setdefault("shadow", True)
        return runner.Runner(self.pkg, graph=graph or default_graph(), roles=roles, **kw)


class GraphValidation(unittest.TestCase):
    def test_default_graph_is_valid_and_has_the_declared_shape(self):
        g = default_graph()
        runner.validate_graph(g, model_call.load_roles())
        self.assertEqual(list(g["stages"]), ["preflight", "pick", "intake", "research", "research_gate", "strategy_brief", "hero_brief", "write_v1",
                                             "pre_review_gate", "gate_fix", "hero_image", "hero_gate", "rubric_before",
                                             "feedback", "revise", "links_retained", "link_fix", "judge", "pairwise_ab",
                                             "pairwise_ba", "judge_round", "verify_score", "title_gate", "prepublish", "package_gate", "preview"])
        st = g["stages"]
        self.assertEqual(st["pick"]["needs"], ["preflight"])  # every tool and route is checked before anything else
        self.assertTrue(st["preflight"]["always_run"])
        self.assertEqual(st["intake"]["needs"], ["pick"])
        self.assertEqual(st["research"]["needs"], ["intake"])  # the question is the title and the claims of the transcript
        self.assertEqual(st["research_gate"]["needs"], ["research"])
        self.assertEqual(st["strategy_brief"]["needs"], ["intake", "research_gate"])  # only gated research reaches a model
        self.assertEqual(st["hero_brief"]["needs"], ["strategy_brief"])  # from brief.yaml: runs beside write_v1
        self.assertEqual(st["hero_gate"]["needs"], ["hero_image"])
        for sid in ("rubric_before", "feedback"):  # no model review before both gates; the two do not depend on each other
            self.assertEqual(st[sid]["needs"], ["pre_review_gate", "hero_gate"])
        self.assertEqual(st["revise"]["needs"], ["feedback", "rubric_before"])
        self.assertEqual(st["revise"]["regate"], ["links_retained", "pre_review_gate", "hero_gate"])
        for sid in ("judge", "pairwise_ab", "pairwise_ba"):
            self.assertEqual(st[sid]["needs"], ["revise"])
        self.assertIn("hero_gate", st["package_gate"]["needs"])
        self.assertEqual(st["hero_image"]["regate"], "pre_review_gate")  # the article gains the image and caption
        self.assertIn("pre_review_gate", st["hero_image"]["needs"])

    def test_cycle_unknown_dependency_missing_timeout_are_hard_errors(self):
        with self.assertRaisesRegex(runner.GraphError, "cycle"):
            runner.validate_graph({"stages": {"a": stage(["b"]), "b": stage(["a"])}})
        with self.assertRaisesRegex(runner.GraphError, "unknown dependency"):
            runner.validate_graph({"stages": {"a": stage(["nope"])}})
        bad = stage()
        del bad["timeout_s"]
        with self.assertRaisesRegex(runner.GraphError, "timeout"):
            runner.validate_graph({"stages": {"a": bad}})
        with self.assertRaisesRegex(runner.GraphError, "timeout"):
            runner.validate_graph({"stages": {"a": stage(timeout=0)}})
        with self.assertRaisesRegex(runner.GraphError, "max_runs"):
            runner.validate_graph({"stages": {"a": stage(max_runs=3)}})
        with self.assertRaisesRegex(runner.GraphError, "role"):
            runner.validate_graph({"stages": {"a": stage(kind="model")}})


class Parallel(TmpCase):
    def test_parallel_group_overlaps(self):
        g = {"stages": {"a": stage(cmd=["sh", "-c", "sleep 0.5"]), "b": stage(cmd=["sh", "-c", "sleep 0.5"]),
                        "c": stage(cmd=["sh", "-c", "sleep 0.5"])}}
        t0 = time.monotonic()
        summary = runner.Runner(self.pkg, graph=g).run()
        wall = time.monotonic() - t0
        self.assertEqual(summary["status"], "ok")
        self.assertLess(wall, 1.2)
        rows = {r["stage"]: r for r in log_rows(self.pkg)}
        starts = [PARSE(r["start"]) for r in rows.values()]
        ends = [PARSE(r["end"]) for r in rows.values()]
        self.assertLess(max(starts), min(ends), "intervals must overlap")
        print("\nparallel overlap: wall %.3f s for 3x0.5 s stages, latest start %.3f s before earliest end"
              % (wall, min(ends) - max(starts)))

    def test_default_graph_runs_hero_brief_beside_write_v1(self):
        g = default_graph()
        for sid in ("hero_brief", "write_v1"):
            g["stages"][sid]["cmd"] = ["sh", "-c", "sleep 0.4"]
            g["stages"][sid]["kind"] = "code"
            g["stages"][sid].pop("role", None)
            g["stages"][sid]["outputs"] = []
        g["stages"]["pre_review_gate"]["needs"] = ["write_v1", "hero_brief"]
        r = self.dry(g)
        r.run()
        rows = {x["stage"]: x for x in log_rows(self.pkg)}
        self.assertLess(max(PARSE(rows[s]["start"]) for s in ("hero_brief", "write_v1")),
                        min(PARSE(rows[s]["end"]) for s in ("hero_brief", "write_v1")))
        self.assertGreaterEqual(PARSE(rows["hero_brief"]["start"]), PARSE(rows["strategy_brief"]["end"]) - 0.001)
        self.assertGreaterEqual(PARSE(rows["write_v1"]["start"]), PARSE(rows["strategy_brief"]["end"]) - 0.001)
        self.assertGreaterEqual(PARSE(rows["research"]["start"]), PARSE(rows["intake"]["end"]) - 0.001)


class Timeouts(TmpCase):
    def test_timeout_kills_process_group_and_runs_fallback_stage(self):
        pidfile = os.path.join(self.pkg, "child.pid")
        slow = stage(timeout=0.8, on_timeout="fallback", fallback="alt",
                     cmd=["sh", "-c", "sleep 60 & echo $! > %s; wait" % pidfile])
        g = {"stages": {"slow": slow, "alt": stage(fallback_only=True, cmd=["sh", "-c", "true"]), "after": stage(["slow"], cmd=["true"])}}
        t0 = time.monotonic()
        summary = runner.Runner(self.pkg, graph=g).run()
        self.assertLess(time.monotonic() - t0, 6)
        self.assertEqual(summary["status"], "ok")
        rows = [r for r in log_rows(self.pkg) if r["stage"] == "slow"]
        self.assertEqual([r["status"] for r in rows], ["timeout", "fallback_used"])
        self.assertEqual(rows[0]["exit_code"], 124)
        with open(pidfile) as fh:
            pid = int(fh.read().strip())
        time.sleep(0.1)
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)
        self.assertIn("after", [r["stage"] for r in log_rows(self.pkg)])

    def test_timeout_with_on_timeout_fail_fails_the_run(self):
        g = {"stages": {"slow": stage(timeout=0.5, cmd=["sleep", "30"]), "after": stage(["slow"], cmd=["true"])}}
        summary = runner.Runner(self.pkg, graph=g).run()
        self.assertEqual(summary["status"], "failed")
        self.assertEqual([r["status"] for r in log_rows(self.pkg)], ["timeout"])

    def test_model_timeout_falls_back_to_next_provider(self):
        roles = exec_roles(self.root, [("slowp", "sleep 30; echo late"), ("fastp", "echo fine")])
        g = {"stages": {"write_v1": stage(kind="model", role="writer", timeout=0.8, on_timeout="fallback", fallback=["fastp"])}}
        r = runner.Runner(self.pkg, graph=g, roles=roles, body_overrides={"write_v1": lambda ctx: ctx.call_model("writer", "hi")})
        # independence needs judge/verifier roles; give them another family
        self.assertEqual(r.run()["status"], "ok")
        rows = log_rows(self.pkg)
        self.assertEqual([(x["provider"], x["status"]) for x in rows if x["stage"] == "write_v1"],
                         [("slowp", "timeout"), ("fastp", "fallback_used")])


def exec_roles(root, specs, family_cycle=("gpt", "claude", "deepseek")):
    """roles.json shape with exec providers, each running `sh -c <script>`; writer list = specs."""
    provs, names = {}, []
    for i, (name, script) in enumerate(specs):
        provs[name] = {"kind": "exec", "model": "m", "family": family_cycle[0], "enabled": True, "prompt_via": "stdin",
                       "billing": "subscription", "billing_evidence": "test", "cmd": ["sh", "-c", script]}
        names.append(name)
    provs["judgep"] = {"kind": "exec", "model": "m", "family": family_cycle[1], "enabled": True, "billing": "subscription",
                       "billing_evidence": "test", "cmd": ["sh", "-c", "cat >/dev/null; echo j"]}
    provs["verip"] = {"kind": "exec", "model": "m", "family": family_cycle[2], "enabled": True, "billing": "subscription",
                      "billing_evidence": "test", "cmd": ["sh", "-c", "cat >/dev/null; echo v"]}
    return {"providers": provs, "roles": {"writer": names, "judge": ["judgep"], "taste": ["judgep"], "verifier": ["verip"]}}


class GateRule(TmpCase):
    def test_failing_gate_never_reaches_judge_and_gate_fix_is_capped_at_two(self):
        fail = LONG + "[[FAIL]]\n"
        r = self.dry(fake_texts={"write_v1": fail, "gate_fix": fail})
        summary = r.run()
        self.assertEqual(summary["status"], "needs_human")
        self.assertTrue(os.path.exists(summary["needs_human"]["gate_report"]))
        rows = log_rows(self.pkg)
        stages = [x["stage"] for x in rows]
        self.assertEqual(r.gate_fix_runs(), 2)
        self.assertEqual(stages.count("gate_fix"), 2)
        self.assertEqual(stages.count("pre_review_gate"), 3)
        for forbidden in ("judge", "hero_image", "revise", "verify_score", "package_gate"):
            self.assertNotIn(forbidden, stages)

    def test_one_gate_fix_repairs_and_the_run_completes(self):
        r = self.dry(fake_texts={"write_v1": LONG + "[[FAIL]]\n"})
        summary = r.run()
        self.assertEqual(summary["status"], "ok")
        self.assertEqual(r.gate_fix_runs(), 1)
        gates = [x for x in log_rows(self.pkg) if x["stage"] == "pre_review_gate"]
        self.assertEqual([g["status"] for g in gates][:2], ["failed", "ok"])
        self.assertTrue(os.path.exists(os.path.join(self.pkg, "evals", "gate-fix", "1-before.md")))

    def test_hand_edited_graph_without_the_dependency_is_still_refused(self):
        g = default_graph()
        g["stages"]["judge"]["needs"] = ["write_v1"]
        g["stages"]["verify_score"]["needs"] = ["write_v1"]
        r = self.dry(g, fake_texts={"write_v1": LONG + "[[FAIL]]\n", "gate_fix": LONG + "[[FAIL]]\n"})
        summary = r.run()
        rows = log_rows(self.pkg)
        judge = [x for x in rows if x["stage"] == "judge"]
        self.assertTrue(judge)
        self.assertTrue(all(x["status"] == "failed" and "review_blocked_by_gate" in x["reason"] for x in judge))
        self.assertNotIn("ok", [x["status"] for x in judge])
        self.assertIn(summary["status"], ("failed", "needs_human"))

    def test_role_relabel_does_not_dodge_the_rule(self):
        g = default_graph()
        g["stages"]["judge"]["role"] = "writer"
        g["stages"]["judge"]["needs"] = ["write_v1"]
        r = self.dry(g, fake_texts={"write_v1": LONG + "[[FAIL]]\n", "gate_fix": LONG + "[[FAIL]]\n"})
        r.run()
        self.assertFalse([x for x in log_rows(self.pkg) if x["stage"] == "judge" and x["status"] == "ok"])

    def test_model_call_for_a_gated_role_inside_any_stage_is_refused(self):
        g = {"stages": {"sneaky": stage(kind="model", role="writer")}}
        r = runner.Runner(self.pkg, graph=g, dry_run=True, shadow=True,
                          body_overrides={"sneaky": lambda ctx: ctx.call_model("judge", "rate this")})
        with open(os.path.join(self.pkg, "article-v1.md"), "w") as fh:
            fh.write("text\n")
        self.assertEqual(r.run()["status"], "failed")
        row = log_rows(self.pkg)[-1]
        self.assertIn("review_blocked_by_gate", row["reason"])

    def test_only_judge_without_a_gate_row_is_refused_and_stale_hash_is_refused(self):
        with open(os.path.join(self.pkg, "article-v1.md"), "w") as fh:
            fh.write("text\n")
        seed_inputs(self.pkg)
        r = self.dry(only="feedback")
        self.assertEqual(r.run()["status"], "failed")
        self.assertIn("review_blocked_by_gate", log_rows(self.pkg)[-1]["reason"])
        # a passing gate for the old text does not cover edited text
        r2 = self.dry(only="pre_review_gate")
        self.assertEqual(r2.run()["status"], "ok")
        # a hero on disk makes the hero gate row a precondition even before any gate has run
        raw = os.path.join(self.pkg, "raw.png")
        hero.write_png(raw, 1600, 900)
        hero.write_hero(self.pkg, hero.ok("dry_run", raw, "none", "dry"), {"image_prompt": "p", "headline": "H", "caption": "c"})
        os.remove(raw)
        # the hero gate row is a second precondition: a passing pre_review_gate alone is not enough
        r2b = self.dry(only="feedback")
        self.assertEqual(r2b.run()["status"], "failed")
        self.assertIn("hero_gate", log_rows(self.pkg)[-1]["reason"])
        self.assertEqual(self.dry(only="hero_gate").run()["status"], "ok")
        r3 = self.dry(only="feedback")
        self.assertEqual(r3.run()["status"], "ok")
        # text edited after the gates: their rows are stale, so the runner re-runs them (in order) before the model review
        with open(os.path.join(self.pkg, "article-v1.md"), "a") as fh:
            fh.write("edited after the gate\n")
        _, new_hash = bodies.current_article(self.pkg)
        r4 = self.dry(only="feedback")
        self.assertEqual(r4.run()["status"], "ok")
        rows = log_rows(self.pkg)
        regated = [x["stage"] for x in rows if x.get("article_hash") == new_hash and x["stage"] in ("pre_review_gate", "hero_gate")]
        self.assertEqual(regated, ["pre_review_gate", "hero_gate"])
        # an edit the gate rejects is still refused: the automatic re-run does not pass a failing text
        with open(os.path.join(self.pkg, "article-v1.md"), "a") as fh:
            fh.write("[[FAIL]]\n")
        r5 = self.dry(only="feedback")
        self.assertEqual(r5.run()["status"], "failed")
        self.assertIn("review_blocked_by_gate", log_rows(self.pkg)[-1]["reason"])

    def test_cap_survives_a_new_runner_instance(self):
        fail = LONG + "[[FAIL]]\n"
        self.dry(fake_texts={"write_v1": fail, "gate_fix": fail}).run()
        r = self.dry(fake_texts={"gate_fix": fail}, only="pre_review_gate")
        self.assertEqual(r.run()["status"], "needs_human")
        self.assertEqual(r.gate_fix_runs(), 2)


class Resume(TmpCase):
    def test_resume_skips_matching_stages_and_invalidates_on_changed_input(self):
        self.dry().run()
        first = len(log_rows(self.pkg))
        s2 = self.dry(resume=True).run()
        self.assertEqual(s2["status"], "ok")
        new = log_rows(self.pkg)[first:]
        by = {}
        for x in new:
            by.setdefault(x["stage"], []).append(x["status"])
        for sid in ("pick", "intake", "research", "strategy_brief", "write_v1", "judge", "revise", "verify_score"):
            self.assertEqual(by[sid], ["skipped_resume"], sid)
        # change an upstream output: write_v1 input hash no longer matches, so it runs again
        with open(os.path.join(self.pkg, "brief.yaml"), "a") as fh:
            fh.write("stance: changed\n")
        before = len(log_rows(self.pkg))
        self.dry(resume=True).run()
        by = {}
        for x in log_rows(self.pkg)[before:]:
            by.setdefault(x["stage"], []).append(x["status"])
        self.assertEqual(by["strategy_brief"], ["skipped_resume"])
        self.assertIn(by["write_v1"][0], ("ok", "fallback_used"))

    def test_resume_requires_outputs_to_exist(self):
        self.dry().run()
        os.remove(os.path.join(self.pkg, "assets", "hero.json"))
        before = len(log_rows(self.pkg))
        self.dry(resume=True).run()
        hero = [x for x in log_rows(self.pkg)[before:] if x["stage"] == "hero_image"]
        self.assertEqual(hero[0]["status"], "ok")


class Independence(TmpCase):
    def same_family_roles(self):
        roles = model_call.load_roles()
        roles = copy.deepcopy(roles)
        roles["roles"]["writer"] = ["claude_sonnet"]
        roles["roles"]["judge"] = ["claude_opus"]
        return roles

    def test_same_family_writer_and_judge_fails_before_any_model_call(self):
        r = self.dry(roles=self.same_family_roles())
        summary = r.run()
        self.assertEqual(summary["status"], "failed")
        self.assertIn("independence_failed", summary["detail"])
        rows = log_rows(self.pkg)
        self.assertEqual([x["stage"] for x in rows], ["_independence"])
        self.assertEqual(rows[0]["status"], "failed")

    def test_degraded_flag_records_independence_and_reason(self):
        roles = self.same_family_roles()
        roles["roles"]["judge"] = ["claude_opus", "hermes_deepseek"]  # the round judge never uses the writer's family
        roles["roles"]["verifier"] = ["claude_opus"]
        r = self.dry(roles=roles, allow_degraded=True)
        summary = r.run()
        self.assertEqual(summary["status"], "ok", summary)
        rows = log_rows(self.pkg)
        self.assertEqual(rows[0]["stage"], "_independence")
        self.assertIn("degraded", rows[0]["reason"])
        self.assertTrue(all(x["independence"] == "degraded" for x in rows))
        self.assertTrue(all("writer family claude equals verifier family" in x["independence_reason"] for x in rows))

    def test_default_roles_have_full_independence_and_unproven_routes_are_disabled(self):
        roles = model_call.load_roles()
        self.assertEqual(model_call.check_independence(roles)["independence"], "full")
        for name in ("codex_cli", "agy", "gemini_cli"):
            self.assertFalse(roles["providers"][name]["enabled"], name)


class ModelCalls(TmpCase):
    def call(self, roles, role="writer", **kw):
        attempts = []
        res = model_call.call_role(roles, role, "prompt", time.monotonic() + 10, on_attempt=attempts.append, **kw)
        return res, attempts

    def test_quota_then_auth_move_to_next_provider_without_retrying_the_same_one(self):
        counter = os.path.join(self.root, "count")
        quota = "echo run >> %s; cat >/dev/null; echo 'Usage Limit Reached, resets in 4 days' >&2; exit 1" % counter
        auth = "cat >/dev/null; echo 'HTTP 401: not logged in' >&2; exit 1"
        roles = exec_roles(self.root, [("p1", quota), ("p2", auth), ("p3", "cat >/dev/null; echo hello")])
        res, attempts = self.call(roles)
        self.assertEqual(res.text, "hello")
        self.assertEqual([(a["provider"], a["status"], a["reason"]) for a in attempts],
                         [("p1", "failed", "QuotaExceeded"), ("p2", "failed", "AuthRequired"), ("p3", "fallback_used", None)])
        with open(counter) as fh:
            self.assertEqual(fh.read().count("run"), 1)

    def test_classification_patterns(self):
        for text, cls in (("Usage Limit Reached", model_call.QuotaExceeded), ("you've hit your usage limit", model_call.QuotaExceeded),
                          ("HTTP 429 too many requests", model_call.QuotaExceeded), ("Not logged in", model_call.AuthRequired),
                          ("Error: HTTP 401 Unauthorized", model_call.AuthRequired), ("all fine", None)):
            self.assertIs(model_call.classify(stderr=text), cls, text)

    def test_malformed_and_unclassified_failure_do_not_fall_through(self):
        roles = exec_roles(self.root, [("p1", "cat >/dev/null; true"), ("p2", "echo never")])
        with self.assertRaises(model_call.Malformed):
            self.call(roles)
        roles = exec_roles(self.root, [("p1", "cat >/dev/null; echo boom >&2; exit 3"), ("p2", "echo never")])
        with self.assertRaises(model_call.ProviderFailed):
            self.call(roles)

    def test_all_providers_failing_raises(self):
        roles = exec_roles(self.root, [("p1", "cat >/dev/null; echo 'Usage limit reached' >&2; exit 1")])
        with self.assertRaises(model_call.AllProvidersFailed):
            self.call(roles)

    def test_claude_cli_usage_parse_and_error_envelope(self):
        stub = os.path.join(self.root, "claude")
        with open(stub, "w") as fh:
            fh.write("#!/bin/sh\ncat >/dev/null\nif [ -n \"$STUB_ERR\" ]; then echo '{\"is_error\":true,\"result\":\"Usage Limit Reached\"}'; exit 1; fi\n"
                     "echo '{\"result\":\"the answer\",\"usage\":{\"input_tokens\":11,\"output_tokens\":7,"
                     "\"cache_read_input_tokens\":5,\"cache_creation_input_tokens\":3}}'\n")
        os.chmod(stub, 0o755)
        roles = {"providers": {"c": {"kind": "claude_cli", "model": "sonnet", "family": "claude", "enabled": True,
                                     "billing": "subscription", "billing_evidence": "t"}},
                 "roles": {"writer": ["c"]}}
        with mock.patch.dict(os.environ, {"ORCH_CLAUDE_BIN": stub}):
            res, _ = self.call(roles)
            self.assertEqual(res.text, "the answer")
            self.assertEqual(res.usage, {"input": 11, "output": 7, "cache_read": 5, "cache_creation": 3})
            roles["providers"]["c"]["env"] = {"STUB_ERR": "1"}
            with self.assertRaises(model_call.AllProvidersFailed):
                self.call(roles)

    def test_claude_call_loads_no_user_settings_hooks_or_memory(self):
        stub = os.path.join(self.root, "claude-argv")
        argv_file = os.path.join(self.root, "argv.txt")
        with open(stub, "w") as fh:
            fh.write("#!/bin/sh\ncat >/dev/null\nfor a in \"$@\"; do printf '%s\\n' \"[$a]\" >> \"" + argv_file + "\"; done\n"
                     "echo '{\"result\":\"the answer\",\"usage\":{\"input_tokens\":1,\"output_tokens\":1}}'\n")
        os.chmod(stub, 0o755)
        roles = {"providers": {"c": {"kind": "claude_cli", "model": "sonnet", "family": "claude", "enabled": True,
                                     "billing": "subscription", "billing_evidence": "t"}},
                 "roles": {"writer": ["c"]}}
        with mock.patch.dict(os.environ, {"ORCH_CLAUDE_BIN": stub}):
            self.call(roles)
        with open(argv_file) as fh:
            argv = fh.read().split("\n")
        i = argv.index("[--setting-sources]")
        self.assertEqual(argv[i + 1], "[]")  # an empty source list: no hooks, CLAUDE.md or memory reach the call
        self.assertIn("[--tools]", argv)

    def test_exec_usage_file_is_read(self):
        script = "cat >/dev/null; echo '{\"input_tokens\": 4, \"output_tokens\": 2}' > {usage_file}; echo ok"
        roles = {"providers": {"h": {"kind": "exec", "model": "m", "family": "x", "enabled": True, "prompt_via": "stdin",
                                     "cmd": ["sh", "-c", script.replace("{usage_file}", "$0"), "{usage_file}"]}},
                 "roles": {"writer": ["h"]}}
        res, _ = self.call(roles)
        self.assertEqual(res.usage["input"], 4)
        self.assertEqual(res.usage["output"], 2)

    def test_api_key_refusal(self):
        roles = exec_roles(self.root, [("p1", "cat >/dev/null; echo hi")])
        for key in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
            with mock.patch.dict(os.environ, {key: "x"}):
                with self.assertRaises(model_call.ForbiddenCredential):
                    self.call(roles)
        self.assertEqual(self.call(roles)[0].text, "hi")

    def test_deepseek_key_goes_only_to_a_provider_with_allow_env_and_api_backup_billing(self):
        roles = model_call.load_roles()
        env = {"DEEPSEEK_API_KEY": "k", "OPENROUTER_API_KEY": "o", "XAI_API_KEY": "x", "PATH": "/usr/bin"}
        with mock.patch.dict(os.environ, env):
            p = dict(roles["providers"]["hermes_deepseek"], name="hermes_deepseek")
            self.assertEqual(model_call.provider_env(p)["DEEPSEEK_API_KEY"], "k")
            for name in roles["providers"]:
                if name != "hermes_deepseek":
                    child = model_call.provider_env(dict(roles["providers"][name], name=name))
                    self.assertFalse([k for k in child if k.endswith("API_KEY")], name)
            self.assertNotIn("OPENROUTER_API_KEY", model_call.provider_env(p))
            named = {"name": "deepseek", "kind": "exec", "billing": "subscription"}
            self.assertNotIn("DEEPSEEK_API_KEY", model_call.provider_env(named))
            with self.assertRaises(model_call.ForbiddenCredential):
                model_call.provider_env({"name": "x", "billing": "subscription", "allow_env": ["DEEPSEEK_API_KEY"]})
            with self.assertRaises(model_call.ForbiddenCredential):
                model_call.provider_env({"name": "x", "billing": "api_backup", "allow_env": ["OPENROUTER_API_KEY"]})

    def test_runner_run_with_forbidden_key_fails_the_stage(self):
        roles = exec_roles(self.root, [("p1", "cat >/dev/null; echo hi")])
        g = {"stages": {"write_v1": stage(kind="model", role="writer")}}
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "x"}):
            r = runner.Runner(self.pkg, graph=g, roles=roles, body_overrides={"write_v1": lambda ctx: ctx.call_model("writer", "p")})
            self.assertEqual(r.run()["status"], "failed")
        self.assertIn("ForbiddenCredential", log_rows(self.pkg)[-1]["reason"])


class LogAndDryRun(TmpCase):
    def test_full_dry_run_and_log_schema(self):
        r = self.dry()
        summary = r.run()
        self.assertEqual(summary["status"], "ok", summary)
        self.assertEqual(summary["disabled"], ["preview"])
        rows = log_rows(self.pkg, preflight=True)
        required = {"stage", "attempt", "start", "end", "seconds", "status", "provider", "model", "family", "usage",
                    "usage_reason", "exit_code", "stderr_tail_path"}
        for x in rows:
            self.assertTrue(required <= set(x), x)
            self.assertIn(x["status"], runner.STATUSES)
            self.assertGreaterEqual(x["seconds"], 0)
            self.assertLessEqual(PARSE(x["start"]), PARSE(x["end"]) + 0.001)
            if x["usage"] is None:
                self.assertTrue(x["usage_reason"])
            else:
                self.assertEqual(set(x["usage"]), {"input", "output", "cache_read", "cache_creation"})
        ran = {x["stage"] for x in rows}
        self.assertEqual(ran, {"preflight", "pick", "intake", "research", "research_gate", "hero_brief", "strategy_brief", "write_v1", "pre_review_gate",
                               "rubric_before", "feedback", "revise", "links_retained", "judge", "pairwise_ab", "pairwise_ba",
                               "judge_round", "hero_image", "hero_gate", "verify_score", "title_gate", "prepublish", "package_gate"})
        model_rows = [x for x in rows if x["stage"] in ("write_v1", "judge", "verify_score")]
        self.assertTrue(all(x["provider"].startswith("fake/") and x["family"] for x in model_rows))
        fam = {x["stage"]: x["family"] for x in model_rows}
        self.assertNotEqual(fam["write_v1"], fam["judge"])
        self.assertNotEqual(fam["write_v1"], fam["verify_score"])
        order = [x["stage"] for x in rows]
        self.assertLess(order.index("pre_review_gate"), order.index("judge"))
        self.assertLess(order.index("pre_review_gate"), order.index("hero_image"))
        gate_rows = [x for x in rows if x["stage"] == "pre_review_gate"]
        self.assertEqual(len(gate_rows), 3, "regate after hero_image and after revise")
        self.assertNotEqual(gate_rows[0]["article_hash"], gate_rows[1]["article_hash"])
        self.assertNotEqual(gate_rows[1]["article_hash"], gate_rows[2]["article_hash"])
        self.assertLess(order.index("hero_image"), order.index("hero_gate"))
        self.assertLess(order.index("hero_gate"), order.index("judge"))

    def test_judge_waits_for_hero_image_and_hero_gate(self):
        self.assertEqual(self.dry().run()["status"], "ok")
        rows = {}
        for x in log_rows(self.pkg):
            if x["stage"] in ("judge", "hero_image", "hero_gate"):
                rows.setdefault(x["stage"], x)
        self.assertGreaterEqual(PARSE(rows["hero_gate"]["start"]), PARSE(rows["hero_image"]["end"]) - 0.001)
        self.assertGreaterEqual(PARSE(rows["judge"]["start"]), PARSE(rows["hero_gate"]["end"]) - 0.001)

    def test_real_mode_unfilled_stage_fails_not_configured(self):
        g = {"stages": {"unfilled": stage(), "package_gate": stage(["unfilled"])}}
        r = runner.Runner(self.pkg, graph=g)
        summary = r.run()
        self.assertEqual(summary["status"], "failed")
        row = log_rows(self.pkg)[0]
        self.assertEqual((row["stage"], row["status"], row["reason"]), ("unfilled", "failed", "not_configured"))
        self.assertNotIn("package_gate", [x["stage"] for x in log_rows(self.pkg)])

    def test_cli_dry_run_and_shadow_root_guard(self):
        out = subprocess.run([sys.executable, os.path.join(SCRIPTS, "run-article-orchestrator.py"), "--article-id", "demo", "--dry-run"],
                             capture_output=True, text=True, cwd=REPO)
        self.assertEqual(out.returncode, 0, out.stderr)
        summary = json.loads(out.stdout)
        self.addCleanup(shutil.rmtree, os.path.dirname(summary["package"]), True)
        self.assertEqual(summary["status"], "ok")
        live = os.path.join(runner.live_root(), "x")
        bad = subprocess.run([sys.executable, os.path.join(SCRIPTS, "run-article-orchestrator.py"), "--article-id", "demo",
                              "--dry-run", "--shadow-root", live], capture_output=True, text=True, cwd=REPO)
        self.assertEqual(bad.returncode, 2)
        self.assertFalse(os.path.exists(live))


# ===================================================================== PR 96 review fixes

def exec_provider(script, **kw):
    p = {"kind": "exec", "model": "m", "family": "x", "enabled": True, "billing": "subscription",
         "billing_evidence": "test", "prompt_via": "stdin", "cmd": ["sh", "-c", script]}
    p.update(kw)
    return p


def one_role_roles(script, **kw):
    return {"providers": {"p": exec_provider(script, **kw)}, "roles": {"writer": ["p"]}}


class ShadowRootConfinement(unittest.TestCase):
    """C1: every reviewer input that wrote into the live workspace must now be refused."""

    def setUp(self):
        self.base = os.path.realpath(tempfile.mkdtemp(prefix="orch-shadow-"))
        self.addCleanup(shutil.rmtree, self.base, True)
        self.live_ws = os.path.join(self.base, "live")
        self.live = os.path.join(self.live_ws, "articles")
        os.makedirs(self.live)
        self.shadow = os.path.join(self.base, "shadow")
        os.makedirs(self.shadow)
        p = mock.patch.dict(os.environ, {"ARTICLE_WORKSPACE_DIR": self.live_ws})
        p.start()
        self.addCleanup(p.stop)

    def cli(self, article_id, shadow=None, extra=()):
        return subprocess.run([sys.executable, os.path.join(SCRIPTS, "run-article-orchestrator.py"), "--article-id", article_id,
                               "--dry-run", "--shadow-root", shadow or self.shadow] + list(extra),
                              capture_output=True, text=True, cwd=REPO)

    def assert_refused(self, res, victim):
        self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
        self.assertEqual(os.listdir(self.live), [], "nothing may be written to the live workspace")
        self.assertFalse(os.path.exists(victim))

    def test_traversal(self):
        self.assert_refused(self.cli("../live/articles/victim-a"), os.path.join(self.live, "victim-a"))

    def test_absolute_id(self):
        self.assert_refused(self.cli(os.path.join(self.live, "victim-b")), os.path.join(self.live, "victim-b"))

    def test_symlinked_directory_inside_id(self):
        os.symlink(self.live, os.path.join(self.shadow, "linkdir"))
        self.assert_refused(self.cli("linkdir/victim-c"), os.path.join(self.live, "victim-c"))

    def test_symlinked_package_dir(self):
        os.makedirs(os.path.join(self.live, "victim-d"))
        os.symlink(os.path.join(self.live, "victim-d"), os.path.join(self.shadow, "victim-d"))
        res = self.cli("victim-d")
        self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
        self.assertEqual(os.listdir(os.path.join(self.live, "victim-d")), [])

    def test_shadow_root_that_is_a_parent_of_or_equal_to_live(self):
        self.assert_refused(self.cli("live/articles/victim-e", shadow=self.base), os.path.join(self.live, "victim-e"))
        self.assert_refused(self.cli("victim-f", shadow=self.live), os.path.join(self.live, "victim-f"))

    def test_symlinked_shadow_root_and_bad_ids(self):
        link = os.path.join(self.base, "rootlink")
        os.symlink(self.live, link)
        self.assert_refused(self.cli("victim-g", shadow=link), os.path.join(self.live, "victim-g"))
        for bad in ("..", ".hidden", "a b", "a/b", "", "x" * 200):
            with self.assertRaises(ValueError, msg=bad):
                runner.resolve_package(bad, self.shadow, self.live, shadow=True)

    def test_valid_id_still_works_and_stays_in_shadow(self):
        res = self.cli("youtube-ok_1.v2")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue(os.path.isdir(os.path.join(self.shadow, "youtube-ok_1.v2", "evals")))
        self.assertEqual(os.listdir(self.live), [])

    def test_no_shadow_root_requires_explicit_live_flag(self):
        res = subprocess.run([sys.executable, os.path.join(SCRIPTS, "run-article-orchestrator.py"), "--article-id", "x"],
                             capture_output=True, text=True, cwd=REPO)
        self.assertEqual(res.returncode, 2)
        self.assertEqual(os.listdir(self.live), [])


class DefaultDenyGate(TmpCase):
    """C2: unknown roles and unknown model stages are gated."""

    def test_critic_role_is_gated(self):
        roles = copy.deepcopy(model_call.load_roles())
        roles["roles"]["critic"] = ["claude_opus"]
        g = {"stages": {"review": stage(kind="model", role="critic")}}
        put(os.path.join(self.pkg, "article-v1.md"), LONG)
        r = runner.Runner(self.pkg, graph=g, roles=roles, dry_run=True, shadow=True)
        self.assertEqual(r.run()["status"], "failed")
        row = log_rows(self.pkg)[-1]
        self.assertEqual(row["status"], "failed")
        self.assertIn("review_blocked_by_gate", row["reason"])

    def test_renamed_judge_stage_is_gated(self):
        g = default_graph()
        g["stages"]["second_opinion"] = dict(g["stages"]["judge"], needs=["write_v1"])
        g["stages"]["judge"]["needs"] = ["pre_review_gate"]
        r = self.dry(g, fake_texts={"write_v1": LONG + "[[FAIL]]\n", "gate_fix": LONG + "[[FAIL]]\n"})
        r.run()
        rows = [x for x in log_rows(self.pkg) if x["stage"] == "second_opinion"]
        self.assertTrue(rows)
        self.assertTrue(all(x["status"] == "failed" and "review_blocked_by_gate" in x["reason"] for x in rows))

    def test_call_inside_a_code_stage_with_unknown_role_is_gated(self):
        roles = copy.deepcopy(model_call.load_roles())
        roles["roles"]["critic"] = ["claude_opus"]
        g = {"stages": {"write_v1": stage(kind="model", role="writer")}}
        r = runner.Runner(self.pkg, graph=g, roles=roles, dry_run=True, shadow=True,
                          body_overrides={"write_v1": lambda ctx: ctx.call_model("critic", "x")})
        self.assertEqual(r.run()["status"], "failed")
        self.assertIn("review_blocked_by_gate", log_rows(self.pkg)[-1]["reason"])

    def test_allowlisted_pre_gate_stages_still_run_before_the_gate(self):
        self.assertEqual(self.dry().run()["status"], "ok")
        for sid in runner.PRE_GATE_STAGE_IDS:
            self.assertNotIn("review_blocked_by_gate", json.dumps([x for x in log_rows(self.pkg) if x["stage"] == sid]))


class TimeoutHardening(TmpCase):
    def test_grandchild_holding_the_pipes_is_killed_after_the_leader_exits(self):
        pidfile = os.path.join(self.root, "gc.pid")
        t0 = time.monotonic()
        with self.assertRaises(runner.procutil.ProcTimeout):
            runner.procutil.run_group(["bash", "-c", "(sleep 300 & echo $! > %s); echo hi" % pidfile], 1.0)
        self.assertLess(time.monotonic() - t0, 1.0 + runner.procutil.KILL_GRACE_S + runner.procutil.PIPE_GRACE_S + 0.5)
        with open(pidfile) as fh:
            pid = int(fh.read().strip())
        time.sleep(0.1)
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_python_body_that_sleeps_past_its_deadline_is_a_timeout_not_ok(self):
        g = {"stages": {"slow": stage(timeout=0.5)}}
        t0 = time.monotonic()
        r = runner.Runner(self.pkg, graph=g, body_overrides={"slow": lambda ctx: time.sleep(30)})
        with mock.patch.object(runner, "STAGE_GRACE_S", 0.3):  # the abandon grace is a constant; 2 s of it only slows the test
            self.assertEqual(r.run()["status"], "failed")
        self.assertLess(time.monotonic() - t0, 0.5 + 0.3 + 1.5)
        self.assertEqual([x["status"] for x in log_rows(self.pkg)], ["timeout"])

    def test_python_body_that_returns_late_but_within_grace_is_still_a_timeout(self):
        g = {"stages": {"slow": stage(timeout=0.3)}}
        r = runner.Runner(self.pkg, graph=g, body_overrides={"slow": lambda ctx: time.sleep(0.8)})
        self.assertEqual(r.run()["status"], "failed")
        self.assertEqual([x["status"] for x in log_rows(self.pkg)], ["timeout"])


class RepairCap(TmpCase):
    def test_only_gate_fix_respects_the_two_run_cap(self):
        put(os.path.join(self.pkg, "article-v1.md"), LONG)
        seed_inputs(self.pkg)
        statuses = []
        for _ in range(4):
            r = self.dry(only="gate_fix")
            statuses.append(r.run()["status"])
        self.assertEqual(statuses, ["ok", "ok", "failed", "failed"])
        self.assertEqual(r.gate_fix_runs(), 2)
        self.assertIn("repair_cap_reached", log_rows(self.pkg)[-1]["reason"])


class Redaction(TmpCase):
    def test_secret_in_provider_stderr_never_reaches_disk(self):
        secret = "sk-ant-api03-ABCDEF1234567890abcdef"
        roles = one_role_roles("cat >/dev/null; echo 'invalid api key %s' >&2; echo 'Bearer abcdefghijklmnop' >&2; exit 4" % secret)
        g = {"stages": {"write_v1": stage(kind="model", role="writer")}}
        r = runner.Runner(self.pkg, graph=g, roles=roles, body_overrides={"write_v1": lambda ctx: ctx.call_model("writer", "p")})
        # the roles lack judge/verifier: skip the preflight by degrading
        r.allow_degraded = True
        r.run()
        blob = ""
        for dirpath, _, files in os.walk(self.pkg):
            for f in files:
                with open(os.path.join(dirpath, f)) as fh:
                    blob += fh.read()
        self.assertNotIn("ABCDEF1234567890", blob)
        self.assertNotIn("abcdefghijklmnop", blob)
        self.assertIn("[REDACTED", blob)

    def test_redact_patterns(self):
        from article_orchestrator.redact import redact
        for raw in ("sk-ant-abcdefghijk12345", "ghp_abcdefghijklmnopqrstuv", "xoxb-12345678-abcdefgh", "AKIAABCDEFGHIJKLMNOP",
                    "Bearer abcdefgh12345678", "FOO_API_KEY=hunter2hunter2", "MY_TOKEN: abcdefgh", "-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----"):
            out = redact("x " + raw + " y")
            self.assertIn("[REDACTED", out, raw)
            self.assertNotIn("abcdefgh", out.replace("[REDACTED", "")) if "abcdefgh" in raw and "KEY-----" not in raw else None
        self.assertEqual(redact("plain text, 401(k) plan"), "plain text, 401(k) plan")


class ErrorClassification(TmpCase):
    def call(self, roles, **kw):
        return model_call.call_role(roles, "writer", "prompt", time.monotonic() + 10, **kw)

    def test_exit_zero_with_error_as_whole_output_is_not_content(self):
        roles = {"providers": {"a": exec_provider("cat >/dev/null; echo 'Error: not logged in, run hermes login'"),
                               "b": exec_provider("cat >/dev/null; echo 'a real answer long enough to be content'")},
                 "roles": {"writer": ["a", "b"]}}
        res = self.call(roles)
        self.assertEqual(res.provider, "b")
        roles = {"providers": {"a": exec_provider("cat >/dev/null; echo 'Usage limit reached, resets in 4 days' >&2")},
                 "roles": {"writer": ["a"]}}
        with self.assertRaises(model_call.AllProvidersFailed):
            self.call(roles)

    def test_article_text_never_classifies(self):
        article = "Article about the 401(k) plan and API rate limit design. HTTP 401 is covered here.\n" * 20
        self.assertIsNone(model_call.classify(stderr="", stdout=article))
        self.assertIsNone(model_call.classify(stderr="warning: unrelated 401(k) mention"))
        roles = {"providers": {"a": exec_provider("cat >/dev/null; cat <<'EOT'\n%sEOT\nexit 1" % article),
                               "b": exec_provider("echo never")}, "roles": {"writer": ["a", "b"]}}
        with self.assertRaises(model_call.ProviderFailed):  # a failed call with article text on stdout does not fall through
            self.call(roles)
        roles = {"providers": {"a": exec_provider("cat >/dev/null; cat <<'EOT'\n%sEOT" % article)}, "roles": {"writer": ["a"]}}
        self.assertIn("401(k)", self.call(roles).text)

    def test_min_chars_blocks_a_one_line_reply(self):
        g = default_graph()
        r = self.dry(g, fake_texts={"write_v1": "Sure, here is your article."})
        summary = r.run()
        self.assertEqual(summary["status"], "failed")
        self.assertFalse(os.path.exists(os.path.join(self.pkg, "article-v1.md")))
        # hero_brief runs beside write_v1, so the last row of the log may be either: pick the row of the stage under test
        w = [x for x in log_rows(self.pkg) if x["stage"] == "write_v1"]
        self.assertTrue(w and w[-1]["status"] == "failed", w)  # one stage runs in one thread: its own rows are in order
        self.assertIn("Malformed", json.dumps(w[-1]))
        self.assertIn("min_chars", json.dumps(g["stages"]["write_v1"]))

    def test_a_slow_sibling_logging_after_the_failing_stage_does_not_hide_its_row(self):
        """Regression for a CI flake: with hero_brief logging after write_v1 failed, the log's last row is hero_brief's. The
        order is forced by an Event set when write_v1's failure row is written (no sleep, no timing)."""
        g = default_graph()
        real = bodies.DRY["hero_brief"]
        failed_logged = threading.Event()

        def hero_after_failure(ctx):
            self.assertTrue(failed_logged.wait(10))
            return real(ctx)
        r = self.dry(g, fake_texts={"write_v1": "Sure, here is your article."}, body_overrides={"hero_brief": hero_after_failure})
        orig = r.log_row

        def log_row(sid, invocation, **f):
            out = orig(sid, invocation, **f)
            if sid == "write_v1" and f.get("status") == "failed":
                failed_logged.set()
            return out
        r.log_row = log_row
        self.assertEqual(r.run()["status"], "failed")
        rows = log_rows(self.pkg)
        self.assertEqual(rows[-1]["stage"], "hero_brief")  # the old assertion would have read this row
        w = [x for x in rows if x["stage"] == "write_v1"]
        self.assertIn("Malformed", json.dumps(w[-1]))


class RolesBilling(TmpCase):
    def test_shipped_roles_are_subscription_first_with_deepseek_last(self):
        roles = model_call.load_roles()
        for name, p in roles["providers"].items():
            self.assertIn(p["billing"], ("subscription", "api_backup"), name)
            self.assertTrue(p["billing_evidence"], name)
        for role, names in roles["roles"].items():
            enabled = [n for n in names if roles["providers"][n]["enabled"]]
            self.assertEqual(roles["providers"][enabled[0]]["billing"], "subscription", role)
            self.assertEqual(roles["providers"]["hermes_deepseek"]["billing"], "api_backup")
            if "hermes_deepseek" in enabled:
                self.assertEqual(enabled[-1], "hermes_deepseek", role)

    def test_metered_first_provider_is_rejected(self):
        roles = copy.deepcopy(model_call.load_roles())
        roles["roles"]["verifier"] = ["hermes_deepseek", "claude_opus"]
        with self.assertRaises(model_call.RolesError):
            model_call.validate_roles(roles)
        bad = copy.deepcopy(model_call.load_roles())
        del bad["providers"]["claude_opus"]["billing"]
        with self.assertRaises(model_call.RolesError):
            model_call.validate_roles(bad)

    def test_billing_is_logged_per_call(self):
        self.dry().run()
        rows = [x for x in log_rows(self.pkg) if x["stage"] == "write_v1"]
        self.assertEqual(rows[0]["billing"], "fake")
        roles = one_role_roles("cat >/dev/null; echo 'a real answer long enough to be content'")
        attempts = []
        model_call.call_role(roles, "writer", "p", time.monotonic() + 5, on_attempt=attempts.append)
        self.assertEqual(attempts[0]["billing"], "subscription")


class UsageNulls(TmpCase):
    def test_missing_usage_fields_are_null_with_a_reason_not_zero(self):
        text, usage, reason, perr, _ = model_call.parse_claude_envelope('{"result":"hi","usage":{"input_tokens":5}}')
        self.assertEqual(usage, {"input": 5, "output": None, "cache_read": None, "cache_creation": None})
        self.assertIn("output", reason)
        _, usage, reason, _, _ = model_call.parse_claude_envelope('{"result":"hi"}')
        self.assertIsNone(usage)
        self.assertTrue(reason)


class PromptNotOnArgv(TmpCase):
    def test_prompt_reaches_the_provider_by_file_or_stdin_and_never_argv(self):
        secret_prompt = "UNIQUE-PROMPT-MARKER " * 5
        out = os.path.join(self.root, "argv.txt")
        script = 'echo "$@" > %s; cat "$1" >> %s; echo ok-and-long-enough-to-be-content' % (out, out)
        p = exec_provider(script, prompt_via="file", cmd=["sh", "-c", script, "sh", "{prompt_file}"])
        roles = {"providers": {"p": p}, "roles": {"writer": ["p"]}}
        model_call.call_role(roles, "writer", secret_prompt, time.monotonic() + 5)
        with open(out) as fh:
            lines = fh.read().splitlines()
        self.assertNotIn("UNIQUE-PROMPT-MARKER", lines[0])
        self.assertIn("UNIQUE-PROMPT-MARKER", lines[1])

    def test_prompt_placeholder_in_cmd_is_rejected(self):
        roles = {"providers": {"p": exec_provider("true", cmd=["echo", "{prompt}"])}, "roles": {"writer": ["p"]}}
        with self.assertRaises(model_call.RolesError):
            model_call.validate_roles(roles)
        for name, p in model_call.load_roles()["providers"].items():
            self.assertFalse(any("{prompt}" in a for a in p.get("cmd", [])), name)


class ResumeAfterEdit(TmpCase):
    def test_gate_reruns_when_the_article_was_edited(self):
        self.dry().run()
        with open(os.path.join(self.pkg, "article-v2.md"), "a") as fh:
            fh.write("an edit after the run\n")
        before = len(log_rows(self.pkg))
        self.dry(resume=True).run()
        gate = [x for x in log_rows(self.pkg)[before:] if x["stage"] == "pre_review_gate"]
        self.assertEqual(gate[0]["status"], "ok")


# ===================================================================== PR 96 re-review fixes (4d23ff3)

HERMES_STUB = """#!/bin/sh
# fake hermes: records argv shape, writes a usage file reporting $STUB_SERVED_PROVIDER / $STUB_SERVED_MODEL
uf=""; prov=""; model=""
while [ $# -gt 0 ]; do
  case "$1" in
    --usage-file) uf="$2"; shift;;
    --provider) prov="$2"; shift;;
    -m) model="$2"; shift;;
  esac
  shift
done
if [ -n "$uf" ] && [ -z "$STUB_NO_USAGE" ]; then
  printf '{"input_tokens": 100, "output_tokens": 3, "cache_read_tokens": 0, "cache_write_tokens": 0, "provider": "%s", "model": "%s"}' "${STUB_SERVED_PROVIDER:-$prov}" "${STUB_SERVED_MODEL:-$model}" > "$uf"
fi
echo "ok, this is the stub reply and it is long enough"
echo "Session: abc" >&2
"""


class HermesShape(TmpCase):
    def setUp(self):
        TmpCase.setUp(self)
        self.bin = os.path.join(self.root, "bin")
        os.makedirs(self.bin)
        put(os.path.join(self.bin, "hermes"), HERMES_STUB)
        os.chmod(os.path.join(self.bin, "hermes"), 0o755)
        p = mock.patch.dict(os.environ, {"PATH": self.bin + os.pathsep + os.environ.get("PATH", "")})
        p.start()
        self.addCleanup(p.stop)

    def roles(self, env=None, role="writer"):
        r = copy.deepcopy(model_call.load_roles())
        r["providers"]["hermes_gemini"]["env"] = env or {}
        r["providers"]["hermes_deepseek"]["env"] = env or {}
        r["roles"][role] = ["hermes_gemini", "hermes_deepseek"]
        return r

    def test_shipped_hermes_command_uses_the_proven_flags_and_no_prompt_on_argv(self):
        roles = model_call.load_roles()
        for name in ("hermes_gemini", "hermes_deepseek", "hermes_gpt"):
            cmd = roles["providers"][name]["cmd"]
            for flag in ("--ignore-user-config", "--usage-file", "--oneshot", "--query-file", "{prompt_file}", "{usage_file}"):
                self.assertIn(flag, cmd, name)
            self.assertLess(cmd.index("--usage-file"), cmd.index("chat"))  # top-level option, before the subcommand
            self.assertFalse(any("{prompt}" in a for a in cmd))
        self.assertFalse(roles["providers"]["hermes_gpt"]["enabled"])
        self.assertIn("openai-codex", roles["providers"]["hermes_gpt"]["disabled_reason"])

    def test_hermes_call_reports_tokens_provider_and_model(self):
        res = model_call.call_role(self.roles(), "writer", "prompt", time.monotonic() + 10)
        self.assertEqual(res.provider, "hermes_gemini")
        self.assertEqual((res.usage["input"], res.usage["output"], res.usage["cache_read"], res.usage["cache_creation"]), (100, 3, 0, 0))
        att = res.attempts[0]
        self.assertEqual((att["reported_provider"], att["reported_model"], att["provider_verified"]),
                         ("google-ai-ultra", "gemini-4-hydrogen", True))
        self.assertEqual((att["requested_provider"], att["requested_model"]), ("google-ai-ultra", "gemini-4-hydrogen"))

    def test_silent_substitution_is_a_mismatch_and_moves_to_the_next_provider(self):
        roles = self.roles(env={"STUB_SERVED_PROVIDER": "deepseek", "STUB_SERVED_MODEL": "deepseek-flash"})
        roles["providers"]["hermes_gemini"]["env"] = {"STUB_SERVED_PROVIDER": "deepseek", "STUB_SERVED_MODEL": "deepseek-flash"}
        roles["providers"]["hermes_deepseek"]["env"] = {}
        attempts = []
        res = model_call.call_role(roles, "writer", "p", time.monotonic() + 10, on_attempt=attempts.append)
        self.assertEqual(res.provider, "hermes_deepseek")
        first = attempts[0]
        self.assertEqual((first["provider"], first["status"], first["reason"]), ("hermes_gemini", "failed", "ProviderMismatch"))
        self.assertEqual((first["requested_provider"], first["reported_provider"], first["reported_model"]),
                         ("google-ai-ultra", "deepseek", "deepseek-flash"))
        self.assertEqual(attempts[1]["status"], "fallback_used")

    def test_model_mismatch_with_the_right_provider_is_also_refused(self):
        roles = self.roles()
        roles["providers"]["hermes_gemini"]["env"] = {"STUB_SERVED_MODEL": "some-other-model"}
        res = model_call.call_role(roles, "writer", "p", time.monotonic() + 10)
        self.assertEqual(res.provider, "hermes_deepseek")

    def test_unverified_provider_refused_for_judge_taste_verifier_but_not_writer(self):
        roles = self.roles(env={"STUB_NO_USAGE": "1"}, role="judge")
        roles["roles"]["taste"] = roles["roles"]["verifier"] = roles["roles"]["judge"]
        for role in ("judge", "taste", "verifier"):
            attempts = []
            with self.assertRaises(model_call.AllProvidersFailed):
                model_call.call_role(roles, role, "p", time.monotonic() + 10, on_attempt=attempts.append)
            self.assertEqual({a["reason"] for a in attempts}, {"unverified_provider"}, role)
        roles["roles"]["writer"] = ["hermes_gemini"]
        res = model_call.call_role(roles, "writer", "p", time.monotonic() + 10)
        self.assertFalse(res.attempts[0]["provider_verified"])

    def test_stage_log_row_carries_requested_and_reported(self):
        roles = self.roles()
        g = {"stages": {"write_v1": stage(kind="model", role="writer")}}
        r = runner.Runner(self.pkg, graph=g, roles=roles, body_overrides={"write_v1": lambda ctx: ctx.call_model("writer", "p")})
        r.allow_degraded = True
        r.run()
        row = [x for x in log_rows(self.pkg) if x["stage"] == "write_v1"][0]
        self.assertEqual((row["reported_provider"], row["reported_model"], row["provider_verified"]), ("google-ai-ultra", "gemini-4-hydrogen", True))
        self.assertEqual(row["usage"]["input"], 100)

    def test_claude_model_usage_mismatch(self):
        stub = os.path.join(self.root, "claude")
        put(stub, "#!/bin/sh\ncat >/dev/null\necho '{\"result\":\"fine answer\",\"usage\":{\"input_tokens\":1,\"output_tokens\":1,"
                  "\"cache_read_input_tokens\":0,\"cache_creation_input_tokens\":0},\"modelUsage\":{\"claude-sonnet-5-5\":{}}}'\n")
        os.chmod(stub, 0o755)
        base = {"kind": "claude_cli", "family": "claude", "enabled": True, "billing": "subscription", "billing_evidence": "t"}
        roles = {"providers": {"o": dict(base, model="opus"), "s": dict(base, model="sonnet")}, "roles": {"judge": ["o", "s"]}}
        with mock.patch.dict(os.environ, {"ORCH_CLAUDE_BIN": stub}):
            attempts = []
            res = model_call.call_role(roles, "judge", "p", time.monotonic() + 10, on_attempt=attempts.append)
        self.assertEqual(res.provider, "s")
        self.assertEqual(attempts[0]["reason"], "ProviderMismatch")
        self.assertEqual(attempts[0]["reported_model"], "claude-sonnet-5-5")


class RedactBeforeTruncate(TmpCase):
    def test_key_straddling_the_4000_char_cut_does_not_reach_disk(self):
        secret = "sk-ant-api03-" + "ABCDEFGHIJ" * 4
        text = "x" * 100 + " " + secret + "y" * (4000 - 20)  # the cut lands 20 chars into the secret
        r = self.dry()
        rel = r._stderr_path("s", 1, 1, text)
        with open(os.path.join(self.pkg, rel)) as fh:
            body = fh.read()
        self.assertNotIn("ABCDEFGHIJ", body)
        self.assertNotIn("api03", body)


class EnvAllowlist(TmpCase):
    def test_provider_env_is_an_allowlist(self):
        extra = {"FOO_TOKEN": "t0k3nvalue123", "AWS_SECRET_ACCESS_KEY": "awssecret12345", "CLAUDE_CODE_OAUTH_TOKEN": "oauth123456",
                 "HERMES_HOME": "/h", "PATH": "/usr/bin", "HOME": "/home/x", "LANG": "C", "TMPDIR": "/tmp", "USER": "x"}
        with mock.patch.dict(os.environ, extra):
            roles = model_call.load_roles()
            gem = model_call.provider_env(dict(roles["providers"]["hermes_gemini"], name="hermes_gemini"))
            self.assertEqual(set(gem), {"PATH", "HOME", "LANG", "TMPDIR", "HERMES_HOME"})
            cl = model_call.provider_env(dict(roles["providers"]["claude_opus"], name="claude_opus"))
            self.assertEqual(set(cl), {"PATH", "HOME", "LANG", "TMPDIR", "CLAUDE_CODE_OAUTH_TOKEN", "USER"})
            for env in (gem, cl):
                self.assertNotIn("FOO_TOKEN", env)
                self.assertNotIn("AWS_SECRET_ACCESS_KEY", env)

    def test_allow_env_cannot_name_forbidden_or_other_api_keys(self):
        for bad in (["OPENAI_API_KEY"], ["OPENROUTER_API_KEY"], ["DEEPSEEK_API_KEY"]):
            with self.assertRaises(model_call.ForbiddenCredential):
                model_call.provider_env({"name": "x", "billing": "subscription", "allow_env": bad})

    def test_code_stage_env_is_an_allowlist_too(self):
        out = os.path.join(self.root, "env.txt")
        g = {"stages": {"dump": stage(cmd=["sh", "-c", "env > %s" % out])}}
        with mock.patch.dict(os.environ, {"FOO_TOKEN": "t0k3nvalue123", "AWS_SECRET_ACCESS_KEY": "awssecret12345",
                                          "ANTHROPIC_AUTH_TOKEN": "zzzzzzzzzz", "MEDIUM_V6_VERIFIER": "/v6.py"}):
            runner.Runner(self.pkg, graph=g).run()
        with open(out) as fh:
            names = {l.split("=", 1)[0] for l in fh if "=" in l}
        self.assertNotIn("FOO_TOKEN", names)
        self.assertNotIn("AWS_SECRET_ACCESS_KEY", names)
        self.assertNotIn("ANTHROPIC_AUTH_TOKEN", names)
        self.assertIn("MEDIUM_V6_VERIFIER", names)
        self.assertIn("PATH", names)


class PreReviewPhase(unittest.TestCase):
    SIX = ["timestamp_links", "recap_narration", "disclaimer_headings", "em_dash", "label_definition_fragments", "v6_format"]

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_phase_pre_review_runs_exactly_six_checks_and_default_is_unchanged(self):
        root = tempfile.mkdtemp(prefix="orch-gate-")
        self.addCleanup(shutil.rmtree, root, True)
        stub = os.path.join(root, "v6.py")
        with open(stub, "w") as fh:
            fh.write("import sys\nprint('{\"ok\":true}')\nsys.exit(0)\n")
        env = dict(os.environ, MEDIUM_V6_VERIFIER=stub)
        gate = os.path.join(REPO, "scripts", "verify-article-package.mjs")
        pkg = os.path.join(root, "pkg")
        os.makedirs(pkg)
        text = "A plain story about a ledger in a locked drawer.\n"
        with open(os.path.join(pkg, "article-v1.md"), "w") as fh:
            fh.write(text)
        res = subprocess.run(["node", gate, "--phase", "pre-review", pkg], capture_output=True, text=True, env=env)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual([c["id"] for c in json.loads(res.stdout)["checks"]], self.SIX)
        with open(os.path.join(pkg, "evals", "pre-review-gate.json")) as fh:
            report = json.load(fh)
        self.assertEqual(report["articleHash"], hashlib.sha256(text.encode()).hexdigest())
        self.assertFalse(os.path.exists(os.path.join(pkg, "evals", "gate-pass.json")))
        # python side agrees on the hash binding
        self.assertEqual(bodies.current_article(pkg), ("article-v1.md", report["articleHash"]))
        # default phase: more checks, gate-pass.json, no pre-review file
        pkg2 = os.path.join(root, "pkg2")
        os.makedirs(pkg2)
        put(os.path.join(pkg2, "article-v1.md"), text)
        res = subprocess.run(["node", gate, pkg2], capture_output=True, text=True, env=env)
        ids = [c["id"] for c in json.loads(res.stdout)["checks"]]
        self.assertTrue(set(self.SIX) < set(ids) and len(ids) > 6)
        self.assertTrue(os.path.exists(os.path.join(pkg2, "evals", "gate-pass.json")))
        self.assertFalse(os.path.exists(os.path.join(pkg2, "evals", "pre-review-gate.json")))
        # em dash fails the pre-review gate
        put(os.path.join(pkg, "article-v1.md"), "Bad — dash\n")
        res = subprocess.run(["node", gate, "--phase", "pre-review", pkg], capture_output=True, text=True, env=env)
        self.assertEqual(res.returncode, 1)
        self.assertEqual(json.loads(res.stdout)["failed"], ["em_dash"])
        res = subprocess.run(["node", gate, "--phase", "bogus", pkg], capture_output=True, text=True, env=env)
        self.assertEqual(res.returncode, 2)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_real_pre_review_stage_body_against_the_node_gate(self):
        root = tempfile.mkdtemp(prefix="orch-realgate-")
        self.addCleanup(shutil.rmtree, root, True)
        stub = os.path.join(root, "v6.py")
        put(stub, "import sys\nprint('{\"ok\":true}')\nsys.exit(0)\n")
        pkg = os.path.join(root, "pkg")
        os.makedirs(pkg)
        put(os.path.join(pkg, "article-v1.md"), "A clean article.\n")
        g = {"stages": {"pre_review_gate": stage(outputs=["evals/pre-review-gate.json"])}}
        with mock.patch.dict(os.environ, {"MEDIUM_V6_VERIFIER": stub}):
            r = runner.Runner(pkg, graph=g)
            self.assertEqual(r.run()["status"], "ok")
        row = [x for x in log_rows(pkg) if x["stage"] == "pre_review_gate"][-1]
        self.assertEqual(row["article_hash"], hashlib.sha256(b"A clean article.\n").hexdigest())
        put(os.path.join(pkg, "article-v1.md"), "An em — dash.\n")
        with mock.patch.dict(os.environ, {"MEDIUM_V6_VERIFIER": stub}):
            self.assertEqual(runner.Runner(pkg, graph=g).run()["status"], "failed")
        self.assertEqual(log_rows(pkg)[-1]["reason"], "gate_failed")


def load_stage_report():
    spec = importlib.util.spec_from_file_location("stage_report_mod", os.path.join(SCRIPTS, "stage-report.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class StageReportUsesStageLog(TmpCase):
    def test_stage_log_is_the_first_source(self):
        self.dry().run()
        mod = load_stage_report()
        rep = mod.build_report(self.pkg, None, None)
        self.assertEqual(rep["source"], "stage_log")
        by = {r["id"]: r for r in rep["stages"]}
        self.assertEqual(by["write_v1"]["token_source"], "stage_log")
        self.assertIsNone(by["write_v1"]["input_tokens"])
        self.assertTrue(by["write_v1"]["null_reason"])
        self.assertEqual(by["hero_image"]["compare_id"], "video_hero")
        self.assertIn("pre_review_gate", by)
        md = mod.render_markdown(rep)
        self.assertIn("stage_log", md)
        self.assertIsNotNone(rep["totals"]["wall_s"])

    def test_feedback_rounds_show_up_in_the_report(self):
        self.dry().run()
        mod = load_stage_report()
        rep = mod.build_report(self.pkg, None, None)
        self.assertEqual(len(rep["rounds"]), 1)
        r = rep["rounds"][0]
        self.assertEqual((r["round"], r["pairwise_verdict"], r["independent"]), (1, "v1_wins", True))
        self.assertIsNotNone(r["rubric_before"])
        self.assertIsNotNone(r["rubric_after"])
        self.assertIsNotNone(r["minutes"])
        md = mod.render_markdown(rep)
        self.assertIn("## Feedback rounds", md)
        by = {x["id"]: x for x in rep["stages"]}
        for sid in ("rubric_before", "feedback", "revise", "links_retained", "judge", "pairwise_ab", "pairwise_ba", "judge_round"):
            self.assertIn(sid, by)

    def test_tokens_are_summed_from_log_rows(self):
        os.makedirs(os.path.join(self.pkg, "evals"))
        rows = [{"stage": "write_v1", "attempt": 1, "start": "2026-12-11T10:00:00.000Z", "end": "2026-12-11T10:00:10.000Z",
                 "seconds": 10.0, "status": "failed", "provider": "a", "model": "m1", "family": "f", "usage": None,
                 "usage_reason": "x", "exit_code": 1, "stderr_tail_path": None},
                {"stage": "write_v1", "attempt": 2, "start": "2026-12-11T10:00:10.000Z", "end": "2026-12-11T10:00:30.000Z",
                 "seconds": 20.0, "status": "fallback_used", "provider": "b", "model": "m2", "family": "g",
                 "usage": {"input": 100, "output": 50, "cache_read": 10, "cache_creation": 5}, "usage_reason": None,
                 "exit_code": 0, "stderr_tail_path": None}]
        with open(os.path.join(self.pkg, "evals", "stage-log.jsonl"), "w") as fh:
            for r in rows:
                fh.write(json.dumps(r) + "\n")
        rep = load_stage_report().build_report(self.pkg, None, None)
        w = [r for r in rep["stages"] if r["id"] == "write_v1"][0]
        self.assertEqual((w["input_tokens"], w["output_tokens"], w["cache_read_tokens"], w["cache_write_tokens"]), (100, 50, 10, 5))
        self.assertEqual(w["wall_s"], 30.0)
        self.assertEqual(w["model"], "m1,m2")


if __name__ == "__main__":
    unittest.main()
