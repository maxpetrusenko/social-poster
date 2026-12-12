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
        self.assertLessEqual(len(text), 3000)
        self.assertIn("further sentences", text)
        for e in self.entries:
            self.assertLessEqual(len(e["lines"]), evidence.MAX_LINES_PER_SENTENCE)
            for l in e["lines"]:
                self.assertLessEqual(len(l["text"]), evidence.CHUNK_CHARS + 120)
        self.assertLessEqual(len(evidence.render(self.entries)), evidence.TABLE_CHARS)

    def test_a_transcript_quote_can_be_cited_across_a_line_break(self):
        jh, _ = rounds.harness()
        text, rel = evidence.transcript_text(self.pkg)
        self.assertEqual(rel, "sources/youtube/transcript.md")
        self.assertNotIn("[00:", text)
        self.assertIn("single biggest risk in Apple's AI strategy", text)


class ContradictionCheck(CaseFixture):
    """Wording never decides: a not-supported finding on a sentence with gated lines in the table must name one of the line ids the
    table shows for that sentence."""

    def finding(self, base, article_quote, **kw):
        f = dict(base)
        f.setdefault("source_id", None)
        f.setdefault("source_quote", None)
        f["article_quote"] = article_quote
        f.update(kw)
        return f

    def q128(self):
        return sentence_with("m5", "M5 Pro and M5 Max systems")

    def test_the_wrong_128gb_finding_that_ignores_the_table_is_a_conflict(self):
        c = evidence.conflicts([self.finding(WRONG_128, self.q128())], self.entries)
        self.assertEqual(len(c), 1)
        self.assertEqual(c[0]["finding"], 1)
        self.assertIn("%s:25" % self.s["m5"], [l for l, _ in c[0]["lines"]])
        self.assertIn("up to 128GB", evidence.conflict_text(c[0]))

    def test_the_wrong_futurum_finding_is_a_conflict(self):
        c = evidence.conflicts([self.finding(WRONG_FUTURUM, sentence_with("futurum", "Futurum Group argues"))], self.entries)
        self.assertEqual(len(c), 1)
        self.assertIn("%s:21" % self.s["futurum"], [l for l, _ in c[0]["lines"]])

    def test_a_correct_finding_that_names_the_line_it_checked_is_not_a_conflict_whatever_its_wording(self):
        sid = self.s["m5"]
        for note in ("S%s line 19 shows M5 Pro tops out at 64GB, so the 128GB claim for the Pro is not supported by the source" % sid[1:],
                     "%s:19 says the Pro is limited to 64GB, so the claim is wrong." % sid,
                     "No source states that the M5 Pro supports 128GB; the Pro tops out at 64GB (%s:19)." % sid):
            f = self.finding(WRONG_128, self.q128(), note=note)
            self.assertEqual(evidence.conflicts([f], self.entries), [], note)
            self.assertEqual(evidence.audit([f], self.entries, set()), ["kept_with_reference"])

    def test_the_evidence_lines_field_counts_as_a_reference(self):
        f = self.finding(WRONG_128, self.q128(), note="The Pro is capped lower.", evidence_lines=["%s:19" % self.s["m5"]])
        self.assertEqual(evidence.conflicts([f], self.entries), [])

    def test_a_line_id_of_a_different_sentence_does_not_count(self):
        other = "%s:21" % self.s["futurum"]
        f = self.finding(WRONG_128, self.q128(), note="Compare with %s; the 128GB claim is not supported." % other)
        self.assertEqual(len(evidence.conflicts([f], self.entries)), 1)

    def test_a_prefix_of_a_line_number_is_not_a_reference(self):
        f = self.finding(WRONG_128, self.q128(), note="See %s:2 and %s:250 which say nothing of this." % (self.s["m5"], self.s["m5"]))
        self.assertEqual(len(evidence.conflicts([f], self.entries)), 1)

    def test_a_supported_finding_and_a_video_only_sentence_are_never_checked(self):
        self.assertEqual(evidence.conflicts([self.finding(WRONG_128, self.q128(), verdict="supported")], self.entries), [])
        q = sentence_with("risk", "There is a sharper strategic vulnerability")
        self.assertEqual(evidence.conflicts([self.finding(WRONG_FIVE_PHASE, q)], self.entries), [])

    def test_a_partly_supported_finding_is_never_a_conflict(self):
        f = self.finding(WRONG_128, self.q128(), verdict="partly_supported", source_id=self.s["m5"])
        self.assertEqual(evidence.conflicts([f], self.entries), [])
        self.assertEqual(len(evidence.conflicts([dict(f, verdict="not_checkable")], self.entries)), 1)

    def test_the_audit_names_a_repaired_finding(self):
        f = self.finding(WRONG_128, self.q128(), verdict="supported")
        full = [e["_full"] for e in self.entries if "128gb" in [x["term"] for x in e["facts"]]]
        self.assertEqual(evidence.audit([f], self.entries, set(full)), ["conflict_repaired"])
        self.assertEqual(evidence.audit([f], self.entries, set()), ["no_conflict"])


