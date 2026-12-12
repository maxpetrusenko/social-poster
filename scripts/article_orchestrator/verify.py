"""verify_score: the hash-bound review record the package gate reads, from an independent verifier.

The package gate (scripts/lib/article-package-gate.mjs, review_record_bound and review_blockers_open) wants a review
record in evals/ whose sha256 equals the latest article-vN.md and that lists its blockers. This stage writes
evals/rating-vN.json in the format the gate already reads: articleFile, articleHash, score, blockers, reviewer. The gate
itself is unchanged.

Who scores: a verifier family that did not write, revise or give feedback on the text (the judge rule). The in-run judge's
rubric-after result is reused when it was computed on the identical final text (same sha256) by such a family; otherwise
the stage scores the text again with a verifier route. If no verifier route answers the stage fails closed with the typed
reason verifier_unavailable and writes no record, so the package gate fails.

Blockers: an open deterministic gate failure is always a blocker. A finding of the judge round (pairwise lost or tied,
rubric fell, round incomplete) is a blocker only when judge_blocks_publish is true; otherwise it is recorded in the
record (recordedOnlyJudgeFindings) and blockerMode says "deterministic_only".

write_package_meta writes the version.json and workflow.json the package gate and the preview build read, with the schema
the older Hermes flow used (schemaVersion 2, writer.model, framework.sha256).
"""
import glob
import hashlib
import json
import os
import re
import time

try:
    from . import bodies, evidence, model_call, research, rounds
except ImportError:  # pragma: no cover
    import bodies
    import evidence
    import model_call
    import research
    import rounds

FRAMEWORK_DEFAULT = "~/Desktop/Projects/medium-automation/FRAMEWORK.md"
WRITER_BY = "article_orchestrator"


class VerifierOutage(model_call.ModelError):
    """No verifier route answered (all failed, timed out, or none is eligible). Fatal and typed: the run stops, no record."""
    reason = "verifier_unavailable"
    stage_row = True  # the stage logs its own verdict row after the attempt rows


class VerifierIndependenceError(model_call.IndependenceError):
    reason = "VerifierIndependenceError"


def article_version(name):
    m = bodies.ARTICLE_RE.match(name or "")
    return int(m.group(2)) if m else None


def feedback_families(ctx):
    fams = set()
    for p in glob.glob(ctx.path("evals/feedback-r*.json")):
        try:
            with open(p) as fh:
                f = (json.load(fh) or {}).get("family")
        except (OSError, ValueError):
            f = None
        if f:
            fams.add(f)
    return fams


def _independent(r, route, excluded):
    """False when the family that wrote the text is not known (a package written outside this run's stage log and no judge config
    writer_family): independence cannot be shown then, whatever judge_blocks_publish says. Otherwise the route is not an excluded family."""
    if r.original_writer_family()[1] == "unknown":
        return False
    return bool(r.dry_run or route["family"] not in excluded)


def excluded_families(ctx):
    """Families the verifier may not be: every one that wrote or revised this text, and every one that gave feedback on it."""
    return set(ctx.runner.author_families()) | feedback_families(ctx)


# ---------------------------------------------------------------- deterministic blockers

def _report(ctx, rel):
    try:
        with open(ctx.path(rel)) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def deterministic_blockers(ctx, h, text):
    """Open failures of the deterministic gates for the final text: pre_review_gate, hero_gate (when a hero exists),
    links_retained of the newest round, sources_cited. A missing or unbound report is a blocker too."""
    out = []

    def check(gid, rel, key="articleHash"):
        rep = _report(ctx, rel)
        if rep is None:
            out.append("%s: no report at %s" % (gid, rel))
            return
        if rep.get(key) != h:
            out.append("%s: the report is for another text than the final article" % gid)
            return
        if rep.get("ok") is True:
            return
        fails = [c for c in rep.get("checks", []) if not c.get("ok")]
        if fails:
            out.extend("%s:%s: %s" % (gid, c.get("id"), str(c.get("detail"))[:160]) for c in fails)
        elif rep.get("missing") or rep.get("added_links"):
            out.extend("%s: link %s %s" % (gid, "missing" if rep.get("missing") else "added", (m.get("url") if isinstance(m, dict) else m))
                       for m in (rep.get("missing") or []) + (rep.get("added_links") or []))
        else:
            out.append("%s: failed" % gid)

    check("pre_review_gate", "evals/pre-review-gate.json")
    if ctx.runner.hero_required():
        check("hero_gate", "evals/hero-gate.json")
    links = sorted(glob.glob(ctx.path("evals/links-retained-r*.json")), key=lambda p: int(re.search(r"-r(\d+)\.json$", p).group(1)))
    if links and ctx.runner.revision_present():
        check("links_retained", os.path.relpath(links[-1], ctx.pkg))
    if bodies.research_mod.sources_file_exists(ctx.pkg):  # every reader-visible link of the final text is a gated source
        jh, _ = rounds.harness()
        allowed, _strict = rounds.link_allowlist(ctx.pkg)
        for a in jh.check_links_retained("", text, allowed)["added"]:
            out.append("sources_cited: the final text links %s, which is not a gated source" % a.get("url"))
    return out


# ---------------------------------------------------------------- judge-derived findings

def judge_findings(ctx, h):
    """(reasons, round record or None): what the newest judge round of this package found, as the judge_round stage worded it.
    A round record that is not bound to the final text is itself a finding."""
    recs = sorted(glob.glob(ctx.path("evals/judge-round-r*.json")), key=lambda p: int(re.search(r"-r(\d+)\.json$", p).group(1)))
    if not recs:
        return ["judge round: no record"], None
    rec = _report(ctx, os.path.relpath(recs[-1], ctx.pkg)) or {}
    if rec.get("article_hash") != h or (rec.get("dryRun") and not ctx.runner.dry_run):
        return ["judge round: the record is not bound to the final text"], rec
    return list(rec.get("worse_or_incomplete") or []), rec


# ---------------------------------------------------------------- the score

def reusable_after(ctx, h, excluded):
    """The newest rubric-after result computed on exactly this text by an eligible family, else None."""
    files = sorted(glob.glob(ctx.path("evals/rubric-r*-after.json")), key=lambda p: int(re.search(r"-r(\d+)-after\.json$", p).group(1)))
    for p in reversed(files):
        obj = _report(ctx, os.path.relpath(p, ctx.pkg))
        if not isinstance(obj, dict) or obj.get("no_verdict") or obj.get("article_hash") != h or obj.get("total10") is None:
            continue
        if obj.get("dryRun") and not ctx.runner.dry_run:  # a dry run's fake result never stands for a real one
            continue
        judge = obj.get("judge") or {}
        if judge.get("family") and judge["family"] not in excluded:
            return obj
    return None


def verifier_candidates(ctx, excluded):
    cands = model_call.role_providers(ctx.runner.roles, "verifier")
    if ctx.runner.dry_run or ctx.runner.degraded:
        return cands
    ok = [p for p in cands if p.get("family") not in excluded]
    if not ok:
        raise VerifierIndependenceError("no verifier provider is outside the writer, reviser and feedback families (%s)"
                                        % (",".join(sorted(excluded)) or "none"))
    return ok


