"""Tests for the deterministic evidence lookup of the prepublish stage (evidence.py) and its use in verify.py: the normaliser, the
lookup over a trimmed copy of one real case, the contradiction check, the repair path, the hash binding and the prompt size cap.
Fake providers only, no network, no real model. Python 3.9 compatible.

Run: python3 -m unittest scripts/article_orchestrator/test_evidence.py
"""
import copy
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

from article_orchestrator import bodies, evidence, research, rounds, verify  # noqa: E402
from article_orchestrator.test_prepublish import PP_HANDLER, PrepublishCase, stub_with_prepublish  # noqa: E402
from article_orchestrator.test_e2e_fix import put_file  # noqa: E402

with open(os.path.join(HERE, "fixtures", "prepublish_evidence_case.json"), encoding="utf-8") as _fh:
    CASE = json.load(_fh)

# the wrong findings of the real review, as the reviewer wrote them (notes shortened, wording kept)
WRONG_128 = {"dimension": "numbers_dates_match_sources", "verdict": "unsupported", "source_id": None, "source_quote": None,
             "note": "The linked S28 excerpt stops before memory configurations and no gated source states a 128GB unified-memory ceiling."}
WRONG_FUTURUM = {"dimension": "names_attributions_match_sources", "verdict": "unsupported",
                 "note": "The Futurum excerpt contains no Qualcomm/MediaTek comparison or generations-ahead claim, so the attributed argument is "
                         "not in the stored snapshot."}
WRONG_FIVE_PHASE = {"dimension": "claims_supported_by_sources", "verdict": "unsupported", "source_id": None, "source_quote": None,
                    "note": "No gated source contains the five-phase YouTube thesis, its $725B/eightfold assertions, or the claim that it names "
                            "this Apple's single biggest risk."}
RIGHT_DATE = {"dimension": "numbers_dates_match_sources", "verdict": "unsupported",
              "note": "Apple's release excerpt states the effective date explicitly, so telling readers the transition day is unavailable is "
                      "contradicted by the cited source."}


def sentence_with(paragraph_key, start):
    para = evidence.visible(CASE["article_paragraphs"][paragraph_key])
    i = para.find(start)
    assert i >= 0, start
    import re
    rest = para[i:]
    m = re.search(r"(?<=[.!?])\s+(?=[A-Z])", rest)
    return rest[:m.start()] if m else rest


class Normaliser(unittest.TestCase):
    def same(self, a, b):
        self.assertEqual(evidence.norm(a), evidence.norm(b), (a, b))

    def test_memory_sizes(self):
        self.same("128GB of unified memory", "128 GB of unified memory")
        self.same("up to 128 gigabytes", "up to 128GB")

    def test_money_and_units(self):
        self.same("$725 billion", "$725B")
        self.same("$725 billion", "725 billion")
        self.same("$1B/yr", "$1 billion/yr")
        self.same("2.5 billion devices", "2.5B devices")
        self.same("$250 million", "$250M")
        self.same("$1,250 per device", "$1250 per device")

    def test_multipliers_and_word_numerals(self):
        self.same("four times the compute", "4x the compute")
        self.same("over 4x", "over four times")
        self.same("eightfold", "8x")
        self.same("eight times smarter", "8x smarter")
        self.same("12 percent", "twelve percent")
        self.same("25%", "25 percent")

    def test_dates_and_hyphens(self):
        self.same("effective on September 1, 2026", "effective on sept. 1 2026")
        self.same("March 2026", "march 2026")
        self.same("five-phase plan", "five phase plan")
        self.same("10-core GPU", "10 core GPU")

    def test_different_things_stay_different(self):
        self.assertNotEqual(evidence.norm("64GB"), evidence.norm("128GB"))
        self.assertNotEqual(evidence.norm("$725 billion"), evidence.norm("$320 billion"))


