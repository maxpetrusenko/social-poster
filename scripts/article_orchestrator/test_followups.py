"""Tests for three follow-ups of the shadow-run fixes: forbidden roots that do not depend on one machine's home directory, dry-run
rows that a real run ignores (version.json ownership and the author families), and the playlist state a targeted --video-id pick
records (and does not record in --shadow mode). No network, no real model. Python 3.9 compatible.

Run: python3 -m unittest scripts/article_orchestrator/test_followups.py  (npm run test:unit)
"""
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.dirname(HERE)
sys.path.insert(0, SCRIPTS)

from article_orchestrator import bodies, runner, tools  # noqa: E402
from article_orchestrator.test_e2e_fix import make_exec, put_file  # noqa: E402
from article_orchestrator.test_orchestrator import TmpCase, log_rows  # noqa: E402

MINI_HOME = "/Users/maxsmacmini"
LIVE_REL = ("Desktop/Projects/social-poster", "Desktop/Projects/social-poster/data/article-workspace",
            "Desktop/Projects/maxpetrusenko.com/nextjs")


def real(p):
    return os.path.realpath(p)


class ForbiddenRootsByHome(TmpCase):
    def package(self):
        put_file(os.path.join(self.pkg, "article-v1.md"), "# T\n\n### S\n\nbody\n")
        put_file(os.path.join(self.pkg, "evals", "gate-pass.json"), "{}")

    def roots(self, home=MINI_HOME, pw_home=None, **env):
        with mock.patch.dict(os.environ, dict({"HOME": home}, **env)):
            with mock.patch("pwd.getpwuid", return_value=mock.Mock(pw_dir=pw_home or home)):
                return bodies.forbidden_roots("/some/checkout")

    def test_the_floor_names_the_live_roots_under_the_running_users_home(self):
        got = self.roots(MINI_HOME)
        for rel in LIVE_REL:
            self.assertIn(os.path.join(MINI_HOME, rel), got)
        self.assertIn(bodies.LIVE_SITE_ROOT, got)  # the existing absolute path stays

    def test_another_home_directory_moves_the_floor_with_it(self):
        got = self.roots("/home/someone")
        for rel in LIVE_REL:
            self.assertIn(os.path.join("/home/someone", rel), got)
        self.assertNotIn(os.path.join(MINI_HOME, LIVE_REL[2]), got)
        self.assertIn(bodies.LIVE_SITE_ROOT, got)

    def test_a_changed_home_variable_cannot_move_the_floor_off_the_account_home(self):
        got = self.roots(home="/tmp/not-the-home", pw_home=MINI_HOME)
        for rel in LIVE_REL:
            self.assertIn(os.path.join(MINI_HOME, rel), got)
            self.assertIn(os.path.join("/tmp/not-the-home", rel), got)

    def test_live_roots_for_given_homes(self):
        self.assertEqual(bodies.live_roots(["/a", "/b"]), [bodies.LIVE_SITE_ROOT] + [os.path.join(h, r) for h in ("/a", "/b") for r in LIVE_REL])
        self.assertEqual(bodies.live_roots([]), [bodies.LIVE_SITE_ROOT])

    def test_config_and_environment_only_add_to_the_floor(self):
        policy = os.path.join(self.root, "policy.json")
        put_file(policy, json.dumps({"forbidden_site_roots": []}))
        with mock.patch.object(bodies, "PREVIEW_POLICY", policy):
            base = self.roots(MINI_HOME)
            self.assertIn(os.path.join(MINI_HOME, LIVE_REL[2]), base)
            put_file(policy, json.dumps({"forbidden_site_roots": ["/extra/one"]}))
            more = self.roots(MINI_HOME, ARTICLE_FORBIDDEN_SITE_ROOTS=os.pathsep.join(["/extra/two", "/extra/three"]))
        self.assertTrue(set(base) <= set(more))
        for x in ("/extra/one", "/extra/two", "/extra/three"):
            self.assertIn(x, more)
        # an environment SITE_ROOT is part of the floor too, and ARTICLE_WORKSPACE_DIR replaces the checkout-relative workspace only
        got = self.roots(MINI_HOME, SITE_ROOT="/srv/site", ARTICLE_WORKSPACE_DIR="/srv/workspace")
        self.assertIn("/srv/site", got)
        self.assertIn("/srv/workspace", got)
        self.assertIn(os.path.join(MINI_HOME, LIVE_REL[1]), got)

    def refused(self, site):
        r = runner.Runner(self.pkg, shadow=True, only="preview", shadow_preview=True, site_root=site)
        self.assertEqual(r.run()["status"], "failed", site)
        self.assertIn("site_root_inside_checkout", log_rows(self.pkg)[-1]["reason"], site)

    def test_a_shadow_preview_under_the_live_site_of_another_home_is_refused_without_config(self):
        self.package()
        other = "/Users/definitely-not-this-host"
        with mock.patch.dict(os.environ, {"HOME": other}):
            with mock.patch("pwd.getpwuid", return_value=mock.Mock(pw_dir=other)):
                for rel in LIVE_REL:
                    site = os.path.join(other, rel, "public")
                    self.refused(site)
                    self.refused(os.path.join(other, rel))
        self.assertFalse(os.path.exists(os.path.join(other, LIVE_REL[2])))  # refused before anything was created

    def test_the_mini_floor_holds_for_the_mini_home(self):
        self.package()
        with mock.patch.dict(os.environ, {"HOME": MINI_HOME}):
            with mock.patch("pwd.getpwuid", return_value=mock.Mock(pw_dir=MINI_HOME)):
                existed = os.path.exists(os.path.join(MINI_HOME, LIVE_REL[2]))
                self.refused(os.path.join(MINI_HOME, LIVE_REL[2], "public", "medium"))
                self.assertEqual(os.path.exists(os.path.join(MINI_HOME, LIVE_REL[2])), existed)

    def test_runner_cli_roots_use_the_same_floor(self):
        with mock.patch.dict(os.environ, {"HOME": "/Users/another-host-user"}):
            with mock.patch("pwd.getpwuid", return_value=mock.Mock(pw_dir="/Users/another-host-user")):
                got = bodies.forbidden_roots(runner.REPO)
        self.assertIn("/Users/another-host-user/Desktop/Projects/maxpetrusenko.com/nextjs", got)


