"""Feedback round: feedback -> revise -> links_retained gate -> pre-review gate -> independent judge.

Stage bodies for the feedback/revise/judge slice. Prompts, validators, link retention, the rubric and the family check
are imported from scripts/judge (judge_harness, defects_harness); nothing of their logic is copied here. Model calls go
through StageCtx.call_model, so the runner's gate rule, usage logging, provider verification and redaction apply.

Stage ids of round 1 are plain (feedback, revise, ...); round 2 clones them with the suffix _r2 (expand_rounds).
"""
import copy
import hashlib
import json
import os
import re
import sys
import threading
import time
from datetime import datetime

try:
    from . import bodies, hero, model_call
    from .redact import redact
except ImportError:  # pragma: no cover
    import bodies
    import hero
    import model_call
    from redact import redact

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
JUDGE_DIR = os.path.join(REPO, "scripts", "judge")
CONFIG_PATH = os.path.join(HERE, "judge_stage.json")
MAX_ROUNDS = 2
ROUND_TEMPLATE_KEY = "{r}"
# stage ids that make up one round (base ids, round 1 names)
ROUND_BASES = ("rubric_before", "feedback", "revise", "link_fix", "links_retained", "judge", "pairwise_ab", "pairwise_ba",
               "judge_round")
SCORE_ATTEMPTS = 2  # fresh calls per rubric run; each one that fails quote verification also gets one repair call (REPAIR_RETRIES)
REPAIR_RETRIES = 1  # one repair call per rejected reply: it names the quotes that were not found and asks for exact ones
REPLY_KEEP_CHARS = 12000  # most of a rejected judge reply that goes back into its repair prompt and into evals/judge-rejected/
ROUND_EXIT = "judge_round"
ROUND_ENTRY = ("rubric_before", "feedback")
JUDGE_STAGE_BASES = ("rubric_before", "judge", "pairwise_ab", "pairwise_ba", "judge_round")
# output guard for revise and link_fix: a reply that is a fraction of the article, or has lost its H1 or most headings, is
# not an article (found on the mini: a hook's 807-character status text replaced a revised article)
MIN_REVISE_RATIO = 0.6
MIN_LINK_FIX_RATIO = 0.9
JUDGE_RETRIES = 1  # same eligible route, once, after a timeout
JUDGE_CALL_RESERVE_S = 2.0


class ConfigError(Exception):
    pass


class JudgeIndependenceError(model_call.IndependenceError):
    """No judge may be used at all: no eligible family exists, or the family rule would be broken. Config/independence
    error: always fatal, never a soft failure."""
    reason = "JudgeIndependenceError"


class JudgeOutage(model_call.ModelError):
    """Eligible judge routes exist but every one failed, timed out or was already tried. The only failure a soft stage may
    record (runner.SOFT_REASON_PREFIXES) while judge_blocks_publish is false; fatal when it is true. `extra` goes on the
    stage's log row (outcome no_verdict)."""
    reason = "judge_unavailable"
    stage_row = True

    def __init__(self, message="", extra=None):
        model_call.ModelError.__init__(self, message)
        self.extra = extra


# ---------------------------------------------------------------- harness import (the only place that touches sys.path)

_HARNESS = []
_HARNESS_LOCK = threading.Lock()


def harness():
    """(judge_harness, defects_harness), imported from scripts/judge once. Stages run in parallel threads, so the
    first import is under a lock."""
    with _HARNESS_LOCK:
        if not _HARNESS:
            if JUDGE_DIR not in sys.path:
                sys.path.insert(0, JUDGE_DIR)
            import judge_harness as jh
            import defects_harness as dh
            _HARNESS.extend([jh, dh])
    return _HARNESS[0], _HARNESS[1]


# ---------------------------------------------------------------- config and graph

DEFAULT_CONFIG = {"feedback_rounds": 1, "judge_blocks_publish": False, "rubric_runs": 1, "seed": "judge-stage-v1",
                  "rubrics": {"default": "rubric.v2.json"}, "writer_family": None}


def load_config(src=None):
    """src: None (judge_stage.json next to this file), a path, or a dict. Validated; unknown keys are an error."""
    if src is None:
        cfg = dict(DEFAULT_CONFIG)
        try:
            with open(CONFIG_PATH) as fh:
                cfg.update(json.load(fh))
        except OSError:
            pass
    elif isinstance(src, dict):
        cfg = dict(DEFAULT_CONFIG)
        cfg.update(src)
    else:
        try:
            with open(src) as fh:
                cfg = dict(DEFAULT_CONFIG)
                cfg.update(json.load(fh))
        except (OSError, ValueError) as ex:
            raise ConfigError("judge config %s unreadable: %s" % (src, ex))
    cfg = {k: v for k, v in cfg.items() if not k.startswith("_")}
    extra = set(cfg) - set(DEFAULT_CONFIG)
    if extra:
        raise ConfigError("unknown judge config keys: %s" % ", ".join(sorted(extra)))
    n = cfg["feedback_rounds"]
    if not isinstance(n, int) or isinstance(n, bool) or n < 1 or n > MAX_ROUNDS:
        raise ConfigError("feedback_rounds must be 1..%d" % MAX_ROUNDS)
    if not isinstance(cfg["judge_blocks_publish"], bool):
        raise ConfigError("judge_blocks_publish must be true or false")
    runs = cfg["rubric_runs"]
    if not isinstance(runs, int) or isinstance(runs, bool) or runs < 1 or runs > 5:
        raise ConfigError("rubric_runs must be 1..5")
    if not isinstance(cfg["rubrics"], dict) or "default" not in cfg["rubrics"]:
        raise ConfigError("rubrics must be an object with a default entry")
    wf = cfg["writer_family"]
    if wf is not None and (not isinstance(wf, str) or not wf.strip()):
        raise ConfigError("writer_family must be null or a family name (only for a package written outside the orchestrator)")
    return cfg


def sfx(n):
    return "" if n == 1 else "_r%d" % n


def _sub(value, n):
    if isinstance(value, str):
        return value.replace(ROUND_TEMPLATE_KEY, str(n))
    if isinstance(value, list):
        return [_sub(v, n) for v in value]
    return value


def expand_rounds(graph, rounds):
    """Return a copy of the graph with the round-1 group templated ({r} -> 1) and, for rounds 2, the group cloned as
    <id>_r2. A round's entry stages (rubric_before, feedback) wait for the previous round's judge_round; verify_score
    waits for the last one. Graphs without round stages come back unchanged."""
    stages = graph.get("stages", {})
    if not any(b in stages for b in ROUND_BASES):
        return graph
    g = copy.deepcopy(graph)
    st = g["stages"]
    group = [b for b in ROUND_BASES if b in st]
    for sid in group:
        st[sid] = {k: _sub(v, 1) for k, v in st[sid].items()}
        st[sid]["round"] = 1
    last = ROUND_EXIT if ROUND_EXIT in st else None
    for n in range(2, rounds + 1):
        ids = {b: b + sfx(n) for b in group}
        prev_exit = ROUND_EXIT + sfx(n - 1)
        for b in group:
            src = copy.deepcopy(graph["stages"][b])
            new = {k: _sub(v, n) for k, v in src.items()}
            new["round"] = n
            new["body"] = b
            new["needs"] = ([prev_exit] + [ids["feedback"] for d in src.get("needs", []) if d == "feedback" and "feedback" in ids]
                            if b in ROUND_ENTRY else [ids.get(d, d) for d in src.get("needs", [])])
            if "trigger" in new:
                new["trigger"] = ids.get(new["trigger"], new["trigger"])
            if "cap_since" in new:
                new["cap_since"] = ids.get(new["cap_since"], new["cap_since"])
            if "regate" in new:
                rg = new["regate"] if isinstance(new["regate"], list) else [new["regate"]]
                new["regate"] = [ids.get(x, x) for x in rg]
            st[ids[b]] = new
        last = ids.get(ROUND_EXIT, last)
    if last and "verify_score" in st:
        st["verify_score"]["needs"] = [last]
    return g


