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
except ImportError:  # pragma: no cover
    import bodies
    import hero
    import model_call

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
JUDGE_DIR = os.path.join(REPO, "scripts", "judge")
CONFIG_PATH = os.path.join(HERE, "judge_stage.json")
MAX_ROUNDS = 2
ROUND_TEMPLATE_KEY = "{r}"
# stage ids that make up one round (base ids, round 1 names)
ROUND_BASES = ("rubric_before", "feedback", "revise", "link_fix", "links_retained", "judge", "pairwise_ab", "pairwise_ba",
               "judge_round")
SCORE_ATTEMPTS = 3  # the harness retries once; DeepSeek failed quote verification twice in a row on a 35-link draft (mini, 2026-12-11)
ROUND_EXIT = "judge_round"
ROUND_ENTRY = ("rubric_before", "feedback")


class ConfigError(Exception):
    pass


class JudgeIndependenceError(model_call.IndependenceError):
    reason = "JudgeIndependenceError"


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
                  "rubrics": {"default": "rubric.v2.json"}}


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
            new["needs"] = ([prev_exit] if b in ROUND_ENTRY else [ids.get(d, d) for d in src.get("needs", [])])
            if "trigger" in new:
                new["trigger"] = ids.get(new["trigger"], new["trigger"])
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
    bodies.write(ctx, rel, json.dumps(obj, indent=2, ensure_ascii=False) + "\n")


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


def check_judge_family(authors, reviser_fam, feedback_fam, judge_fam):
    """Refuse a judge that wrote or revised the text, or shares the feedback giver's family. Uses the harness's own
    role check (arm_independence) for the reviser and feedback relations."""
    jh, _ = harness()
    if judge_fam is None:
        raise JudgeIndependenceError("judge provider reports no family")
    if judge_fam in authors:
        raise JudgeIndependenceError("judge family %s wrote or revised this text" % judge_fam)
    writer = next(iter(sorted(authors)), None)
    try:
        arm = jh.arm_independence(writer, reviser_fam or "unknown", feedback_fam or "unknown", {"judge": judge_fam},
                                  allow_degraded=True)
    except jh.RoleViolation as ex:
        raise JudgeIndependenceError(str(ex))
    if arm["cells"].get("judge") == "same_family":
        raise JudgeIndependenceError("judge family %s equals the feedback family of this round" % judge_fam)
    return arm


def judge_candidates(ctx, feedback_fam):
    """(allowed providers in role order, skipped [{provider, reason}]). Gemini first, then DeepSeek; a family that wrote
    or revised the text, the reviser's family and this round's feedback family are skipped with the reason."""
    r = ctx.runner
    allowed, skipped = [], []
    authors, rfam = r.author_families(), reviser_family(r)
    for p in model_call.role_providers(r.roles, "judge", only=ctx.provider_only, exclude=ctx.exclude):
        try:
            check_judge_family(authors, rfam, feedback_fam, p["family"])
            allowed.append(p)
        except JudgeIndependenceError as ex:
            skipped.append({"provider": p["name"], "reason": "skipped: %s" % ex})
    return allowed, skipped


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
    prompt = dh.feedback_prompt_defects(data, md, pre_review_text(ctx))
    validator = dh.make_feedback_validator_defects(md)
    wf = r.writer_family()
    rfam = reviser_family(r)
    cands = feedback_candidates(ctx, wf)
    if not cands:
        return {"ok": False, "reason": "feedback_no_enabled_provider"}

    def extra_for(a):
        fam = a.get("family")
        independent = wf is not None and fam != wf
        return {"round": n, "kind": "feedback", "writer_family": wf or "unknown", "feedback_family": fam,
                "independent": independent,
                "independence_reason": None if independent else (
                    "writer family unknown" if wf is None else "feedback family equals writer family %s" % wf)}
    ctx.row_extra = extra_for
    skipped, chosen, parsed, res = [], None, None, None
    for p in cands:
        try:
            res = ctx.call_model("feedback", prompt, fake_text=r.fake_text(ctx.sid, fake_feedback(md)), only=[p["name"]],
                                 skip_families=())
        except model_call.Timeout:
            raise
        except model_call.ModelError as ex:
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
    independent = wf is not None and res.family != wf
    rec = {"round": n, "article_file": name, "article_hash": h0, "provider": res.provider, "model": res.model,
           "family": res.family, "writer_family": wf or "unknown", "reviser_family": rfam, "independent": independent,
           "independence_reason": None if independent else (
               "writer family unknown" if wf is None else "no feedback provider of another family answered"),
           "feedback_reviser_same_family": res.family == rfam, "skipped": skipped, "defects": parsed["defects"],
           "quotes_found": parsed["quotes_found"], "taxonomy": "defects.v1"}
    _jwrite(ctx, "evals/feedback-r%d.json" % n, rec)
    return {"extra": {k: rec[k] for k in ("round", "provider", "family", "writer_family", "independent", "skipped")}}