class OwnerPackage(TmpCase):
    """A package whose version.json the orchestrator wrote: article-v2.md, version.json and a stage log with an ok write_v1 and package_gate."""

    def build(self, pkg, v1="# T\n\n### S\n\nfirst draft\n", v2="# T\n\n### S\n\nsecond draft\n", dry=()):
        os.makedirs(os.path.join(pkg, "evals"), exist_ok=True)
        put_file(os.path.join(pkg, "article-v1.md"), v1)
        put_file(os.path.join(pkg, "article-v2.md"), v2)
        h1 = bodies._file_sha(os.path.join(pkg, "article-v1.md"))
        h2 = bodies._file_sha(os.path.join(pkg, "article-v2.md"))
        ver = {"slug": os.path.basename(pkg), "articleFile": "article-v2.md", "articleHash": h2, "writtenBy": bodies.ORCHESTRATOR_META}
        put_file(os.path.join(pkg, "version.json"), json.dumps(ver))
        rows = [{"stage": "write_v1", "status": "ok", "article_hash": h1, "family": "gemini"},
                {"stage": "package_gate", "status": "ok", "article_hash": h2, "extra": {"version_sha256": bodies.version_sha256(pkg)}}]
        for r in rows:
            if r["stage"] in dry:
                r["dry_run"] = True
        put_file(os.path.join(pkg, "evals", "stage-log.jsonl"), "".join(json.dumps(r) + "\n" for r in rows))
        return h1, h2