def round_ids(stages, n):
    return [b + sfx(n) for b in ROUND_BASES if b + sfx(n) in stages]


# ---------------------------------------------------------------- small helpers

def round_of(stage):
    return int(stage.get("round", 1))


def _jload(ctx, rel, default=None):
    try:
        with open(ctx.path(rel)) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def _jwrite(ctx, rel, obj):
    if getattr(ctx.runner, "dry_run", False) is True and isinstance(obj, dict):
        obj = dict(obj, dryRun=True)  # marked, so a real run never reuses a fake result
    bodies.write(ctx, rel, json.dumps(obj, indent=2, ensure_ascii=False) + "\n")


def _remove(ctx, rel):
    """A stage deletes its own output before it works, so a file of an earlier run can never stand for this one."""
    try:
        os.remove(ctx.path(rel))
    except OSError:
        pass


def sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def snapshot_rel(n):
    return "evals/rounds/r%d-before.md" % n


def reviser_family(runner):
    ps = model_call.role_providers(runner.roles, "reviser")
    return ps[0]["family"] if ps else None


def pre_review_text(ctx):
    rep = _jload(ctx, "evals/pre-review-gate.json") or {}
    bad = [c for c in rep.get("checks", []) if not c.get("ok")]
    if not rep:
        return "(no pre-review gate report on disk)"
    if not bad:
        return "pre-review gate: all %d checks passed on this draft." % len(rep.get("checks", []))
    return "pre-review gate failures:\n" + "\n".join("- %s: %s" % (c.get("id"), c.get("detail")) for c in bad)


def next_article_name(pkg):
    top = 0
    for n in os.listdir(pkg):
        m = bodies.ARTICLE_RE.match(n)
        if m:
            top = max(top, int(m.group(2)))
    return "article-v%d.md" % (top + 1)


def article_category(ctx):
    """category: line of brief.yaml (the strategy brief), else 'default'."""
    m = re.search(r"^category:\s*['\"]?([A-Za-z0-9 _-]+?)['\"]?\s*$", bodies.read(ctx, "brief.yaml"), re.M)
    return m.group(1).strip().lower().replace(" ", "-") if m else "default"


def _ts(value):
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=None).timestamp()
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- family planning (feedback and judge)

def feedback_candidates(ctx, writer_family):
    """Enabled feedback providers, ones of another family than the writer first, then the rest (flagged not independent)."""
    cands = model_call.role_providers(ctx.runner.roles, "feedback", only=ctx.provider_only, exclude=ctx.exclude)
    indep = [p for p in cands if writer_family is None or p["family"] != writer_family]
    return indep + [p for p in cands if p not in indep]


def predicted_feedback_family(ctx, writer_family):
    c = feedback_candidates(ctx, writer_family)
    return c[0]["family"] if c else None


_UNSET = object()


def check_judge_family(authors, reviser_fam, feedback_fam, judge_fam, writer=_UNSET):
    """Refuse a judge that wrote or revised the text, or shares the feedback giver's family. Uses the harness's own
    role check (arm_independence) for the reviser and feedback relations. writer = the family that wrote the draft
    (None = unknown); left out, it is taken from `authors` as the older callers did."""
    jh, _ = harness()
    if judge_fam is None:
        raise JudgeIndependenceError("judge provider reports no family")
    if judge_fam in authors:
        raise JudgeIndependenceError("judge family %s wrote or revised this text" % judge_fam)
    if writer is _UNSET:
        writer = next(iter(sorted(authors)), None)
    try:
        arm = jh.arm_independence(writer, reviser_fam or "unknown", feedback_fam or "unknown", {"judge": judge_fam},
                                  allow_degraded=True)
    except jh.RoleViolation as ex:
        raise JudgeIndependenceError(str(ex))
    if arm["cells"].get("judge") == "same_family":
        raise JudgeIndependenceError("judge family %s equals the feedback family of this round" % judge_fam)
    return arm


def possible_feedback_families(ctx):
    """Families of every enabled provider of the feedback role: what the feedback giver of this round may turn out to be."""
    return sorted({p["family"] for p in model_call.role_providers(ctx.runner.roles, "feedback")})


def _file_sha(path):
    try:
        with open(path, "rb") as fh:
            return hashlib.sha256(fh.read()).hexdigest()
    except OSError:
        return None


def round_feedback_families(ctx, n):
    """(families the judge must differ from, mode).

    A stage that waits for feedback (every stage after revise; rubric_before when the graph says needs: [feedback]) reads
    the COMPLETED feedback record of this round, and only one bound to the text it was written for. rubric_before in
    its default parallel position cannot know the feedback family, so it must be independent of every family a feedback
    provider of the role chain may have (mode any_possible): its route is then safe whichever provider answers."""
    base = ctx.stage.get("body", ctx.sid)
    fb_id = "feedback" + sfx(n)
    if base == "rubric_before" and fb_id not in ctx.stage.get("needs", []):
        return possible_feedback_families(ctx), "any_possible"
    if base == "rubric_before":
        _, expected = bodies.current_article(ctx.pkg)
    else:
        expected = (_jload(ctx, "evals/revise-r%d.json" % n) or {}).get("before_sha256")
    fb = _round_feedback(ctx, n)
    if not fb or not expected or fb.get("article_hash") != expected or not fb.get("family"):
        raise JudgeIndependenceError("the feedback record of round %d is missing or belongs to another text: the judge cannot "
                                     "be chosen independent of the feedback family" % n)
    return [fb["family"]], "completed"


class JudgePlan(object):
    def __init__(self, allowed_all, now, skipped, fb_fams, fb_mode, writer, writer_source):
        self.all = allowed_all  # family-eligible routes, ignoring what this attempt already tried
        self.now = now  # of those, the ones this attempt may still use
        self.skipped = skipped
        self.fb_fams = fb_fams
        self.fb_mode = fb_mode
        self.writer = writer
        self.writer_source = writer_source

    def independence(self, judge_family):
        """(independent of the writer, reason). Unknown writer family never counts as independent."""
        if self.writer is None:
            return False, "writer_family_unknown"
        if judge_family == self.writer:
            return False, "judge family equals writer family %s" % self.writer
        return True, None