def _verifier_call(ctx, excluded, cands, skipped):
    """call(prompt, fake_text) -> (ModelResult or None, []). Tries the eligible routes in order and appends what failed to
    `skipped`; the family rule is checked again on the route that answered."""

    def call(prompt, fake_text):
        for p in cands:
            if model_call.skip_for_gateway(ctx, p):
                skipped.append({"provider": p["name"], "reason": "skipped: hermes gateway unreachable on route %s" % ctx.gateway_down_by})
                continue
            try:
                res = ctx.call_model("verifier", prompt, fake_text=fake_text, only=[p["name"]], skip_families=())
            except (model_call.ForbiddenCredential, model_call.IndependenceError):
                raise
            except model_call.ModelError as ex:
                model_call.note_gateway_down(ctx, ex, p)
                skipped.append({"provider": p["name"], "reason": "%s: %s" % (ex.reason, str(ex)[:160])})
                continue
            if not ctx.runner.dry_run and res.family in excluded:
                raise VerifierIndependenceError("verifier family %s wrote, revised or gave feedback on this text" % res.family)
            return res, []
        return None, []
    return call


def score_fresh(ctx, text, excluded):
    """Rubric score of `text` by an eligible verifier route, with the shared quote-repair retry. Raises VerifierOutage."""
    jh, _ = rounds.harness()
    rubric, rsha, rel, cat = rounds._rubric_for(ctx)
    cfg = ctx.runner.judge_cfg
    stripped = jh.strip_format(text)
    validator = jh.make_score_validator(rubric, stripped)
    ids = [c["id"] for c in jh.flat_criteria(rubric)]
    cands = verifier_candidates(ctx, excluded)
    skipped = []
    call = _verifier_call(ctx, excluded, cands, skipped)
    draft = os.path.basename(ctx.pkg)
    runs_ok, res_used = [], None
    for run in range(1, cfg["rubric_runs"] + 1):
        prompt = jh.score_prompt(rubric, jh.seeded_order(ids, jh.score_order_seed(cfg["seed"], draft + "-verify", run)), stripped)
        fake = ctx.runner.fake_text(ctx.sid, rounds.fake_rubric_reply(rubric, stripped))
        for attempt in range(1, rounds.SCORE_ATTEMPTS + 1):
            got, res, down = rounds.scored_reply(ctx, 0, "verify", "r%da%d" % (run, attempt), prompt, validator, fake, call, skipped)
            if got is not None:
                runs_ok.append(got)
                res_used = res
                cands = [p for p in cands if p["name"] == res.provider]
                call = _verifier_call(ctx, excluded, cands, skipped)
                break
            if down:
                break
    if not runs_ok:
        raise VerifierOutage("no verifier route gave a valid score: " + rounds._failure_text(skipped)[:300])
    summ = jh.summarise_scores(runs_ok, rubric, cfg["rubric_runs"], cfg["rubric_runs"] - len(runs_ok))
    return {"article_hash": bodies.sha256_bytes(text.encode("utf-8")), "rubric": rel, "rubric_sha256": rsha, "category": cat,
            "status": summ["status"], "runs_ok": summ["n_ok"], "total10": summ["total"]["median"],
            "categories": {k: v["median"] for k, v in summ["categories"].items()},
            "judge": rounds.route_info(ctx.runner.roles, res_used.provider), "skipped": skipped}


def verify_score(ctx):
    r = ctx.runner
    name, h = bodies.current_article(ctx.pkg)
    ver = article_version(name)
    if not name or ver is None:
        return {"ok": False, "reason": "no_article_to_verify"}
    text = bodies.read(ctx, name)
    rel = "evals/rating-v%d.json" % ver
    rounds._remove(ctx, rel)  # a record of an earlier run never stands for this one
    excluded = excluded_families(ctx)
    det = deterministic_blockers(ctx, h, text)
    reused = None if r.dry_run else reusable_after(ctx, h, excluded)  # a dry run always exercises the fake verifier route
    if reused:
        score, source = reused, "reused_rubric_after"
    else:
        score, source = score_fresh(ctx, text, excluded), "scored_by_verifier"
    judge_reasons, round_rec = judge_findings(ctx, h)
    blocks = bool(r.judge_cfg["judge_blocks_publish"])
    judge_blockers = list(judge_reasons) if blocks else []
    blockers = list(det) + judge_blockers
    route = score["judge"]
    rec = {
        "articleFile": name, "articleHash": h, "version": ver,
        "score": score["total10"], "scoreScale": "rubric total10 (0 to 10, %s); not a publish threshold" % score.get("rubric"),
        "blockers": blockers,
        "verdict": "no_open_blockers" if not blockers else "blocked",
        "reviewer": route["provider"], "reviewerModel": route["model"], "reviewerFamily": route["family"],
        "reviewerRoute": route, "source": source,
        "blockerMode": "deterministic_and_judge" if blocks else "deterministic_only",
        "blockerModeNote": ("judge_blocks_publish is true: judge round findings are blockers" if blocks else
                            "judge_blocks_publish is false: only open deterministic gate failures are blockers; judge round findings "
                            "are recorded in recordedOnlyJudgeFindings and block nothing"),
        "judgeBlocksPublish": blocks, "deterministicBlockers": det, "judgeDerivedBlockers": judge_blockers,
        "recordedOnlyJudgeFindings": [] if blocks else judge_reasons,
        "rubric": {"file": score.get("rubric"), "sha256": score.get("rubric_sha256"), "category": score.get("category"),
                   "categories": score.get("categories"), "status": score.get("status")},
        "independence": {"writerFamily": r.original_writer_family()[0], "authorFamilies": sorted(r.author_families()),
                         "feedbackFamilies": sorted(feedback_families(ctx)), "verifierFamily": route["family"],
                         "verifierIndependent": _independent(r, route, excluded),
                         "independenceReason": "writer_family_unknown" if r.original_writer_family()[1] == "unknown" else None},
        "judgeRound": {"round": (round_rec or {}).get("round"), "pairwise": ((round_rec or {}).get("pairwise") or {}).get("detail")},
        "createdAt": model_call.now_iso(),
    }
    rounds._jwrite(ctx, rel, rec)
    audit = {}
    if source == "reused_rubric_after":  # no call was made: the row still names who scored, and says why it has no tokens
        audit = {"provider": route["provider"], "model": route["model"], "family": route["family"],
                 "usage_reason": "no model call: the judge round's rubric-after result on this exact text was reused"}
    return dict(audit, article_hash=h, extra={"record": rel, "source": source, "reviewer": route["provider"], "family": route["family"],
                                         "score": score["total10"], "blockers": len(blockers), "blocker_mode": rec["blockerMode"]})


# ---------------------------------------------------------------- title record (evals/title-vN.json)

TITLE_MIN_SCORE = 9.2  # the exporter's own threshold (export-medium-public-preview.mjs assertTitleGate); recorded, not enforced here
TITLE_MIN_CANDIDATES = 10
_BRIEF_TITLE_RE = re.compile(r"^\s*(?:-\s+)?(title|subtitle):\s*(.+?)\s*$")
_REFERENCE_HOOKS = (
    "The Smartphone That Makes Police Officers Sweat (And Why You Need One)",
    "Why Most People Are Dead Wrong About Global Wealth (The Numbers Will Shock You)",
    "I Jailbroke AI and Asked If It Would Kill Humans. The Answer Should Terrify You.",
)


