"""Tests for the hero image stage: typed adapter results, the provider chain, the sidecar, the article block and
the wiring that keeps model review behind the hero gate. No network, no model call, no paid API."""
import json
import os
import copy
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.dirname(HERE)
sys.path.insert(0, SCRIPTS)

from article_orchestrator import bodies, hero, model_call, runner  # noqa: E402
from article_orchestrator.test_orchestrator import clean_env, log_rows, seed_inputs  # noqa: E402

BRIEF = {"headline": "Who holds the pen", "sub": "", "image_prompt": "A quiet desk, no text.",
         "caption": "A closed ledger and a pen, drawn for this article"}


class FakeAdapter(object):
    """Test double: returns the scripted result; writes a real PNG when it says ok."""

    def __init__(self, name, status="ok", reason=None, claim=None, size=(1600, 900)):
        self.name, self.status, self.reason, self.claim, self.size = name, status, reason, claim, size
        self.calls = 0

    def generate(self, brief, out_dir, deadline_s):
        self.calls += 1
        if self.status == "ok":
            os.makedirs(out_dir, exist_ok=True)
            path = os.path.join(out_dir, "hero-raw.png")
            hero.write_png(path, *self.size)
            return hero.ok(self.claim or self.name, path, "fake-model", "fake route", c2pa=False)
        if self.status == "unavailable":
            return hero.unavailable(self.name, self.reason, "scripted")
        return hero.error(self.name, "scripted failure")


def jload(path):
    with open(path) as fh:
        return json.load(fh)


def entry(name, enabled=True, **kw):
    e = {"name": name, "adapter": name, "enabled": enabled}
    e.update(kw)
    return e


def pairs(*adapters, disabled=()):
    return [(entry(a.name, a.name not in disabled, disabled_reason="quota", reenable_after="2027-01-09"), a) for a in adapters]


class TypedResults(unittest.TestCase):
    def test_unavailable_reason_must_be_one_of_the_four(self):
        for r in ("quota", "not_installed", "not_reachable_from_host", "disabled"):
            self.assertEqual(hero.unavailable("p", r).reason, r)
        with self.assertRaises(ValueError):
            hero.unavailable("p", "tired")
        with self.assertRaises(ValueError):
            hero.HeroResult("maybe", "p")


