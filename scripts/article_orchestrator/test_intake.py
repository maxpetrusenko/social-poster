"""Tests for the intake stage and its gate. No network, no yt-dlp: the process runner is a fake.

Run: python3 -m unittest scripts/article_orchestrator/test_intake.py
"""
import json
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.dirname(HERE)
sys.path.insert(0, SCRIPTS)

from article_orchestrator import bodies, intake, procutil, runner  # noqa: E402
from article_orchestrator.test_orchestrator import TmpCase, log_rows, put, seed_inputs, stage  # noqa: E402

VID = "KSRsR7eSu7A"
SENT = ("Apple agreed to pay Google around a billion dollars a year to run a custom version of the model inside the "
        "assistant and that is what the whole deal was about for the people in the room. ")


def transcript(vid=VID, words_mult=20, body=None, header=True):
    head = ("# Captured YouTube captions\n\nSource URL: https://www.youtube.com/watch?v=%s\nYouTube ID: %s\n\n" % (vid, vid)) if header else ""
    return head + "[00:00] " + (body if body is not None else SENT * words_mult) + "\n"


def meta(vid=VID, duration=300, language="en", title="How Apple Accidentally Won"):
    return {"id": vid, "title": title, "channel": "c", "upload_date": "20260918", "duration": duration, "language": language,
            "webpage_url": "https://www.youtube.com/watch?v=%s" % vid, "description": "d"}


def cfg(**kw):
    c = intake.load_config()
    c["locate_roots"] = []
    c.update(kw)
    return c


class Pkg(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="intake-test-")
        self.pkg = os.path.join(self.root, "pkg")
        os.makedirs(os.path.join(self.pkg, "sources"))
        self.addCleanup(shutil.rmtree, self.root, True)

    def pick(self, vid=VID):
        put(os.path.join(self.pkg, "sources", "pick.json"), json.dumps({"videoId": vid}))

    def files(self, text=None, m=None):
        os.makedirs(os.path.join(self.pkg, "sources", "youtube"), exist_ok=True)
        put(os.path.join(self.pkg, intake.TRANSCRIPT_REL), text if text is not None else transcript())
        put(os.path.join(self.pkg, intake.METADATA_REL), json.dumps(m if m is not None else meta()))

    def gate(self, **kw):
        return intake.gate(self.pkg, cfg(**kw), VID)


class GateChecks(Pkg):
    def test_good_files_pass_and_are_bound_to_their_hashes(self):
        self.files()
        rep = self.gate()
        self.assertTrue(rep["ok"], rep)
        self.assertEqual(rep["transcriptSha256"], intake.sha256_file(os.path.join(self.pkg, intake.TRANSCRIPT_REL)))
        self.assertEqual(intake.binding(self.pkg)["metadata_sha256"], rep["metadataSha256"])

    def failed(self, **kw):
        rep = self.gate(**kw)
        self.assertFalse(rep["ok"], rep)
        return rep["failed"]

    def test_missing_transcript(self):
        self.files()
        os.unlink(os.path.join(self.pkg, intake.TRANSCRIPT_REL))
        self.assertIn("transcript_exists", self.failed())
        self.assertIsNone(intake.binding(self.pkg))

    def test_missing_metadata_or_title(self):
        self.files(m=meta(title=""))
        self.assertIn("metadata_exists", self.failed())

    def test_too_short(self):
        self.files(text=transcript(words_mult=2), m=meta(duration=20))
        self.assertIn("transcript_min_length", self.failed())

    def test_words_per_second_out_of_range_both_ways(self):
        self.files(m=meta(duration=100000))  # captions of a different, much shorter video
        self.assertIn("transcript_matches_duration", self.failed())
        self.files(m=meta(duration=5))  # rolling-caption duplication
        self.assertIn("transcript_matches_duration", self.failed())
        self.files(m=meta(duration=None))
        self.assertIn("transcript_matches_duration", self.failed())

    def test_not_english(self):
        es = "El gobierno anunció una nueva política económica para los próximos años con muchas medidas importantes. " * 30
        self.files(text=transcript(body=es))
        self.assertIn("language", self.failed())  # function words are Spanish although the metadata says en
        self.files(m=meta(language="es"))
        self.assertIn("language", self.failed())

    def test_video_id_must_match_the_pick_everywhere(self):
        self.files(m=meta(vid="AAAAAAAAAAA"))
        self.assertIn("video_id_matches_pick", self.failed())
        self.files(text=transcript(vid="BBBBBBBBBBB"))  # captions of another video under the right metadata
        self.assertIn("video_id_matches_pick", self.failed())
        m = meta()
        m["webpage_url"] = "https://www.youtube.com/watch?v=CCCCCCCCCCC"
        self.files(m=m)
        self.assertIn("video_id_matches_pick", self.failed())

    def test_a_transcript_without_any_header_is_judged_on_the_metadata_id(self):
        self.files(text=transcript(header=False))
        self.assertTrue(self.gate()["ok"])