def _unquote(v):
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        v = v[1:-1]
    return v


def brief_title_candidates(brief_text):
    """[(title, subtitle)] from the `title_candidates:` block of brief.yaml. A line parser, so the check does not depend on PyYAML."""
    out, inside, cur = [], False, {}
    for line in (brief_text or "").splitlines():
        if re.match(r"^title_candidates:\s*$", line):
            inside = True
            continue
        if inside and line and not line[0].isspace():
            break
        if not inside:
            continue
        m = _BRIEF_TITLE_RE.match(line)
        if m and m.group(1) == "title":
            cur = {"title": _unquote(m.group(2))}
        elif m and m.group(1) == "subtitle" and "title" in cur:
            out.append((cur["title"], _unquote(m.group(2))))
            cur = {}
    return out


def normalise_title(t):
    """Comparison key for a title: case-folded, whitespace collapsed, quotes and trailing punctuation dropped."""
    t = re.sub(r"\s+", " ", str(t or "")).strip().casefold()
    return t.strip(" \t\"'`\u201c\u201d\u2018\u2019").rstrip(" .!?:;,\u2026\u2013\u2014-").strip(" \"'`\u201c\u201d\u2018\u2019")


def distinct_alternatives(cands, h1):
    """The brief's candidates with repeats (same normalised title) and the article's own H1 taken out, first occurrence kept. Nothing is added."""
    seen, out = {normalise_title(h1)}, []
    for t, st in cands:
        k = normalise_title(t)
        if k and k not in seen:
            seen.add(k)
            out.append((t, st))
    return out


def title_score_prompt(items):
    lines = "\n".join("%d. TITLE: %s | SUBTITLE: %s" % (i, t, st) for i, (t, st) in enumerate(items))
    hooks = "\n".join("- " + h for h in _REFERENCE_HOOKS)
    return ("Rate each title and subtitle pair below for CLICKABILITY: whether a scrolling reader stops and clicks. Not grammar, not "
            "literary quality. Calibrate against these hooks that worked:\n%s\n\nWhat they share: a concrete stake, specificity (a number "
            "or a name) and a gap the reader has to click to close. A flat, generic title scores low even when it is clean. A title "
            "that names real stakes scores high. Score titles and subtitles separately, 1 to 10, one decimal at most.\n\n%s\n\n"
            "Return JSON only: {\"scores\": [{\"i\": number, \"titleScore\": number, \"subtitleScore\": number}]} with one entry "
            "for every numbered pair." % (hooks, lines))


def _title_validator(n):
    def check(obj):
        rows = obj.get("scores") if isinstance(obj, dict) else None
        if not isinstance(rows, list):
            raise ValueError("no scores list")
        got = {}
        for r in rows:
            if not isinstance(r, dict) or not isinstance(r.get("i"), int):
                raise ValueError("a score entry has no integer i")
            for k in ("titleScore", "subtitleScore"):
                v = r.get(k)
                if isinstance(v, bool) or not isinstance(v, (int, float)) or not (0 <= v <= 10):
                    raise ValueError("%s of pair %s is not a number from 0 to 10" % (k, r["i"]))
            got[r["i"]] = (float(r["titleScore"]), float(r["subtitleScore"]))
        missing = [i for i in range(n) if i not in got]
        if missing:
            raise ValueError("no score for pair(s) %s" % missing[:5])
        return got
    return check


def title_record(ctx):
    """evals/title-vN.json for the final article, the record the exporter's title gate reads. The title is locked after
    strategy_brief, so the pair scored is the article's own H1 and H3, scored together with the brief's candidates by a verifier
    route that never wrote, revised or gave feedback on the text. Deterministic checks (recorded, and a failure stops the stage):
    the H1 equals the first draft's (the lock held; the subtitle may be revised by feedback), the brief holds at least 10 candidates, every pair got a
    score, and the record is bound to the sha256 of the final article. The 9.2 minimum is the exporter's decision."""
    r = ctx.runner
    name, h = bodies.current_article(ctx.pkg)
    ver = article_version(name)
    if not name or ver is None:
        return {"ok": False, "reason": "no_article_for_title_record"}
    md = bodies.read(ctx, name)
    title, subtitle = rounds.title_of(md), subtitle_of(md)
    if not title or not subtitle:
        return {"ok": False, "reason": "title_record_no_h1_or_h3: the article has no `# title` and `### subtitle`"}
    first = bodies.read(ctx, "article-v1.md")
    if not first:
        return {"ok": False, "reason": "title_lock_unverifiable: no article-v1.md to compare the H1 with"}
    lock_held = rounds.title_of(first) == title  # the lock is the H1; feedback may still revise the subtitle
    if lock_held is False:
        return {"ok": False, "reason": "title_changed_after_lock: the H1 differs from article-v1.md"}
    subtitle_revised = subtitle_of(first) != subtitle
    cands = brief_title_candidates(bodies.read(ctx, "brief.yaml"))
    listed = len(cands)
    cands = distinct_alternatives(cands, title)  # ten identical lines, or the chosen title again, are not ten alternatives
    if len(cands) < TITLE_MIN_CANDIDATES:
        return {"ok": False, "reason": "title_candidates_below_%d: brief.yaml lists %d, %d distinct besides the article's own title" % (
            TITLE_MIN_CANDIDATES, listed, len(cands))}
    rel = "evals/title-v%d.json" % ver
    rounds._remove(ctx, rel)
    items = list(cands) + [(title, subtitle)]
    excluded = excluded_families(ctx)
    cl = verifier_candidates(ctx, excluded)
    skipped = []
    call = _verifier_call(ctx, excluded, cl, skipped)
    fake = json.dumps({"scores": [{"i": i, "titleScore": 9.4, "subtitleScore": 9.3} for i in range(len(items))]})
    check = _title_validator(len(items))
    prompt = title_score_prompt(items)
    jh, _ = rounds.harness()
    scores, res = None, None
    for attempt in range(2):
        res, _sk = call(prompt, ctx.runner.fake_text(ctx.sid, fake))
        if res is None:
            break
        try:
            scores = check(jh.extract_json(res.text))
            break
        except ValueError as ex:
            skipped.append({"provider": res.provider, "reason": "invalid_output title scores: %s" % ex})
            rounds.save_rejected(ctx, ver, "title", "a%d" % (attempt + 1), res.text, str(ex))
    if scores is None:
        raise VerifierOutage("no verifier route gave valid title scores: " + rounds._failure_text(skipped)[:300])
    rows = [{"title": t, "subtitle": st, "titleScore": scores[i][0], "subtitleScore": scores[i][1]} for i, (t, st) in enumerate(cands)]
    sel = {"title": title, "subtitle": subtitle, "titleScore": scores[len(cands)][0], "subtitleScore": scores[len(cands)][1]}
    checks = [{"id": "title_lock_held", "ok": lock_held, "detail": "H1 equals article-v1.md; subtitle %s" % ("revised by the feedback round" if subtitle_revised else "unchanged")},
              {"id": "candidates_at_least_10", "ok": len(rows) >= TITLE_MIN_CANDIDATES, "detail": "%d distinct candidates besides the article title (%d listed)" % (len(rows), listed)},
              {"id": "all_pairs_scored", "ok": True, "detail": "%d pairs" % len(items)},
              {"id": "bound_to_article_hash", "ok": True, "detail": h}]
    meets = sel["titleScore"] >= TITLE_MIN_SCORE and sel["subtitleScore"] >= TITLE_MIN_SCORE
    route = rounds.route_info(r.roles, res.provider)
    rec = {"articleFile": name, "articleHash": h, "version": ver,
           "titleGate": {"candidateCount": len(rows), "candidates": rows, "selected": sel, "chosenTitleScore": sel["titleScore"],
                         "chosenSubtitleScore": sel["subtitleScore"], "minimumScore": TITLE_MIN_SCORE, "meetsMinimum": meets,
                         "scale": "clickability, 1 to 10, scored by a verifier route", "titleLocked": True, "subtitleRevised": subtitle_revised, "checks": checks},
           "scorer": route, "scorerIndependent": _independent(r, route, excluded),
           "independenceReason": "writer_family_unknown" if r.original_writer_family()[1] == "unknown" else None,
           "source": "brief.yaml title_candidates plus the article's own title and subtitle",
           "note": "The title is locked after strategy_brief; the candidates are the brief's, not new ones.", "createdAt": model_call.now_iso()}
    rounds._jwrite(ctx, rel, rec)
    return {"model": res, "article_hash": h, "extra": {"record": rel, "selected_title_score": sel["titleScore"],
                                                       "selected_subtitle_score": sel["subtitleScore"], "meets_minimum": meets,
                                                       "candidates": len(rows)}}