def judge_plan(ctx, n):
    """Eligible judge routes for this stage, Gemini first, then DeepSeek.

    Two different failures. No route whose family may judge (it wrote or revised the text, is the reviser's family or a
    feedback family of this round) is a config/independence error: JudgeIndependenceError, fatal in every mode. Eligible
    routes that this attempt cannot use (already tried, excluded by a runner fallback) are an outage, which the caller
    raises as JudgeOutage after recording no_verdict. An unknown writer family fails closed when judge_blocks_publish is
    true; otherwise it is recorded (independent false, writer_family_unknown)."""
    r = ctx.runner
    wfam, wsrc = r.original_writer_family()
    if wfam is None and r.judge_cfg["judge_blocks_publish"]:
        raise JudgeIndependenceError("writer_family_unknown: judge_blocks_publish is true and the family that wrote this "
                                     "package is not in its stage log (set judge config writer_family for a package written "
                                     "outside the orchestrator)")
    fb_fams, mode = round_feedback_families(ctx, n)
    authors, rfam = r.author_families(), reviser_family(r)
    allowed_all, skipped = [], []
    for p in model_call.role_providers(r.roles, "judge"):  # deliberately no only/exclude: eligibility is not outage state
        try:
            for f in fb_fams:
                check_judge_family(authors, rfam, f, p["family"], writer=wfam)
            allowed_all.append(p)
        except JudgeIndependenceError as ex:
            skipped.append({"provider": p["name"], "reason": "skipped: %s" % ex})
    if not allowed_all:
        raise JudgeIndependenceError("no judge family is eligible outside the writer, reviser and feedback families (%s) "
                                     "(skipped: %s)" % (",".join(fb_fams) or "none",
                                                        "; ".join("%s %s" % (x["provider"], x["reason"]) for x in skipped)))
    now = [p for p in allowed_all if (ctx.provider_only is None or p["name"] in ctx.provider_only) and p["name"] not in ctx.exclude]
    return JudgePlan(allowed_all, now, skipped, fb_fams, mode, wfam, wsrc)


def route_info(roles, name):
    p = roles["providers"][name]
    return {"provider": name, "model": p.get("model"), "family": p.get("family"), "billing": p.get("billing"),
            "route_kind": "fallback" if p.get("billing") == "api_backup" else "primary"}


# ---------------------------------------------------------------- fake replies (dry run only)

def fake_feedback(md):
    body = [l for l in md.splitlines() if l.strip() and not l.lstrip().startswith(("#", "!", "*", "_"))]
    quote = " ".join((body[0] if body else md).split()[:12])
    return json.dumps({"defects": [{"rank": 1, "criterion": "padding", "quote": quote,
                                    "fix": "Cut the filler and say the concrete thing."}]})


def fake_revised(md):
    return md.rstrip() + "\n\nOne claim in the draft now carries its source.\n"


def fake_link_fix(md, missing):
    return md.rstrip() + "\n\nSources: " + " ".join("[%s](%s)" % (m.get("anchor") or "source", m["url"]) for m in missing) + "\n"


def fake_rubric_reply(rubric, stripped, score=2):
    """A reply the harness validator accepts: every criterion scored `score` with enough distinct verbatim quotes."""
    jh, _ = harness()
    words = stripped.split()
    out = {}
    for c in jh.flat_criteria(rubric):
        n2, n1 = jh.criterion_counts(c)
        need = n2 if score == 2 else n1
        quotes = []
        for i in range(max(need, 1)):
            start = (i * 31) % max(1, len(words) - 12)
            quotes.append(" ".join(words[start:start + 12]))
        out[c["id"]] = {"score": score, "quotes": quotes}
    return json.dumps({"criteria": out})


# ---------------------------------------------------------------- title lock
#
# The article title (the H1) is fixed after strategy_brief: the hero title card is rendered from it, and revise() refuses a
# result whose H1 changed. Feedback must therefore not ask for a title change. The prompt says so, and code drops any
# feedback item that targets the title or the H1 before it can reach the reviser (the guard in validate_article_output
# stays as the second line). Dropped items are logged as dropped_title_items. A repo choice the owner can change.

TITLE_LOCK_FEEDBACK = ("SCOPE: the article title (the H1 line) is fixed and out of scope. Do not list a defect about the title or "
                       "the H1, do not quote it, and do not suggest changing it. The subtitle and every other line are in scope.\n\n")
TITLE_LOCK_REVISE = ("SCOPE: keep the H1 title line exactly as it is, character for character. Any defect that would change it "
                     "has already been removed. Keep the hero image line (`![...](assets/hero...)`) exactly as it is too: the alt "
                     "text is the caption the hero gate checks.\n\n")
_HERO_LINE_RE = re.compile(r"^!\[[^\]]*\]\(assets/hero\.[^)]*\)[ \t]*$", re.M)


def restore_hero_line(before, after):
    """(text, restored). The hero image line of the draft (its alt text is the caption the hero gate reads) is put back when the
    reviser rewrote it: a mechanical copy of the line the gated draft had, not a text change."""
    old, new = _HERO_LINE_RE.search(before or ""), _HERO_LINE_RE.search(after or "")
    if not old or not new or old.group(0) == new.group(0):
        return after, False
    return after[:new.start()] + old.group(0) + after[new.end():], True


def title_of(md):
    m = _H1_RE.search(md or "")
    return m.group(1) if m else None


def targets_title(defect, md):
    """True when the defect's quote is the H1 title (or part of it, or contains it): the quote sits on the H1 line and
    nowhere else in the text. A quote that also appears in the body, or in the subtitle, is not a title item."""
    jh, _ = harness()
    title = title_of(md)
    q = jh.norm_for_quote(str(defect.get("quote") or "")).strip(" .…")
    if not title or not q:
        return False
    t = jh.norm_for_quote(title)
    if q not in t and t not in q:
        return False
    body = "\n".join(l for l in md.splitlines() if not (_H1_RE.match(l) and jh.norm_for_quote(l) == t))
    return q not in jh.norm_for_quote(body)


def drop_title_items(defects, md):
    """(kept defects renumbered from 1, dropped items). Deterministic, on the structured feedback."""
    kept, dropped = [], []
    for d in defects or []:
        (dropped if targets_title(d, md) else kept).append(d)
    kept = [dict(d, rank=i) for i, d in enumerate(kept, start=1)]
    return kept, [{"rank": d.get("rank"), "criterion": d.get("criterion"), "quote": d.get("quote"), "reason": "targets_title_h1"}
                  for d in dropped]


# ---------------------------------------------------------------- feedback

def feedback(ctx):
    n = round_of(ctx.stage)
    jh, dh = harness()
    r = ctx.runner
    name, h0 = bodies.current_article(ctx.pkg)
    if not name:
        return {"ok": False, "reason": "no_article_for_feedback"}
    md = bodies.read(ctx, name)
    data, _ = dh.load_defects()
    prompt = TITLE_LOCK_FEEDBACK + dh.feedback_prompt_defects(data, md, pre_review_text(ctx))
    validator = dh.make_feedback_validator_defects(md)
    wf = r.writer_family()
    rfam = reviser_family(r)
    _remove(ctx, "evals/feedback-r%d.json" % n)
    cands = feedback_candidates(ctx, wf)
    if not cands:
        return {"ok": False, "reason": "feedback_no_enabled_provider"}

    def extra_for(a):
        fam = a.get("family")
        independent = wf is not None and fam != wf
        return {"round": n, "kind": "feedback", "writer_family": wf or "unknown", "feedback_family": fam,
                "reviser_family": rfam, "feedback_reviser_same_family": fam == rfam, "independent": independent,
                "independence_reason": None if independent else (
                    "writer_family_unknown" if wf is None else "feedback family equals writer family %s" % wf)}
    ctx.row_extra = extra_for
    skipped, chosen, parsed, res = [], None, None, None
    for p in cands:
        if model_call.skip_for_gateway(ctx, p):
            skipped.append({"provider": p["name"], "reason": "skipped: hermes gateway unreachable on route %s" % ctx.gateway_down_by})
            continue
        try:
            res = ctx.call_model("feedback", prompt, fake_text=r.fake_text(ctx.sid, fake_feedback(md)), only=[p["name"]],
                                 skip_families=())
        except model_call.Timeout:
            raise
        except (model_call.ForbiddenCredential, model_call.IndependenceError):
            raise  # never a "skipped provider": the run must stop
        except model_call.ModelError as ex:
            model_call.note_gateway_down(ctx, ex, p)
            skipped.append({"provider": p["name"], "reason": "%s: %s" % (ex.reason, str(ex)[:160])})
            continue
        try:
            parsed = validator(jh.extract_json(res.text), res.text)
        except ValueError as ex:
            skipped.append({"provider": p["name"], "reason": "invalid_output: %s" % ex})
            parsed = None
            continue
        chosen = p
        break
    if chosen is None:
        reasons = "; ".join("%s=%s" % (s["provider"], s["reason"]) for s in skipped)
        return {"ok": False, "reason": "feedback_unavailable: " + reasons[:300]}
    kept, dropped_title = drop_title_items(parsed["defects"], md)
    if not kept:
        return {"ok": False, "reason": "feedback_only_title_items: every defect targeted the locked title",
                "extra": {"round": n, "dropped_title_items": dropped_title}}
    parsed = dict(parsed, defects=kept, quotes_found=sum(1 for d in kept if d.get("quote_found")), n=len(kept))
    independent = wf is not None and res.family != wf
    rec = {"round": n, "article_file": name, "article_hash": h0, "provider": res.provider, "model": res.model,
           "family": res.family, "writer_family": wf or "unknown", "reviser_family": rfam, "independent": independent,
           "independence_reason": None if independent else (
               "writer_family_unknown" if wf is None else "no feedback provider of another family answered"),
           "feedback_reviser_same_family": res.family == rfam, "skipped": skipped, "defects": parsed["defects"],
           "quotes_found": parsed["quotes_found"], "taxonomy": "defects.v1", "dropped_title_items": dropped_title}
    _jwrite(ctx, "evals/feedback-r%d.json" % n, rec)
    extra = {k: rec[k] for k in ("round", "provider", "family", "writer_family", "independent", "independence_reason",
                                 "feedback_reviser_same_family", "skipped")}
    extra["dropped_title_items"] = dropped_title
    return {"extra": extra}