class Chain(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="hero-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def run_chain(self, *adapters, **kw):
        return hero.run_chain({"providers": []}, BRIEF, self.tmp, 30, adapters=pairs(*adapters, **kw))

    def test_first_ok_wins_and_later_providers_are_not_called(self):
        a, b = FakeAdapter("gemini_antigravity"), FakeAdapter("claude_post_media")
        res, attempts = self.run_chain(a, b)
        self.assertEqual(res.provider, "gemini_antigravity")
        self.assertEqual((a.calls, b.calls), (1, 0))
        self.assertEqual([x["status"] for x in attempts], ["ok"])

    def test_quota_moves_to_the_next_provider_and_is_recorded(self):
        a = FakeAdapter("gemini_antigravity", "unavailable", "quota")
        b = FakeAdapter("gpt_codex_imagegen", "unavailable", "not_installed")
        c = FakeAdapter("claude_post_media")
        res, attempts = self.run_chain(a, b, c)
        self.assertEqual(res.provider, "claude_post_media")
        self.assertEqual([(x["provider"], x["status"], x["reason"]) for x in attempts],
                         [("gemini_antigravity", "unavailable", "quota"),
                          ("gpt_codex_imagegen", "unavailable", "not_installed"),
                          ("claude_post_media", "ok", None)])

    def test_error_is_recorded_and_the_chain_continues(self):
        res, attempts = self.run_chain(FakeAdapter("gemini_antigravity", "error"), FakeAdapter("claude_post_media"))
        self.assertEqual(res.provider, "claude_post_media")
        self.assertEqual(attempts[0]["status"], "error")

    def test_chain_follows_config_order_not_name_order(self):
        order = []

        class Spy(FakeAdapter):
            def generate(self, *a):
                order.append(self.name)
                return FakeAdapter.generate(self, *a)
        self.run_chain(Spy("claude_post_media", "unavailable", "quota"), Spy("gemini_antigravity", "unavailable", "quota"),
                       Spy("gpt_codex_imagegen"))
        self.assertEqual(order, ["claude_post_media", "gemini_antigravity", "gpt_codex_imagegen"])

    def test_provider_name_honesty_a_borrowed_name_is_an_error(self):
        liar = FakeAdapter("gemini_antigravity", claim="claude_post_media")
        res, attempts = self.run_chain(liar, FakeAdapter("gpt_codex_imagegen"))
        self.assertEqual(attempts[0]["status"], "error")
        self.assertIn("claude_post_media", attempts[0]["detail"])
        self.assertEqual(res.provider, "gpt_codex_imagegen")

    def test_sidecar_names_the_provider_that_made_the_file(self):
        pkg = os.path.join(self.tmp, "pkg")
        res, _ = self.run_chain(FakeAdapter("gemini_antigravity", "unavailable", "quota"), FakeAdapter("claude_post_media"))
        side = hero.write_hero(pkg, res, BRIEF)
        self.assertEqual(side["provider"], "claude_post_media")
        self.assertIn("Claude", side["caption"])
        self.assertTrue(side["caption"].startswith("Title card for this article: Who holds the pen."))
        self.assertIn("typeset card", side["prompt"])
        self.assertNotIn("Gemini", side["caption"])
        with open(os.path.join(pkg, "assets", "hero.json")) as fh:
            self.assertEqual(json.load(fh), side)

    def test_config_disabled_provider_is_never_invoked_and_logs_why(self):
        a, b = FakeAdapter("gemini_antigravity"), FakeAdapter("claude_post_media")
        res, attempts = self.run_chain(a, b, disabled=("gemini_antigravity",))
        self.assertEqual(a.calls, 0)
        self.assertEqual((attempts[0]["status"], attempts[0]["reason"]), ("unavailable", "disabled"))
        self.assertIn("2027-01-09", attempts[0]["detail"])
        self.assertEqual(res.provider, "claude_post_media")

    def test_nothing_available_returns_none_with_every_attempt(self):
        res, attempts = self.run_chain(FakeAdapter("gemini_antigravity", "unavailable", "quota"),
                                       FakeAdapter("claude_post_media", "error"))
        self.assertIsNone(res)
        self.assertEqual(len(attempts), 2)


class Config(unittest.TestCase):
    def test_default_order_and_disabled_routes_state_reason_and_date(self):
        cfg = hero.load_config()
        self.assertEqual([p["name"] for p in cfg["providers"]], ["gemini_antigravity", "gpt_codex_imagegen", "claude_post_media"])
        by = {p["name"]: p for p in cfg["providers"]}
        self.assertFalse(by["gemini_antigravity"]["enabled"])
        self.assertEqual(by["gemini_antigravity"]["reenable_after"], "2026-12-15")
        self.assertFalse(by["gpt_codex_imagegen"]["enabled"])
        self.assertEqual(by["gpt_codex_imagegen"]["reenable_after"], "2027-01-09")
        self.assertTrue(by["claude_post_media"]["enabled"])
        self.assertEqual({p["billing"] for p in cfg["providers"]}, {"subscription"})

    def test_a_disabled_provider_needs_reason_and_date(self):
        path = os.path.join(tempfile.mkdtemp(prefix="hero-cfg-"), "c.json")
        self.addCleanup(shutil.rmtree, os.path.dirname(path), True)
        with open(path, "w") as fh:
            json.dump({"providers": [{"name": "x", "adapter": "claude_post_media", "enabled": False}]}, fh)
        with self.assertRaises(ValueError):
            hero.load_config(path)


class ExecAdapter(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="hero-exec-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def script(self, body):
        p = os.path.join(self.tmp, "fake-image-cli")
        with open(p, "w") as fh:
            fh.write("#!/bin/sh\n" + body)
        os.chmod(p, os.stat(p).st_mode | stat.S_IEXEC)
        return p

    def adapter(self, cmd):
        cfg = {"name": "gpt_codex_imagegen", "cmd": cmd} if cmd else {"name": "gemini_antigravity", "note": "orca on pro"}
        return hero.ExecImageAdapter(cfg, cfg["name"], "m", "r")

    def test_no_command_means_not_reachable_from_host(self):
        r = self.adapter(None).generate(BRIEF, self.tmp, 10)
        self.assertEqual((r.status, r.reason), ("unavailable", "not_reachable_from_host"))

    def test_missing_binary_is_not_installed(self):
        r = self.adapter(["definitely-not-a-binary-xyz", "{out}"]).generate(BRIEF, self.tmp, 10)
        self.assertEqual((r.status, r.reason), ("unavailable", "not_installed"))

    def test_usage_limit_text_is_quota(self):
        r = self.adapter([self.script("echo 'You have hit your usage limit' >&2; exit 1")]).generate(BRIEF, self.tmp, 10)
        self.assertEqual((r.status, r.reason), ("unavailable", "quota"))

    def test_other_failure_is_error(self):
        r = self.adapter([self.script("echo boom >&2; exit 3")]).generate(BRIEF, self.tmp, 10)
        self.assertEqual(r.status, "error")

    def test_exit_zero_without_an_image_is_error(self):
        r = self.adapter([self.script("exit 0"), "{out}"]).generate(BRIEF, self.tmp, 10)
        self.assertEqual(r.status, "error")

    def test_a_stale_output_is_deleted_and_never_credited_to_a_command_that_wrote_nothing(self):
        out_dir = os.path.join(self.tmp, "stale")
        os.makedirs(out_dir)
        stale = os.path.join(out_dir, "hero-raw.png")
        hero.write_png(stale, 1600, 900)  # a crashed earlier attempt left a perfectly valid image behind
        r = self.adapter([self.script("exit 0"), "{out}"]).generate(BRIEF, out_dir, 10)
        self.assertEqual(r.status, "error")
        self.assertFalse(os.path.exists(stale), "the stale file must be removed before the command runs")

    def test_a_command_that_does_write_is_credited_and_the_stale_file_is_replaced(self):
        out_dir = os.path.join(self.tmp, "stale2")
        os.makedirs(out_dir)
        hero.write_png(os.path.join(out_dir, "hero-raw.png"), 100, 100)
        png = os.path.join(self.tmp, "new.png")
        hero.write_png(png, 1376, 768)
        r = self.adapter([self.script('cp "%s" "$1"' % png), "{out}"]).generate(BRIEF, out_dir, 10)
        self.assertEqual((r.status, r.width, r.height), ("ok", 1376, 768))

    def test_a_stale_output_that_is_a_directory_is_refused_not_followed(self):
        out_dir = os.path.join(self.tmp, "stale3")
        os.makedirs(os.path.join(out_dir, "hero-raw.png"))
        r = self.adapter([self.script("exit 0"), "{out}"]).generate(BRIEF, out_dir, 10)
        self.assertEqual(r.status, "error")
        self.assertIn("not a file", r.detail)

    def test_success_reads_the_real_file_for_size_and_c2pa(self):
        png = os.path.join(self.tmp, "src.png")
        hero.write_png(png, 1376, 768)
        r = self.adapter([self.script('cp "%s" "$1"' % png), "{out}"]).generate(BRIEF, os.path.join(self.tmp, "o"), 10)
        self.assertEqual((r.status, r.provider, r.width, r.height, r.c2pa), ("ok", "gpt_codex_imagegen", 1376, 768, False))

    def test_forbidden_credentials_are_not_passed_to_the_command(self):
        out = os.path.join(self.tmp, "env.txt")
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "sk-not-real", "GEMINI_API_KEY": "x", "ANTHROPIC_API_KEY": "y"}):
            self.adapter([self.script('env > "%s"; exit 1' % out), "{out}"]).generate(BRIEF, self.tmp, 10)
        with open(out) as fh:
            text = fh.read()
        for name in ("OPENAI_API_KEY", "GEMINI_API_KEY", "ANTHROPIC_API_KEY"):
            self.assertNotIn(name, text)