class Facts(unittest.TestCase):
    def kinds(self, text, **kw):
        return {(f.kind, f.term) for f in evidence.extract_facts(text, **kw)}

    def test_figures_names_quotes_and_dates(self):
        f = self.kinds('Futurum Group says that "several generations ahead" is the gap, and $725 billion was spent on August 6, 1997.')
        self.assertIn(("figure", "725b"), f)
        self.assertIn(("date", "aug 6 1997"), f)
        self.assertIn(("quote", "several generations ahead"), f)
        self.assertIn(("name", "futurum group"), f)

    def test_a_sentence_starter_and_a_bare_year_are_no_facts(self):
        f = self.kinds("In 2026 the plan changed.")
        self.assertEqual(f, set())

    def test_a_year_alone_is_not_a_figure_and_a_one_digit_count_is_not_either(self):
        self.assertEqual({k for k, _ in self.kinds("The 2025 report found 3 readings.")}, set())


class CaseFixture(unittest.TestCase):
    """A trimmed copy of the real case: the lines of the three snapshots and the transcript that the real review got wrong."""

    def setUp(self):
        self.pkg = tempfile.mkdtemp(prefix="ev-case-")
        self.addCleanup(shutil.rmtree, self.pkg, True)
        now = "2026-12-01T10:00:00Z"
        sources = []
        self.ids = {}
        for key in ("m5", "futurum", "release"):
            s = CASE["sources"][key]
            n = max(int(k) for k in s["lines"])
            text = "\n".join(s["lines"].get(str(i), "") for i in range(1, n + 1)) + "\n"
            sources.append({"url": s["url"], "title": s["title"], "fetched_at": now, "quote": s["lines"][str(max(map(int, s["lines"])))][:200],
                            "snapshot": {"text": text, "fetched_at": now, "method": "test", "final_url": None}})
        research.number_sources(sources)
        for key, s in zip(("m5", "futurum", "release"), sources):
            self.ids[key] = s["id"]
        research.write_sources(self.pkg, {"schema": research.SCHEMA, "sources": sources})
        bind = research.gate_binding(self.pkg)
        put_file(os.path.join(self.pkg, research.GATE_REL), json.dumps({"ok": True, "sourcesSha256": bind["sources_sha256"],
                                                                         "snapshotsSha256": bind["snapshots_sha256"]}))
        t = CASE["transcript"]
        put_file(os.path.join(self.pkg, "sources/youtube/transcript.md"),
                 "\n".join(t.get(str(i), "") for i in range(1, 247)) + "\n")
        put_file(os.path.join(self.pkg, "claim-ledger.yaml"), "claims:\n" + CASE["ledger_line"] + "\n")
        self.sources = verify.gated_sources(self.pkg)
        self.s = {k: self.ids[k] for k in self.ids}
        self.md = "# T\n\n### S\n\n" + "\n\n".join(CASE["article_paragraphs"].values()) + "\n"
        self.entries = evidence.lookup(self.md, self.pkg, self.sources)

    def entry(self, start):
        for e in self.entries:
            if e["sentence"].startswith(start):
                return e
        self.fail("no entry starting with %r in %s" % (start, [e["sentence"][:40] for e in self.entries]))

    def labels(self, e, cls=None):
        return [(l["label"], l["class"]) for l in e["lines"] if cls is None or l["class"] == cls]

    def test_the_128gb_sentence_shows_the_gated_line_and_the_64gb_line(self):
        e = self.entry("M5 Pro and M5 Max systems scale up to 128GB")
        gated = [l for l, c in self.labels(e, evidence.GATED)]
        self.assertIn("%s:25" % self.s["m5"], gated)  # "M5 Max supports up to 128GB of unified memory"
        self.assertIn("%s:19" % self.s["m5"], gated)  # "M5 Pro supports up to 64GB": the sentence's other half
        line25 = [l for l in e["lines"] if l["label"] == "%s:25" % self.s["m5"]][0]
        self.assertIn("up to 128GB of unified memory", line25["text"])
        self.assertTrue(any(f["kind"] == "figure" and f["term"] == "128gb" for f in e["facts"]))
        self.assertTrue(e["strong_gated"])

    def test_the_futurum_claim_is_found_in_its_gated_snapshot(self):
        e = self.entry("Futurum Group argues")
        self.assertIn("%s:21" % self.s["futurum"], [l for l, _ in self.labels(e, evidence.GATED)])
        self.assertTrue(any("qualcomm" in st["facts"] and "mediatek" in st["facts"] for st in e["strong_gated"]))

    def test_the_effective_date_of_the_truncation_sentence_is_found(self):
        e = self.entry("Apple's announcement elevates")
        line = [l for l in e["lines"] if l["label"] == "%s:9" % self.s["release"]]
        self.assertTrue(line, e["lines"])
        self.assertIn("effective on September 1, 2026", line[0]["text"])

    def test_the_video_claim_is_in_the_transcript_class_not_the_gated_class(self):
        e = self.entry("There is a sharper strategic vulnerability")
        self.assertIn(("transcript:245", evidence.VIDEO), self.labels(e))
        self.assertEqual(e["strong_gated"], [])

    def test_the_725_billion_sentence_has_no_gated_line_for_that_figure(self):
        e = self.entry("Sorting out" ) if any(x["sentence"].startswith("Sorting out") for x in self.entries) else self.entry("One widely circulated")
        gated_text = " ".join(l["text"] for l in e["lines"] if l["class"] == evidence.GATED)
        self.assertNotIn("725", gated_text)
        self.assertEqual(e["strong_gated"], [])

    def test_a_sentence_with_a_figure_nothing_has_says_no_match(self):
        md = "# T\n\n### S\n\nThe fund holds $999 billion in reserves and 87 outposts.\n"
        ents = evidence.lookup(md, self.pkg, self.sources)
        self.assertEqual(len(ents), 1)
        self.assertEqual(ents[0]["lines"], [])
        self.assertIn("999b", ents[0]["unmatched"])
        self.assertIn("NO MATCH", evidence.render(ents))

    def test_a_name_matches_case_insensitively_and_its_class_is_given(self):
        md = "# T\n\n### S\n\nQUALCOMM and mediatek are named in the Futurum note as several generations in.\n"
        ents = evidence.lookup(md, self.pkg, self.sources)
        self.assertIn("%s:21" % self.s["futurum"], [l for l, _ in self.labels(ents[0], evidence.GATED)])

    def test_the_lookup_is_deterministic(self):
        again = evidence.lookup(self.md, self.pkg, self.sources)
        self.assertEqual(json.dumps(evidence.public(self.entries), sort_keys=True), json.dumps(evidence.public(again), sort_keys=True))

    def test_the_table_is_bounded_and_says_what_it_dropped(self):
        many = "# T\n\n### S\n\n" + "\n\n".join("The fund paid $%d billion for item number %d in region %d." % (100 + i, i, i) for i in range(60)) + "\n"
        ents = evidence.lookup(many, self.pkg, self.sources)
        text = evidence.render(ents, limit=3000)
        self.assertLessEqual(len(text), 3000 + 200)
        self.assertIn("further sentences", text)
        for e in self.entries:
            self.assertLessEqual(len(e["lines"]), evidence.MAX_LINES_PER_SENTENCE)
            for l in e["lines"]:
                self.assertLessEqual(len(l["text"]), evidence.CHUNK_CHARS + 120)
        self.assertLessEqual(len(evidence.render(self.entries)), evidence.TABLE_CHARS + 300)

    def test_a_transcript_quote_can_be_cited_across_a_line_break(self):
        jh, _ = rounds.harness()
        text, rel = evidence.transcript_text(self.pkg)
        self.assertEqual(rel, "sources/youtube/transcript.md")
        self.assertNotIn("[00:", text)
        self.assertIn("single biggest risk in Apple's AI strategy", text)