# ---------------------------------------------------------------- revise and the links gate

def revise(ctx):
    n = round_of(ctx.stage)
    jh, _ = harness()
    name, h0 = bodies.current_article(ctx.pkg)
    if not name:
        return {"ok": False, "reason": "no_article_to_revise"}
    declared = (_jload(ctx, "version.json") or {}).get("articleFile")
    if declared:
        return {"ok": False, "reason": "revise_article_pinned_by_version_json: %s" % declared}
    fb = _jload(ctx, "evals/feedback-r%d.json" % n)
    if not fb or not fb.get("defects"):
        return {"ok": False, "reason": "no_feedback_for_revise"}
    if fb.get("article_hash") != h0:
        return {"ok": False, "reason": "feedback_is_for_another_text: feedback hash %s, article %s" % (str(fb.get("article_hash"))[:12], h0[:12])}
    md0 = bodies.read(ctx, name)
    bodies.write(ctx, snapshot_rel(n), md0)
    # the reviser is a writer-type role: it may share the original writer's family (the judge never may)
    res = ctx.call_model("reviser", jh.revise_prompt(md0, fb["defects"], pre_review_text(ctx)),
                         fake_text=ctx.runner.fake_text(ctx.sid, fake_revised(md0)), skip_families=())
    md1 = jh.clean_revision(res.text)
    if md1.strip() == md0.strip():
        return {"ok": False, "reason": "revise_unchanged: the reviser returned the article as it was"}
    if "assets/hero." in md0 and "assets/hero." not in md1:
        return {"ok": False, "reason": "revise_dropped_hero: the image line is gone from the revised text"}
    new_name = next_article_name(ctx.pkg)
    bodies.write(ctx, new_name, md1)
    _jwrite(ctx, "evals/revise-r%d.json" % n, {
        "round": n, "before_file": name, "before_sha256": h0, "after_file": new_name, "after_sha256": sha(md1),
        "provider": res.provider, "family": res.family, "snapshot": snapshot_rel(n)})
    return {"article_hash": sha(md1), "extra": {"round": n, "before_file": name, "after_file": new_name}}


def links_retained(ctx):
    """Deterministic gate: every source link of the pre-revision text is still in the revised text (harness function,
    no feedback exemption, same URL normalisation)."""
    n = round_of(ctx.stage)
    jh, _ = harness()
    before = bodies.read(ctx, snapshot_rel(n), None)
    name, h = bodies.current_article(ctx.pkg)
    if before is None or not name:
        return {"ok": False, "reason": "gate_error_no_pre_revision_text"}
    after = bodies.read(ctx, name)
    kept = jh.check_links_kept(before, after, [])
    missing = [{"url": r["url"], "anchor": r["anchor"]} for r in kept["removed"]]
    report = {"gate": "links_retained", "round": n, "ok": not missing, "articleFile": name, "articleHash": h,
              "beforeSha256": sha(before), "links_before": len(jh.extract_urls(before)), "links_after": len(jh.extract_urls(after)),
              "missing": missing, "check": "judge_harness.check_links_kept(v0, v1, defects=[])"}
    _jwrite(ctx, "evals/links-retained-r%d.json" % n, report)
    if missing:
        return {"ok": False, "reason": "gate_failed", "article_hash": h,
                "extra": {"round": n, "missing": [m["url"] for m in missing]}}
    return {"article_hash": h, "extra": {"round": n, "links": report["links_before"]}}


