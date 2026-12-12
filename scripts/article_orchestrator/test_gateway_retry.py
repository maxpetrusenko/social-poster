"""Tests for the bounded retry of Hermes gateway transport failures. No model calls, no network, no sleeping.

Run: python3 -m unittest scripts/article_orchestrator/test_gateway_retry.py

The fake `hermes` is a shell script on PATH. It fails with the real signature seen on the mini on 2026-12-11 (proof run 5,
the gateway process restarted mid-run): exit 1, stderr `Error: Gateway inaccessible: incomplete_control_response`.
"""
import importlib.util
import json
import os
import stat
import sys
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.dirname(HERE)
sys.path.insert(0, SCRIPTS)

from article_orchestrator import model_call, runner  # noqa: E402
runner_mod = runner
from article_orchestrator.test_orchestrator import TmpCase, log_rows, stage  # noqa: E402

spec = importlib.util.spec_from_file_location("stage_report", os.path.join(SCRIPTS, "stage-report.py"))
stage_report = importlib.util.module_from_spec(spec)
spec.loader.exec_module(stage_report)

REAL_ERR = "Error: Gateway inaccessible: incomplete_control_response"
USAGE = '{"input_tokens": 11, "output_tokens": 5, "provider": "deepseek", "model": "deepseek-flash"}'


def hermes_roles(deepseek_billing="api_backup"):
    """The real hermes_deepseek route shape (cmd[0] == hermes), first provider subscription as roles.json requires."""
    cmd = ["hermes", "--usage-file", "{usage_file}", "chat", "--oneshot", "-Q", "--query-file", "{prompt_file}", "-m", "{model}"]
    return {"providers": {"h": {"kind": "exec", "model": "deepseek-flash", "family": "deepseek", "enabled": True,
                                "billing": "subscription", "billing_evidence": "test", "prompt_via": "file",
                                "expect_provider": "deepseek", "cmd": cmd}},
            "roles": {"writer": ["h"]}}