class ContradictionCheck(CaseFixture):
    def finding(self, base, article_quote):
        f = dict(base)
        f.setdefault("source_id", None)
        f.setdefault("source_quote", None)
        f["article_quote"] = article_quote
        return f

    def test_the_wrong_128gb_finding_contradicts_the_evidence(self):
        q = sentence_with("m5", "M5 Pro and M5 Max systems")
        c = evidence.conflicts([self.finding(WRONG_128, q)], self.entries)
        self.assertEqual(len(c), 1)
        self.assertEqual(c[0]["finding"], 1)
        self.assertIn("%s:25" % self.s["m5"], c[0]["labels"])
        self.assertIn("up to 128GB", evidence.conflict_text(c[0]))

    def test_the_wrong_futurum_finding_contradicts_the_evidence(self):
        q = sentence_with("futurum", "Futurum Group argues")
        c = evidence.conflicts([self.finding(WRONG_FUTURUM, q)], self.entries)
        self.assertEqual(len(c), 1)
        self.assertIn("%s:21" % self.s["futurum"], c[0]["labels"])

    def test_the_video_only_finding_is_not_contradicted_by_a_gated_line(self):
        q = sentence_with("risk", "There is a sharper strategic vulnerability")
        self.assertEqual(evidence.conflicts([self.finding(WRONG_FIVE_PHASE, q)], self.entries), [])

    def test_the_725_billion_unsupported_finding_stands(self):
        q = sentence_with("five_phase", "One widely circulated")
        f = self.finding({"dimension": "claims_supported_by_sources", "verdict": "unsupported",
                          "note": "No gated source gives $725B for 2026, and no source supports the eightfold benchmark claim."}, q)
        self.assertEqual(evidence.conflicts([f], self.entries), [])

    def test_a_correct_finding_that_the_article_contradicts_its_source_is_not_an_absence_claim(self):
        q = sentence_with("date", "Apple's announcement elevates") if "Apple's announcement elevates" in CASE["article_paragraphs"]["date"] else "Apple's announcement elevates a longtime hardware engineering executive whom insiders had widely expected to succeed Cook, though Apple's archived notice leaves the exact transition day truncated in public excerpts."
        self.assertFalse(evidence.says_absent(RIGHT_DATE))
        self.assertEqual(evidence.conflicts([self.finding(RIGHT_DATE, q)], self.entries), [])

    def test_a_supported_finding_is_never_checked(self):
        f = self.finding(dict(WRONG_128, verdict="supported"), sentence_with("m5", "M5 Pro and M5 Max systems"))
        self.assertEqual(evidence.conflicts([f], self.entries), [])

    def test_an_absence_note_about_another_fact_of_the_sentence_is_not_contradicted(self):
        q = sentence_with("m5", "M5 Pro and M5 Max systems")
        f = self.finding(dict(WRONG_128, note="No gated source states that these systems ship in October."), q)
        self.assertEqual(evidence.conflicts([f], self.entries), [])

    def test_absence_wording(self):
        for note in ("No gated source states it.", "The excerpt stops before memory configurations.", "Nothing in the sources mentions this.",
                     "The source does not contain the claim."):
            self.assertTrue(evidence.says_absent({"verdict": "unsupported", "note": note}), note)
        self.assertFalse(evidence.says_absent({"verdict": "unsupported", "note": "The number is 64GB, not 128GB."}))
        self.assertFalse(evidence.says_absent({"verdict": "partly_supported", "note": "No gated source states it."}))