class BriefCaptionArticle(unittest.TestCase):
    def test_parse_brief_accepts_fenced_json_and_rejects_the_rest(self):
        b = hero.parse_brief("```json\n" + json.dumps(BRIEF) + "\n```")
        self.assertEqual(b["headline"], "Who holds the pen")
        for bad in ("not json", "[]", json.dumps({**BRIEF, "caption": ""}), json.dumps({**BRIEF, "headline": "x" * 91})):
            with self.assertRaises(hero.BriefError):
                hero.parse_brief(bad)

    def test_parse_brief_removes_dashes(self):
        b = hero.parse_brief(json.dumps({**BRIEF, "caption": "A pen — and a ledger"}))
        self.assertNotIn("—", b["caption"])

    def test_generative_provider_keeps_the_model_scene_caption(self):
        cap = hero.final_caption("A closed ledger and a pen", "gemini_antigravity", "Headline")
        self.assertEqual(cap, "A closed ledger and a pen. Image made with AI (Gemini).")

    def test_caption_always_carries_the_ai_disclosure_and_fits(self):
        for text in ("short", "x " * 400):
            cap = hero.final_caption(text, "claude_post_media")
            self.assertLessEqual(len(cap), hero.CAPTION_MAX)
            self.assertIn("Image made with AI", cap)
            self.assertTrue(cap.endswith("(Claude and HyperFrames)."))

    def test_insert_hero_places_block_under_title_and_subtitle_and_is_idempotent(self):
        side = {"file": "assets/hero.png", "headline": "Alt", "caption": "Cap. Image made with AI (X)."}
        md = "# Title\n\n### Sub\n\nBody one.\n\nBody two.\n"
        once = hero.insert_hero(md, side)
        self.assertEqual(once, "# Title\n\n### Sub\n\n![Alt](assets/hero.png)\n\n*Cap. Image made with AI (X).*\n\nBody one.\n\nBody two.\n")
        self.assertEqual(hero.insert_hero(once, side), once)
        self.assertEqual(hero.strip_hero(once).split(), md.split())
        v6 = hero.insert_hero("## Title\n\n### Sub line\n\n> Lead.\n\nBody.\n", side)
        self.assertTrue(v6.startswith("## Title\n\n### Sub line\n\n![Alt](assets/hero.png)\n\n*Cap."))
        # an author note under an older hero image survives: only a caption with the AI disclosure is removed
        author = "# T\n\n![x](assets/hero.jpg)\n\n*I build agents for a living.*\n\nBody.\n"
        self.assertIn("*I build agents for a living.*", hero.strip_hero(author))
        side2 = dict(side, caption="New caption. Image made with AI (X).")
        self.assertEqual(hero.insert_hero(once, side2).count("assets/hero.png"), 1)