def link_fix(ctx):
    """The one automatic re-revise: the missing links are listed in the prompt; the article is edited in place."""
    n = round_of(ctx.stage)
    jh, _ = harness()
    rep = _jload(ctx, "evals/links-retained-r%d.json" % n) or {}
    missing = rep.get("missing") or []
    name, _ = bodies.current_article(ctx.pkg)
    before = bodies.read(ctx, snapshot_rel(n), None)
    if not missing or not name or before is None:
        return {"ok": False, "reason": "link_fix_nothing_to_fix"}
    revised = bodies.read(ctx, name)
    lines = "\n".join("- %s%s" % (m["url"], (" (anchor text: %s)" % m["anchor"]) if m.get("anchor") else "") for m in missing)
    prompt = bodies.fill(bodies.prompt_for(ctx), original=before, revised=revised, missing=lines)
    res = ctx.call_model("reviser", prompt, fake_text=ctx.runner.fake_text(ctx.sid, fake_link_fix(revised, missing)),
                         skip_families=())
    bodies.write(ctx, "evals/link-fix/r%d-before.md" % n, revised)
    bodies.write(ctx, name, jh.clean_revision(res.text))
    return {"extra": {"round": n, "restored": [m["url"] for m in missing]}}


# ---------------------------------------------------------------- judge: rubric before/after, pairwise

def _round_feedback(ctx, n):
    return _jload(ctx, "evals/feedback-r%d.json" % n)


def _feedback_family(ctx, n):
    fb = _round_feedback(ctx, n)
    if fb:
        return fb.get("family")
    return predicted_feedback_family(ctx, ctx.runner.writer_family())


def _judge_call(ctx, n, which, prompt, fake_text, candidates):
    """Try the allowed judge providers in order; return (ModelResult, skipped). Every success is re-checked against the
    family rule on the provider that actually answered."""
    r = ctx.runner
    authors, rfam = r.author_families(), reviser_family(r)
    skipped = []
    for p in candidates:
        fam_now = _feedback_family(ctx, n)

        def extra_for(a, _fam=fam_now):
            return {"round": n, "kind": "judge", "which": which, "judge_family": a.get("family"),
                    "route_kind": a.get("route_kind"), "feedback_family": _fam}
        ctx.row_extra = extra_for
        try:
            res = ctx.call_model("judge", prompt, fake_text=fake_text, only=[p["name"]], skip_families=())
        except model_call.Timeout:
            raise
        except model_call.ModelError as ex:
            skipped.append({"provider": p["name"], "reason": "%s: %s" % (ex.reason, str(ex)[:160])})
            continue
        check_judge_family(r.author_families(), rfam, _feedback_family(ctx, n), res.family)
        return res, skipped
    return None, skipped


def _pinned_candidates(ctx, n):
    """The judge chosen in rubric_before, so before, after and pairwise come from one judge. Falls back to a fresh
    plan when rubric_before did not run (soft failure)."""
    before = _jload(ctx, "evals/rubric-r%d-before.json" % n) or {}
    fam = _feedback_family(ctx, n)
    allowed, skipped = judge_candidates(ctx, fam)
    pin = (before.get("judge") or {}).get("provider")
    if pin:
        pinned = [p for p in allowed if p["name"] == pin]
        if not pinned:
            raise JudgeIndependenceError("the judge %s of this round is no longer allowed after revision" % pin)
        return pinned, skipped
    return allowed, skipped


def _rubric_for(ctx):
    jh, _ = harness()
    cfg = ctx.runner.judge_cfg
    cat = article_category(ctx)
    rel = cfg["rubrics"].get(cat) or cfg["rubrics"]["default"]
    rubric, rsha = jh.load_rubric(os.path.join(JUDGE_DIR, rel))
    return rubric, rsha, rel, cat


def _score(ctx, n, which, text, candidates):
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
        got = None
        for attempt in range(1, SCORE_ATTEMPTS + 1):
            res, sk = _judge_call(ctx, n, which, prompt, ctx.runner.fake_text(ctx.sid, fake_rubric_reply(rubric, stripped)), cands)
            skipped += sk
            if res is None:
                break
            try:
                got = validator(jh.extract_json(res.text), res.text)
                res_used = res
                cands = [p for p in cands if p["name"] == res.provider]  # stay on the judge that answered
                break
            except ValueError as ex:
                skipped.append({"provider": res.provider, "reason": "invalid_output attempt %d: %s" % (attempt, ex)})
        if got is None:
            errors += 1
        else:
            runs_ok.append(got)
    if not runs_ok:
        return None, skipped
    summ = jh.summarise_scores(runs_ok, rubric, cfg["rubric_runs"], errors)
    out = {"round": n, "which": which, "article_hash": bodies.sha256_bytes(text.encode("utf-8")), "rubric": rel,
           "rubric_sha256": rsha, "category": cat, "status": summ["status"], "runs_ok": summ["n_ok"],
           "total10": summ["total"]["median"], "categories": {k: v["median"] for k, v in summ["categories"].items()},
           "capped_by_quote_count": summ["capped_by_quote_count"], "judge": route_info(ctx.runner.roles, res_used.provider), "skipped": skipped}
    return out, skipped