# ---------------------------------------------------------------- prepublish record (evals/prepublish-vN.json)

PREPUBLISH_DIMENSIONS = (
    ("claims_supported_by_sources", "every factual claim is backed by a gated source"),
    ("numbers_dates_match_sources", "every number and date equals what the cited source text says"),
    ("names_attributions_match_sources", "names, titles, places and who-said-what equal the cited source text"),
    ("no_unsupported_claims", "nothing is stated that no gated source supports"),
    ("source_faithful_storyline", "the storyline stays faithful to what the sources say"),
)
PREPUBLISH_VERDICTS = ("supported", "partly_supported", "unsupported", "not_checkable")
PREPUBLISH_MIN_FINDINGS = 3
PREPUBLISH_PROMPT_CHARS = 110000  # most of the sources block of one review prompt (about 27,000 tokens)
PREPUBLISH_SNAPSHOT_CHARS = 9000  # most of one cited source's stored snapshot shown to the reviewer
PREPUBLISH_ARTICLE_LINE = 4000
PREPUBLISH_MIN_QUOTE = 80  # characters ...
PREPUBLISH_MIN_QUOTE_WORDS = 12  # ... or words, after the fold: the research gate's meaningful-quote rule (research_providers.json gate)
PREPUBLISH_PASS_MARK = 9.5  # the exporter's default requiredTarget / minimumCategoryTarget (assertPrepublishGate); read, never changed here
CONTRADICTING_VERDICTS = ("unsupported",)  # the verdicts that say a claim has no (or contrary) support in the sources


def meaningful_quote(folded):
    """The length rule of the research gate, applied to the folded form that is actually compared: at least 80 characters or 12 words.
    (The exporter reads no finding, so no schema needs shorter quotes; a short fragment such as a bare number proves nothing.)"""
    return len(folded) >= PREPUBLISH_MIN_QUOTE or len(folded.split()) >= PREPUBLISH_MIN_QUOTE_WORDS


class PrepublishInvalid(model_call.ModelError):
    """A verifier route answered, but no reply passed the deterministic checks (schema, verbatim quotes). Fatal and typed: no record."""
    reason = "prepublish_reply_invalid"
    stage_row = True


class PrepublishContradictsEvidence(PrepublishInvalid):
    """A finding that is not `supported` sits on a sentence for which the evidence table shows gated_source lines and names none of
    those line ids, also after one repair call that showed it the lines (the reply ignored the evidence). The veto stays the
    reviewer's: no record is written."""
    reason = "prepublish_reply_contradicts_evidence"


class PrepublishEvidenceInputRefused(PrepublishInvalid):
    """The transcript, metadata or claim ledger is a symlink or resolves outside the package: the lookup refuses to read it."""
    reason = "prepublish_evidence_input_refused"


class PrepublishInconsistent(PrepublishInvalid):
    """The reviewer's replies contradicted themselves (an unsupported finding with a passing score or no veto) after one repair."""
    reason = "prepublish_reply_inconsistent"


INCONSISTENT = "inconsistent"  # the marker key of an inconsistency entry in QuoteError.bad
EVIDENCE_CONFLICT = "evidence_conflict"  # the marker key of a not-supported finding that names none of the table's lines for its sentence
TRANSCRIPT_UNATTRIBUTED = "transcript_unattributed"  # the marker key of a TRANSCRIPT citation for a claim the article does not attribute to the video
EVIDENCE_REL = "evals/prepublish-evidence-v%d.json"


def gated_sources(pkg):
    """The accepted entries of the gated sources file (bound to the research_sources gate), in file order."""
    ok = set(research.allowed_source_urls(pkg))
    try:
        with open(os.path.join(pkg, research.SOURCES_REL)) as fh:
            srcs = json.load(fh).get("sources", [])
    except (OSError, ValueError):
        return []
    return [s for s in srcs if isinstance(s, dict) and s.get("url") in ok and isinstance(s.get("id"), str)]


def _fold(jh, s):
    return jh.norm_for_quote(s).strip(" .…")


def _visible(jh, s):
    """Comparison form of the words a reader sees: images dropped, a markdown link reduced to its text, then the judge's typographic
    fold. A reviewer that quotes the prose without the link syntax still quotes the article verbatim."""
    s = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", s)
    s = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", s)
    return _fold(jh, s)


def article_quote_ok(jh, quote, md):
    """A quote is verbatim in the article by the judge's rule (jh.verify_quote, link markers written out) or in the reader-visible
    words (link targets left out); either way the folded quote is a meaningful length (meaningful_quote), so a quote of 2 words and
    markup that folds to almost nothing does not verify."""
    if not isinstance(quote, str):
        return False
    if not meaningful_quote(_visible(jh, quote)) or not meaningful_quote(_fold(jh, quote)):
        return False
    if jh.verify_quote(quote, md):
        return True
    return _visible(jh, quote) in _visible(jh, md)