# ---------------------------------------------------------------- revise and the links gate

_H1_RE = re.compile(r"^#[ \t]+(\S.*?)\s*$", re.M)
_HEADING_RE = re.compile(r"^#{1,6}[ \t]+\S", re.M)
SOURCE_LIST_FILES = ("brief.yaml", "claim-ledger.yaml", "sources/claim-ledger.yaml", "sources/source-manifest.yaml",
                     "sources/metadata.json", "sources/video-metadata.json", "sources/description.md")
_URL_IN_FILE = re.compile(r"https?://[^\s<>\"'`\[\]\\]+")


def link_allowlist(pkg):
    """(allowed URLs, strict). With a gated sources file: its accepted entries plus the video page (research.allowed_source_urls,
    bound to the gate), strict = True. A package without one (older package, revision-only graph): the old broad list
    (legacy_source_urls), strict = False. The rejected list, research notes, brief.yaml and claim-ledger.yaml are never
    sources of a package that has a sources file."""
    if bodies.research_mod.sources_file_exists(pkg):
        return bodies.research_mod.allowed_source_urls(pkg), True
    return legacy_source_urls(pkg), False


def legacy_source_urls(pkg):
    """URLs the package itself lists as sources (brief, claim ledger, source manifest, video metadata and description,
    research notes and batches), normalised. Only for packages that have no gated sources file."""
    jh, _ = harness()
    paths = [os.path.join(pkg, rel) for rel in SOURCE_LIST_FILES]
    for sub in ("research",):
        d = os.path.join(pkg, sub)
        if os.path.isdir(d):
            paths += [os.path.join(d, n) for n in sorted(os.listdir(d))]
    urls = set()
    for pth in paths:
        try:
            if os.path.getsize(pth) > 2000000:
                continue
            with open(pth, errors="replace") as fh:
                for m in _URL_IN_FILE.finditer(fh.read()):
                    urls.add(jh.norm_link_url(m.group(0).rstrip(").")))
        except OSError:
            continue
    return sorted(urls)


def validate_article_output(src, out, min_ratio):
    """None when `out` can stand for the article `src`, else the reason (logged as invalid_model_output). A model result
    must be at least min_ratio of the input's length, keep the H1 title and keep at least half of the headings. This does
    not depend on how the model was called (--setting-sources) so a hook text or a refusal cannot become the article."""
    n_src, n_out = len(src.strip()), len(out.strip())
    if n_out < min_ratio * n_src:
        return "result has %d chars, the article it replaces %d (minimum %d%%)" % (n_out, n_src, int(min_ratio * 100))
    h_src, h_out = _H1_RE.search(src), _H1_RE.search(out)
    if h_src and not h_out:
        return "result has no H1 title (the article's is: %s)" % h_src.group(1)[:80]
    if h_src and h_out and h_src.group(1) != h_out.group(1):
        return "result changed the H1 title (%s -> %s)" % (h_src.group(1)[:60], h_out.group(1)[:60])
    k_src, k_out = len(_HEADING_RE.findall(src)), len(_HEADING_RE.findall(out))
    if k_src >= 2 and k_out * 2 < k_src:
        return "result keeps %d of the article's %d headings" % (k_out, k_src)
    return None


def revise(ctx):
    n = round_of(ctx.stage)
    jh, _ = harness()
    name, h0 = bodies.current_article(ctx.pkg)
    if not name:
        return {"ok": False, "reason": "no_article_to_revise"}
    ver = _jload(ctx, "version.json") or {}
    declared = ver.get("articleFile") if not bodies.owns_version_json(ctx.pkg) else None  # not the one this run wrote
    if declared:
        return {"ok": False, "reason": "revise_article_pinned_by_version_json: %s" % declared}
    fb = _jload(ctx, "evals/feedback-r%d.json" % n)
    if not fb or not fb.get("defects"):
        return {"ok": False, "reason": "no_feedback_for_revise"}
    if fb.get("article_hash") != h0:
        return {"ok": False, "reason": "feedback_is_for_another_text: feedback hash %s, article %s" % (str(fb.get("article_hash"))[:12], h0[:12])}
    md0 = bodies.read(ctx, name)
    defects, dropped_title = drop_title_items(fb["defects"], md0)  # idempotent: also covers a feedback record written elsewhere
    if not defects:
        return {"ok": False, "reason": "revise_only_title_items: every defect targeted the locked title",
                "extra": {"round": n, "dropped_title_items": dropped_title}}
    bodies.write(ctx, snapshot_rel(n), md0)
    # the reviser is a writer-type role: it may share the original writer's family (the judge never may)
    res = ctx.call_model("reviser", TITLE_LOCK_REVISE + jh.revise_prompt(md0, defects, pre_review_text(ctx)),
                         fake_text=ctx.runner.fake_text(ctx.sid, fake_revised(md0)), skip_families=())
    md1 = jh.clean_revision(res.text)
    bad = validate_article_output(md0, md1, MIN_REVISE_RATIO)
    if bad:
        return {"ok": False, "reason": "invalid_model_output: revise: " + bad,
                "extra": {"round": n, "provider": res.provider, "family": res.family, "chars": len(md1.strip())}}
    if md1.strip() == md0.strip():
        return {"ok": False, "reason": "revise_unchanged: the reviser returned the article as it was"}
    if "assets/hero." in md0 and "assets/hero." not in md1:
        return {"ok": False, "reason": "revise_dropped_hero: the image line is gone from the revised text"}
    md1, hero_restored = restore_hero_line(md0, md1)
    # links the reviser added are judged by the links_retained gate that follows (strict against the gated sources), whose
    # link_fix repair removes them; nothing here writes them anywhere a gated stage reads before that gate ran
    new_name = next_article_name(ctx.pkg)
    bodies.write(ctx, new_name, md1)
    _jwrite(ctx, "evals/revise-r%d.json" % n, {
        "round": n, "before_file": name, "before_sha256": h0, "after_file": new_name, "after_sha256": sha(md1),
        "provider": res.provider, "family": res.family, "snapshot": snapshot_rel(n), "dropped_title_items": dropped_title,
        "hero_line_restored": hero_restored})
    return {"article_hash": sha(md1), "extra": {"round": n, "before_file": name, "after_file": new_name,
                                                "dropped_title_items": dropped_title, "hero_line_restored": hero_restored}}