class RunIntake(Pkg):
    def make_run(self, calls, vtt_text=None, rc=0, timeout_on=None, no_info=False, no_vtt=False, title="How Apple Accidentally Won", argvs=None):
        def run(argv, t, env=None, **kw):
            calls.append((os.path.basename(argv[0]), t, sorted(env or {})))
            if argvs is not None:
                argvs.append(list(argv))
            if os.path.basename(argv[0]) == "yt-dlp":
                if timeout_on == "yt-dlp":
                    raise procutil.ProcTimeout("t")
                out = argv[argv.index("-o") + 1]
                work = os.path.dirname(out)
                if rc == 0:
                    if not no_info:
                        put(os.path.join(work, VID + ".info.json"), json.dumps({"id": VID, "title": title,
                            "channel": "c", "upload_date": "20260918", "duration": 300, "language": "en",
                            "webpage_url": "https://www.youtube.com/watch?v=" + VID, "description": "d"}))
                    if not no_vtt:
                        put(os.path.join(work, VID + ".en.vtt"), "WEBVTT\n")
                return rc, "", "boom" if rc else ""
            # vtt2md.py
            put(argv[3], vtt_text if vtt_text is not None else transcript(header=False).replace("[00:00]", "[00:00]") +
                "videoId: %s\n" % VID)
            return 0, "cues_in=1", ""
        return run

    def cfg_with_tools(self, **kw):
        yt, v2m = os.path.join(self.root, "yt-dlp"), os.path.join(self.root, "vtt2md.py")
        put(yt, "")
        put(v2m, "")
        return cfg(yt_dlp_candidates=[yt], vtt2md_candidates=[v2m], **kw)

    def test_fetch_writes_files_and_gate_and_env_is_an_allowlist(self):
        self.pick()
        calls = []
        res = intake.run_intake(self.pkg, self.cfg_with_tools(), 60, run=self.make_run(calls))
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["source"], "fetched:yt-dlp")
        self.assertTrue(os.path.isfile(os.path.join(self.pkg, intake.GATE_REL)))
        self.assertFalse(os.path.lexists(os.path.join(self.pkg, intake.WORK_REL)), "work dir is removed")
        for _, t, env in calls:
            self.assertLessEqual(t, 60)
            self.assertTrue(set(env) <= set(intake.ENV_KEEP), env)
        with open(os.path.join(self.pkg, intake.METADATA_REL)) as fh:
            self.assertEqual(json.load(fh)["intake_source"], "fetched:yt-dlp")

    def test_a_title_that_looks_like_an_option_is_passed_as_a_value_and_the_video_id_is_checked_first(self):
        self.pick()
        argvs = []
        res = intake.run_intake(self.pkg, self.cfg_with_tools(), 60, run=self.make_run([], title="--output=/tmp/x -rf", argvs=argvs))
        self.assertTrue(res["ok"], res)
        yt = [a for a in argvs if os.path.basename(a[0]) == "yt-dlp"][0]
        self.assertEqual(yt[-2], "--")  # the URL cannot be read as an option
        v2m = [a for a in argvs if a[1].endswith("vtt2md.py")][0]
        self.assertIn("--title=--output=/tmp/x -rf", v2m)  # value glued to its option, never a separate argv item
        self.assertNotIn("--title", v2m)
        self.assertTrue(all(a.startswith("--") or not a.startswith("-") for a in v2m[2:]))
        for bad in ("-oEvil1234", "abc", "KSRsR7eSu7A;ls", "", None, "KSRsR7eSu7A\n"):
            ran = []
            with self.assertRaises(intake.IntakeError):
                intake.fetch(bad, self.cfg_with_tools(), 60, os.path.join(self.root, "w"), run=lambda *a, **k: ran.append(a))
            self.assertEqual(ran, [], bad)

    def test_typed_failures(self):
        self.pick()
        c = self.cfg_with_tools()
        for kw, reason in (({"rc": 1}, "fetch_failed"), ({"timeout_on": "yt-dlp"}, "fetch_timeout"), ({"no_vtt": True}, "no_captions"),
                           ({"no_info": True}, "fetch_failed")):
            res = intake.run_intake(self.pkg, c, 60, run=self.make_run([], **kw))
            self.assertFalse(res["ok"])
            self.assertTrue(res["reason"].startswith(reason), (kw, res["reason"]))
        res = intake.run_intake(self.pkg, cfg(yt_dlp_candidates=["/nonexistent/yt-dlp"]), 60, run=self.make_run([]))
        self.assertTrue(res["reason"].startswith("yt_dlp_not_installed"))
        res = intake.run_intake(self.pkg, cfg(yt_dlp_candidates=[os.path.join(self.root, "x")], vtt2md_candidates=["/nope"]), 60)
        self.assertTrue(res["reason"].startswith(("yt_dlp_not_installed", "vtt2md_not_found")))

    def test_gate_failure_after_a_successful_fetch_is_the_stage_failure(self):
        self.pick()
        short = "# Transcript\n\nvideoId: %s\n\n[00:00] too short\n" % VID
        res = intake.run_intake(self.pkg, self.cfg_with_tools(), 60, run=self.make_run([], vtt_text=short))
        self.assertFalse(res["ok"])
        self.assertTrue(res["reason"].startswith("intake_gate_failed: "), res["reason"])
        self.assertIn("transcript_min_length", res["reason"])
        with open(os.path.join(self.pkg, intake.GATE_REL)) as fh:
            self.assertFalse(json.load(fh)["ok"])

    def test_no_pick_or_bad_pick(self):
        self.assertTrue(intake.run_intake(self.pkg, cfg(), 5)["reason"].startswith("no_pick"))
        put(os.path.join(self.pkg, "sources", "pick.json"), json.dumps({"videoId": "../etc"}))
        self.assertTrue(intake.run_intake(self.pkg, cfg(), 5)["reason"].startswith("no_pick"))

    def test_locate_reuses_an_existing_package_read_only_and_checks_the_id(self):
        ws = os.path.join(self.root, "articles")
        pk = os.path.join(ws, "youtube-apple-ai-race-" + VID.lower())  # package dirs are not always case-preserving
        os.makedirs(os.path.join(pk, "sources", "supplied-video", "youtube"))
        put(os.path.join(pk, "sources", "supplied-video", "youtube", "transcript.md"), transcript())
        put(os.path.join(pk, "sources", "supplied-video", "metadata.json"), json.dumps(
            {"selectedId": VID, "title": "How Apple", "author": "c", "sourceUrl": "https://www.youtube.com/watch?v=" + VID,
             "publishedDate": "2026-09-18", "primaryCaptionLanguage": "en", "videoDurationSeconds": 300}))
        self.pick()
        before = {n: os.path.getmtime(os.path.join(dp, n)) for dp, _, fs in os.walk(pk) for n in fs}
        res = intake.run_intake(self.pkg, cfg(locate_roots=[ws]), 5, run=lambda *a, **k: self.fail("must not fetch"))
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["source"].startswith("located:"))
        after = {n: os.path.getmtime(os.path.join(dp, n)) for dp, _, fs in os.walk(pk) for n in fs}
        self.assertEqual(before, after)
        with open(os.path.join(self.pkg, intake.METADATA_REL)) as fh:
            m = json.load(fh)
        self.assertEqual((m["id"], m["duration"], m["language"]), (VID, 300, "en"))
        # a package of another id (same suffix by accident) is not taken
        put(os.path.join(pk, "sources", "supplied-video", "metadata.json"), json.dumps({"selectedId": "ZZZZZZZZZZZ", "title": "x"}))
        self.assertIsNone(intake.locate(VID, [ws]))