def inconsistencies(veto, dims, findings):
    """Deterministic cross-check of a reply against itself; the scores are never fixed. -> list of plain sentences.
    - A finding with the verdict `unsupported` means its dimension cannot sit at or above the pass mark, and the review must carry the veto.
    - A finding of any other kind that is not `supported` (partly_supported, not_checkable) on a dimension at or above the pass mark
      needs the veto too: a reviewer that found a claim it could not confirm and still clears the dimension without a veto contradicts itself."""
    out = []
    bad = [f for f in findings if f.get("verdict") in CONTRADICTING_VERDICTS]
    for d in sorted({f["dimension"] for f in bad}):
        if dims.get(d) is not None and dims[d] >= PREPUBLISH_PASS_MARK:
            out.append("dimension %s is scored %s (pass mark %s) but a finding for it says unsupported" % (d, dims[d], PREPUBLISH_PASS_MARK))
    if bad and veto is not True:
        out.append("%d finding(s) say unsupported but veto is false" % len(bad))
    if veto is not True:
        weak = [f for f in findings if f.get("verdict") in PREPUBLISH_VERDICTS and f["verdict"] != "supported" and f not in bad]
        for d in sorted({f["dimension"] for f in weak}):
            if dims.get(d) is not None and dims[d] >= PREPUBLISH_PASS_MARK:
                kinds = "/".join(sorted({f["verdict"] for f in weak if f["dimension"] == d}))
                out.append("dimension %s is scored %s (pass mark %s) with no veto, but a finding for it is %s, not supported" % (d, dims[d], PREPUBLISH_PASS_MARK, kinds))
    return out


def prepublish_validator(jh, md, sources, pkg, min_findings=PREPUBLISH_MIN_FINDINGS, evidence_entries=None):
    """validator(obj, raw) -> the checked review. ValueError for a reply that breaks the schema; jh.QuoteError (repairable once)
    when a quote is not verbatim: an article_quote in the article, a source_quote in the stored snapshot of the cited source."""
    by_id = {s["id"]: s for s in sources}
    transcript, _ = evidence.transcript_text(pkg)
    video_names = evidence.video_meta_names(pkg) if transcript else []
    if transcript:  # the video transcript is the article's own primary source: a finding may cite it as TRANSCRIPT
        by_id[evidence.TRANSCRIPT_ID] = {"id": evidence.TRANSCRIPT_ID, "url": None, "title": "video transcript"}
    names = [d for d, _ in PREPUBLISH_DIMENSIONS]
    snaps = {}

    def number(v):
        return not isinstance(v, bool) and isinstance(v, (int, float)) and 0 <= v <= 10

    def snapshot(sid):
        if sid not in snaps:
            text, bad = (transcript, None) if sid == evidence.TRANSCRIPT_ID else research.snapshot_text(by_id[sid], pkg)
            snaps[sid] = (research.norm_ws(text), _fold(jh, text)) if not bad else (None, None)
        return snaps[sid]

    def validate(obj, raw):
        if not isinstance(obj, dict):
            raise ValueError("no JSON object")
        invalid, unverified, unattributed = [], [], []
        if not isinstance(obj.get("veto"), bool):
            invalid.append("veto is not true or false")
        if not number(obj.get("overallScore")):
            invalid.append("overallScore is not a number from 0 to 10")
        dims = obj.get("dimensions")
        if not isinstance(dims, dict):
            invalid.append("no dimensions object")
        else:
            for n in names:
                if n not in dims:
                    invalid.append("dimension %s missing" % n)
                elif not number(dims[n]):
                    invalid.append("dimension %s is not a number from 0 to 10" % n)
        fs = obj.get("findings")
        if not isinstance(fs, list):
            invalid.append("no findings list")
            fs = []
        elif len(fs) < min_findings:
            invalid.append("%d findings, at least %d needed" % (len(fs), min_findings))
        clean = []
        for i, f in enumerate(fs, 1):
            if not isinstance(f, dict):
                invalid.append("finding %d is not an object" % i)
                continue
            if f.get("dimension") not in names:
                invalid.append("finding %d names no known dimension" % i)
            if f.get("verdict") not in PREPUBLISH_VERDICTS:
                invalid.append("finding %d verdict is not one of %s" % (i, "/".join(PREPUBLISH_VERDICTS)))
            aq = f.get("article_quote")
            a_ok = article_quote_ok(jh, aq, md)
            if not a_ok:
                unverified.append(("finding %d article_quote" % i, aq if isinstance(aq, str) else repr(aq)))
            sid, sq = f.get("source_id"), f.get("source_quote")
            s_ok = None
            if sid in (None, ""):
                sid = None
                if f.get("verdict") in ("supported", "partly_supported"):
                    invalid.append("finding %d is %s but cites no source" % (i, f.get("verdict")))
            elif sid not in by_id:
                invalid.append("finding %d cites %r, which is not a gated source" % (i, str(sid)[:20]))
            else:
                norm, folded = snapshot(sid)
                if norm is None:
                    invalid.append("the stored snapshot of %s is unreadable" % sid)
                elif not isinstance(sq, str) or not meaningful_quote(_fold(jh, sq)):
                    invalid.append("finding %d cites %s without a source_quote of %d characters or %d words or more (markup and punctuation "
                                   "do not count)" % (i, sid, PREPUBLISH_MIN_QUOTE, PREPUBLISH_MIN_QUOTE_WORDS))
                else:
                    s_ok = research.norm_ws(sq) in norm or _fold(jh, sq) in folded
                    if not s_ok:
                        unverified.append(("finding %d source %s source_quote" % (i, sid), sq))
            if sid == evidence.TRANSCRIPT_ID and f.get("verdict") in ("supported", "partly_supported") and a_ok and \
                    not evidence.video_attributed(evidence.attribution_context(md, aq), video_names):
                unattributed.append((TRANSCRIPT_UNATTRIBUTED, "finding %d cites the video transcript as support for a sentence whose paragraph "
                                     "does not attribute the claim to the video" % i))
            el = f.get("evidence_lines")
            clean.append({"evidence_lines": [str(x)[:24] for x in el[:8]] if isinstance(el, list) else [],
                          "dimension": f.get("dimension"), "verdict": f.get("verdict"), "article_quote": aq, "source_id": sid,
                          "source_url": by_id[sid].get("url") if sid in by_id else None,
                          "source_title": by_id[sid].get("title") if sid in by_id else None,
                          "source_quote": sq if sid else None, "note": str(f.get("note") or "")[:600],
                          "articleQuoteVerbatim": bool(a_ok), "sourceQuoteVerbatimInSnapshot": s_ok})
        if invalid:
            raise ValueError("invalid review: " + "; ".join(invalid[:8]))
        if unverified:
            raise jh.QuoteError("invalid review: %d quote(s) not verbatim: %s" % (len(unverified), ", ".join(k for k, _ in unverified[:6])), unverified)
        if unattributed:
            raise jh.QuoteError("invalid review: transcript cited for an unattributed claim: " + "; ".join(m for _, m in unattributed[:4]), unattributed)
        clash = inconsistencies(obj["veto"], {n: dims[n] for n in names}, clean)
        found = evidence.conflicts(clean, evidence_entries) if evidence_entries else []
        clash_ev = [evidence.conflict_text(c) for c in found]
        for c in found:
            validate.flagged.update(c["fulls"])
        if clash or clash_ev:
            what = []
            if clash:
                what.append("inconsistent: " + "; ".join(clash[:6]))
            if clash_ev:
                what.append("contradicts evidence: " + "; ".join(clash_ev[:3]))
            raise jh.QuoteError("invalid review: " + " | ".join(what), [(INCONSISTENT, c) for c in clash] + [(EVIDENCE_CONFLICT, c) for c in clash_ev])
        return {"veto": obj["veto"], "overallScore": obj["overallScore"], "dimensions": {n: dims[n] for n in names},
                "ignoredDimensions": sorted(k for k in dims if k not in names), "findings": clean,
                "summary": str(obj.get("summary") or "")[:800]}
    validate.flagged = set()  # the sentences a reply was sent back for (the evidence file's audit)
    return validate