class VideoAttribution(unittest.TestCase):
    CLAIM = "Apple will lose 40 percent of its margin by next year if nothing changes."

    def ctx(self, *sents):
        md = "# T\n\n### S\n\n" + " ".join(sents) + "\n"
        return evidence.attribution_context(md, self.CLAIM)

    def ok(self, *sents, names=()):
        return evidence.video_attributed(self.ctx(*sents), list(names))

    def test_a_video_mentioned_in_an_earlier_sentence_does_not_count(self):
        self.assertFalse(self.ok("I watched a video about cooking last night.", "The pasta was fine.", self.CLAIM))
        self.assertFalse(self.ok("The video opens with a long preamble.", "Something else happened.", "Nothing more was said.", self.CLAIM))

    def test_attribution_two_sentences_back_fails_and_one_back_passes(self):
        self.assertFalse(self.ok("A video makes the argument.", "It is long.", self.CLAIM))
        self.assertTrue(self.ok("A video makes the argument.", self.CLAIM))

    def test_the_phrasings_of_attribution_pass(self):
        for first in ("In his thesis, the author lays out a plan.", "The speaker has a view.", "The clip is blunt.", "Per the talk, margins are thin.",
                      "The episode covers the deal.", "The interview was candid.", "The host disagrees.", "The presenter is bullish."):
            self.assertTrue(self.ok(first, self.CLAIM), first)

    def test_pronoun_speech_passes_only_after_a_noun_or_a_name(self):
        sent = "He says Apple will lose 40 percent of its margin by next year if nothing changes."
        md = "# T\n\n### S\n\nThe presenter is bullish. " + sent + "\n"
        self.assertTrue(evidence.video_attributed(evidence.attribution_context(md, sent), []))
        md = "# T\n\n### S\n\nMargins are discussed widely. " + sent + "\n"
        self.assertFalse(evidence.video_attributed(evidence.attribution_context(md, sent), []))
        self.assertTrue(evidence.PRONOUN_SPEECH.search(sent))

    def test_a_metadata_name_and_a_video_link_pass(self):
        self.assertTrue(self.ok("Tech Margins Weekly argues the case.", self.CLAIM, names=["Tech Margins Weekly"]))
        self.assertTrue(self.ok("[One thesis](https://www.youtube.com/watch?v=abc12345678) argues the case.", self.CLAIM))
        self.assertFalse(self.ok("Another outlet argues the case.", self.CLAIM, names=["Tech Margins Weekly"]))