class DryRowsInARealRun(OwnerPackage):
    def test_real_rows_make_the_version_json_the_orchestrators_own(self):
        self.build(self.pkg)
        self.assertTrue(bodies.owns_version_json(self.pkg))

    def test_dry_run_rows_never_stand_for_a_write_or_a_gate(self):
        for dry in (("write_v1",), ("package_gate",), ("write_v1", "package_gate")):
            pkg = os.path.join(self.root, "pkg-" + "-".join(dry))
            os.makedirs(pkg)
            self.build(pkg, dry=dry)
            self.assertFalse(bodies.owns_version_json(pkg), dry)
            shutil.copy(os.path.join(pkg, "article-v2.md"), os.path.join(pkg, "article-v3.md"))
            self.assertEqual(bodies.current_article(pkg)[0], "article-v2.md", dry)  # the pin holds: not the newest file

    def test_a_dry_row_does_not_hide_a_real_one(self):
        self.build(self.pkg)
        with open(os.path.join(self.pkg, "evals", "stage-log.jsonl"), "a") as fh:
            fh.write(json.dumps({"stage": "package_gate", "status": "failed", "dry_run": True, "article_hash": "0" * 64}) + "\n")
        self.assertTrue(bodies.owns_version_json(self.pkg))

    def test_a_version_json_copied_with_its_stage_log_from_another_package_keeps_the_pin(self):
        a = os.path.join(self.root, "package-a")
        self.build(a)
        self.assertTrue(bodies.owns_version_json(a))
        # case 1: copied into a package of another name that has its own, newer articles
        b = os.path.join(self.root, "package-b")
        os.makedirs(os.path.join(b, "evals"))
        for n, t in (("article-v1.md", "b one\n"), ("article-v2.md", "b two\n"), ("article-v3.md", "# T\n\n### S\n\nb three\n")):
            put_file(os.path.join(b, n), t)
        shutil.copy(os.path.join(a, "version.json"), os.path.join(b, "version.json"))
        shutil.copy(os.path.join(a, "evals", "stage-log.jsonl"), os.path.join(b, "evals", "stage-log.jsonl"))
        self.assertFalse(bodies.owns_version_json(b))
        self.assertEqual(bodies.current_article(b)[0], "article-v2.md")  # the copied version.json still pins its file
        # case 2: copied into a directory of the same name elsewhere, whose articles are other texts
        other_root = os.path.join(self.root, "elsewhere")
        c = os.path.join(other_root, "package-a")
        os.makedirs(os.path.join(c, "evals"))
        for n, t in (("article-v1.md", "c one\n"), ("article-v2.md", "c two\n"), ("article-v3.md", "# T\n\n### S\n\nc three\n")):
            put_file(os.path.join(c, n), t)
        shutil.copy(os.path.join(a, "version.json"), os.path.join(c, "version.json"))
        shutil.copy(os.path.join(a, "evals", "stage-log.jsonl"), os.path.join(c, "evals", "stage-log.jsonl"))
        self.assertFalse(bodies.owns_version_json(c))
        self.assertEqual(bodies.current_article(c)[0], "article-v2.md")
        # the original keeps its own exemption from the pin
        shutil.copy(os.path.join(a, "article-v2.md"), os.path.join(a, "article-v3.md"))
        self.assertTrue(bodies.owns_version_json(a))
        self.assertEqual(bodies.current_article(a)[0], "article-v3.md")

    def author_runner(self, dry_run):
        put_file(os.path.join(self.pkg, "article-v1.md"), "# T\n\nbody\n")
        rows = [{"stage": "write_v1", "status": "ok", "family": "gemini", "run_id": "r1"},
                {"stage": "revise", "status": "ok", "family": "claude", "run_id": "r2", "dry_run": True},
                {"stage": "link_fix", "status": "fallback_used", "family": "gpt", "run_id": "r3", "dry_run": True}]
        put_file(os.path.join(self.pkg, "evals", "stage-log.jsonl"), "".join(json.dumps(r) + "\n" for r in rows))
        return runner.Runner(self.pkg, dry_run=dry_run, shadow=True)

    def test_a_real_run_ignores_the_authors_a_dry_run_logged(self):
        r = self.author_runner(False)
        self.assertEqual([x["stage"] for x in r._author_rows()], ["write_v1"])
        self.assertEqual(r.author_families(), {"gemini"})
        self.assertEqual(r.writer_family(), "gemini")

    def test_a_dry_run_still_sees_its_own_rows(self):
        r = self.author_runner(True)
        self.assertEqual(r.author_families(), {"gemini", "claude", "gpt"})