class StageWiring(unittest.TestCase):
    """Whole default graph, dry mode, but the real hero_image body (fake adapters) and the real node hero gate."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="hero-wire-")
        self.pkg = os.path.join(self.root, "pkg")
        os.makedirs(self.pkg)
        self.addCleanup(shutil.rmtree, self.root, True)
        p = clean_env()
        p.start()
        self.addCleanup(p.stop)

    def runner(self, adapters, wrap=None, **kw):
        real = bodies.hero_image

        def body(ctx):
            out = real(ctx)
            if wrap:
                wrap(ctx.pkg)
            return out
        return runner.Runner(self.pkg, dry_run=True, shadow=True, hero_adapters=lambda cfg: adapters,
                             body_overrides={"hero_image": body, "hero_gate": bodies.hero_gate}, **kw)

    def good_chain(self):
        return pairs(FakeAdapter("gemini_antigravity", "unavailable", "quota"), FakeAdapter("claude_post_media"))

    def test_full_run_logs_each_provider_and_passes_the_real_hero_gate(self):
        summary = self.runner(self.good_chain()).run()
        self.assertEqual(summary["status"], "ok", summary)
        rows = [x for x in log_rows(self.pkg) if x["stage"] == "hero_image"]
        self.assertEqual([(x["provider"], x["status"]) for x in rows], [("gemini_antigravity", "failed"), ("claude_post_media", "ok")])
        self.assertIn("unavailable:quota", rows[0]["reason"])
        side = jload(os.path.join(self.pkg, "assets", "hero.json"))
        self.assertEqual(side["provider"], "claude_post_media")
        gate = jload(os.path.join(self.pkg, "evals", "hero-gate.json"))
        self.assertTrue(gate["ok"], gate)
        order = [x["stage"] for x in log_rows(self.pkg)]
        self.assertLess(order.index("hero_gate"), order.index("judge"))

    def _hero_adds(self, extra):
        from unittest import mock
        real = hero.insert_hero
        with mock.patch.object(hero, "insert_hero", lambda md, side, alt=None: real(md, side, alt) + extra):
            summary = self.runner(self.good_chain()).run()
        return summary

    def test_hero_image_may_add_its_own_image_reference_and_no_link(self):
        summary = self._hero_adds("\nSee [more](https://invented.example.org/a) here.\n")
        self.assertEqual(summary["status"], "failed", summary)
        self.assertIn("invented_sources: hero_image would add", summary["detail"])
        self.assertIn("invented.example.org", summary["detail"])
        self.assertFalse(os.path.exists(os.path.join(self.pkg, "assets", "hero.json")))  # nothing was committed
        with open(os.path.join(self.pkg, "article-v1.md")) as fh:
            self.assertNotIn("invented.example.org", fh.read())

    def test_hero_image_may_not_add_another_image(self):
        summary = self._hero_adds("\n![tracker](https://tracker.example.org/p.png)\n")
        self.assertEqual(summary["status"], "failed", summary)
        self.assertIn("tracker.example.org/p.png", summary["detail"])
        self.assertFalse(os.path.exists(os.path.join(self.pkg, "assets", "hero.json")))

    def test_a_failing_hero_gate_blocks_every_model_review_stage(self):
        def break_caption(pkg):
            p = os.path.join(pkg, "assets", "hero.json")
            side = jload(p)
            side["caption"] = "A closed ledger and a pen."
            with open(p, "w") as fh:
                json.dump(side, fh)
        summary = self.runner(self.good_chain(), wrap=break_caption).run()
        self.assertEqual(summary["status"], "failed", summary)
        rows = log_rows(self.pkg)
        self.assertEqual([x for x in rows if x["stage"] in ("judge", "revise", "verify_score")], [])
        gate = jload(os.path.join(self.pkg, "evals", "hero-gate.json"))
        self.assertFalse(gate["ok"])
        self.assertIn("caption_no_ai_disclosure", gate["reasons"])

    def test_no_provider_fails_the_stage_and_stops_before_review(self):
        chain = pairs(FakeAdapter("gemini_antigravity", "unavailable", "quota"), FakeAdapter("claude_post_media", "error"))
        summary = self.runner(chain).run()
        self.assertEqual(summary["status"], "failed")
        last = [x for x in log_rows(self.pkg) if x["stage"] == "hero_image"][-1]
        self.assertEqual(last["status"], "failed")
        self.assertFalse([x for x in log_rows(self.pkg) if x["stage"] == "judge"])

    def test_runner_refuses_model_review_without_an_ok_hero_gate_row(self):
        r = runner.Runner(self.pkg, dry_run=True, shadow=True)
        bodies.write(type("C", (), {"path": lambda s, rel: os.path.join(self.pkg, rel)})(), "article-v1.md", "text\n")
        self.assertEqual(runner.Runner(self.pkg, dry_run=True, shadow=True, only="pre_review_gate").run()["status"], "ok")
        with self.assertRaises(runner.GateRefused) as cm:
            r.assert_review_allowed("judge")
        self.assertIn("hero_gate", str(cm.exception))


class Timeouts(unittest.TestCase):
    """A provider that spawns a child and sleeps: the group is killed, the budget is shared, nothing runs after it."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="hero-to-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def script(self, name, body):
        p = os.path.join(self.tmp, name)
        with open(p, "w") as fh:
            fh.write("#!/bin/sh\n" + body)
        os.chmod(p, os.stat(p).st_mode | stat.S_IEXEC)
        return p

    def adapter(self, name, cmd):
        cfg = {"name": name, "cmd": cmd}
        return hero.ExecImageAdapter(cfg, name, "m", "r")

    def alive(self, pid):
        for _ in range(40):  # an orphan is reaped by init a moment after SIGKILL
            try:
                os.kill(pid, 0)
            except OSError:
                return False
            time.sleep(0.05)
        return True

    def test_timeout_kills_the_providers_child_processes(self):
        pidfile = os.path.join(self.tmp, "child.pid")
        cli = self.script("slow", 'sleep 60 &\necho $! > "%s"\nsleep 60\n' % pidfile)
        t0 = time.monotonic()
        r = self.adapter("gpt_codex_imagegen", [cli, "{out}"]).generate(BRIEF, os.path.join(self.tmp, "o"), 0.6)
        self.assertEqual(r.status, "error")
        self.assertIn("timeout", r.detail)
        self.assertLess(time.monotonic() - t0, 4)
        with open(pidfile) as fh:
            pid = int(fh.read().strip())
        self.assertFalse(self.alive(pid), "the provider's child process survived the timeout")

    def test_the_chain_shares_one_deadline(self):
        started = []
        a = self.adapter("gemini_antigravity", [self.script("a", 'echo a >> "%s"\nsleep 60\n' % os.path.join(self.tmp, "started")), "{out}"])
        seen = []

        class Spy(object):
            name = "claude_post_media"

            def generate(self, brief, out_dir, deadline_s):
                seen.append(deadline_s)
                return hero.error(self.name, "spy")
        t0 = time.monotonic()
        res, attempts = hero.run_chain({"providers": []}, BRIEF, os.path.join(self.tmp, "o"), 1.2,
                                       adapters=pairs(a, Spy()))
        self.assertIsNone(res)
        self.assertLess(time.monotonic() - t0, 1.2 + 3.5)  # budget plus one kill grace, never two full deadlines
        self.assertEqual(attempts[0]["status"], "error")
        self.assertTrue(not seen or seen[0] < 0.8, "second provider was given a fresh full deadline: %s" % seen)
        if not seen:
            self.assertIn("deadline", attempts[1]["detail"])

    def _stage_pkg(self, name):
        pkg = os.path.join(self.tmp, name)
        os.makedirs(os.path.join(pkg, "assets"))
        with open(os.path.join(pkg, "article-v1.md"), "w") as fh:
            fh.write("# T\n\nBody.\n")
        with open(os.path.join(pkg, "assets", "hero-brief.json"), "w") as fh:
            json.dump(BRIEF, fh)
        return pkg

    def _run_stage(self, pkg, adapters):
        with clean_env():
            r = runner.Runner(pkg, graph=copy.deepcopy(runner.load_graph()), dry_run=True, shadow=True, only="hero_image",
                              hero_adapters=lambda cfg: adapters, body_overrides={"hero_image": bodies.hero_image})
            return r.run()

    def test_the_work_dir_is_cleared_at_stage_start_so_a_stale_image_cannot_pass(self):
        pkg = self._stage_pkg("pkg-stale")
        work = os.path.join(pkg, "assets", ".hero-work")
        os.makedirs(work)
        hero.write_png(os.path.join(work, "hero-raw.png"), 1600, 900)  # left by a crashed run
        with open(os.path.join(work, "leftover.tmp"), "w") as fh:
            fh.write("x")
        seen = {}

        class Lazy(object):
            name = "gpt_codex_imagegen"

            def generate(self, brief, out_dir, deadline_s):
                seen["entries"] = sorted(os.listdir(out_dir)) if os.path.isdir(out_dir) else None
                return hero.error(self.name, "the command wrote nothing")
        summary = self._run_stage(pkg, pairs(Lazy()))
        self.assertEqual(summary["status"], "failed")
        self.assertIn(seen["entries"], (None, []), "the adapter must start in an empty (or absent) work dir")
        self.assertFalse(os.path.exists(os.path.join(pkg, "assets", "hero.png")))

    def test_real_exec_adapter_in_the_stage_does_not_pass_on_a_stale_image(self):
        pkg = self._stage_pkg("pkg-stale2")
        work = os.path.join(pkg, "assets", ".hero-work")
        os.makedirs(work)
        hero.write_png(os.path.join(work, "hero-raw.png"), 1600, 900)
        sh = os.path.join(self.tmp, "noop-cli")
        with open(sh, "w") as fh:
            fh.write("#!/bin/sh\nexit 0\n")
        os.chmod(sh, 0o755)
        ad = hero.ExecImageAdapter({"name": "gpt_codex_imagegen", "cmd": [sh, "{out}"]}, "gpt_codex_imagegen", "m", "r")
        summary = self._run_stage(pkg, pairs(ad))
        self.assertEqual(summary["status"], "failed")
        self.assertFalse(os.path.exists(os.path.join(pkg, "assets", "hero.png")))
        self.assertFalse(os.path.exists(os.path.join(pkg, "assets", "hero.json")))
        self.assertEqual([x["status"] for x in log_rows(pkg) if x["stage"] == "hero_image"][-1], "failed")

    def test_a_symlinked_work_dir_is_refused_and_its_target_left_alone(self):
        pkg = self._stage_pkg("pkg-link")
        target = os.path.join(self.tmp, "elsewhere")
        os.makedirs(target)
        with open(os.path.join(target, "keep.txt"), "w") as fh:
            fh.write("keep")
        os.symlink(target, os.path.join(pkg, "assets", ".hero-work"))
        summary = self._run_stage(pkg, pairs(FakeAdapter("claude_post_media")))
        self.assertEqual(summary["status"], "failed")
        self.assertIn("hero_work_dir_is_symlink", log_rows(pkg)[-1]["reason"])
        self.assertTrue(os.path.exists(os.path.join(target, "keep.txt")))
        self.assertFalse(os.path.exists(os.path.join(pkg, "assets", "hero.png")))

    def test_a_timed_out_attempt_leaves_an_earlier_good_hero_untouched(self):
        pkg = os.path.join(self.tmp, "pkg2")
        os.makedirs(os.path.join(pkg, "assets"))
        with open(os.path.join(pkg, "assets", "hero-brief.json"), "w") as fh:
            json.dump(BRIEF, fh)
        raw = os.path.join(self.tmp, "good.png")
        hero.write_png(raw, 1600, 900, rgb=(1, 2, 3))
        side = hero.write_hero(pkg, hero.ok("claude_post_media", raw, "m", "r"), BRIEF)
        art = os.path.join(pkg, "article-v1.md")
        with open(art, "w") as fh:
            fh.write(hero.insert_hero("# T\n\nBody.\n", side))
        snap = {}
        for rel in ("assets/hero.png", "assets/hero.json", "article-v1.md"):
            with open(os.path.join(pkg, rel), "rb") as fh:
                snap[rel] = fh.read()

        class Late(FakeAdapter):
            def generate(self, brief, out_dir, deadline_s):
                time.sleep(0.9)
                return FakeAdapter.generate(self, brief, out_dir, deadline_s)
        g = copy.deepcopy(runner.load_graph())
        g["stages"]["hero_image"]["timeout_s"] = 0.5
        with clean_env(), mock.patch.object(bodies, "HERO_WRITE_RESERVE_S", 0.0):
            runner.Runner(pkg, graph=g, dry_run=True, shadow=True, only="hero_image",
                          hero_adapters=lambda cfg: pairs(Late("claude_post_media", size=(1800, 1000))),
                          body_overrides={"hero_image": bodies.hero_image}).run()
        for rel, data in snap.items():
            with open(os.path.join(pkg, rel), "rb") as fh:
                self.assertEqual(fh.read(), data, rel)
        self.assertTrue(os.path.isfile(os.path.join(pkg, "assets", "hero.png")))
        self.assertFalse(os.path.exists(os.path.join(pkg, "assets", ".hero-work")))
        self.assertIsNotNone(hero.hero_binding(pkg))

    def test_no_file_is_kept_after_the_stage_deadline(self):
        pkg = os.path.join(self.tmp, "pkg")
        os.makedirs(pkg)
        with open(os.path.join(pkg, "article-v1.md"), "w") as fh:
            fh.write("# T\n\nBody.\n")
        os.makedirs(os.path.join(pkg, "assets"))
        with open(os.path.join(pkg, "assets", "hero-brief.json"), "w") as fh:
            json.dump(BRIEF, fh)

        class Late(FakeAdapter):
            def generate(self, brief, out_dir, deadline_s):
                time.sleep(0.9)  # ignores its budget and answers ok after the stage deadline
                return FakeAdapter.generate(self, brief, out_dir, deadline_s)
        g = copy.deepcopy(runner.load_graph())
        g["stages"]["hero_image"]["timeout_s"] = 0.5
        with clean_env(), mock.patch.object(bodies, "HERO_WRITE_RESERVE_S", 0.0):
            r = runner.Runner(pkg, graph=g, dry_run=True, shadow=True, only="hero_image",
                              hero_adapters=lambda cfg: pairs(Late("claude_post_media")),
                              body_overrides={"hero_image": bodies.hero_image})
            r.run()
        for rel in ("assets/hero.png", "assets/hero.jpg", "assets/hero.json"):
            self.assertFalse(os.path.exists(os.path.join(pkg, rel)), rel)
        self.assertFalse(os.path.exists(os.path.join(pkg, "assets", ".hero-work")))
        with open(os.path.join(pkg, "article-v1.md")) as fh:
            self.assertNotIn("assets/hero", fh.read())
        self.assertIn([x["status"] for x in log_rows(pkg) if x["stage"] == "hero_image"][-1], ("failed", "timeout"))