def links_retained(ctx):
    """Deterministic gate on the links a reader sees (judge_harness.check_links_retained, no feedback exemption).

    Fails when a link of the pre-revision text is not visible in the revised text (removed, moved into an HTML comment,
    a code fence or inline code, changed in path/query/fragment case, or turned from a markdown link into a bare URL),
    and when the revision shows a link that the pre-revision text did not and the package does not list as a source
    (added_links: a reviser must not invent sources). The old judge_harness.check_links_kept is unchanged for old run data."""
    n = round_of(ctx.stage)
    jh, _ = harness()
    before = bodies.read(ctx, snapshot_rel(n), None)
    name, h = bodies.current_article(ctx.pkg)
    if before is None or not name:
        return {"ok": False, "reason": "gate_error_no_pre_revision_text"}
    after = bodies.read(ctx, name)
    allowed, strict = link_allowlist(ctx.pkg)
    res = jh.check_links_retained(before, after, allowed)
    missing, added = res["missing"], list(res["added"])
    if strict:  # nothing is exempt because the earlier text showed it: every link of the revised text must be a gated source
        seen = {a["url"] for a in added}
        added += [a for a in jh.check_links_retained("", after, allowed)["added"] if a["url"] not in seen]
    ok = not missing and not added
    report = {"gate": "links_retained", "round": n, "ok": ok, "articleFile": name, "articleHash": h,
              "beforeSha256": sha(before), "links_before": res["before"], "links_after": res["after"],
              "missing": missing, "added_links": added,
              "check": "judge_harness.check_links_retained(v0, v1, package source list): reader-visible links only"}
    _jwrite(ctx, "evals/links-retained-r%d.json" % n, report)
    if not ok:
        return {"ok": False, "reason": "gate_failed", "article_hash": h,
                "extra": {"round": n, "missing": [m["url"] for m in missing], "added_links": [a["url"] for a in added]}}
    return {"article_hash": h, "extra": {"round": n, "links": report["links_before"]}}


def link_fix(ctx):
    """The one automatic re-revise: missing links are put back and invented links taken out; the article is edited in place."""
    n = round_of(ctx.stage)
    jh, _ = harness()
    rep = _jload(ctx, "evals/links-retained-r%d.json" % n) or {}
    missing = rep.get("missing") or []
    added = rep.get("added_links") or []
    name, _ = bodies.current_article(ctx.pkg)
    before = bodies.read(ctx, snapshot_rel(n), None)
    if not (missing or added) or not name or before is None:
        return {"ok": False, "reason": "link_fix_nothing_to_fix"}
    revised = bodies.read(ctx, name)
    lines = "\n".join("- %s%s [%s]" % (m["url"], (" (anchor text: %s)" % m["anchor"]) if m.get("anchor") else "", m.get("reason") or "removed")
                      for m in missing) or "(none)"
    extra_lines = "\n".join("- %s" % a["url"] for a in added) or "(none)"
    prompt = bodies.fill(bodies.prompt_for(ctx), original=before, revised=revised, missing=lines, added=extra_lines)
    res = ctx.call_model("reviser", prompt, fake_text=ctx.runner.fake_text(ctx.sid, fake_link_fix(revised, missing)),
                         skip_families=())
    fixed = jh.clean_revision(res.text)
    bad = validate_article_output(revised, fixed, MIN_LINK_FIX_RATIO)
    if bad:
        return {"ok": False, "reason": "invalid_model_output: link_fix: " + bad,
                "extra": {"round": n, "provider": res.provider, "family": res.family, "chars": len(fixed.strip())}}
    # a link this fix leaves or adds is judged by the links_retained gate that regates the repaired text (strict against the
    # gated sources); a second failure there stops the run needs_human
    bodies.write(ctx, "evals/link-fix/r%d-before.md" % n, revised)
    bodies.write(ctx, name, fixed)
    return {"extra": {"round": n, "restored": [m["url"] for m in missing], "removed_added": [a["url"] for a in added]}}


# ---------------------------------------------------------------- judge: rubric before/after, pairwise
#
# Every judge artifact (rubric before, rubric after, pairwise, the round summary) carries a binding: the round number and
# the sha256 of the pre-revision text (evals/rounds/r<N>-before.md) and, for everything scored after the revision, of the
# revised text. judge_round and the pin lookup accept an artifact only when its binding equals the texts on disk now;
# anything else is ignored. A stage deletes its own output first and, when its judge route is out, writes a no_verdict
# artifact (with the reason) instead of leaving an older file standing.

def _round_feedback(ctx, n):
    return _jload(ctx, "evals/feedback-r%d.json" % n)


def make_binding(n, before_text, after_text=None):
    return {"round": n, "before_sha256": sha(before_text) if before_text is not None else None,
            "after_sha256": sha(after_text) if after_text is not None else None}


def expected_binding(ctx, n):
    """What a valid artifact of round n must be bound to, from the files on disk now."""
    snap = bodies.read(ctx, snapshot_rel(n), None)
    name, _ = bodies.current_article(ctx.pkg)
    return make_binding(n, snap, bodies.read(ctx, name) if name else None)


def load_bound(ctx, rel, exp, need_after):
    """(artifact, None) when the file is bound to the texts of `exp`; else (None, why). A recorded no_verdict is returned
    as (None, "no_verdict: <reason>") so the round summary can say why."""
    obj = _jload(ctx, rel)
    if not isinstance(obj, dict):
        return None, "no artifact"
    b = obj.get("binding") or {}
    if exp["before_sha256"] is None:
        return None, "no pre-revision text"
    if b.get("round") != exp["round"] or b.get("before_sha256") != exp["before_sha256"] \
            or (need_after and (exp["after_sha256"] is None or b.get("after_sha256") != exp["after_sha256"])):
        return None, "ignored: artifact is bound to other texts (round %s, before %s, after %s)" % (
            b.get("round"), str(b.get("before_sha256"))[:8], str(b.get("after_sha256"))[:8])
    if obj.get("no_verdict"):
        return None, "no_verdict: %s" % obj.get("reason")
    return obj, None


def judge_text_hashes(pkg, sid, stage):
    """Texts a judge-stage result belongs to, for the stage's resume input hash. rubric_before scores the text that is
    on disk when it runs, which after its round's revise is the snapshot."""
    n = round_of(stage)
    name, h = bodies.current_article(pkg)
    snap = _file_sha(os.path.join(pkg, snapshot_rel(n)))
    if stage.get("body", sid) == "rubric_before":
        try:
            with open(os.path.join(pkg, "evals", "revise-r%d.json" % n)) as fh:
                rev = json.load(fh)
        except (OSError, ValueError):
            rev = None
        if rev and name and snap and rev.get("after_file") == name:
            return {"before": snap}
        return {"before": h}
    return {"before": snap, "after": h}