def rubric_before(ctx):
    n = round_of(ctx.stage)
    name, _ = bodies.current_article(ctx.pkg)
    if not name:
        return {"ok": False, "reason": "no_article_to_score"}
    allowed, skipped = judge_candidates(ctx, _feedback_family(ctx, n))
    if not allowed:
        raise JudgeIndependenceError("no judge provider outside the writer, reviser and feedback families (skipped: %s)"
                                     % "; ".join("%s %s" % (s["provider"], s["reason"]) for s in skipped))
    out, sk = _score(ctx, n, "before", bodies.read(ctx, name), allowed)
    if out is None:
        return {"ok": False, "reason": "judge_unavailable: " + "; ".join("%s=%s" % (s["provider"], s["reason"]) for s in sk)[:300]}
    out["skipped"] = skipped + out["skipped"]
    _jwrite(ctx, "evals/rubric-r%d-before.json" % n, out)
    return {"extra": {"round": n, "total10": out["total10"], "judge": out["judge"]["provider"]}}


def judge(ctx):
    """Rubric score of the revised text (same judge, same rubric, same criterion order as rubric_before)."""
    n = round_of(ctx.stage)
    name, _ = bodies.current_article(ctx.pkg)
    cands, skipped = _pinned_candidates(ctx, n)
    if not cands:
        raise JudgeIndependenceError("no judge provider outside the writer, reviser and feedback families")
    out, sk = _score(ctx, n, "after", bodies.read(ctx, name), cands)
    if out is None:
        return {"ok": False, "reason": "judge_unavailable: " + "; ".join("%s=%s" % (s["provider"], s["reason"]) for s in sk)[:300]}
    out["skipped"] = skipped + out["skipped"]
    _jwrite(ctx, "evals/rubric-r%d-after.json" % n, out)
    return {"extra": {"round": n, "total10": out["total10"], "judge": out["judge"]["provider"]}}


def _pairwise(ctx, order):
    n = round_of(ctx.stage)
    jh, _ = harness()
    name, _ = bodies.current_article(ctx.pkg)
    before = bodies.read(ctx, snapshot_rel(n), None)
    if before is None:
        return {"ok": False, "reason": "no_pre_revision_text"}
    after = bodies.read(ctx, name)
    s0, s1 = jh.strip_format(before), jh.strip_format(after)
    a_text, b_text = (s0, s1) if order == "ab" else (s1, s0)
    fake = json.dumps({"winner": "B" if order == "ab" else "A", "reason": "dry run: the revised text is the better one"})
    cands, skipped = _pinned_candidates(ctx, n)
    if not cands:
        raise JudgeIndependenceError("no judge provider outside the writer, reviser and feedback families")
    res = None
    for attempt in (1, 2):
        res, sk = _judge_call(ctx, n, "pairwise_" + order, jh.pairwise_prompt(a_text, b_text),
                              ctx.runner.fake_text(ctx.sid, fake), cands)
        skipped += sk
        if res is None:
            return {"ok": False, "reason": "judge_unavailable: " + "; ".join("%s=%s" % (s["provider"], s["reason"]) for s in skipped)[:300]}
        try:
            parsed = jh.validate_pairwise(jh.extract_json(res.text), res.text)
            break
        except ValueError as ex:
            skipped.append({"provider": res.provider, "reason": "invalid_output attempt %d: %s" % (attempt, ex)})
            parsed = None
    if parsed is None:
        return {"ok": False, "reason": "judge_malformed: pairwise answer invalid twice"}
    _jwrite(ctx, "evals/pairwise-r%d-%s.json" % (n, order), {
        "round": n, "order": "v0=A,v1=B" if order == "ab" else "v1=A,v0=B", "winner": parsed["winner"], "reason": parsed["reason"],
        "judge": route_info(ctx.runner.roles, res.provider), "article_hash": bodies.sha256_bytes(after.encode("utf-8")),
        "skipped": skipped})
    return {"extra": {"round": n, "order": order, "winner": parsed["winner"]}}


