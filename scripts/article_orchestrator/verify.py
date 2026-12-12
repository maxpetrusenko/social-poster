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
    from . import bodies, model_call, rounds
except ImportError:  # pragma: no cover
    import bodies
    import model_call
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
            try:
                res = ctx.call_model("verifier", prompt, fake_text=fake_text, only=[p["name"]], skip_families=())
            except (model_call.ForbiddenCredential, model_call.IndependenceError):
                raise
            except model_call.ModelError as ex:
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