class LocateAndLanguage(Pkg):
    def test_locate_matches_the_metadata_id_not_the_slug_suffix(self):
        root = os.path.join(self.root, "articles")
        other = os.path.join(root, "youtube-x-" + VID.lower())  # slug suffix looks like the id (lowercased) but the metadata is another video
        mine = os.path.join(root, "youtube-top-001-percent-playbook-zzzz")  # slug says nothing about the id
        for base, vid in ((other, "AAAAAAAAAAA"), (mine, VID)):
            os.makedirs(os.path.join(base, "sources", "youtube"))
            put(os.path.join(base, intake.TRANSCRIPT_REL), transcript(vid=vid))
            put(os.path.join(base, intake.METADATA_REL), json.dumps(meta(vid=vid)))
        text, m, found = intake.locate(VID, [root])
        self.assertEqual((found, m["id"]), (mine, VID))
        self.assertIsNone(intake.locate("BBBBBBBBBBB", [root]))
        self.assertIsNone(intake.locate(VID, [os.path.join(self.root, "missing")]))

    def test_a_missing_metadata_language_is_accepted_only_by_the_detection(self):
        self.files(m=meta(language=""))
        rep = self.gate()
        self.assertTrue(rep["ok"], rep)
        self.assertEqual(rep["language"]["metadata"], "")
        self.assertEqual(rep["language"]["accepted_by"], "detected_only")
        self.assertGreaterEqual(rep["language"]["detected_english_ratio"], rep["language"]["threshold"])
        es = "El gobierno anunció una nueva política económica para los próximos años con muchas medidas importantes. " * 30
        self.files(text=transcript(body=es), m=meta(language=""))
        rep = self.gate()
        self.assertFalse(rep["ok"])
        self.assertIn("language", rep["failed"])
        self.assertEqual(rep["language"]["accepted_by"], "rejected")

    def test_a_metadata_language_that_is_present_is_recorded_with_the_detection(self):
        self.files()
        lang = self.gate()["language"]
        self.assertEqual((lang["metadata"], lang["accepted_by"]), ("en", "metadata_and_detected"))