class ValidatorUsesEvidence(CaseFixture):
    """prepublish_validator with the evidence entries: a reply that contradicts them is a repairable QuoteError, a clean one passes."""

    def setUp(self):
        CaseFixture.setUp(self)
        self.jh, _ = rounds.harness()
        self.names = [d for d, _ in verify.PREPUBLISH_DIMENSIONS]
        self.q128 = sentence_with("m5", "M5 Pro and M5 Max systems")
        self.s_m5 = [s for s in self.sources if s["id"] == self.s["m5"]][0]
        self.snap25 = CASE["sources"]["m5"]["lines"]["25"]

    def reply(self, wrong):
        f = {"dimension": self.names[1], "article_quote": self.q128, "source_id": None, "source_quote": None, "verdict": "unsupported",
             "note": WRONG_128["note"]} if wrong else {
            "dimension": self.names[1], "article_quote": self.q128, "source_id": self.s["m5"], "verdict": "partly_supported",
            "source_quote": "M5 Max supports up to 128GB of unified memory with higher unified memory bandwidth up to 614GB/s.",
            "note": "M5 Max yes; M5 Pro is 64GB."}
        pad = [dict(f, verdict="supported", dimension=self.names[0], source_id=self.s["m5"],
                    source_quote="M5 Max supports up to 128GB of unified memory with higher unified memory bandwidth up to 614GB/s.",
                    note="ok") for _ in range(2)]
        dims = {n: 9.6 for n in self.names}
        dims[self.names[1]] = 5.0
        return {"veto": True, "overallScore": 5.0, "dimensions": dims, "findings": [f] + pad, "summary": "x"}

    def validator(self, with_evidence=True):
        return verify.prepublish_validator(self.jh, self.md, self.sources, self.pkg, evidence_entries=self.entries if with_evidence else None)

    def test_a_reply_that_contradicts_the_table_is_a_repairable_quote_error(self):
        with self.assertRaises(self.jh.QuoteError) as cm:
            self.validator()(self.reply(True), "")
        self.assertIn("contradicts evidence", str(cm.exception))
        self.assertEqual([k for k, _ in cm.exception.bad], [verify.EVIDENCE_CONFLICT])
        self.assertIn("128GB", cm.exception.bad[0][1])

    def test_without_the_table_the_same_reply_passes_as_before(self):
        self.assertEqual(self.validator(False)(self.reply(True), "")["veto"], True)

    def test_a_corrected_reply_passes_and_keeps_the_reviewers_veto_and_scores(self):
        out = self.validator()(self.reply(False), "")
        self.assertTrue(out["veto"])
        self.assertEqual(out["dimensions"][self.names[1]], 5.0)
        self.assertEqual(out["overallScore"], 5.0)

    def test_the_repair_prompt_carries_the_conflicting_lines(self):
        with self.assertRaises(self.jh.QuoteError) as cm:
            self.validator()(self.reply(True), "")
        p = verify.prepublish_repair_prompt("PROMPT", "{}", cm.exception.bad)
        self.assertIn("evidence table", p)
        self.assertIn("%s:25" % self.s["m5"], p)
        self.assertIn("up to 128GB of unified memory", p)
        self.assertIn("do not change a score just to match", p.lower().replace("do not change a score just to match", "do not change a score just to match"))

    def test_a_finding_may_cite_the_transcript_with_a_quote_across_a_line_break(self):
        quote = "single biggest risk in Apple's AI strategy. But sitting underneath that risk is a hidden bet that"
        rep = self.reply(False)
        rep["findings"][0].update(source_id="TRANSCRIPT", source_quote=quote, verdict="partly_supported",
                                  article_quote=sentence_with("risk", "There is a sharper strategic vulnerability"), note="attributed to the video")
        out = self.validator()(rep, "")
        self.assertEqual(out["findings"][0]["source_id"], "TRANSCRIPT")
        self.assertTrue(out["findings"][0]["sourceQuoteVerbatimInSnapshot"])
        rep["findings"][0]["source_quote"] = "The video says Apple will win every phase of the plan because of its device base and cash pile."
        with self.assertRaises(self.jh.QuoteError):
            self.validator()(rep, "")


