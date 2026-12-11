"""Tests for the hero image stage: typed adapter results, the provider chain, the sidecar, the article block and
the wiring that keeps model review behind the hero gate. No network, no model call, no paid API."""
import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.dirname(HERE)
sys.path.insert(0, SCRIPTS)

from article_orchestrator import bodies, hero, model_call, runner  # noqa: E402
from article_orchestrator.test_orchestrator import clean_env, log_rows  # noqa: E402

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


if __name__ == "__main__":
    unittest.main()