class TargetedPickRecording(TmpCase):
    """--video-id: a real (non-shadow) run records the pick in the playlist state the default picker uses; --shadow does not, and the run summary says so."""

    def setUp(self):
        TmpCase.setUp(self)
        self.addCleanup(tools.configure, None)
        self.ws = os.path.join(self.root, "workspace")
        os.makedirs(self.ws)
        env = mock.patch.dict(os.environ, {"ARTICLE_WORKSPACE_DIR": self.ws})
        env.start()
        self.addCleanup(env.stop)

    def run_pick(self, **kw):
        r = runner.Runner(self.pkg, only="pick", video_id="KSRsR7eSu7A", **kw)
        return r.run()

    def state(self, name):
        p = os.path.join(self.ws, name)
        return json.load(open(p)) if os.path.exists(p) else None

    def test_a_real_targeted_pick_is_recorded_in_the_default_pickers_state(self):
        s = self.run_pick(shadow=False)
        self.assertEqual(s["status"], "ok", s)
        self.assertEqual(self.state("playlist-attempts.json"), {"KSRsR7eSu7A": 1})
        marker = self.state("playlist-picked.json")
        self.assertEqual(marker["videoId"], "KSRsR7eSu7A")
        self.assertRegex(marker["date"], r"^\d{4}-\d{2}-\d{2}$")
        self.assertEqual(s["pick"]["video_id"], "KSRsR7eSu7A")
        self.assertEqual((s["pick"]["requested"], s["pick"]["recorded"]), (True, True))
        self.assertIn("recorded in the playlist state (attempt 1)", s["pick"]["note"])
        with open(os.path.join(self.pkg, "sources", "pick.json")) as fh:
            self.assertTrue(json.load(fh)["recorded"])
        self.assertEqual(json.load(open(os.path.join(self.pkg, "evals", "orchestrator-run.json")))["pick"]["recorded"], True)

    def test_a_second_targeted_pick_counts_as_another_attempt(self):
        self.run_pick(shadow=False)
        self.run_pick(shadow=False)
        self.assertEqual(self.state("playlist-attempts.json"), {"KSRsR7eSu7A": 2})

    def test_a_shadow_targeted_pick_is_not_recorded_and_the_summary_says_so(self):
        s = self.run_pick(shadow=True)
        self.assertEqual(s["status"], "ok", s)
        self.assertEqual(os.listdir(self.ws), [])  # nothing written to the playlist state
        self.assertEqual((s["pick"]["video_id"], s["pick"]["requested"], s["pick"]["recorded"]), ("KSRsR7eSu7A", True, False))
        self.assertIn("not recorded in the playlist state (--shadow mode)", s["pick"]["note"])
        self.assertIn("weekly job can still pick this video", s["pick"]["note"])

    def test_a_dry_run_pick_is_not_recorded_either(self):
        s = self.run_pick(shadow=True, dry_run=True)
        self.assertEqual(os.listdir(self.ws), [])
        self.assertFalse(s["pick"]["recorded"])
        self.assertIn("dry-run", s["pick"]["note"])

    def fake_node(self, reply):
        log = os.path.join(self.root, "argv.txt")
        script = "#!/bin/sh\necho \"$@\" > %s\ncat <<'EOF'\n%s\nEOF\n" % (log, json.dumps(reply))
        p = make_exec(os.path.join(self.root, "bin", "node"), script)
        return {"fallback_dirs": [], "tools": {"node": {"candidates": [p]}}}, log

    def test_the_picker_is_started_without_no_record_only_in_a_real_run(self):
        cfg, log = self.fake_node({"videoId": "KSRsR7eSu7A", "requested": True, "recorded": True, "attempt": 3})
        s = runner.Runner(self.pkg, only="pick", video_id="KSRsR7eSu7A", shadow=False, tools_config=cfg).run()
        self.assertEqual(s["status"], "ok", s)
        self.assertNotIn("--no-record", open(log).read().split())
        self.assertEqual(s["pick"]["recorded"], True)
        self.assertIn("attempt 3", s["pick"]["note"])
        cfg, log = self.fake_node({"videoId": "KSRsR7eSu7A", "requested": True, "recorded": False})
        s = runner.Runner(self.pkg, only="pick", video_id="KSRsR7eSu7A", shadow=True, tools_config=cfg).run()
        self.assertIn("--no-record", open(log).read().split())
        self.assertFalse(s["pick"]["recorded"])

    def test_a_package_without_a_pick_has_no_pick_summary(self):
        r = runner.Runner(self.pkg, dry_run=True, shadow=True, only="preflight")
        self.assertIsNone(r.pick_summary())

    def test_the_default_pick_reports_its_recording_too(self):
        cfg, _ = self.fake_node({"videoId": "AAAAAAAAAAA", "title": "t", "attempt": 1, "alreadyPicked": False})
        s = runner.Runner(self.pkg, only="pick", shadow=False, tools_config=cfg).run()
        self.assertEqual((s["pick"]["requested"], s["pick"]["recorded"]), (False, True))


if __name__ == "__main__":
    unittest.main()