def pairwise_ab(ctx):
    return _pairwise(ctx, "ab")


def pairwise_ba(ctx):
    return _pairwise(ctx, "ba")


def _round_cost(ctx, n):
    """Minutes, tokens, cost and providers for this round's stages, from the stage log of this run."""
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
    # cost_usd_est is what the metered route (DeepSeek, route_kind fallback) cost; subscription routes report an estimate of
    # what the tokens would cost at list price, which is not charged
    metered = sum(x.get("cost_usd_est") or 0.0 for x in rows if x.get("route_kind") == "fallback")
    unmetered = sum(x.get("cost_usd_est") or 0.0 for x in rows if x.get("route_kind") != "fallback")
    return {"minutes": round((max(ends) - min(starts)) / 60.0, 3) if starts and ends else None,
            "tokens": tok, "calls_without_usage": null_usage, "cost_usd_est": round(metered, 6),
            "cost_usd_est_subscription_routes": round(unmetered, 6),
            "providers": sorted(set(x["provider"] for x in rows if x.get("provider")))}


def judge_round(ctx):
    """Collects the round: before/after rubric scores, the order-swapped pairwise verdict, minutes, tokens, providers,
    feedback independence. Recorded in evals/ and in the stage log. It gates publishing only when
    judge_blocks_publish is true."""
    n = round_of(ctx.stage)
    jh, _ = harness()
    fb = _round_feedback(ctx, n) or {}
    b = _jload(ctx, "evals/rubric-r%d-before.json" % n)
    a = _jload(ctx, "evals/rubric-r%d-after.json" % n)
    ab = _jload(ctx, "evals/pairwise-r%d-ab.json" % n)
    ba = _jload(ctx, "evals/pairwise-r%d-ba.json" % n)
    verdict = jh.pairwise_verdict(ab and ab["winner"], ba and ba["winner"])
    name, h = bodies.current_article(ctx.pkg)
    rec = {"round": n, "article_hash": h, "article_file": name,
           "feedback": {k: fb.get(k) for k in ("provider", "model", "family", "writer_family", "independent", "independence_reason",
                                                "feedback_reviser_same_family", "skipped")},
           "judge": (a or b or {}).get("judge"),
           "rubric": {"file": (a or b or {}).get("rubric"), "sha256": (a or b or {}).get("rubric_sha256"),
                      "category": (a or b or {}).get("category"),
                      "before": b and {"total10": b["total10"], "categories": b["categories"], "status": b["status"]},
                      "after": a and {"total10": a["total10"], "categories": a["categories"], "status": a["status"]},
                      "delta_total10": round(a["total10"] - b["total10"], 3) if a and b and a["total10"] is not None and b["total10"] is not None else None},
           "pairwise": {"v0_first": ab and ab["winner"], "v1_first": ba and ba["winner"], "verdict": verdict,
                        "judge": (ab or ba or {}).get("judge")}}
    rec.update(_round_cost(ctx, n))
    cfg = ctx.runner.judge_cfg
    reasons = []
    if verdict == "v0_wins":
        reasons.append("pairwise: the pre-revision text won in both orders")
    if rec["rubric"]["delta_total10"] is not None and rec["rubric"]["delta_total10"] < 0:
        reasons.append("rubric: total10 fell by %s" % -rec["rubric"]["delta_total10"])
    if not (a and b and ab and ba):
        reasons.append("judge result incomplete")
    rec["worse_or_incomplete"] = reasons
    rec["judge_blocks_publish"] = bool(cfg["judge_blocks_publish"])
    rec["blocked"] = bool(cfg["judge_blocks_publish"] and reasons)
    _jwrite(ctx, "evals/judge-round-r%d.json" % n, rec)
    with open(ctx.path("evals/judge-rounds.jsonl"), "a") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    extra = {k: rec[k] for k in ("round", "minutes", "tokens", "cost_usd_est", "cost_usd_est_subscription_routes", "providers", "judge",
                                 "feedback", "pairwise")}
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