def _outage(ctx, rel, n, which, binding, message, skipped, plan=None):
    """No judge result: write the no_verdict artifact (so no older file stands in) and raise the typed, soft outage."""
    extra = {"round": n, "outcome": "no_verdict", "which": which, "kind": "judge_outage", "reason": message[:300],
             "routes": [{"provider": x["provider"], "reason": x["reason"][:120]} for x in skipped][:8]}
    _jwrite(ctx, rel, {"round": n, "which": which, "no_verdict": True, "reason": message[:600], "binding": binding,
                       "routes": skipped, "eligible": [p["name"] for p in plan.all] if plan else None})
    raise JudgeOutage(message[:300], extra=extra)


def _judge_call(ctx, n, which, prompt, fake_text, candidates, plan):
    """Try the allowed judge providers in order; return (ModelResult, skipped), (None, skipped) when every eligible route
    failed or timed out. A timeout retries the same route once (JUDGE_RETRIES) before it counts as down. The family rule
    is re-checked on the provider that actually answered. ForbiddenCredential and IndependenceError are never swallowed."""
    r = ctx.runner
    rfam = reviser_family(r)
    skipped = []

    def extra_for(a):
        indep, why = plan.independence(a.get("family"))
        return {"round": n, "kind": "judge", "which": which, "judge_family": a.get("family"), "route_kind": a.get("route_kind"),
                "feedback_family": plan.fb_fams[0] if len(plan.fb_fams) == 1 else None, "feedback_families": plan.fb_fams,
                "feedback_mode": plan.fb_mode, "writer_family": plan.writer or "unknown", "independent": indep,
                "independence_reason": why}
    ctx.row_extra = extra_for
    for i, p in enumerate(candidates):
        if model_call.skip_for_gateway(ctx, p):
            skipped.append({"provider": p["name"], "reason": "skipped: hermes gateway unreachable on route %s" % ctx.gateway_down_by})
            continue
        start = time.monotonic()
        reserve = min(JUDGE_CALL_RESERVE_S, 0.1 * max(0.0, ctx.deadline - start))
        slice_end = start + max(0.0, ctx.deadline - reserve - start) / (len(candidates) - i)
        for attempt in range(1, JUDGE_RETRIES + 2):
            t = time.monotonic()
            until = t + max(0.0, slice_end - t) / (JUDGE_RETRIES + 2 - attempt)
            try:
                res = ctx.call_model("judge", prompt, fake_text=fake_text, only=[p["name"]], skip_families=(), until=until)
            except model_call.Timeout as ex:
                skipped.append({"provider": p["name"], "reason": "Timeout: attempt %d of %d%s" % (
                    attempt, JUDGE_RETRIES + 1, "" if attempt <= JUDGE_RETRIES else ", route treated as down")})
                continue
            except (model_call.ForbiddenCredential, model_call.IndependenceError):
                raise
            except model_call.ModelError as ex:
                model_call.note_gateway_down(ctx, ex, p)
                skipped.append({"provider": p["name"], "reason": "%s: %s" % (ex.reason, str(ex)[:160])})
                break
            wfam, _ = r.original_writer_family()
            for f in plan.fb_fams:
                check_judge_family(r.author_families(), rfam, f, res.family, writer=wfam)
            return res, skipped
    return None, skipped


def _pinned_candidates(ctx, n, plan, exp):
    """The judge chosen in rubric_before (only a before-score bound to this round's pre-revision text counts), so before,
    after and pairwise come from one judge. Without a valid one, the plan's routes in order."""
    before, _ = load_bound(ctx, "evals/rubric-r%d-before.json" % n, exp, need_after=False)
    pin = ((before or {}).get("judge") or {}).get("provider")
    if pin:
        if pin not in [p["name"] for p in plan.all]:
            raise JudgeIndependenceError("the judge %s of this round is no longer allowed after revision" % pin)
        return [p for p in plan.now if p["name"] == pin]
    return list(plan.now)


def _rubric_for(ctx):
    jh, _ = harness()
    cfg = ctx.runner.judge_cfg
    cat = article_category(ctx)
    rel = cfg["rubrics"].get(cat) or cfg["rubrics"]["default"]
    rubric, rsha = jh.load_rubric(os.path.join(JUDGE_DIR, rel))
    return rubric, rsha, rel, cat


def repair_prompt(prompt, reply, bad):
    """The original scoring prompt plus the rejected reply and the quotes that were not found in the article."""
    lines = "\n".join('- %s: "%s"' % (cid, str(q)[:240].replace("\n", " ")) for cid, q in bad[:12])
    return (prompt + "\n\nYOUR PREVIOUS REPLY WAS REJECTED. These quotes were not found verbatim in the article text above:\n"
            + lines + "\n\nPrevious reply:\n" + (reply or "")[:REPLY_KEEP_CHARS] + "\n\n"
            "Return the complete JSON object again. Every quote must be copied exactly, character for character, from the article "
            "text between <<<ARTICLE and ARTICLE>>>: no ellipsis, no added or changed words, no comment or explanation inside a "
            "quote. If a criterion has no passage that qualifies, quote the passage closest to where the element should be and "
            "score it 0. Put anything else you want to say outside the quotes lists.\n")


def save_rejected(ctx, n, which, tag, reply, why):
    """Keep a rejected judge reply (redacted) so the cause of a rejection can be read afterwards."""
    rel = "evals/judge-rejected/r%d-%s-%s.txt" % (n, which, tag)
    bodies.write(ctx, rel, "rejected: %s\n\n%s\n" % (why, redact((reply or "")[:REPLY_KEEP_CHARS * 2])))
    return rel


def scored_reply(ctx, n, which, tag, prompt, validator, fake_text, call, skipped, repair_fn=None):
    """One reply that the validator accepts, or None. A reply with quotes that are not in the text gets REPAIR_RETRIES repair
    calls (repair_prompt: the quotes that failed, the exact-copy rule); an invalid reply of another kind, or a quote that is
    still not found after the repair, is recorded in `skipped` and no score is taken from it. call(prompt, fake_text) ->
    (ModelResult or None, skipped list). Returns (validated result, ModelResult, route_down): (None, None, False) for a reply
    that stayed invalid, (None, None, True) when no route answered."""
    jh, _ = harness()
    res, sk = call(prompt, fake_text)
    skipped += sk
    if res is None:
        return None, None, True
    for repair in range(REPAIR_RETRIES + 1):
        try:
            return validator(jh.extract_json(res.text), res.text), res, False
        except jh.QuoteError as ex:
            saved = save_rejected(ctx, n, which, "%s-%d" % (tag, repair), res.text, str(ex))
            skipped.append({"provider": res.provider, "reason": "invalid_output %s: %s [%s]" % (
                tag if not repair else tag + " repair", ex, saved)})
            if repair >= REPAIR_RETRIES:
                return None, None, False
            res, sk = call((repair_fn or repair_prompt)(prompt, res.text, ex.bad), fake_text)
            skipped += sk
            if res is None:
                return None, None, True
        except ValueError as ex:
            saved = save_rejected(ctx, n, which, "%s-%d" % (tag, repair), res.text, str(ex))
            skipped.append({"provider": res.provider, "reason": "invalid_output %s: %s [%s]" % (tag, ex, saved)})
            return None, None, False
    return None, None, False