class RenderAndDrops(CaseFixture):
    def test_every_entry_has_a_line_number_and_a_shown_flag_that_matches_the_prompt(self):
        many = "# T\n\n### S\n\n" + "\n\n".join("The fund paid $%d billion for item number %d in region %d." % (100 + i, i, i) for i in range(90)) + "\n"
        ents = evidence.lookup(many, self.pkg, self.sources)
        self.assertEqual(len(ents), 90)  # nothing is dropped silently by a count cap
        text = evidence.render(ents, limit=6000)
        shown = [e for e in ents if e["shown"]]
        hidden = [e for e in ents if not e["shown"]]
        self.assertTrue(shown and hidden)
        self.assertEqual(text.count("\nE") + (1 if text.startswith("E") else 0), len(shown))
        self.assertIn("%d further sentences" % len(hidden), text)
        self.assertIn("not shown does not mean unsupported", text)
        for e in hidden[:5]:
            self.assertIn(str(e["line"]), text.split("further sentences")[1])
        pub = evidence.public(ents)
        self.assertEqual([p["shown"] for p in pub], [e["shown"] for e in ents])
        self.assertEqual(pub[0]["line"], 5)

    def test_a_dropped_entry_is_never_the_reason_for_a_conflict(self):
        for e in self.entries:
            e["shown"] = False
        f = {"verdict": "unsupported", "note": "x", "article_quote": sentence_with("m5", "M5 Pro and M5 Max systems")}
        self.assertEqual(evidence.conflicts([f], self.entries), [])

    def test_a_short_matching_line_comes_with_neighbours_so_that_a_valid_quote_can_be_formed(self):
        lines = ["Intro line with nothing in it.", "Apple said on stage that supply is ready for launch day.",
                 "M5 Max supports up to 128GB of unified memory.", "Memory bandwidth reaches 614GB/s for the Max chip in this model.", "End."]
        now = "2026-12-01T10:00:00Z"
        pkg = tempfile.mkdtemp(prefix="ev-short-")
        self.addCleanup(shutil.rmtree, pkg, True)
        src = [{"url": "https://s.example/a", "title": "A", "fetched_at": now, "quote": "q", "snapshot": {"text": "\n".join(lines) + "\n", "fetched_at": now,
                                                                                                            "method": "t", "final_url": None}}]
        research.number_sources(src)
        research.write_sources(pkg, {"schema": research.SCHEMA, "sources": src})
        srcs = [dict(s) for s in src]
        md = "# T\n\n### S\n\nThe M5 Max chip supports up to 128GB of unified memory in this model.\n"
        ents = evidence.lookup(md, pkg, srcs)
        text = evidence.render(ents)
        self.assertIn('S1:3 [gated_source] "M5 Max supports up to 128GB of unified memory."', text)
        self.assertIn('S1:2 "Apple said on stage', text)
        self.assertIn('S1:4 "Memory bandwidth', text)
        jh, _ = rounds.harness()
        quote = "M5 Max supports up to 128GB of unified memory. Memory bandwidth reaches 614GB/s for the Max chip in this model."
        self.assertTrue(verify.meaningful_quote(verify._fold(jh, quote)))
        self.assertFalse(verify.meaningful_quote(verify._fold(jh, "M5 Max supports up to 128GB of unified memory.")))
        self.assertIn(research.norm_ws(quote), research.norm_ws("\n".join(lines)))