class GatewayRetry(TmpCase):
    def setUp(self):
        TmpCase.setUp(self)
        self.bindir = os.path.join(self.root, "bin")
        os.makedirs(self.bindir)
        self.count = os.path.join(self.root, "count")
        self.sleeps = []
        for patch in (mock.patch.dict(os.environ, {"PATH": self.bindir + os.pathsep + os.environ.get("PATH", "")}),
                      mock.patch.object(model_call, "GATEWAY_RETRY_WAITS", (20, 60)),
                      mock.patch.object(model_call, "_sleep", self.sleeps.append)):
            patch.start()
            self.addCleanup(patch.stop)

    def fake_hermes(self, fail_times, stderr=REAL_ERR, rc=1, stdout=""):
        """A hermes that fails fail_times times, then answers `fine` and writes a usage file."""
        script = ("#!/bin/sh\nn=$(cat %s 2>/dev/null || echo 0); n=$((n+1)); echo $n > %s\n"
                  "if [ $n -le %d ]; then echo '%s'; echo '%s' >&2; exit %d; fi\n"
                  "while [ $# -gt 0 ]; do [ \"$1\" = --usage-file ] && uf=$2; shift; done\n"
                  "echo '%s' > \"$uf\"; echo fine\n") % (self.count, self.count, fail_times, stdout, stderr, rc, USAGE)
        path = os.path.join(self.bindir, "hermes")
        with open(path, "w") as fh:
            fh.write(script)
        os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)

    def calls(self):
        with open(self.count) as fh:
            return int(fh.read())

    def call(self, deadline_s=1000):
        rows = []
        try:
            res = model_call.call_role(hermes_roles(), "writer", "prompt", time.monotonic() + deadline_s, on_attempt=rows.append)
        except model_call.ModelError as ex:
            return ex, rows
        return res, rows

    def test_success_after_one_drop(self):
        self.fake_hermes(1)
        res, rows = self.call()
        self.assertEqual(res.text, "fine")
        self.assertEqual(self.calls(), 2)
        self.assertEqual(self.sleeps, [20])
        self.assertEqual([(r["status"], r["reason"]) for r in rows], [("failed", "gateway_transport"), ("ok", None)])
        self.assertEqual(rows[0]["extra"]["gateway_retry"], {"attempt": 1, "of": 3, "reason": "gateway_transport",
                                                              "pattern": "gateway_inaccessible", "wait_s": 20})
        self.assertIsNone(rows[0]["usage"])
        self.assertEqual(rows[1]["usage"]["input"], 11)

    def test_success_after_two_drops(self):
        self.fake_hermes(2)
        res, rows = self.call()
        self.assertEqual(res.text, "fine")
        self.assertEqual(self.calls(), 3)
        self.assertEqual(self.sleeps, [20, 60])
        self.assertEqual([r["status"] for r in rows], ["failed", "failed", "ok"])
        self.assertEqual([r["extra"]["gateway_retry"]["attempt"] for r in rows[:2]], [1, 2])

    def test_failure_after_three_attempts_names_the_reason(self):
        self.fake_hermes(99)
        ex, rows = self.call()
        self.assertIsInstance(ex, model_call.GatewayUnreachable)
        self.assertEqual(ex.reason, "hermes_gateway_unreachable_after_3_attempts")
        self.assertEqual(self.calls(), 3)
        self.assertEqual(self.sleeps, [20, 60])
        self.assertEqual([r["reason"] for r in rows],
                         ["gateway_transport", "gateway_transport", "hermes_gateway_unreachable_after_3_attempts"])
        self.assertIn(REAL_ERR, str(ex))

    def test_non_transport_failures_are_not_retried(self):
        for stderr, rc in (("Error: model returned malformed output", 1), ("segfault", 139), ("", 2)):
            with self.subTest(stderr=stderr, rc=rc):
                self.sleeps[:] = []
                if os.path.exists(self.count):
                    os.remove(self.count)
                self.fake_hermes(99, stderr=stderr, rc=rc)
                ex, rows = self.call()
                self.assertIsInstance(ex, model_call.ProviderFailed)
                self.assertNotIsInstance(ex, (model_call.GatewayTransport, model_call.GatewayUnreachable))
                self.assertEqual(self.calls(), 1)
                self.assertEqual(self.sleeps, [])
                self.assertEqual(len(rows), 1)

    def test_transport_text_with_exit_zero_is_not_a_failure_or_a_retry(self):
        self.fake_hermes(0)
        script = os.path.join(self.bindir, "hermes")
        with open(script, "w") as fh:
            fh.write("#!/bin/sh\necho 1 >> %s\necho 'an essay on how Gateway inaccessible errors happen'\n" % self.count)
        res, rows = self.call()
        self.assertEqual(self.sleeps, [])
        self.assertEqual(len(rows), 1)

    def test_transport_text_on_stdout_only_is_not_transport(self):
        self.fake_hermes(99, stderr="Error: something else", stdout=REAL_ERR)
        ex, rows = self.call()
        self.assertNotIsInstance(ex, (model_call.GatewayTransport, model_call.GatewayUnreachable))
        self.assertEqual(self.calls(), 1)

    def test_retry_needs_budget_for_the_wait_plus_a_minimum_attempt(self):
        self.fake_hermes(99)
        with mock.patch.object(model_call, "GATEWAY_RETRY_WAITS", (60, 60)):
            ex, rows = self.call(deadline_s=60.5)  # 0.5 s would be left after the wait
        self.assertEqual(ex.reason, "hermes_gateway_unreachable_after_1_attempts")
        self.assertEqual(self.calls(), 1)
        self.assertEqual(self.sleeps, [])

    def test_empty_reply_and_non_hermes_exec_are_not_retried(self):
        roles = hermes_roles()
        roles["providers"]["h"]["cmd"] = ["sh", "-c", "echo 1 >> %s; echo '%s' >&2; exit 1" % (self.count, REAL_ERR)]
        with self.assertRaises(model_call.ProviderFailed) as cm:
            model_call.call_role(roles, "writer", "p", time.monotonic() + 100)
        self.assertNotIsInstance(cm.exception, model_call.GatewayTransport)
        self.assertEqual(self.calls(), 1)
        self.assertEqual(self.sleeps, [])
        self.fake_hermes(0, stdout="")  # exits 0 with `fine`; now make it print nothing
        with open(os.path.join(self.bindir, "hermes"), "w") as fh:
            fh.write("#!/bin/sh\necho 1 >> %s\nexit 0\n" % self.count)
        os.remove(self.count)
        ex, rows = self.call()
        self.assertIsInstance(ex, model_call.Malformed)
        self.assertEqual(self.sleeps, [])

    def test_model_timeout_is_not_retried(self):
        with open(os.path.join(self.bindir, "hermes"), "w") as fh:
            fh.write("#!/bin/sh\necho 1 >> %s\nsleep 30\n" % self.count)
        os.chmod(os.path.join(self.bindir, "hermes"), 0o755)
        ex, rows = self.call(deadline_s=0.7)
        self.assertIsInstance(ex, model_call.Timeout)
        self.assertEqual(self.calls(), 1)
        self.assertEqual(self.sleeps, [])

    def test_deadline_cuts_the_wait(self):
        self.fake_hermes(99)
        ex, rows = self.call(deadline_s=15)  # the first wait is 20 s: no room
        self.assertEqual(ex.reason, "hermes_gateway_unreachable_after_1_attempts")
        self.assertEqual(self.calls(), 1)
        self.assertEqual(self.sleeps, [])
        self.assertEqual(len(rows), 1)
        # room for the first wait but not the second
        self.calls_reset()
        self.fake_hermes(99)
        ex, rows = self.call(deadline_s=50)
        self.assertEqual(ex.reason, "hermes_gateway_unreachable_after_2_attempts")
        self.assertEqual(self.calls(), 2)
        self.assertEqual(self.sleeps, [20])

    def calls_reset(self):
        self.sleeps[:] = []
        if os.path.exists(self.count):
            os.remove(self.count)

    def test_each_pattern_classifies(self):
        cases = [("gateway_inaccessible", 1, REAL_ERR),
                 ("gateway_inaccessible", 1, "Error: Gateway inaccessible: control_timeout"),
                 ("gateway_draining", 1, "Error: Gateway draining: not_ready"),
                 ("gateway_draining", 1, "Error: Gateway draining: update_paused"),
                 ("gateway_starting", 1, "Error: Gateway starting: deadline"),
                 ("gateway_starting", 1, "Error: Gateway absent: not_ready"),
                 ("connection_refused", 1, "Error: [Errno 61] Connection refused to hermes gateway"),
                 ("connection_refused", 1, "connect ECONNREFUSED 127.0.0.1:8642"),
                 ("connection_reset", 1, "Error: gateway connection reset by peer"),
                 ("connection_reset", 1, "read ECONNRESET localhost:8642"),
                 ("gateway_unreachable", 1, "hermes gateway is unreachable"),
                 ("gateway_unreachable", 2, "gateway not running")]
        for name, rc, text in cases:
            with self.subTest(text=text):
                self.assertEqual(model_call.gateway_transport_reason(rc, text), name)
        # stdout is never scanned
        self.assertEqual(model_call.gateway_transport_reason.__code__.co_argcount, 2)
        # a provider-side refusal or reset is not a gateway drop
        for text in ("Error: Connection reset by peer", "Error: [Errno 61] Connection refused", "read ECONNRESET",
                     "openai: connection reset while streaming from api.deepseek.com"):
            self.assertIsNone(model_call.gateway_transport_reason(1, text), text)
        # not transport: exit 0, unrelated text, a long stdout (an article), a long line
        self.assertIsNone(model_call.gateway_transport_reason(0, REAL_ERR))
        self.assertIsNone(model_call.gateway_transport_reason(1, "Error: rate limited"))
        self.assertIsNone(model_call.gateway_transport_reason(1, "x " * 400 + REAL_ERR))
        self.assertIsNone(model_call.gateway_transport_reason(1, "Error: request timed out"))
        # NOT_SENT is raised per RPC, so it can appear while the turn already runs: a retry could bill the turn twice
        self.assertIsNone(model_call.gateway_transport_reason(
            1, "Error: Gateway disconnected before the request was sent; nothing was sent."))
        # anchored: the same words in the middle of a line are not a signature
        for text in ("note: Error: Gateway draining: not_ready", "the model wrote Gateway inaccessible: incomplete_control_response",
                     "warn Gateway starting: deadline"):
            self.assertIsNone(model_call.gateway_transport_reason(1, text), text)
        # deliberately not retried: auth/config faults, operator states, crashes on start, unknown outcome
        for text in ("Error: Gateway inaccessible: authorization", "Error: Gateway inaccessible: profile_mismatch",
                     "Error: Gateway inaccessible: unsafe_control_permissions", "Error: Gateway conflict: not_ready",
                     "Error: Gateway incompatible: runtime_protocol", "Error: Gateway could not start: Traceback ...",
                     "Gateway disconnected; turn outcome is unknown. Resume the printed session ID",
                     "Gateway connection failed; no local fallback"):
            self.assertIsNone(model_call.gateway_transport_reason(1, text), text)
        self.assertEqual(len(model_call.GATEWAY_TRANSPORT_PATTERNS), 6)  # one test case above per table entry

    def test_draining_signature_is_retried_end_to_end(self):
        self.fake_hermes(1, stderr="Error: Gateway draining: not_ready")
        res, rows = self.call()
        self.assertEqual(res.text, "fine")
        self.assertEqual(self.sleeps, [20])
        self.assertEqual(rows[0]["extra"]["gateway_retry"]["pattern"], "gateway_draining")

    def test_a_second_hermes_route_is_skipped_after_the_gateway_was_found_down(self):
        from article_orchestrator import verify
        calls = []

        class Ctx(object):
            gateway_down_by = None
            runner = mock.Mock(dry_run=True)

            def call_model(self, role, prompt, fake_text=None, only=None, skip_families=None):
                calls.append(only[0])
                if only[0] == "hermes_a":
                    raise model_call.GatewayUnreachable("down", "hermes_a", attempts=3)
                return model_call.ModelResult("ok", only[0], "m", "f", None, None, 0, "", [])
        cands = [{"name": "hermes_a", "kind": "exec", "cmd": ["hermes"]}, {"name": "hermes_b", "kind": "exec", "cmd": ["hermes"]},
                 {"name": "claude_c", "kind": "claude_cli"}]
        skipped = []
        res, _ = verify._verifier_call(Ctx(), set(), cands, skipped)("p", None)
        self.assertEqual(calls, ["hermes_a", "claude_c"])  # the paid hermes route was not called; the non-hermes route was
        self.assertEqual(res.provider, "claude_c")
        self.assertIn("skipped: hermes gateway unreachable", skipped[1]["reason"])

    def test_not_sent_text_is_a_normal_failure_not_a_retry(self):
        self.fake_hermes(99, stderr="Error: Gateway disconnected before the request was sent; nothing was sent.")
        ex, rows = self.call()
        self.assertNotIsInstance(ex, (model_call.GatewayTransport, model_call.GatewayUnreachable))
        self.assertEqual(self.calls(), 1)
        self.assertEqual(self.sleeps, [])

    def ctx_call(self, ctx):
        rows = []
        try:
            res = model_call.call_role(hermes_roles(), "writer", "prompt", time.monotonic() + 1000, on_attempt=rows.append,
                                       gateway_ctx=ctx)
        except model_call.ModelError as ex:
            model_call.note_gateway_down(ctx, ex, {"name": "h"})
            return ex, rows
        return res, rows

    def test_a_down_route_waits_once_per_stage_then_probes_with_one_attempt(self):
        ctx = mock.Mock(gateway_down_by=None)
        self.fake_hermes(99)
        ex, _ = self.ctx_call(ctx)
        self.assertEqual(self.sleeps, [20, 60])
        self.assertEqual(ctx.gateway_down_by, "h")
        for _i in range(3):  # later calls (rubric runs, judge attempts): one attempt each, no waits
            ex, rows = self.ctx_call(ctx)
            self.assertEqual(ex.reason, "hermes_gateway_unreachable_after_1_attempts")
            self.assertIn("probe after a known outage", str(ex))
            self.assertEqual(len(rows), 1)
        self.assertEqual(self.sleeps, [20, 60])  # total mocked sleep: the first call's waits only
        self.assertEqual(self.calls(), 3 + 3)

    def test_a_successful_probe_clears_the_marker_so_other_hermes_routes_run_again(self):
        ctx = mock.Mock(gateway_down_by="h")
        other = {"name": "hermes_b", "kind": "exec", "cmd": ["hermes"]}
        self.assertTrue(model_call.skip_for_gateway(ctx, other))
        self.fake_hermes(0)
        res, rows = self.ctx_call(ctx)
        self.assertEqual(res.text, "fine")
        self.assertEqual(self.sleeps, [])
        self.assertIsNone(ctx.gateway_down_by)
        self.assertFalse(model_call.skip_for_gateway(ctx, other))

    def test_quota_text_stays_quota(self):
        self.fake_hermes(99, stderr="Usage Limit Reached, resets in 4 days")
        ex, rows = self.call()
        self.assertIsInstance(ex, model_call.AllProvidersFailed)
        self.assertEqual(self.sleeps, [])
        self.assertEqual(rows[0]["reason"], "QuotaExceeded")

    def stage_run(self, fail_times):
        self.fake_hermes(fail_times)
        g = {"stages": {"write_v1": stage(kind="model", role="writer", timeout=100, on_timeout="fail")}}
        roles = hermes_roles()
        for name, fam in (("judgep", "claude"), ("verip", "gpt")):  # the independence check wants a judge and a verifier
            roles["providers"][name] = {"kind": "exec", "model": "m", "family": fam, "enabled": True, "billing": "subscription",
                                        "billing_evidence": "test", "cmd": ["sh", "-c", "cat >/dev/null; echo x"]}
        roles["roles"].update({"judge": ["judgep"], "taste": ["judgep"], "verifier": ["verip"]})
        r = runner.Runner(self.pkg, graph=g, roles=roles,
                          body_overrides={"write_v1": lambda ctx: ctx.call_model("writer", "hi")})
        return r.run()

    def test_stage_log_rows_and_stage_report_totals(self):
        summary = self.stage_run(2)
        self.assertEqual(summary["status"], "ok")
        rows = [r for r in log_rows(self.pkg) if r["stage"] == "write_v1"]
        self.assertEqual([r["status"] for r in rows], ["failed", "failed", "ok"])
        self.assertEqual([r["attempt"] for r in rows], [1, 2, 3])
        self.assertEqual([r["reason"] for r in rows], ["gateway_transport", "gateway_transport", None])
        self.assertEqual([r["extra"]["gateway_retry"]["wait_s"] for r in rows[:2]], [20, 60])
        self.assertEqual([r["exit_code"] for r in rows], [1, 1, 0])
        self.assertIsNone(rows[0]["usage"])
        self.assertEqual(rows[0]["cost_usd_billed"], 0.0)
        rep = stage_report.report_from_stage_log(self.pkg, log_rows(self.pkg))
        st = [s for s in rep["stages"] if s["id"] == "write_v1"][0]
        self.assertEqual(st["attempts"], 3)
        self.assertEqual((st["input_tokens"], st["output_tokens"]), (11, 5))  # the failed attempts add no tokens
        self.assertEqual(rep["totals"]["input_tokens"], 11)
        self.assertEqual(st["api_calls"], 1)
        self.assertFalse(st["partial"])  # two drops then success: tokens are complete

    def test_partial_stays_true_for_a_real_partial_stage_and_wall_s_includes_the_waits(self):
        def row(att, t0, t1, status, reason, usage, wait=None, provider="h"):
            return {"stage": "s", "attempt": att, "start": "2026-12-12T03:00:%06.3fZ" % t0 if False else _ts(t0),
                    "end": _ts(t1), "seconds": t1 - t0, "status": status, "provider": provider, "reason": reason,
                    "usage": usage, "extra": {"gateway_retry": {"attempt": att, "wait_s": wait}} if wait else None}

        def _ts(sec):
            return "2026-12-12T03:%02d:%06.3fZ" % (int(sec // 60), sec % 60)
        u = {"input": 1, "output": 1, "cache_read": None, "cache_creation": None}
        # real partial: a provider row without usage that is not a gateway retry
        rep = stage_report.report_from_stage_log(self.pkg, [row(1, 0, 1, "failed", "ProviderFailed", None),
                                                            row(2, 1, 2, "ok", None, u)])
        self.assertTrue(rep["stages"][0]["partial"])
        # 2 drops, waits of 20 and 60 s between rows, then success: wall_s covers the waits, rows keep honest seconds
        rows = [row(1, 0, 1, "failed", "gateway_transport", None, wait=20),
                row(2, 21, 22, "failed", "gateway_transport", None, wait=60),
                row(3, 82, 84, "ok", None, u)]
        rep = stage_report.report_from_stage_log(self.pkg, rows)
        st = rep["stages"][0]
        self.assertEqual(st["wall_s"], 84.0)
        self.assertFalse(st["partial"])
        self.assertEqual([r["seconds"] for r in rows], [1, 1, 2])
        rows_no_wait = [dict(r, extra=None) for r in rows]
        self.assertEqual(stage_report.report_from_stage_log(self.pkg, rows_no_wait)["stages"][0]["wall_s"], 4.0)

    def test_stage_fails_with_the_clear_reason(self):
        summary = self.stage_run(99)
        self.assertEqual(summary["status"], "failed")
        rows = [r for r in log_rows(self.pkg) if r["stage"] == "write_v1"]
        self.assertEqual([r["status"] for r in rows], ["failed"] * 3)
        self.assertEqual(rows[-1]["reason"], "hermes_gateway_unreachable_after_3_attempts")
        rep = stage_report.report_from_stage_log(self.pkg, log_rows(self.pkg))
        st = [s for s in rep["stages"] if s["id"] == "write_v1"][0]
        self.assertIsNone(st["input_tokens"])
        self.assertTrue(json.dumps(rep))


if __name__ == "__main__":
    unittest.main()