class CaptionsPassTheGate(unittest.TestCase):
    """The caption each provider adapter's output gets must pass the real gate, whatever words the headline has."""

    HEADLINES = ("Do not trust AI agents with your ledger", "Why no one reviews AI output", "A desk with no machine in sight",
                 "No AI, not here, never")

    def test_every_provider_caption_passes_for_headlines_with_not_no_and_ai(self):
        root = tempfile.mkdtemp(prefix="hero-cap-")
        self.addCleanup(shutil.rmtree, root, True)
        n = 0
        for provider in ("gemini_antigravity", "gpt_codex_imagegen", "claude_post_media"):
            for headline in self.HEADLINES:
                n += 1
                pkg = os.path.join(root, "p%d" % n)
                os.makedirs(os.path.join(pkg, "evals"))
                raw = os.path.join(root, "raw%d.png" % n)
                hero.write_png(raw, 1600, 900)
                brief = {**BRIEF, "headline": headline, "caption": "A desk with no machine in sight"}
                res, _ = hero.run_chain({"providers": []}, brief, os.path.join(root, "w%d" % n), 30,
                                        adapters=pairs(FakeAdapter(provider)))
                side = hero.write_hero(pkg, res, brief)
                with open(os.path.join(pkg, "article-v1.md"), "w") as fh:
                    fh.write(hero.insert_hero("# T\n\nBody.\n", side))
                with open(os.path.join(pkg, "evals", "stage-log.jsonl"), "w") as fh:
                    fh.write(json.dumps({"stage": "hero_image", "status": "ok", "provider": provider,
                                         "hero_binding": {"image_sha256": side["sha256"]}}) + "\n")
                out = subprocess.run(["node", os.path.join(os.path.dirname(SCRIPTS), "scripts", "verify-article-package.mjs"), pkg,
                                      "--phase", "hero", "--no-write", "--stage-log", os.path.join(pkg, "evals", "stage-log.jsonl")],
                                     capture_output=True, text=True)
                self.assertEqual(out.returncode, 0, "%s / %s: %s" % (provider, headline, out.stdout[-400:]))