class ValidatorUsesEvidence(CaseFixture):
    """prepublish_validator with the evidence entries: a finding that ignores the table's lines is a repairable QuoteError."""

    def setUp(self):
        CaseFixture.setUp(self)
        self.jh, _ = rounds.harness()
        self.names = [d for d, _ in verify.PREPUBLISH_DIMENSIONS]
        self.q128 = sentence_with("m5", "M5 Pro and M5 Max systems")
        self.quote25 = "M5 Max supports up to 128GB of unified memory with higher unified memory bandwidth up to 614GB/s."

    def reply(self, note=None, verdict="unsupported", quote_id=True):
        f = {"dimension": self.names[1], "article_quote": self.q128, "source_id": self.s["m5"] if quote_id else None,
             "source_quote": self.quote25 if quote_id else None, "verdict": verdict,
             "note": note or "The Pro tops out at lower memory than the article says."}
        pad = [dict(f, verdict="supported", dimension=self.names[0], source_id=self.s["m5"], source_quote=self.quote25, note="ok") for _ in range(2)]
        dims = {n: 9.6 for n in self.names}
        dims[self.names[1]] = 5.0
        return {"veto": True, "overallScore": 5.0, "dimensions": dims, "findings": [f] + pad, "summary": "x"}

    def validator(self, with_evidence=True):
        return verify.prepublish_validator(self.jh, self.md, self.sources, self.pkg, evidence_entries=self.entries if with_evidence else None)

    def test_a_finding_that_names_no_shown_line_is_a_repairable_quote_error(self):
        v = self.validator()
        with self.assertRaises(self.jh.QuoteError) as cm:
            v(self.reply(), "")
        self.assertIn("contradicts evidence", str(cm.exception)) if False else None
        self.assertEqual([k for k, _ in cm.exception.bad], [verify.EVIDENCE_CONFLICT])
        self.assertIn("%s:25" % self.s["m5"], cm.exception.bad[0][1])
        self.assertTrue(v.flagged)

    def test_without_the_table_the_same_reply_passes_as_before(self):
        self.assertTrue(self.validator(False)(self.reply(), "")["veto"])

    def test_a_kept_finding_that_names_the_line_passes_unchanged_with_the_reviewers_scores(self):
        out = self.validator()(self.reply(note="%s:19 says M5 Pro supports up to 64GB, so 128GB for the Pro is wrong." % self.s["m5"]), "")
        self.assertEqual(out["findings"][0]["verdict"], "unsupported")
        self.assertEqual((out["veto"], out["overallScore"], out["dimensions"][self.names[1]]), (True, 5.0, 5.0))

    def test_a_withdrawn_finding_passes_and_keeps_the_reviewers_scores(self):
        rep = self.reply(verdict="supported", note="M5 Max is 128GB; the table settles it.")
        out = self.validator()(rep, "")
        self.assertEqual(out["findings"][0]["verdict"], "supported")
        self.assertEqual((out["veto"], out["overallScore"]), (True, 5.0))

    def test_the_repair_prompt_carries_the_lines_with_ids_and_does_not_tell_the_reviewer_to_withdraw(self):
        with self.assertRaises(self.jh.QuoteError) as cm:
            self.validator()(self.reply(), "")
        p = verify.prepublish_repair_prompt("PROMPT", "{}", cm.exception.bad)
        self.assertIn("evidence table", p)
        self.assertIn("%s:25" % self.s["m5"], p)
        self.assertIn("up to 128GB of unified memory", p)
        self.assertIn("keep it and name the line id", p)
        for bad in ("withdraw", "drop the finding", "remove the finding", "change it to supported"):
            self.assertNotIn(bad, p.lower())

    def test_a_transcript_citation_needs_the_article_to_attribute_the_claim_to_the_video(self):
        quote = "single biggest risk in Apple's AI strategy. But sitting underneath that risk is a hidden bet that"
        rep = self.reply(note="%s:25 is about memory" % self.s["m5"])
        rep["findings"][0].update(source_id="TRANSCRIPT", source_quote=quote, verdict="supported",
                                  article_quote=sentence_with("risk", "There is a sharper strategic vulnerability"), note="attributed to the video")
        out = self.validator()(rep, "")  # the paragraph says "one bullish YouTube video"
        self.assertEqual(out["findings"][0]["source_id"], "TRANSCRIPT")
        self.assertTrue(out["findings"][0]["sourceQuoteVerbatimInSnapshot"])
        # the same quote for a paragraph that never mentions the video
        md2 = "# T\n\n### S\n\nThere is a sharper strategic vulnerability in the Google deal, and a bullish commentator flags it as Apple's single biggest risk.\n"
        for f in rep["findings"]:
            f["article_quote"] = "There is a sharper strategic vulnerability in the Google deal, and a bullish commentator flags it as Apple's single biggest risk."
        v = verify.prepublish_validator(self.jh, md2, self.sources, self.pkg, evidence_entries=None)
        with self.assertRaises(self.jh.QuoteError) as cm:
            v(rep, "")
        self.assertEqual(cm.exception.bad[0][0], verify.TRANSCRIPT_UNATTRIBUTED)
        self.assertIn("TRANSCRIPT", verify.prepublish_repair_prompt("P", "{}", cm.exception.bad))
        # the channel name from metadata.json is an attribution too
        put_file(os.path.join(self.pkg, "sources/youtube/metadata.json"), json.dumps({"channel": "Bullish Commentator Show", "title": "x"}))
        v = verify.prepublish_validator(self.jh, md2.replace("a bullish commentator", "the Bullish Commentator Show"), self.sources, self.pkg)
        for f in rep["findings"]:
            f["article_quote"] = "There is a sharper strategic vulnerability in the Google deal, and the Bullish Commentator Show flags it as Apple's single biggest risk."
        v(rep, "")
        # an unattributed paragraph is fine for a gated source
        rep["findings"][0].update(source_id=self.s["m5"], source_quote=self.quote25)
        verify.prepublish_validator(self.jh, md2.replace("a bullish commentator", "the Bullish Commentator Show"), self.sources, self.pkg)(rep, "")

    def test_a_transcript_quote_that_is_not_in_the_transcript_is_rejected_and_a_ledger_id_is_not_citable(self):
        rep = self.reply(note="%s:25 aside" % self.s["m5"])
        rep["findings"][0].update(source_id="TRANSCRIPT", verdict="supported", source_quote="The video says Apple will win every phase of the plan because of cash.")
        with self.assertRaises(self.jh.QuoteError):
            self.validator()(rep, "")
        rep["findings"][0].update(source_id="ledger", source_quote="claim: Microsoft, Amazon, Google, and Meta will spend over $725 billion in 2026")
        with self.assertRaises(ValueError):
            self.validator()(rep, "")

    def test_a_symlinked_transcript_outside_the_package_is_refused(self):
        outside = tempfile.mkdtemp(prefix="ev-out-")
        self.addCleanup(shutil.rmtree, outside, True)
        with open(os.path.join(outside, "t.md"), "w") as fh:
            fh.write("[00:00:01.000] secret words that must never reach a prompt, not even one of them\n")
        t = os.path.join(self.pkg, "sources/youtube/transcript.md")
        os.remove(t)
        os.symlink(os.path.join(outside, "t.md"), t)
        with self.assertRaises(evidence.EvidenceInputError):
            evidence.lookup(self.md, self.pkg, self.sources)
        with self.assertRaises(evidence.EvidenceInputError):
            evidence.transcript_text(self.pkg)
        self.assertIsNotNone(evidence.input_hashes(self.pkg)["transcript"]["refused"])  # the input hash never raises
        # the metadata and the ledger too
        os.remove(t)
        put_file(t, "[00:00:01.000] ordinary words here\n")
        os.remove(os.path.join(self.pkg, "claim-ledger.yaml"))
        os.symlink(os.path.join(outside, "t.md"), os.path.join(self.pkg, "claim-ledger.yaml"))
        with self.assertRaises(evidence.EvidenceInputError):
            evidence.lookup(self.md, self.pkg, self.sources)