def _score(ctx, n, which, text, candidates, plan, call=None, tag_prefix=""):
    jh, _ = harness()
    rubric, rsha, rel, cat = _rubric_for(ctx)
    cfg = ctx.runner.judge_cfg
    stripped = jh.strip_format(text)
    ids = [c["id"] for c in jh.flat_criteria(rubric)]
    validator = jh.make_score_validator(rubric, stripped)
    draft = os.path.basename(ctx.pkg)
    runs_ok, errors, skipped, res_used = [], 0, [], None
    cands = list(candidates)
    for run in range(1, cfg["rubric_runs"] + 1):
        order = jh.seeded_order(ids, jh.score_order_seed(cfg["seed"], draft, run))
        prompt = jh.score_prompt(rubric, order, stripped)
        fake = ctx.runner.fake_text(ctx.sid, fake_rubric_reply(rubric, stripped))
        got = None
        for attempt in range(1, SCORE_ATTEMPTS + 1):
            def default_call(pr, ft, _c=None):
                return _judge_call(ctx, n, which, pr, ft, cands, plan)
            got, res, down = scored_reply(ctx, n, which, "%sa%d" % (tag_prefix, attempt), prompt, validator, fake,
                                          call or default_call, skipped)
            if got is not None:
                res_used = res
                cands = [p for p in cands if p["name"] == res.provider]  # stay on the judge that answered
                break
            if down:
                break
        if got is None:
            errors += 1
        else:
            runs_ok.append(got)
    if not runs_ok:
        return None, skipped
    summ = jh.summarise_scores(runs_ok, rubric, cfg["rubric_runs"], errors)
    indep, why = plan.independence(res_used.family)
    out = {"round": n, "which": which, "article_hash": bodies.sha256_bytes(text.encode("utf-8")), "rubric": rel,
           "rubric_sha256": rsha, "category": cat, "status": summ["status"], "runs_ok": summ["n_ok"],
           "total10": summ["total"]["median"], "categories": {k: v["median"] for k, v in summ["categories"].items()},
           "capped_by_quote_count": summ["capped_by_quote_count"], "judge": route_info(ctx.runner.roles, res_used.provider),
           "independent": indep, "independence_reason": why, "skipped": skipped}
    return out, skipped


def _failure_text(sk):
    return "; ".join("%s=%s" % (s["provider"], s["reason"]) for s in sk)


def rubric_before(ctx):
    n = round_of(ctx.stage)
    rel = "evals/rubric-r%d-before.json" % n
    _remove(ctx, rel)
    name, _ = bodies.current_article(ctx.pkg)
    if not name:
        return {"ok": False, "reason": "no_article_to_score"}
    text = bodies.read(ctx, name)
    binding = make_binding(n, text)
    plan = judge_plan(ctx, n)
    if not plan.now:
        _outage(ctx, rel, n, "before", binding, "eligible judge routes %s were already tried or excluded in this stage"
                % ",".join(p["name"] for p in plan.all), plan.skipped, plan)
    out, sk = _score(ctx, n, "before", text, plan.now, plan)
    if out is None:
        _outage(ctx, rel, n, "before", binding, "eligible judge routes failed: " + _failure_text(sk), plan.skipped + sk, plan)
    out["skipped"] = plan.skipped + out["skipped"]
    out["binding"] = binding
    _jwrite(ctx, rel, out)
    return {"extra": {"round": n, "total10": out["total10"], "judge": out["judge"]["provider"],
                      "feedback_mode": plan.fb_mode, "independent": out["independent"]}}


def judge(ctx):
    """Rubric score of the revised text (same judge, same rubric, same criterion order as rubric_before)."""
    n = round_of(ctx.stage)
    rel = "evals/rubric-r%d-after.json" % n
    _remove(ctx, rel)
    name, _ = bodies.current_article(ctx.pkg)
    exp = expected_binding(ctx, n)
    if not name or exp["before_sha256"] is None:
        return {"ok": False, "reason": "no_pre_revision_text"}
    text = bodies.read(ctx, name)
    plan = judge_plan(ctx, n)
    cands = _pinned_candidates(ctx, n, plan, exp)
    if not cands:
        _outage(ctx, rel, n, "after", exp, "the judge of this round is not usable in this stage (already tried or excluded)",
                plan.skipped, plan)
    out, sk = _score(ctx, n, "after", text, cands, plan)
    if out is None:
        _outage(ctx, rel, n, "after", exp, "eligible judge routes failed: " + _failure_text(sk), plan.skipped + sk, plan)
    out["skipped"] = plan.skipped + out["skipped"]
    out["binding"] = exp
    _jwrite(ctx, rel, out)
    return {"extra": {"round": n, "total10": out["total10"], "judge": out["judge"]["provider"], "independent": out["independent"]}}


def _pairwise(ctx, order):
    n = round_of(ctx.stage)
    jh, _ = harness()
    rel = "evals/pairwise-r%d-%s.json" % (n, order)
    _remove(ctx, rel)
    name, _ = bodies.current_article(ctx.pkg)
    before = bodies.read(ctx, snapshot_rel(n), None)
    if before is None or not name:
        return {"ok": False, "reason": "no_pre_revision_text"}
    after = bodies.read(ctx, name)
    exp = expected_binding(ctx, n)
    s0, s1 = jh.strip_format(before), jh.strip_format(after)
    a_text, b_text = (s0, s1) if order == "ab" else (s1, s0)
    fake = json.dumps({"winner": "B" if order == "ab" else "A", "reason": "dry run: the revised text is the better one"})
    plan = judge_plan(ctx, n)
    cands = _pinned_candidates(ctx, n, plan, exp)
    skipped = list(plan.skipped)
    if not cands:
        _outage(ctx, rel, n, "pairwise_" + order, exp, "the judge of this round is not usable in this stage (already tried or excluded)",
                skipped, plan)
    parsed, res = None, None
    for attempt in (1, 2):
        res, sk = _judge_call(ctx, n, "pairwise_" + order, jh.pairwise_prompt(a_text, b_text), ctx.runner.fake_text(ctx.sid, fake),
                              cands, plan)
        skipped += sk
        if res is None:
            _outage(ctx, rel, n, "pairwise_" + order, exp, "eligible judge routes failed: " + _failure_text(skipped), skipped, plan)
        try:
            parsed = jh.validate_pairwise(jh.extract_json(res.text), res.text)
            break
        except ValueError as ex:
            skipped.append({"provider": res.provider, "reason": "invalid_output attempt %d: %s" % (attempt, ex)})
            parsed = None
    if parsed is None:
        _outage(ctx, rel, n, "pairwise_" + order, exp, "judge answered with unusable output twice: " + _failure_text(skipped), skipped, plan)
    indep, why = plan.independence(res.family)
    _jwrite(ctx, rel, {
        "round": n, "order": "v0=A,v1=B" if order == "ab" else "v1=A,v0=B", "winner": parsed["winner"], "reason": parsed["reason"],
        "judge": route_info(ctx.runner.roles, res.provider), "independent": indep, "independence_reason": why,
        "article_hash": bodies.sha256_bytes(after.encode("utf-8")), "binding": exp, "skipped": skipped})
    return {"extra": {"round": n, "order": order, "winner": parsed["winner"], "independent": indep}}


def pairwise_ab(ctx):
    return _pairwise(ctx, "ab")


def pairwise_ba(ctx):
    return _pairwise(ctx, "ba")