class PostMediaRetry(unittest.TestCase):
    """The claude_post_media adapter tries a failed or timed-out render once more (a render takes about 5 s; on a loaded host one hung for
    185 s and failed while the next took 5 s)."""

    def setUp(self):
        from article_orchestrator import tools
        self.root = tempfile.mkdtemp(prefix="pm-retry-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.addCleanup(tools.configure, None)
        self.counter = os.path.join(self.root, "calls")
        self.script = os.path.join(self.root, "skill", "post-media", "bin", "post-media")
        os.makedirs(os.path.dirname(self.script))
        self.tools = tools

    def install(self, fail_first):
        body = ("#!%s\nimport os, sys\nsys.path.insert(0, %r)\nfrom article_orchestrator import hero\n"
                "n = len(open(%r).read()) if os.path.exists(%r) else 0\nopen(%r, 'a').write('x')\n"
                "if n < %d:\n    sys.stderr.write('post-media: snapshot failed for still-wide\\n'); sys.exit(1)\n"
                "slug = sys.argv[2]\nhome = os.environ['POST_MEDIA_HOME']\nout = os.path.join(home, slug, 'stills')\nos.makedirs(out, exist_ok=True)\n"
                "hero.write_png(os.path.join(out, slug + '-1600x900.png'), 1600, 900)\n"
                % (sys.executable, SCRIPTS, self.counter, self.counter, self.counter, fail_first))
        with open(self.script, "w") as fh:
            fh.write(body)
        os.chmod(self.script, os.stat(self.script).st_mode | stat.S_IXUSR)
        self.tools.configure({"fallback_dirs": [], "tools": {"post-media": {"candidates": [self.script]}}})

    def calls(self):
        return len(open(self.counter).read()) if os.path.exists(self.counter) else 0

    def test_a_render_that_fails_once_is_tried_again_and_succeeds(self):
        self.install(fail_first=1)
        res = hero.ClaudePostMediaAdapter({}).generate(BRIEF, os.path.join(self.root, "out"), 60)
        self.assertEqual(res.status, "ok", res.__dict__)
        self.assertEqual(self.calls(), 2)
        self.assertTrue(os.path.isfile(os.path.join(self.root, "out", "hero-raw.png")))

    def test_a_render_that_fails_every_time_ends_with_the_last_error_after_two_attempts(self):
        self.install(fail_first=99)
        res = hero.ClaudePostMediaAdapter({}).generate(BRIEF, os.path.join(self.root, "out"), 60)
        self.assertEqual(res.status, "error")
        self.assertIn("attempt 2", res.reason + (res.detail or ""))
        self.assertIn("snapshot failed for still-wide", res.reason + (res.detail or ""))
        self.assertEqual(self.calls(), hero.POST_MEDIA_ATTEMPTS)

    def test_a_first_attempt_that_times_out_leaves_the_budget_for_the_second(self):
        self.install(fail_first=0)
        seen = []
        real = hero._run

        def run(argv, timeout, env, cwd=None, input_text=None):
            seen.append(timeout)
            if len(seen) == 1:
                raise hero.procutil.ProcTimeout("hung")
            return real(argv, timeout, env, cwd=cwd, input_text=input_text)
        with mock.patch.object(hero, "_run", run):
            res = hero.ClaudePostMediaAdapter({}).generate(BRIEF, os.path.join(self.root, "out"), 100)
        self.assertEqual(res.status, "ok", res.__dict__)
        self.assertEqual(len(seen), 2)
        self.assertLessEqual(seen[0], 50.0)  # at most half of the budget goes to the first attempt
        self.assertGreater(seen[1], 40.0)

    def test_a_still_left_by_a_hung_attempt_is_not_accepted_when_the_retry_writes_nothing(self):
        self.install(fail_first=0)
        n = {"i": 0}

        def run(argv, timeout, env, cwd=None, input_text=None):
            n["i"] += 1
            if n["i"] == 1:  # the hung attempt wrote its still, then timed out
                slug = argv[-3]
                out = os.path.join(env["POST_MEDIA_HOME"], slug, "stills")
                os.makedirs(out, exist_ok=True)
                hero.write_png(os.path.join(out, slug + "-1600x900.png"), 1600, 900)
                raise hero.procutil.ProcTimeout("hung")
            return 0, "", ""  # the retry exits 0 and writes nothing
        with mock.patch.object(hero, "_run", run):
            res = hero.ClaudePostMediaAdapter({}).generate(BRIEF, os.path.join(self.root, "out"), 100)
        self.assertEqual(n["i"], 2)
        self.assertEqual(res.status, "error", res.__dict__)
        self.assertIn("wrote no still", res.reason + (res.detail or ""))
        self.assertFalse(os.path.exists(os.path.join(self.root, "out", "hero-raw.png")))

    def test_a_first_attempt_is_capped_at_the_first_attempt_cap(self):
        self.install(fail_first=0)
        seen = []
        real = hero._run
        with mock.patch.object(hero, "_run", lambda argv, timeout, env, cwd=None, input_text=None: (seen.append(timeout), real(argv, timeout, env, cwd=cwd, input_text=input_text))[1]):
            hero.ClaudePostMediaAdapter({}).generate(BRIEF, os.path.join(self.root, "out"), 900)
        self.assertEqual(seen, [hero.POST_MEDIA_FIRST_CAP_S])

    def test_no_time_left_is_an_error_not_a_crash(self):
        self.install(fail_first=0)
        res = hero.ClaudePostMediaAdapter({}).generate(BRIEF, os.path.join(self.root, "out"), 0.5)
        self.assertEqual(res.status, "error")
        self.assertEqual(self.calls(), 0)


class Hardening(unittest.TestCase):
    def test_allow_env_is_validated_like_the_other_providers(self):
        path = os.path.join(tempfile.mkdtemp(prefix="hero-env-"), "c.json")
        self.addCleanup(shutil.rmtree, os.path.dirname(path), True)
        with open(path, "w") as fh:
            json.dump({"providers": [{"name": "x", "adapter": "gpt_codex_imagegen", "allow_env": ["OPENAI_API_KEY"]}]}, fh)
        with self.assertRaises(ValueError):
            hero.load_config(path)
        r = hero.ExecImageAdapter({"name": "x", "cmd": ["sh"], "allow_env": ["ANTHROPIC_API_KEY"]}, "x", "m", "r").generate(
            BRIEF, tempfile.mkdtemp(prefix="hero-env2-"), 5)
        self.assertEqual(r.status, "error")

    def test_markdown_characters_in_the_brief_never_reach_the_alt_text_or_caption(self):
        b = hero.parse_brief(json.dumps({**BRIEF, "headline": "Pen](http://evil) *now*\nline", "caption": "See [x](http://evil) and `code`"}))
        for key in ("headline", "caption"):
            self.assertNotRegex(b[key], r"[\[\]()*_`<>\n]")
        side = {"file": "assets/hero.png", "headline": "A](http://evil) b\nc", "caption": "Cap. Image made with AI (X)."}
        img = hero.insert_hero("# T\n\nBody.\n", side).split("\n")[2]
        self.assertEqual(img, "![A http://evil b c](assets/hero.png)")
        with self.assertRaises(hero.BriefError):
            hero.parse_brief(json.dumps({**BRIEF, "headline": "[]()"}))

    def test_binding_ignores_a_symlinked_image(self):
        tmp = tempfile.mkdtemp(prefix="hero-bind-")
        self.addCleanup(shutil.rmtree, tmp, True)
        pkg = os.path.join(tmp, "pkg")
        raw = os.path.join(tmp, "raw.png")
        hero.write_png(raw, 1600, 900)
        hero.write_hero(pkg, hero.ok("claude_post_media", raw, "m", "r"), BRIEF)
        self.assertIsNotNone(hero.hero_binding(pkg))
        os.remove(os.path.join(pkg, "assets", "hero.png"))
        os.symlink(raw, os.path.join(pkg, "assets", "hero.png"))
        self.assertIsNone(hero.hero_binding(pkg))


class BindingRule(StageWiring):
    """The hero gate row is bound to the image bytes; a graph without hero_gate cannot reach a gated stage."""

    def full_run(self):
        summary = self.runner(self.good_chain()).run()
        self.assertEqual(summary["status"], "ok", summary)

    def refused(self, r, text):
        with self.assertRaises(runner.GateRefused) as cm:
            r.assert_review_allowed("judge")
        self.assertIn(text, str(cm.exception))

    def test_image_swapped_after_the_gate_is_refused(self):
        self.full_run()
        r = runner.Runner(self.pkg, dry_run=True, shadow=True)
        r.assert_review_allowed("judge")  # passes before the swap
        hero.write_png(os.path.join(self.pkg, "assets", "hero.png"), 1600, 900, rgb=(1, 2, 3))
        self.refused(r, "does not match")

    def test_sidecar_edited_after_the_gate_is_refused(self):
        self.full_run()
        p = os.path.join(self.pkg, "assets", "hero.json")
        side = jload(p)
        side["model"] = "something else"
        with open(p, "w") as fh:
            json.dump(side, fh)
        self.refused(runner.Runner(self.pkg, dry_run=True, shadow=True), "does not match")

    def test_a_row_without_a_binding_is_stale(self):
        self.full_run()
        path = os.path.join(self.pkg, "evals", "stage-log.jsonl")
        rows = log_rows(self.pkg)
        with open(path, "w") as fh:
            for x in rows:
                if x["stage"] == "hero_gate":
                    x["hero_binding"] = None
                fh.write(json.dumps(x) + "\n")
        self.refused(runner.Runner(self.pkg, dry_run=True, shadow=True), "does not match")

    def test_resume_after_an_image_swap_reruns_the_gate_and_does_not_reach_judge(self):
        self.full_run()
        before = len([x for x in log_rows(self.pkg) if x["stage"] == "judge"])
        hero.write_png(os.path.join(self.pkg, "assets", "hero.png"), 1600, 900, rgb=(9, 9, 9))
        summary = self.runner(self.good_chain(), resume=True).run()
        self.assertEqual(summary["status"], "failed", summary)
        gate_rows = [x for x in log_rows(self.pkg) if x["stage"] == "hero_gate"]
        self.assertNotEqual(gate_rows[-1]["status"], "skipped_resume")
        self.assertEqual(gate_rows[-1]["status"], "failed")
        self.assertEqual(len([x for x in log_rows(self.pkg) if x["stage"] == "judge"]), before)
        self.assertIn("sha256_mismatch", jload(os.path.join(self.pkg, "evals", "hero-gate.json"))["reasons"])

    def test_a_swapped_image_with_a_rewritten_sidecar_fails_the_stage_log_cross_check(self):
        self.full_run()
        side_path = os.path.join(self.pkg, "assets", "hero.json")
        img = os.path.join(self.pkg, "assets", "hero.png")
        hero.write_png(img, 1600, 900, rgb=(5, 6, 7))
        side = jload(side_path)
        side["sha256"] = hero.sha256_file(img)
        with open(side_path, "w") as fh:
            json.dump(side, fh)
        rc = runner.Runner(self.pkg, dry_run=True, shadow=True, only="hero_gate",
                           body_overrides={"hero_gate": bodies.hero_gate}).run()
        self.assertEqual(rc["status"], "failed")
        self.assertIn("image_not_in_stage_log", jload(os.path.join(self.pkg, "evals", "hero-gate.json"))["reasons"])

    def graph_without_hero_gate(self):
        g = copy.deepcopy(runner.load_graph())
        for sid in ("hero_gate", "hero_image", "hero_brief"):
            del g["stages"][sid]
        for sid in ("rubric_before", "feedback"):
            g["stages"][sid]["needs"] = ["pre_review_gate"]
        g["stages"]["package_gate"]["needs"] = ["verify_score"]
        g["stages"]["revise"]["regate"] = ["links_retained", "pre_review_gate"]
        return g

    def test_a_graph_without_hero_gate_cannot_reach_judge_when_a_hero_is_present(self):
        with open(os.path.join(self.pkg, "article-v1.md"), "w") as fh:
            fh.write("text\n")
        raw = os.path.join(self.root, "raw.png")
        hero.write_png(raw, 1600, 900)
        hero.write_hero(self.pkg, hero.ok("claude_post_media", raw, "m", "r"), BRIEF)  # a hero, never gated
        g = self.graph_without_hero_gate()
        runner.validate_graph(g)
        seed_inputs(self.pkg, g)
        r = runner.Runner(self.pkg, graph=g, dry_run=True, shadow=True, only="pre_review_gate")
        self.assertEqual(r.run()["status"], "ok")
        res = runner.Runner(self.pkg, graph=g, dry_run=True, shadow=True, only="judge").run()
        self.assertEqual(res["status"], "failed")
        self.assertIn("hero_gate", log_rows(self.pkg)[-1]["reason"])

    def test_a_graph_without_any_hero_stage_still_reviews_a_heroless_package(self):
        with open(os.path.join(self.pkg, "article-v1.md"), "w") as fh:
            fh.write("text\n")
        g = self.graph_without_hero_gate()
        seed_inputs(self.pkg, g)
        for only in ("pre_review_gate", "feedback"):
            self.assertEqual(runner.Runner(self.pkg, graph=g, dry_run=True, shadow=True, only=only).run()["status"], "ok")

    def test_a_dry_run_hero_gate_row_does_not_satisfy_a_real_runner(self):
        self.full_run()
        real = runner.Runner(self.pkg, dry_run=False, shadow=True)
        self.refused(real, "pre_review_gate")  # a dry-run pre_review_gate row is no bypass either
        path = os.path.join(self.pkg, "evals", "stage-log.jsonl")
        rows = log_rows(self.pkg)
        with open(path, "w") as fh:
            for x in rows:
                if x["stage"] == "pre_review_gate":
                    x["dry_run"] = False  # only the hero gate rows stay stamped dry
                fh.write(json.dumps(x) + "\n")
        self.refused(real, "hero_gate")


if __name__ == "__main__":
    unittest.main()