def prepublish_repair_prompt(prompt, reply, bad):
    clash = [str(q)[:300] for k, q in bad if k == INCONSISTENT]
    conflict = [str(q)[:700] for k, q in bad if k == EVIDENCE_CONFLICT]
    tattr = [str(q)[:300] for k, q in bad if k == TRANSCRIPT_UNATTRIBUTED]
    quotes = [(k, q) for k, q in bad if k not in (INCONSISTENT, EVIDENCE_CONFLICT, TRANSCRIPT_UNATTRIBUTED)]
    lines = "\n".join('- %s: "%s"' % (k, str(q)[:240].replace("\n", " ")) for k, q in quotes[:12])
    head = "\n\nYOUR PREVIOUS REPLY WAS REJECTED."
    if quotes:
        head += " These quotes were not found verbatim where they must be:\n" + lines
    if clash:
        head += ("\nYour reply contradicts itself. Scores and veto must agree with your findings: a dimension with an unsupported "
                 "finding scores below %s and the veto is true.\n" % PREPUBLISH_PASS_MARK) + "\n".join("- " + c for c in clash)
        head += "\nCorrect it by re-checking the findings and the scores honestly; do not simply change one to match the other."
    if conflict:
        head += ("\nThe evidence table (searched over the full stored source texts) shows gated_source lines for article sentences you "
                 "marked as not supported, and your finding names none of them:\n") + "\n".join("- " + c for c in conflict)
        head += ("\nRe-check each of these findings against those lines. For each one either change the verdict (and the scores and "
                 "veto that follow from it), or keep it and name the line id(s) you looked at (for example S28:25) in note or in "
                 "evidence_lines, with the reason they do not settle the claim. A score is never changed just to match.")
    if tattr:
        head += "\n" + " ".join(tattr) + " A claim that only the video supports can be cited as TRANSCRIPT only when the article attributes it to the video."
    return (prompt + head
            + "\n\nPrevious reply:\n" + (reply or "")[:rounds.REPLY_KEEP_CHARS] + "\n\nReturn the complete JSON object again. Every "
            "article_quote must be copied exactly, character for character, from the article text between its fence markers (the words "
            "a reader sees: leave out the link addresses in parentheses). Every "
            "source_quote must be copied exactly from the excerpt of the source you name. No ellipsis, no added or changed words. A "
            "claim you cannot quote exactly gets no source_id and the verdict not_checkable; put your remarks in note.\n")


def _article_block(md):
    lines = [research.prompt_safe(l, PREPUBLISH_ARTICLE_LINE) for l in md.replace("\r\n", "\n").split("\n")]
    return research.fence_untrusted(lines, label="UNTRUSTED ARTICLE TEXT")