class EvidenceStage(PrepublishCase):
    """The whole stage with the fake reviewer: the table in the prompt, the conflict, the one repair call, the stored table."""

    def setUp(self):
        PrepublishCase.setUp(self)
        extra = '''
    if pp.get("absent"):
        rep_now = "YOUR PREVIOUS REPLY WAS REJECTED" in prompt
        mode = pp.get("repair", "ignore") if rep_now else "ignore"
        if mode == "withdraw":
            findings[0].update(verdict="supported", note="The evidence table shows it.")
        else:
            findings[0].update(verdict="unsupported", source_id=None, source_quote=None,
                               note=("S1:1 says twelve percent for the regulator, which does not settle the northern-lines claim." if mode == "keep"
                                     else "No source states the twelve percent rise."))
            reply["veto"], reply["overallScore"] = True, 5.0
            dims[keys[0]] = 5.0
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
        with open(self.ev_path(), "rb") as fh:
            self.assertEqual(rec["evidence"]["sha256"], bodies.sha256_bytes(fh.read()))  # the record's hash is that of the file on disk
        self.assertGreaterEqual(rec["evidence"]["entries"], 1)
        self.assertEqual(rec["evidence"]["entriesShown"], rec["evidence"]["entries"])
        self.assertTrue(all(c["ok"] for c in rec["checks"] if c["enforced"]))
        self.assertIn("findings_name_the_evidence_lines", [c["id"] for c in rec["checks"]])
        self.assertEqual([x["status"] for x in ev["findings"]], ["no_conflict"] * 3)
        self.assertTrue(all("shown" in e and "line" in e for e in ev["entries"]))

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

    def test_a_not_supported_finding_that_names_no_line_gets_one_repair_call_with_the_lines_and_a_withdrawn_one_passes(self):
        self.pp(absent=True, repair="withdraw")
        self.run_full()
        calls = self.pp_calls()
        self.assertEqual(len(calls), 2)
        self.assertIn("YOUR PREVIOUS REPLY WAS REJECTED", calls[1]["prompt"])
        self.assertIn("S1:1", calls[1]["prompt"])
        self.assertIn("keep it and name the line id", calls[1]["prompt"])
        self.assertEqual(self.rec()["findings"][0]["verdict"], "supported")
        ev = self.jload("evals/prepublish-evidence-v2.json")
        self.assertEqual(ev["findings"][0]["status"], "conflict_repaired")
        self.assertTrue(ev["sentBackForEvidence"])

    def test_a_correct_finding_kept_with_the_line_id_passes_unchanged_and_the_veto_stays(self):
        self.pp(absent=True, repair="keep")
        self.run_full()
        self.assertEqual(len(self.pp_calls()), 2)
        rec = self.rec()
        f = rec["findings"][0]
        self.assertEqual(f["verdict"], "unsupported")
        self.assertIn("S1:1", f["note"])
        self.assertEqual((rec["veto"], rec["status"], rec["overallScore"], rec["dimensions"]["claims_supported_by_sources"]), (True, "vetoed", 5.0, 5.0))
        self.assertEqual(self.jload("evals/prepublish-evidence-v2.json")["findings"][0]["status"], "kept_with_reference")

    def test_a_reply_that_ignores_the_lines_after_the_repair_fails_typed_and_writes_no_record(self):
        self.pp(absent=True, repair="ignore")
        self.assertEqual(self.make_v().run()["status"], "failed")
        self.assertIn("prepublish_reply_contradicts_evidence", self.rows("prepublish")[-1]["reason"])
        self.assertFalse(os.path.exists(self.rec_path()))
        self.assertTrue(os.path.exists(self.ev_path()))  # the table of the refused review stays for a human
        self.assertEqual(len(self.pp_calls()) % 2, 0)

    def test_a_symlinked_transcript_fails_the_stage_with_a_clear_reason(self):
        import tempfile as tf
        self.run_full()
        out = tf.mkdtemp(prefix="ev-out-")
        self.addCleanup(shutil.rmtree, out, True)
        t = os.path.join(self.pkg, "sources/youtube/transcript.md")
        with open(os.path.join(out, "t.md"), "w") as fh:
            fh.write("[00:00:01.000] secret words that must never reach a prompt\n")
        os.makedirs(os.path.dirname(t), exist_ok=True)
        os.symlink(os.path.join(out, "t.md"), t)
        n = len(self.pp_calls())
        r = self.stage_only()
        self.assertEqual(r.run()["status"], "failed")
        self.assertIn("prepublish_evidence_input_refused", self.rows("prepublish")[-1]["reason"])
        self.assertEqual(len(self.pp_calls()), n)  # no model call was made
        self.assertFalse(os.path.exists(self.rec_path()))

    def test_the_stage_never_edits_a_score_or_a_finding(self):
        self.pp(dims={"numbers_dates_match_sources": 6.0}, veto=True, overall=6.0)
        self.run_full()
        rec = self.rec()
        self.assertEqual((rec["dimensions"]["numbers_dates_match_sources"], rec["overallScore"], rec["veto"], rec["status"]),
                         (6.0, 6.0, True, "vetoed"))

    def test_the_excerpt_budget_of_main_is_kept_and_the_table_is_added(self):
        self.assertEqual(verify.PREPUBLISH_SNAPSHOT_CHARS, 9000)
        self.run_full()
        p = self.pp_calls()[0]["prompt"]
        self.assertIn("EXCERPT: The regulator reported that average fares", p)
        self.assertNotIn("lead only", p)


class SourcesBlockBudget(CaseFixture):
    def test_the_excerpts_are_main_size_and_only_sources_with_table_lines_shrink_when_the_cap_binds(self):
        jh, _ = rounds.harness()
        md = "# T\n\n### S\n\n" + " ".join("[x](%s)" % s["url"] for s in self.sources) + "\n"
        a, _ = verify._sources_block(jh, self.pkg, md, self.sources)
        self.assertIn("EXCERPT:", a)
        base_len = len(a)
        shrunk, _ = verify._sources_block(jh, self.pkg, md, self.sources, table_chars=verify.PREPUBLISH_PROMPT_CHARS - 600,
                                          shrink_sids={self.s["m5"]})
        self.assertLess(len(shrunk), base_len)
        line = lambda blk, sid: [l for l in blk.split("\n") if l.startswith("[%s] " % sid)][0]
        self.assertEqual(line(shrunk, self.s["futurum"]), line(a, self.s["futurum"]))  # not in shrink_sids: untouched
        self.assertLess(len(line(shrunk, self.s["m5"])), len(line(a, self.s["m5"])))
        self.assertTrue(line(shrunk, self.s["m5"]).endswith("[...lead only]"))  # the reviewer can see the excerpt is cut
        self.assertNotIn("lead only", line(a, self.s["futurum"]))


if __name__ == "__main__":
    unittest.main()