class RunnerRule(TmpCase):
    """The runner side: no model stage or call before the intake gate is ok for the files on disk now."""

    def test_default_graph_dry_run_passes_the_real_gate_and_logs_the_binding(self):
        self.assertEqual(self.dry().run()["status"], "ok")
        row = [x for x in log_rows(self.pkg) if x["stage"] == "intake"][-1]
        self.assertEqual(row["extra"]["transcript_sha256"], intake.binding(self.pkg)["transcript_sha256"])
        self.assertTrue(row["extra"]["video_id"])

    def test_a_failing_intake_gate_stops_the_run_before_any_model_stage(self):
        def short_intake(ctx):
            vid = intake.read_pick(ctx.pkg)
            os.makedirs(ctx.path("sources/youtube"), exist_ok=True)
            put(ctx.path(intake.TRANSCRIPT_REL), "# Transcript\n\nvideoId: %s\n\n[00:00] a few words\n" % vid)
            put(ctx.path(intake.METADATA_REL), json.dumps(meta(vid)))
            rep = intake.gate(ctx.pkg, cfg(), vid)
            intake.write_gate(ctx.pkg, rep)
            return {"ok": False, "reason": "intake_gate_failed: " + ", ".join(rep["failed"])}
        r = self.dry(body_overrides={"intake": short_intake})
        summary = r.run()
        self.assertEqual(summary["status"], "failed")
        self.assertIn("intake_gate_failed", summary["detail"])
        ran = {x["stage"] for x in log_rows(self.pkg)}
        self.assertFalse(ran & {"research", "strategy_brief", "write_v1", "hero_brief"}, ran)
        self.assertFalse([x for x in log_rows(self.pkg) if x["provider"] and x["provider"].startswith("fake/")])

    def test_transcript_edited_after_the_gate_refuses_every_model_stage_and_call(self):
        seed_inputs(self.pkg)
        r = self.dry(only="strategy_brief")
        r.assert_inputs_ready("strategy_brief")  # fine before the edit
        with open(os.path.join(self.pkg, intake.TRANSCRIPT_REL), "a") as fh:
            fh.write("\nedited after the gate\n")
        with self.assertRaises(runner.GateRefused) as cm:
            r.assert_inputs_ready("strategy_brief")
        self.assertIn("intake gate", str(cm.exception))
        res = self.dry(only="strategy_brief").run()
        self.assertEqual(res["status"], "failed")
        self.assertIn("review_blocked_by_gate", log_rows(self.pkg)[-1]["reason"])
        self.assertFalse([x for x in log_rows(self.pkg) if x["stage"] == "strategy_brief" and x["provider"]])

    def test_a_dry_intake_row_does_not_satisfy_a_real_runner(self):
        seed_inputs(self.pkg)
        real = runner.Runner(self.pkg, dry_run=False, shadow=True)
        with self.assertRaises(runner.GateRefused):
            real.assert_inputs_ready("write_v1")

    def test_a_hand_edited_gate_report_does_not_pass(self):
        seed_inputs(self.pkg)
        p = os.path.join(self.pkg, intake.GATE_REL)
        with open(p) as fh:
            rep = json.load(fh)
        rep["transcriptSha256"] = "0" * 64
        put(p, json.dumps(rep))
        with self.assertRaises(runner.GateRefused):
            self.dry(only="write_v1").assert_inputs_ready("write_v1")

    def test_resume_keeps_the_binding_on_the_skipped_row(self):
        self.dry().run()
        self.assertEqual(self.dry(resume=True).run()["status"], "ok")
        row = [x for x in log_rows(self.pkg) if x["stage"] == "intake"][-1]
        self.assertEqual(row["status"], "skipped_resume")
        self.assertEqual(row["extra"]["transcript_sha256"], intake.binding(self.pkg)["transcript_sha256"])
        self.dry(only="strategy_brief").assert_inputs_ready("strategy_brief")


if __name__ == "__main__":
    unittest.main()