def _round_cost(ctx, n):
    """Minutes, tokens, billed cost and providers for this round's stages, from the stage log of this run."""
    r = ctx.runner
    ids = set(round_ids(r.stages, n))
    rows = [x for x in r.read_log() if x.get("stage") in ids and x.get("run_id") == r.run_id]
    starts = [t for t in (_ts(x.get("start")) for x in rows) if t is not None]
    ends = [t for t in (_ts(x.get("end")) for x in rows) if t is not None]
    tok = {"input": 0, "output": 0, "cache_read": 0, "cache_creation": 0}
    null_usage = 0
    for x in rows:
        u = x.get("usage")
        if isinstance(u, dict):
            for k in tok:
                tok[k] += u.get(k) or 0
        elif x.get("provider"):
            null_usage += 1

    def billed(x):
        # same rule as the stage log's cost_usd_billed: only the metered route (api_backup, route_kind fallback) is charged
        if "cost_usd_billed" in x:
            return x.get("cost_usd_billed") or 0.0
        return (x.get("cost_usd_est") or 0.0) if x.get("route_kind") == "fallback" else 0.0
    metered = sum(billed(x) for x in rows)
    notional = sum(x.get("cost_usd_est") or 0.0 for x in rows if x.get("route_kind") != "fallback")
    return {"minutes": round((max(ends) - min(starts)) / 60.0, 3) if starts and ends else None,
            "tokens": tok, "calls_without_usage": null_usage, "cost_usd_est": round(metered, 6), "cost_usd_billed": round(metered, 6),
            "cost_usd_est_subscription_routes": round(notional, 6), "cost_usd_notional_subscription": round(notional, 6),
            "providers": sorted(set(x["provider"] for x in rows if x.get("provider")))}


def pairwise_detail(ab, ba, verdict):
    """Why the verdict is what it is: v1_wins, v0_wins, tie, position_disagreement (the two orders pick different texts),
    one_order_tie (one order tied, the other picked a text), or no_verdict."""
    if ab is None or ba is None:
        return "no_verdict"
    if verdict != "inconclusive":
        return verdict
    pick1 = {"A": "v0", "B": "v1", "tie": "tie"}[ab["winner"]]
    pick2 = {"A": "v1", "B": "v0", "tie": "tie"}[ba["winner"]]
    return "position_disagreement" if {pick1, pick2} == {"v0", "v1"} else "one_order_tie"


# With judge_blocks_publish true each of these outcomes has one defined result (README table); false records them only.
PAIRWISE_BLOCKING = {
    "v1_wins": None,
    "v0_wins": "pairwise: the pre-revision text won in both orders",
    "tie": "pairwise: tie in both orders, the revision was not shown to be better",
    "position_disagreement": "pairwise: the two orders pick different texts (position disagreement)",
    "one_order_tie": "pairwise: one order tied and the other picked a text (inconclusive)",
    "no_verdict": "pairwise: no verdict (judge outage)",
}


def judge_round(ctx):
    """Collects the round: before/after rubric scores, the order-swapped pairwise verdict, minutes, tokens, providers,
    feedback and judge independence. Only artifacts bound to this round's texts are read; anything else is reported as
    no_verdict with the reason. Recorded in evals/ and in the stage log. It gates publishing only when
    judge_blocks_publish is true."""
    n = round_of(ctx.stage)
    jh, _ = harness()
    rel = "evals/judge-round-r%d.json" % n
    _remove(ctx, rel)
    fb = _round_feedback(ctx, n) or {}
    exp = expected_binding(ctx, n)
    b, why_b = load_bound(ctx, "evals/rubric-r%d-before.json" % n, exp, need_after=False)
    a, why_a = load_bound(ctx, "evals/rubric-r%d-after.json" % n, exp, need_after=True)
    ab, why_ab = load_bound(ctx, "evals/pairwise-r%d-ab.json" % n, exp, need_after=True)
    ba, why_ba = load_bound(ctx, "evals/pairwise-r%d-ba.json" % n, exp, need_after=True)
    verdict = jh.pairwise_verdict(ab and ab["winner"], ba and ba["winner"]) if ab and ba else "no_verdict"
    detail = pairwise_detail(ab, ba, verdict)
    name, h = bodies.current_article(ctx.pkg)
    cfg = ctx.runner.judge_cfg
    wfam, wsrc = ctx.runner.original_writer_family()
    judge_info = (a or b or ab or ba or {}).get("judge")
    if wfam is None:
        indep, indep_why = False, "writer_family_unknown"
    elif judge_info and judge_info.get("family") in ctx.runner.author_families():
        indep, indep_why = False, "judge family wrote or revised this text"
    else:
        indep, indep_why = judge_info is not None, None if judge_info else "no judge answered"
    rec = {"round": n, "article_hash": h, "article_file": name, "binding": exp,
           "feedback": {k: fb.get(k) for k in ("provider", "model", "family", "writer_family", "independent", "independence_reason",
                                                "feedback_reviser_same_family", "skipped")},
           "judge": judge_info, "writer_family": wfam or "unknown", "writer_family_source": wsrc,
           "judge_independent_of_writer": indep, "judge_independence_reason": indep_why,
           "rubric": {"file": (a or b or {}).get("rubric"), "sha256": (a or b or {}).get("rubric_sha256"),
                      "category": (a or b or {}).get("category"),
                      "before": b and {"total10": b["total10"], "categories": b["categories"], "status": b["status"]},
                      "after": a and {"total10": a["total10"], "categories": a["categories"], "status": a["status"]},
                      "before_no_verdict": None if b else why_b, "after_no_verdict": None if a else why_a,
                      "delta_total10": round(a["total10"] - b["total10"], 3) if a and b and a["total10"] is not None and b["total10"] is not None else None},
           "pairwise": {"v0_first": ab and ab["winner"], "v1_first": ba and ba["winner"], "verdict": verdict, "detail": detail,
                        "no_verdict_reasons": {k: v for k, v in (("ab", None if ab else why_ab), ("ba", None if ba else why_ba)) if v},
                        "judge": (ab or ba or {}).get("judge")}}
    rec.update(_round_cost(ctx, n))
    reasons = []
    if PAIRWISE_BLOCKING.get(detail):
        reasons.append(PAIRWISE_BLOCKING[detail])
    if rec["rubric"]["delta_total10"] is not None and rec["rubric"]["delta_total10"] < 0:
        reasons.append("rubric: total10 fell by %s" % -rec["rubric"]["delta_total10"])
    if not (a and b and ab and ba):
        reasons.append("judge result incomplete")
    rec["worse_or_incomplete"] = reasons
    # an unknown writer family fails closed before any judge call when judge_blocks_publish is true (judge_plan); when it is
    # false the round runs and says so here
    rec["warnings"] = ["judge independence from the writer unverified: writer_family_unknown"] if indep_why == "writer_family_unknown" else []
    rec["judge_blocks_publish"] = bool(cfg["judge_blocks_publish"])
    rec["blocked"] = bool(cfg["judge_blocks_publish"] and reasons)
    _jwrite(ctx, rel, rec)
    with open(ctx.path("evals/judge-rounds.jsonl"), "a") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    extra = {k: rec[k] for k in ("round", "minutes", "tokens", "cost_usd_est", "cost_usd_billed", "cost_usd_est_subscription_routes",
                                 "cost_usd_notional_subscription", "providers", "judge", "feedback", "pairwise",
                                 "judge_independent_of_writer", "judge_independence_reason")}
    extra["rubric"] = {"before": rec["rubric"]["before"] and rec["rubric"]["before"]["total10"],
                       "after": rec["rubric"]["after"] and rec["rubric"]["after"]["total10"],
                       "delta_total10": rec["rubric"]["delta_total10"]}
    extra["blocked"] = rec["blocked"]
    if rec["blocked"]:
        return {"ok": False, "reason": "judge_blocks_publish: " + "; ".join(reasons), "extra": extra}
    return {"extra": extra}


BODIES = {"feedback": feedback, "revise": revise, "links_retained": links_retained, "link_fix": link_fix,
          "rubric_before": rubric_before, "judge": judge, "pairwise_ab": pairwise_ab, "pairwise_ba": pairwise_ba,
          "judge_round": judge_round}