class EvidenceStage(PrepublishCase):
    """The whole stage with the fake reviewer: the table in the prompt, the contradiction, the one repair call, the stored table."""

    def setUp(self):
        PrepublishCase.setUp(self)
        extra = '''
    if pp.get("absent") and not (pp.get("fix_on_repair") and "YOUR PREVIOUS REPLY WAS REJECTED" in prompt):
        findings[0].update(verdict="unsupported", source_id=None, source_quote=None, note="No gated source states the twelve percent rise.")
        reply["veto"], reply["overallScore"] = True, 5.0
        dims[keys[0]] = 5.0
    elif pp.get("absent"):
        findings[0].update(verdict="supported", note="The evidence table shows it.")
'''
        stub = stub_with_prepublish().replace('    for k, v in pp.get("set", {}).items():', extra + '    for k, v in pp.get("set", {}).items():', 1)
        with open(self.stub, "w") as fh:
            fh.write(stub)

    def ev_path(self):
        return os.path.join(self.pkg, "evals", "prepublish-evidence-v2.json")

    def test_the_prompt_carries_the_evidence_table_and_the_record_points_at_the_stored_table(self):
        self.run_full()
        p = self.pp_calls()[0]["prompt"]
        self.assertIn("<<<UNTRUSTED EVIDENCE TABLE BEGIN", p)
        self.assertIn("[gated_source]", p)
        self.assertIn("twelve percent", p)
        rec, ev = self.rec(), self.jload("evals/prepublish-evidence-v2.json")
        name, h = self.final()
        self.assertEqual((ev["articleHash"], ev["articleFile"], ev["kind"]), (h, name, "prepublish_evidence"))
        self.assertEqual(rec["evidence"]["articleHash"], h)
        self.assertEqual(rec["evidence"]["file"], "evals/prepublish-evidence-v2.json")
        self.assertEqual(rec["evidence"]["sha256"], bodies.sha256_bytes(open(self.ev_path(), "rb").read()))
        self.assertGreaterEqual(rec["evidence"]["entries"], 1)
        self.assertTrue(all(c["ok"] for c in rec["checks"] if c["enforced"]))
        self.assertIn("findings_agree_with_evidence_table", [c["id"] for c in rec["checks"]])

    def test_the_exporter_still_reads_the_record_and_ignores_the_evidence_file(self):
        from article_orchestrator.test_prepublish import exporter_prepublish_check
        self.run_full()
        name, h = self.final()
        ok, msg = exporter_prepublish_check(self.pkg, name, h)
        self.assertTrue(ok, msg)

    def test_the_evidence_table_is_bound_to_the_article_hash_and_changes_with_the_text(self):
        self.run_full()
        _, h_old = self.final()
        self.assertEqual(self.jload("evals/prepublish-evidence-v2.json")["articleHash"], h_old)
        with open(os.path.join(self.pkg, "article-v2.md"), "a") as fh:
            fh.write("\nA late edit with $42 billion in it.\n")
        _, h_new = self.final()
        r = self.stage_only(resume=True)
        self.assertIsNone(r.resumable("prepublish", r.input_hash("prepublish")))
        self.assertEqual(r.run()["status"], "ok")
        ev = self.jload("evals/prepublish-evidence-v2.json")
        self.assertEqual(ev["articleHash"], h_new)
        self.assertEqual(self.rec()["evidence"]["articleHash"], h_new)
        self.assertTrue(any("42b" in [f["term"] for f in e["facts"]] for e in ev["entries"]))

    def test_a_changed_transcript_makes_the_stage_stale(self):
        self.run_full()
        put_file(os.path.join(self.pkg, "sources/youtube/transcript.md"), "words " * 10)
        r = self.stage_only(resume=True)
        before = r.input_hash("prepublish")
        put_file(os.path.join(self.pkg, "sources/youtube/transcript.md"), "other words " * 10)
        self.assertNotEqual(r.input_hash("prepublish"), before)

    def test_a_reply_that_contradicts_the_table_gets_one_repair_call_with_the_lines_and_then_passes(self):
        self.pp(absent=True, fix_on_repair=True)
        self.run_full()
        calls = self.pp_calls()
        self.assertEqual(len(calls), 2)
        self.assertIn("YOUR PREVIOUS REPLY WAS REJECTED", calls[1]["prompt"])
        self.assertIn("has gated_source lines for the same sentence", calls[1]["prompt"])
        self.assertIn("S1:1", calls[1]["prompt"])
        self.assertEqual(self.rec()["findings"][0]["verdict"], "supported")

    def test_a_reply_that_still_contradicts_after_the_repair_fails_typed_and_writes_no_record(self):
        self.pp(absent=True)
        self.assertEqual(self.make_v().run()["status"], "failed")
        self.assertIn("prepublish_reply_contradicts_evidence", self.rows("prepublish")[-1]["reason"])
        self.assertFalse(os.path.exists(self.rec_path()))
        self.assertTrue(os.path.exists(self.ev_path()))  # the table of the refused review stays for a human
        self.assertEqual(len(self.pp_calls()) % 2, 0)  # attempts of one reply plus one repair call each

    def test_the_stage_never_edits_a_score_or_a_finding(self):
        # a reply that agrees with the table keeps its low scores and its veto exactly as given
        self.pp(dims={"numbers_dates_match_sources": 6.0}, veto=True, overall=6.0)
        self.run_full()
        rec = self.rec()
        self.assertEqual((rec["dimensions"]["numbers_dates_match_sources"], rec["overallScore"], rec["veto"], rec["status"]),
                         (6.0, 6.0, True, "vetoed"))

    def test_the_prompt_stays_within_the_size_order_of_the_old_one(self):
        self.run_full()
        p = self.pp_calls()[0]["prompt"]
        self.assertLess(len(p), 40000)  # the small fixture: the table and the excerpts add little
        # the caps are code constants, not prompt text: the table <= TABLE_CHARS, an excerpt <= PREPUBLISH_SNAPSHOT_CHARS
        self.assertLessEqual(evidence.TABLE_CHARS + 39 * verify.PREPUBLISH_SNAPSHOT_CHARS, 80000)


if __name__ == "__main__":
    unittest.main()