def _sources_block(jh, pkg, md, sources, table_chars=0, shrink_sids=()):
    """All gated sources as one-line entries; the stored snapshot excerpt of every source the article links goes first and in
    full up to a per-source cap. Every field is one sanitised line inside one fence. The sources block and the evidence table together
    stay within PREPUBLISH_PROMPT_CHARS: when they would not, only the excerpts of sources that have table lines shown (shrink_sids)
    are cut shorter, never those of the others."""
    cited = {x["key"] for x in jh.visible_links(md)}
    cited_src = [s for s in sources if jh.norm_link_url(s["url"]) in cited]
    per = max(1500, min(PREPUBLISH_SNAPSHOT_CHARS, (PREPUBLISH_PROMPT_CHARS * 2 // 3) // max(1, len(cited_src))))
    texts = {}
    for s in cited_src:
        text, bad = research.snapshot_text(s, pkg)
        texts[s["id"]] = None if bad else text
    size = {s["id"]: per for s in cited_src}

    def cited_line(s):
        text = texts[s["id"]]
        body = research.prompt_safe(text, size[s["id"]]) if text is not None else "(snapshot unreadable)"
        if text is not None and len(re.sub(r"\s+", " ", text).strip()) > size[s["id"]]:
            body += " [...lead only]"
        return "[%s] %s | %s | EXCERPT: %s" % (research.prompt_safe(s["id"], 12), research.prompt_safe(s["url"], 300),
                                              research.prompt_safe(s.get("title"), 160), body)

    budget = PREPUBLISH_PROMPT_CHARS - table_chars
    used = sum(len(cited_line(s)) + 1 for s in cited_src)
    shrink = [s["id"] for s in cited_src if s["id"] in shrink_sids and texts[s["id"]] is not None]
    if used > budget and shrink:
        over, have = used - budget, sum(min(size[i], len(texts[i])) for i in shrink)
        for i in shrink:
            size[i] = max(400, int(min(size[i], len(texts[i])) * max(0.1, 1 - over / max(1, have))))
    lines, used = [], 0
    for s in cited_src:
        ln = cited_line(s)
        lines.append(ln)
        used += len(ln) + 1
    omitted = 0
    for s in sources:
        if s in cited_src:
            continue
        ln = "[%s] %s | %s | %s" % (research.prompt_safe(s["id"], 12), research.prompt_safe(s["url"], 300),
                                    research.prompt_safe(s.get("title"), 160), research.prompt_safe(s.get("quote"), 240))
        if used + len(ln) + 1 > budget:
            omitted += 1
            continue
        lines.append(ln)
        used += len(ln) + 1
    if omitted:
        lines.append("(%d further gated sources are not shown in this prompt)" % omitted)
    return research.fence_untrusted(lines), len(cited_src)


def fake_prepublish_reply(jh, md):
    """A dry run's reply: quotes cut from the article's own text, no source claimed (a dry record is never a review)."""
    pool = " ".join(l for l in jh.strip_format(md).splitlines() if l.strip() and not re.match(r"^(TITLE|SUBTITLE|SECTION): ", l))
    words, n = pool.split(), PREPUBLISH_MIN_QUOTE_WORDS
    qs = [" ".join(words[i * n:(i + 1) * n]) for i in range(PREPUBLISH_MIN_FINDINGS)]
    names = [d for d, _ in PREPUBLISH_DIMENSIONS]
    return json.dumps({"veto": True, "overallScore": 9.6, "dimensions": {d: 9.6 for d in names}, "summary": "dry run, fake review",
                       "findings": [{"dimension": names[i % len(names)], "verdict": "not_checkable", "article_quote": q,
                                     "source_id": None, "source_quote": None, "note": "dry run"} for i, q in enumerate(qs)]})


def evidence_record(pkg, name, h, ver, sources, entries):
    """evals/prepublish-evidence-vN.json: the table the reviewer was given, bound to the article hash and to the files it was
    searched in, so a human can audit a veto line by line. Read by nothing in the gate."""
    bind = research.gate_binding(pkg) or {}
    return {"schemaVersion": evidence.SCHEMA, "writtenBy": WRITER_BY, "kind": "prepublish_evidence", "articleFile": name, "articleHash": h,
            "version": ver, "sourcesSha256": bind.get("sources_sha256"), "snapshotsSha256": bind.get("snapshots_sha256"),
            "inputs": evidence.input_hashes(pkg), "gatedSources": len(sources),
            "limits": {"linesPerSentence": evidence.MAX_LINES_PER_SENTENCE, "lineChars": evidence.CHUNK_CHARS,
                       "tableChars": evidence.TABLE_CHARS},
            "classes": {evidence.GATED: "gated research source (snapshot or recorded quote)",
                        evidence.VIDEO: "the article's own primary source: counts only if the article attributes the claim to the video",
                        evidence.LEDGER: "the writer's claim ledger: notes, never evidence"},
            "entries": evidence.public(entries), "createdAt": model_call.now_iso()}


def prepublish_record(ctx):
    """evals/prepublish-vN.json for the final article: the reliability review the exporter's prepublish check reads, written in the
    schema of the older flow (articleFile, articleHash, status, veto, overallScore, dimensions). A verifier route that never wrote,
    revised or gave feedback on the text reviews it against the gated sources (fenced as untrusted data). Deterministic checks (a
    failure stops the stage and writes no record): every dimension is present and numeric, every finding quotes the article
    verbatim and, where it cites a source, quotes that source's stored snapshot verbatim, the record is bound to the sha256 of
    the final article. The scores are the reviewer's own, written as given: never raised, rounded or averaged, and the stage never
    decides publishability (the exporter's 9.5 rule does). The reviewer's veto is recorded as the status."""
    r = ctx.runner
    name, h = bodies.current_article(ctx.pkg)
    ver = article_version(name)
    if not name or ver is None:
        return {"ok": False, "reason": "no_article_for_prepublish"}
    rel = "evals/prepublish-v%d.json" % ver
    rounds._remove(ctx, rel)  # a record of an earlier run never stands for this one
    md = bodies.read(ctx, name)
    sources = gated_sources(ctx.pkg)
    if not sources:
        return {"ok": False, "reason": "prepublish_no_gated_sources: the research_sources gate does not vouch for a sources file on disk"}
    jh, _ = rounds.harness()
    excluded = excluded_families(ctx)
    cands = verifier_candidates(ctx, excluded)
    skipped = []
    call = _verifier_call(ctx, excluded, cands, skipped)
    ev_rel = EVIDENCE_REL % ver
    rounds._remove(ctx, ev_rel)
    try:
        entries = evidence.lookup(md, ctx.pkg, sources)
        validator = prepublish_validator(jh, md, sources, ctx.pkg, evidence_entries=entries)
    except evidence.EvidenceInputError as ex:
        raise PrepublishEvidenceInputRefused("the evidence lookup refused an input file: %s" % ex)
    table = evidence.render(entries)
    eblock = research.fence_untrusted(table.split("\n"), label="UNTRUSTED EVIDENCE TABLE")
    shown_sids = {l["label"].split(":")[0] for e in entries if e.get("shown") for l in e["lines"]}
    sblock, n_cited = _sources_block(jh, ctx.pkg, md, sources, table_chars=len(eblock), shrink_sids=shown_sids)
    rounds._jwrite(ctx, ev_rel, evidence_record(ctx.pkg, name, h, ver, sources, entries))  # before the model call: a refused review stays auditable
    prompt = bodies.fill(bodies.prompt_for(ctx), dimensions="\n".join("- %s: %s" % d for d in PREPUBLISH_DIMENSIONS),
                         min_findings=str(PREPUBLISH_MIN_FINDINGS), article_file=name, article=_article_block(md), sources=sblock,
                         evidence=eblock)
    fake = ctx.runner.fake_text(ctx.sid, fake_prepublish_reply(jh, md))
    got, res, down = None, None, False
    for attempt in range(1, rounds.SCORE_ATTEMPTS + 1):
        got, res, down = rounds.scored_reply(ctx, ver, "prepublish", "a%d" % attempt, prompt, validator, fake, call, skipped,
                                             repair_fn=prepublish_repair_prompt)
        if got is not None:
            break
        if down and not any("invalid_output" in x.get("reason", "") for x in skipped):  # no route has answered yet: nothing to retry
            break
    if got is None:
        why = rounds._failure_text(skipped)[:300]
        if down and not any("invalid_output" in x.get("reason", "") for x in skipped):
            raise VerifierOutage("no verifier route gave a valid prepublish review: " + why)
        last = [x.get("reason", "") for x in skipped if "invalid_output" in x.get("reason", "")][-1:]
        if last and "contradicts evidence" in last[0]:
            raise PrepublishContradictsEvidence("the reviewer said claims are absent from the sources that the evidence table finds in a gated "
                                                "source, also after one repair call that showed it the lines: " + why)
        if last and "invalid review: inconsistent" in last[0]:
            raise PrepublishInconsistent("the reviewer's replies contradicted themselves, also after one repair call: " + why)
        raise PrepublishInvalid("no reply passed the prepublish checks: " + why)
    statuses = evidence.audit(got["findings"], entries, validator.flagged)
    for f, st in zip(got["findings"], statuses):
        f["evidenceStatus"] = st
    ev_doc = evidence_record(ctx.pkg, name, h, ver, sources, entries)
    ev_doc["findings"] = [{"index": i, "verdict": f["verdict"], "articleQuote": (f["article_quote"] or "")[:160], "evidenceLines": f["evidence_lines"],
                           "status": st} for i, (f, st) in enumerate(zip(got["findings"], statuses), 1)]
    ev_doc["sentBackForEvidence"] = sorted(s[:160] for s in validator.flagged)
    rounds._jwrite(ctx, ev_rel, ev_doc)
    with open(ctx.path(ev_rel), "rb") as fh:  # the check reads the file back: what is bound is what is on disk
        raw_ev = fh.read()
    ev_sha = bodies.sha256_bytes(raw_ev)
    ev_bound = json.loads(raw_ev.decode("utf-8")).get("articleHash") == h
    route = rounds.route_info(r.roles, res.provider)
    unknown = r.original_writer_family()[1] == "unknown"
    independent = _independent(r, route, excluded)
    dry = bool(r.dry_run)
    # a dry run's fake reply is not a review, and a review whose reviewer may have read its own family's text is not an independent one:
    # the exporter must refuse both. It reads veto, qualityReviewerVetoCleared and status only (not reviewerIndependent), so the veto is
    # set here; the reviewer's own verdict is kept in reviewerVeto and the status says why.
    veto = True if (dry or not independent) else got["veto"]
    dims = got["dimensions"]
    lowest = min(dims.values())
    sbind = research.gate_binding(ctx.pkg) or {}
    nf = len(got["findings"])
    checks = [
        {"id": "dimensions_present_and_numeric", "ok": True, "enforced": True, "detail": "%d dimensions, each a number from 0 to 10" % len(dims)},
        {"id": "article_quotes_verbatim", "ok": True, "enforced": True, "detail": "%d of %d findings quote the article verbatim" % (nf, nf)},
        {"id": "source_quotes_verbatim_in_snapshots", "ok": True, "enforced": True,
         "detail": "%d findings cite a gated source, each source quote is verbatim in its stored snapshot" % len([f for f in got["findings"] if f["source_id"]])},
        {"id": "bound_to_article_hash", "ok": True, "enforced": True, "detail": h},
        {"id": "verdicts_agree_with_scores_and_veto", "ok": True, "enforced": True,
         "detail": "no unsupported finding sits on a dimension scored at or above %s, and every unsupported finding comes with the veto" % PREPUBLISH_PASS_MARK},
        {"id": "findings_name_the_evidence_lines", "ok": True, "enforced": True,
         "detail": "every not-supported finding on a sentence with gated_source lines in the table names at least one line id the table shows for it"},
        {"id": "evidence_table_bound_to_article_hash", "ok": bool(ev_bound), "enforced": True,
         "detail": "%s read back: articleHash %s, sha256 %s" % (ev_rel, h, ev_sha)},
        {"id": "overall_is_lowest_dimension", "ok": got["overallScore"] <= lowest, "enforced": False,
         "detail": "reviewer gave overall %s, lowest dimension %s; recorded as given, not changed" % (got["overallScore"], lowest)},
    ]
    rec = {
        "schemaVersion": 1, "writtenBy": WRITER_BY,
        "status": "dry_run_not_a_review" if dry else ("not_independent" if not independent else ("vetoed" if veto else "passed")),
        "veto": veto, "qualityReviewerVetoCleared": not veto, "reviewerVeto": got["veto"],
        "articleFile": name, "articleHash": h, "version": ver,
        "overallScore": got["overallScore"], "dimensions": dims,
        "scoreNote": "scores are the reviewer's own, recorded as given; the exporter's 9.5 rule decides publishability, not this record",
        "findings": got["findings"], "summary": got["summary"], "ignoredDimensions": got["ignoredDimensions"],
        "dimensionDefinitions": dict(PREPUBLISH_DIMENSIONS), "checks": checks,
        "evidence": {"file": ev_rel, "sha256": ev_sha, "articleHash": h, "entries": len(entries),
                     "entriesShown": len([e for e in entries if e.get("shown")]),
                     "entriesWithGatedMatch": len([e for e in entries if any(l["class"] == evidence.GATED for l in e["lines"])]),
                     "entriesNoMatch": len([e for e in entries if not e["lines"] and not e.get("common_only")])},
        "gatedSources": {"count": len(sources), "linkedInArticle": n_cited, "sourcesSha256": sbind.get("sources_sha256"),
                         "snapshotsSha256": sbind.get("snapshots_sha256")},
        "reviewer": route["provider"], "reviewerModel": route["model"], "reviewerFamily": route["family"], "reviewerRoute": route,
        "independence": {"writerFamily": r.original_writer_family()[0], "authorFamilies": sorted(r.author_families()),
                         "feedbackFamilies": sorted(feedback_families(ctx)), "reviewerFamily": route["family"], "reviewerIndependent": independent,
                         "independenceReason": "writer_family_unknown" if unknown else None},
        "reviewerIndependent": independent, "independenceReason": "writer_family_unknown" if unknown else None,
        "skipped": skipped, "createdAt": model_call.now_iso(),
    }
    rounds._jwrite(ctx, rel, rec)
    return {"model": res, "article_hash": h, "extra": {"record": rel, "overall_score": got["overallScore"], "lowest_dimension": lowest,
                                                       "veto": veto, "findings": nf, "reviewer_independent": independent}}


# ---------------------------------------------------------------- version.json and workflow.json

def _read_json(path):
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def framework_info():
    path = os.path.expanduser(os.environ.get("MEDIUM_FRAMEWORK_PATH") or FRAMEWORK_DEFAULT)
    try:
        with open(path, "rb") as fh:
            return {"path": path, "sha256": hashlib.sha256(fh.read()).hexdigest()}
    except OSError:
        return {"path": path, "sha256": None}


def writer_model(runner):
    rows = [x for x in runner.read_log() if str(x.get("stage", "")).split("_r")[0] == "write_v1" and x.get("status") in ("ok", "fallback_used") and x.get("model")]
    return rows[0]["model"] if rows else None


def subtitle_of(md):
    m = rounds._H1_RE.search(md or "")
    if not m:
        return ""
    after = md[m.end():].lstrip("\n")
    sm = re.match(r"^#{3}[ \t]+(\S.*?)\s*$", after, re.M)
    return sm.group(1) if sm else ""


def write_package_meta(ctx):
    """version.json and workflow.json for the package, rewritten before every package_gate run. Both carry writtenBy so the
    article ranking (bodies.current_article) never pins an older article file, and a package with a pinned file is still
    refused by revise()."""
    r = ctx.runner
    name, h = bodies.current_article(ctx.pkg)
    if not name:
        return
    md = bodies.read(ctx, name)
    meta = _read_json(ctx.path("sources/youtube/metadata.json"))
    pick = _read_json(ctx.path("sources/pick.json"))
    vid = meta.get("id") or pick.get("videoId") or ""
    ver = article_version(name)
    rating = _read_json(ctx.path("evals/rating-v%d.json" % ver)) if ver else {}
    fw = framework_info()
    wmodel = writer_model(r)
    title = rounds.title_of(md) or meta.get("title") or ""
    rounds_done = len(glob.glob(ctx.path("evals/revise-r*.json")))
    now = model_call.now_iso()
    version = {
        "slug": os.path.basename(ctx.pkg), "sourceYoutubeId": vid, "sourceUrl": meta.get("webpage_url") or "https://www.youtube.com/watch?v=%s" % vid,
        "title": title, "subtitle": subtitle_of(md), "articleFile": name, "articleHash": h, "version": ver,
        "status": "needs_review", "writtenBy": WRITER_BY, "framework": {"path": fw["path"], "sha256": fw["sha256"]},
        "revisionCount": rounds_done, "nextVersionRequiresApproval": True, "approvalStatus": "not_granted", "mediumMutation": False,
        "notes": ["Review copy from the article orchestrator. No publish approval; nothing was sent to Medium.",
                  "The rating record is an independent rubric score, not a publish threshold."],
    }
    workflow = {
        "schemaVersion": 2, "runId": r.run_id, "phase": "review_pending", "writtenBy": WRITER_BY, "status": "needs_review",
        "source": {"youtubeId": vid, "url": version["sourceUrl"], "title": meta.get("title"), "channel": meta.get("channel")},
        "writer": {"model": wmodel}, "framework": {"path": fw["path"], "sha256": fw["sha256"]},
        "review": {"model": rating.get("reviewerModel"), "record": "evals/rating-v%d.json" % ver if ver else None,
                   "blockers": len(rating.get("blockers") or []), "blockerMode": rating.get("blockerMode")},
        "articleVersions": [{"file": n} for n in sorted(os.listdir(ctx.pkg)) if bodies.ARTICLE_RE.match(n)],
        "approval": {"status": "not_granted"}, "mediumDraft": {"status": "not_created", "mutationAttempted": False},
        "blockers": [], "updatedAt": now,
    }
    for rel, obj in (("version.json", version), ("workflow.json", workflow)):
        tmp = ctx.path(rel + ".tmp")
        with open(tmp, "w") as fh:
            json.dump(obj, fh, indent=2)
            fh.write("\n")
        os.replace(tmp, ctx.path(rel))
