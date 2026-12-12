"""Stage runner for the personal Medium article create path.

Runs the stages declared in stages.json in parallel groups (a thread pool over stages whose dependencies are
done), kills the whole process group of a stage on timeout, then applies on_timeout. Writes
<package>/evals/stage-log.jsonl (one row per attempt) and refuses to start a judge, taste or verifier model
stage until the newest pre_review_gate row for the current article hash is ok. That rule lives in the runner
(execute_stage and StageCtx.call_model), not in the graph, so a hand-edited graph cannot remove it.
"""
import argparse
import concurrent.futures as cf
import copy
import glob
import hashlib
import json
import os
import sys
import tempfile
import threading
import time
import traceback
import uuid

import re

try:
    from . import bodies, evidence, hero, intake, model_call, procutil, research, rounds, tools
    from .redact import redact, redact_obj
except ImportError:  # pragma: no cover
    import bodies
    import evidence
    import hero
    import intake
    import model_call
    import procutil
    import research
    import rounds
    import tools
    from redact import redact, redact_obj

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
# Default-deny: every model stage and every model call is gated unless it is on this allowlist of stages that
# run before any review (writer role only). Unknown stage ids and unknown roles are therefore gated.
# link_fix repairs the text of a revision whose links gate failed (its own pre-review regate comes after it), like gate_fix.
PRE_GATE_STAGE_IDS = ("strategy_brief", "write_v1", "gate_fix", "hero_brief", "intake", "research", "link_fix", "link_fix_r2")
PRE_GATE_ROLES = ("writer", "reviser")
CODE_STAGE_ENV = ("ARTICLE_WORKSPACE_DIR", "PLAYLIST_PRIORITY_FILE", "YOUTUBE_MEDIUM_PLAYLIST_URL",
                  "MEDIUM_V6_VERIFIER", "MEDIUM_FRAMEWORK_PATH")
ARTICLE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
VIDEO_ID_RE = intake.VIDEO_ID_RE  # strict: 11 characters of [A-Za-z0-9_-], nothing else reaches a command line
STAGE_GRACE_S = 2.0  # a body that ignores the deadline is abandoned this long after it
GATE_STAGE = "pre_review_gate"
HERO_GATE_STAGE = "hero_gate"
LINKS_STAGE = "links_retained"
INTAKE_STAGE = "intake"
RESEARCH_GATE_STAGE = "research_gate"
# Gated stages that run on a text no revision has produced yet, or that repair a failed links gate: they are the only
# gated stages that may start without an ok links_retained row for the current article hash.
PRE_LINKS_STAGE_IDS = ("rubric_before", "feedback", "revise", "link_fix", "link_fix_r2")
# The only failure reasons of a soft (measurement) stage that may be recorded instead of stopping the run while
# judge_blocks_publish is false: a typed judge-route outage (rounds.JudgeOutage: every eligible route failed or timed
# out). Everything else stays fatal: code errors ("exception: ..."), missing outputs, a refused gate, a failed
# deterministic gate, IndependenceError/JudgeIndependenceError, ForbiddenCredential.
SOFT_REASON_PREFIXES = ("judge_unavailable",)
GATE_FIX_CAP = 2
FRESH_PASSES = GATE_FIX_CAP + 1  # a repair inside the loop can make an earlier gate stale again; bounded by the repair cap
KINDS = ("code", "model")
STATUSES = ("ok", "failed", "timeout", "skipped_resume", "fallback_used")


class GraphError(Exception):
    pass


class GateRefused(Exception):
    reason = "review_blocked_by_gate"


# ---------------------------------------------------------------- graph

def load_graph(path=None):
    with open(path or os.path.join(HERE, "stages.json")) as fh:
        return json.load(fh)


def _regates(s):
    """regate is one stage id or a list of ids, run in order after the stage succeeds."""
    rg = s.get("regate")
    if rg is None:
        return []
    return [rg] if isinstance(rg, str) else list(rg)


def validate_graph(graph, roles=None):
    """Hard errors: unknown dependency, cycle, missing timeout, bad kind or role, bad fallback."""
    stages = graph.get("stages")
    if not isinstance(stages, dict) or not stages:
        raise GraphError("graph has no stages")
    for sid, s in stages.items():
        t = s.get("timeout_s")
        if not isinstance(t, (int, float)) or isinstance(t, bool) or t <= 0:
            raise GraphError("stage %s: missing or invalid timeout_s" % sid)
        if s.get("kind") not in KINDS:
            raise GraphError("stage %s: kind must be one of %s" % (sid, KINDS))
        for d in s.get("needs", []):
            if d not in stages:
                raise GraphError("stage %s: unknown dependency %s" % (sid, d))
            if d == sid:
                raise GraphError("stage %s depends on itself" % sid)
        if s["kind"] == "model":
            role = s.get("role")
            if not role:
                raise GraphError("stage %s: model stage needs a role" % sid)
            if roles is not None and role not in roles["roles"]:
                raise GraphError("stage %s: unknown role %s" % (sid, role))
        if not isinstance(s.get("outputs", []), list):
            raise GraphError("stage %s: outputs must be a list" % sid)
        ot = s.get("on_timeout", "fail")
        if ot not in ("fallback", "fail"):
            raise GraphError("stage %s: on_timeout must be fallback or fail" % sid)
        fb = s.get("fallback")
        if ot == "fallback" and not fb:
            raise GraphError("stage %s: on_timeout fallback needs a fallback" % sid)
        if isinstance(fb, str) and (fb not in stages or fb == sid):
            raise GraphError("stage %s: fallback stage %s unknown" % (sid, fb))
        if isinstance(fb, list) and roles is not None:
            for p in fb:
                if p not in roles["providers"]:
                    raise GraphError("stage %s: fallback provider %s not in roles.json" % (sid, p))
        if s.get("trigger") is not None and s["trigger"] not in stages:
            raise GraphError("stage %s: trigger %s unknown" % (sid, s["trigger"]))
        for g in _regates(s):
            if g not in stages:
                raise GraphError("stage %s: regate %s unknown" % (sid, g))
        mr = s.get("max_runs", GATE_FIX_CAP)
        if not isinstance(mr, int) or mr < 1 or mr > GATE_FIX_CAP:
            raise GraphError("stage %s: max_runs must be 1..%d" % (sid, GATE_FIX_CAP))
    # regate chains: a stage that (through other stages) regates itself would recurse for ever
    def regate_walk(sid, path):
        for g in _regates(stages[sid]):
            if g in path:
                raise GraphError("graph has a regate cycle: %s" % " -> ".join(path + [g]))
            regate_walk(g, path + [g])
    for sid in stages:
        regate_walk(sid, [sid])
    # cycle check (Kahn)
    indeg = {sid: len(s.get("needs", [])) for sid, s in stages.items()}
    queue = [sid for sid, n in indeg.items() if n == 0]
    seen = 0
    while queue:
        cur = queue.pop()
        seen += 1
        for sid, s in stages.items():
            if cur in s.get("needs", []):
                indeg[sid] -= 1
                if indeg[sid] == 0:
                    queue.append(sid)
    if seen != len(stages):
        raise GraphError("graph has a cycle among: %s" % ", ".join(sorted(s for s, n in indeg.items() if n > 0)))
    return True


# ---------------------------------------------------------------- context

class StageCtx(object):
    def __init__(self, runner, sid, stage, deadline, invocation, provider_only=None, exclude=(), after_fallback=False):
        self.runner = runner
        self.sid = sid
        self.stage = stage
        self.deadline = deadline
        self.invocation = invocation
        self.provider_only = provider_only
        self.exclude = tuple(exclude)
        self.after_fallback = after_fallback
        self.pkg = runner.pkg
        self.rows = []  # statuses of rows written by this attempt
        self.tried = []  # providers tried
        self.gateway_down_by = None  # provider whose Hermes calls ended hermes_gateway_unreachable_* in this stage
        self.row_extra = None  # dict, or callable(attempt row) -> dict, merged into the "extra" of every row a model call logs

    def path(self, rel):
        return os.path.join(self.pkg, rel)

    def run(self, argv, input_text=None, cwd=None, env=None):
        return procutil.run_group(argv, self.deadline - time.monotonic(), input_text=input_text,
                                  env=env if env is not None else self.runner.child_env(self.stage), cwd=cwd)

    def call_model(self, role, prompt, fake_text=None, only=None, skip_families=None, until=None):
        """One model call through the role chain. only = provider names to use (intersected with the stage's own
        timeout-fallback list); skip_families overrides the default "never the family that wrote the text" skip, for
        stages that do their own, stricter family planning (feedback, judge). until = a time.monotonic() value that caps
        this one call below the stage deadline (a judge call keeps time for one retry of the same route)."""
        r = self.runner
        r.assert_inputs_ready(self.sid)  # no model call before the intake gate and the research_sources gate are ok
        if r.call_is_gated(self.sid, role):
            r.assert_review_allowed(self.sid)
        skip = ()
        if skip_families is not None:
            skip = tuple(skip_families)
        elif role not in PRE_GATE_ROLES and not r.degraded:
            skip = tuple(sorted(r.author_families()))  # every family that wrote or revised this text, not only the last
        eff_only = self.provider_only
        if only is not None:
            eff_only = [n for n in only if self.provider_only is None or n in self.provider_only]
        candidates = model_call.role_providers(r.roles, role, only=eff_only, exclude=self.exclude)
        if skip and not [p for p in candidates if p.get("family") not in skip] and not r.dry_run:
            raise model_call.IndependenceError("every %s provider shares the writer family %s" % (role, skip[0]))

        def on_attempt(a):
            self.tried.append(a["provider"])
            self.rows.append(a["status"])
            r.log_attempt(self, a)

        deadline = self.deadline if until is None else min(self.deadline, until)
        res = model_call.call_role(r.roles, role, prompt, deadline, on_attempt=on_attempt,
                                   only=eff_only, exclude=self.exclude, skip_families=skip,
                                   fake=r.dry_run, fake_text=fake_text, after_fallback=self.after_fallback,
                                   gateway_ctx=self)
        need = int(self.stage.get("min_chars", 0) or 0)
        if need and len((res.text or "").strip()) < need:
            raise model_call.Malformed("output has %d chars, stage %s needs at least %d"
                                       % (len((res.text or "").strip()), self.sid, need), res.provider)
        return res


# ---------------------------------------------------------------- runner

class Runner(object):
    def __init__(self, package_dir, graph=None, roles=None, dry_run=False, resume=False, only=None,
                 shadow=False, shadow_preview=False, with_preview=False, allow_degraded=False, repo_root=None, fake_texts=None,
                 max_workers=8, extra_inputs=None, body_overrides=None, hero_config=None, hero_adapters=None,
                 judge_config=None, research_config=None, research_adapters=None, intake_config=None, intake_run=None,
                 clock=None, video_id=None, site_root=None, tools_config=None):
        if video_id is not None and not (isinstance(video_id, str) and VIDEO_ID_RE.match(video_id)):
            raise GraphError("video id %r must match %s" % (str(video_id)[:20], VIDEO_ID_RE.pattern))
        if shadow_preview and not shadow:
            # a shadow preview skips the exporter's rating checks: it can only ever run in a shadow package, never a live one
            raise GraphError("shadow_preview_needs_shadow_root: --shadow (allow-low-rating preview) requires --shadow-root; it cannot "
                             "run on the live article workspace")
        self.video_id = video_id  # None = the picker's default (next video of the playlist)
        self.site_root = site_root  # None = the preview builds into <package>/preview-site
        self.tools_config = tools_config
        tools.configure(tools_config)  # process-wide: procutil gives every child the configured and fallback tool dirs
        self.pkg = os.path.abspath(package_dir)
        self.judge_cfg = rounds.load_config(judge_config)
        self.graph = rounds.expand_rounds(graph if graph is not None else load_graph(), self.judge_cfg["feedback_rounds"])
        self.roles = roles if roles is not None else model_call.load_roles()
        model_call.validate_roles(self.roles)
        validate_graph(self.graph, self.roles)
        self.stages = self.graph["stages"]
        if not dry_run and "preflight" not in self.stages:
            # a real run always checks the host first: a graph file cannot remove the stage
            self.stages["preflight"] = copy.deepcopy(load_graph()["stages"]["preflight"])
        self.dry_run = dry_run
        self.resume = resume
        self.only = only
        self.shadow = shadow
        self.shadow_preview = bool(shadow_preview)  # --shadow: the only mode that may build a preview with --allow-low-rating
        self.preflight_note = None
        self.not_publishable = None
        self.with_preview = with_preview
        self.allow_degraded = allow_degraded
        self.repo_root = repo_root or REPO
        self.fake_texts = fake_texts or {}
        self.max_workers = max_workers
        self.extra_inputs = extra_inputs or {}
        self.body_overrides = body_overrides or {}
        self.hero_config = hero_config
        self._hero_adapters = hero_adapters
        self.research_config = research_config
        self._research_adapters = research_adapters
        self.intake_config = intake_config
        self.intake_run = intake_run  # test double for the yt-dlp / vtt2md process runner
        self.clock = clock or time.monotonic  # the research chain's budget clock (a fake clock in tests)
        self.degraded = False
        self.independence = None
        self.run_id = uuid.uuid4().hex[:12]
        self.lock = threading.RLock()
        self.fresh_lock = threading.RLock()  # one stage at a time brings the text-bound gates up to date
        self.log_path = os.path.join(self.pkg, "evals", "stage-log.jsonl")
        self.needs_human = None
        self.soft_failures = {}
        self.results = {}
        self.repair_for = {}
        for sid, s in self.stages.items():
            if s.get("trigger"):
                self.repair_for[s["trigger"]] = sid
        if only and only not in self.stages:
            raise GraphError("--only: unknown stage %s" % only)

    def child_env(self, stage):
        """Allowlisted env for code stages: PATH, HOME, LANG, TMPDIR, the variables the stage scripts read
        (CODE_STAGE_ENV) and the stage's own allow_env. Never the rest of the parent environment."""
        names = list(model_call.BASE_ENV) + list(CODE_STAGE_ENV) + list(stage.get("allow_env") or [])
        return {k: os.environ[k] for k in names if k in os.environ and k not in model_call.FORBIDDEN_ENV}

    # ----- log
    def read_log(self):
        rows = []
        try:
            with open(self.log_path) as fh:
                for line in fh:
                    line = line.strip()
                    if line:
                        try:
                            rows.append(json.loads(line))
                        except ValueError:
                            pass
        except OSError:
            pass
        return rows

    def article_hash(self):
        return bodies.current_article(self.pkg)[1]

    def _append(self, row):
        with self.lock:
            os.makedirs(os.path.dirname(self.log_path), exist_ok=True)
            with open(self.log_path, "a") as fh:
                fh.write(json.dumps(row, sort_keys=False) + "\n")
                fh.flush()

    def _next_invocation(self, sid):
        with self.lock:
            mx = 0
            for r in self.read_log():
                if r.get("stage") == sid and isinstance(r.get("invocation"), int):
                    mx = max(mx, r["invocation"])
            return mx + 1

    def _attempt_no(self, key):
        with self.lock:
            self._attempts = getattr(self, "_attempts", {})
            self._attempts[key] = self._attempts.get(key, 0) + 1
            return self._attempts[key]

    def _stderr_path(self, sid, invocation, attempt, text):
        if not text or not text.strip():
            return None
        rel = os.path.join("evals", "stderr", "%s-%d-%d.txt" % (sid, invocation, attempt))
        p = os.path.join(self.pkg, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as fh:
            fh.write(redact(text)[-4000:])
        return rel

    def log_row(self, sid, invocation, **f):
        attempt = self._attempt_no((sid, invocation))
        row = {"run_id": self.run_id, "stage": sid, "invocation": invocation, "attempt": attempt,
               "start": f.get("start"), "end": f.get("end"), "seconds": f.get("seconds"),
               "status": f["status"], "provider": f.get("provider"), "model": f.get("model"),
               "family": f.get("family"), "billing": f.get("billing"), "usage": f.get("usage"),
               "usage_reason": f.get("usage_reason"),
               "requested_provider": f.get("requested_provider"), "requested_model": f.get("requested_model"),
               "reported_provider": f.get("reported_provider"), "reported_model": f.get("reported_model"),
               "provider_verified": f.get("provider_verified"),
               "route_kind": f.get("route_kind"), "cost_usd_est": f.get("cost_usd_est"),
               # billed = what a metered route (api_backup, route_kind fallback) cost; a subscription call bills 0 and its
               # reported estimate is only a notional list price
               "cost_usd_billed": self._billed(f), "cost_usd_notional": self._notional(f),
               "exit_code": f.get("exit_code"),
               "stderr_tail_path": self._stderr_path(sid, invocation, attempt, f.get("stderr")),
               "input_hash": f.get("input_hash"), "article_hash": f.get("article_hash") or self.article_hash(),
               "reason": f.get("reason"), "hero_binding": f.get("hero_binding"), "extra": f.get("extra"),
               "dry_run": bool(self.dry_run),
               "independence": (self.independence or {}).get("independence"),
               "independence_reason": (self.independence or {}).get("reason") if self.degraded else None}
        if row["status"] not in STATUSES:
            raise ValueError("bad status %s" % row["status"])
        if row["usage"] is None and not row["usage_reason"]:
            row["usage_reason"] = "stage ran no model call" if self.stages.get(sid, {}).get("kind") != "model" \
                else "provider reported no usage"
        self._append(redact_obj(row))
        return row

    @staticmethod
    def _billed(f):
        if not f.get("provider"):
            return None
        return float(f.get("cost_usd_est") or 0.0) if f.get("route_kind") == "fallback" else 0.0

    @staticmethod
    def _notional(f):
        if not f.get("provider") or f.get("route_kind") == "fallback":
            return None
        return f.get("cost_usd_est")

    def log_attempt(self, ctx, a):
        self.log_row(ctx.sid, ctx.invocation, start=a["start"], end=a["end"], seconds=a["seconds"],
                     status=a["status"], provider=a["provider"], model=a["model"], family=a["family"],
                     billing=a.get("billing"), requested_provider=a.get("requested_provider"),
                     requested_model=a.get("requested_model"), reported_provider=a.get("reported_provider"),
                     reported_model=a.get("reported_model"), provider_verified=a.get("provider_verified"),
                     usage=a["usage"], usage_reason=a["usage_reason"], exit_code=a["exit_code"],
                     stderr=a.get("stderr"), reason=a.get("reason"), input_hash=getattr(ctx, "input_hash", None),
                     route_kind=a.get("route_kind"), cost_usd_est=a.get("cost_usd_est"),
                     extra=dict(self._row_extra(ctx, a) or {}, **(a.get("extra") or {})) or None)

    @staticmethod
    def _row_extra(ctx, a):
        ex = ctx.row_extra
        if callable(ex):
            ex = ex(a)
        return dict(ex) if ex else None

    # ----- rules
    def fake_text(self, sid, default):
        return self.fake_texts.get(sid, default)

    def assert_review_allowed(self, sid):
        """The hard ordering rule: no judge/taste/verifier model stage without an ok gate row for this article."""
        name, h = bodies.current_article(self.pkg)
        if not name:
            raise GateRefused("no article text; pre_review_gate cannot have passed")
        rows = [r for r in self.read_log() if r.get("stage") == GATE_STAGE and r.get("article_hash") == h
                and (not r.get("dry_run") or self.dry_run)]
        if not rows or rows[-1].get("status") not in ("ok", "skipped_resume"):
            last = rows[-1].get("status") if rows else "no row"
            raise GateRefused("stage %s refused: newest %s row for article hash %s is %s"
                              % (sid, GATE_STAGE, h[:12], last))
        if self.hero_required():
            cur = hero.hero_binding(self.pkg)
            hrows = [r for r in self.read_log() if r.get("stage") == HERO_GATE_STAGE and r.get("article_hash") == h
                     and (not r.get("dry_run") or self.dry_run)]
            if not hrows or hrows[-1].get("status") not in ("ok", "skipped_resume"):
                last = hrows[-1].get("status") if hrows else "no row"
                raise GateRefused("stage %s refused: newest %s row for article hash %s is %s"
                                  % (sid, HERO_GATE_STAGE, h[:12], last))
            if cur is None or hrows[-1].get("hero_binding") != cur:
                raise GateRefused("stage %s refused: the %s row does not match the hero image and sidecar on disk "
                                  "(image swapped, sidecar edited or row predates the binding)" % (sid, HERO_GATE_STAGE))
        if sid not in PRE_LINKS_STAGE_IDS and self.revision_present():
            lrows = [r for r in self.read_log() if str(r.get("stage", "")).startswith(LINKS_STAGE) and r.get("article_hash") == h
                     and (not r.get("dry_run") or self.dry_run)]
            if not lrows or lrows[-1].get("status") not in ("ok", "skipped_resume"):
                last = lrows[-1].get("status") if lrows else "no row"
                raise GateRefused("stage %s refused: newest %s row for the revised article hash %s is %s"
                                  % (sid, LINKS_STAGE, h[:12], last))

    def assert_inputs_ready(self, sid):
        """No model call before the intake gate and the research_sources gate are ok for the files on disk now. Each gate
        row must be the newest of its stage, ok (or a resume of an ok), and its report must be ok and carry the sha256 of
        the transcript and metadata, and of the sources file, that are on disk. A graph without an intake or research_gate
        stage (a revision-only graph on an existing package) has nothing to check. A dry run accepts dry rows."""
        def newest(stage):
            rows = [r for r in self.read_log() if r.get("stage") == stage and (not r.get("dry_run") or self.dry_run)]
            return rows[-1] if rows else None

        def report(rel):
            try:
                with open(os.path.join(self.pkg, rel)) as fh:
                    return json.load(fh)
            except (OSError, ValueError):
                return {}
        if INTAKE_STAGE in self.stages:
            row, now = newest(INTAKE_STAGE), intake.binding(self.pkg)
            rep = report(intake.GATE_REL)
            ex = (row or {}).get("extra") or {}
            if (not row or row.get("status") not in ("ok", "skipped_resume") or now is None or rep.get("ok") is not True
                    or rep.get("transcriptSha256") != now["transcript_sha256"] or rep.get("metadataSha256") != now["metadata_sha256"]
                    or ex.get("transcript_sha256") != now["transcript_sha256"] or ex.get("metadata_sha256") != now["metadata_sha256"]):
                raise GateRefused("stage %s refused: no ok intake gate row bound to the transcript and metadata on disk (newest row: %s)"
                                  % (sid, (row or {}).get("status", "no row")))
        if RESEARCH_GATE_STAGE in self.stages:
            row, now = newest(RESEARCH_GATE_STAGE), research.gate_binding(self.pkg)
            rep = report(research.GATE_REL)
            ex = (row or {}).get("extra") or {}
            if (not row or row.get("status") not in ("ok", "skipped_resume") or now is None or rep.get("ok") is not True
                    or rep.get("sourcesSha256") != now["sources_sha256"] or ex.get("sources_sha256") != now["sources_sha256"]
                    or not now.get("snapshots_sha256") or rep.get("snapshotsSha256") != now["snapshots_sha256"]
                    or ex.get("snapshots_sha256") != now["snapshots_sha256"]):
                raise GateRefused("stage %s refused: no ok research_sources gate row bound to the sources file and its snapshots on disk (newest row: %s)"
                                  % (sid, (row or {}).get("status", "no row")))

    # ----- gate freshness
    def _links_gate_id(self, sid):
        """The links_retained stage that belongs to this stage's round (the newest round for a stage outside the rounds)."""
        stage = self.stages.get(sid, {})
        ids = [k for k in self.stages if re.fullmatch(LINKS_STAGE + r"(_r\d+)?", str(k))]
        if not ids:
            return None
        if "round" in stage:
            want = LINKS_STAGE + rounds.sfx(rounds.round_of(stage))
            return want if want in self.stages else None
        return max(ids, key=lambda k: rounds.round_of(self.stages[k]))

    def stale_gates(self, sid):
        """Deterministic gates, in dependency order (links_retained, pre_review_gate, hero_gate), that a model review stage
        needs and whose newest row is not an ok row for the article text on disk now. Any stage that changes the article
        (revise, link_fix, gate_fix, hero_image's reference insert) leaves the gates of the text it replaced stale."""
        name, h = bodies.current_article(self.pkg)
        if not name:
            return []
        ids = []
        if sid not in PRE_LINKS_STAGE_IDS and self.revision_present():
            lid = self._links_gate_id(sid)
            if lid:
                ids.append(lid)
        if GATE_STAGE in self.stages:
            ids.append(GATE_STAGE)
        if HERO_GATE_STAGE in self.stages and self.hero_required():
            ids.append(HERO_GATE_STAGE)
        log, stale = self.read_log(), []
        for gid in ids:
            live = [r for r in log if r.get("stage") == gid and (not r.get("dry_run") or self.dry_run)]
            if not live:
                continue  # never ran in this package: that is a refusal (assert_review_allowed), not staleness
            rows = [r for r in live if r.get("article_hash") == h]
            good = bool(rows) and rows[-1].get("status") in ("ok", "skipped_resume")
            if good and gid == HERO_GATE_STAGE:
                good = hero.hero_binding(self.pkg) is not None and rows[-1].get("hero_binding") == hero.hero_binding(self.pkg)
            if not good:
                stale.append(gid)
        return stale

    def ensure_fresh_gates(self, sid):
        """Re-run the stale gates of stale_gates(sid), in order, before a model review starts (normal run and --resume).
        A gate that still fails after its repair stage stops the run (needs_human or failed). Returns None when every gate is
        fresh, else the failed result dict."""
        if not self.stale_gates(sid):
            return None
        with self.fresh_lock:  # judge, pairwise_ab and pairwise_ba start together: one of them does the work
            for _ in range(FRESH_PASSES):
                stale = self.stale_gates(sid)
                if not stale:
                    return None
                for gid in stale:  # a gate that needs its repair stage (gate_fix) changes the text: the pass is repeated
                    res = self.run_with_repair(gid)
                    if res["status"] != "ok":
                        return {"status": "failed", "reason": "%s: stage %s refused: %s did not pass for the current text after an "
                                "automatic re-run (%s)" % (GateRefused.reason, sid, gid, res.get("reason"))}
            if self.stale_gates(sid):
                return {"status": "failed", "reason": "%s: stage %s refused: gates_not_stable_after_%d_passes (%s)"
                        % (GateRefused.reason, sid, FRESH_PASSES, ", ".join(self.stale_gates(sid)))}
        return None

    def research_adapters(self, cfg):
        """Adapters for the research chain: the real ones, or a test double list of (config entry, adapter)."""
        return self._research_adapters(cfg) if self._research_adapters else None

    def revision_present(self):
        """True once the graph has a links gate or the log holds a revise row: every later review needs a links row."""
        if any(str(k).startswith(LINKS_STAGE) for k in self.stages):
            return True
        return any(str(r.get("stage", "")).startswith("revise") and r.get("status") in ("ok", "fallback_used")
                   for r in self.read_log())

    def hero_required(self):
        """Unconditional once a hero exists: the graph has a hero stage, or the package holds a hero sidecar or image.
        A graph without a hero_gate stage then has no row that can satisfy it, so a gated stage is refused (fail closed)."""
        return bool({"hero_image", HERO_GATE_STAGE} & set(self.stages)) or hero.hero_present(self.pkg)

    def hero_adapters(self, cfg):
        """Adapters for the hero chain: the real ones, or a test double list of (config entry, adapter)."""
        return self._hero_adapters(cfg) if self._hero_adapters else None

    def is_gated(self, sid):
        """Default-deny: a model stage is gated unless its id is on PRE_GATE_STAGE_IDS."""
        s = self.stages[sid]
        return s["kind"] == "model" and sid not in PRE_GATE_STAGE_IDS

    def call_is_gated(self, sid, role):
        return not (sid in PRE_GATE_STAGE_IDS and role in PRE_GATE_ROLES)

    def repair_runs(self, sid):
        """Distinct runs of a repair stage, counted from the stage log (survives restarts and --only). A stage with
        cap_since (link_fix: "revise") counts only the runs after the newest ok run of that stage, so the cap is per
        revision: a second run of the package gets its own fix attempt instead of inheriting the first run's."""
        rows = self.read_log()
        since = self.stages[sid].get("cap_since")
        if since:
            last = [i for i, r in enumerate(rows) if r.get("stage") == since and r.get("status") in ("ok", "fallback_used")]
            rows = rows[last[-1] + 1:] if last else rows
        inv = set()
        for r in rows:
            if r.get("stage") == sid and r.get("status") != "skipped_resume" and not str(r.get("reason") or "").startswith("repair_cap_reached"):
                inv.add((r.get("run_id"), r.get("invocation")))
        return len(inv)

    def gate_fix_runs(self):
        return self.repair_runs("gate_fix")

    AUTHOR_STAGES = ("write_v1", "gate_fix", "revise", "link_fix")

    def _author_rows(self):
        return [r for r in self.read_log() if str(r.get("stage", "")).split("_r")[0] in self.AUTHOR_STAGES
                and r.get("status") in ("ok", "fallback_used") and r.get("family") and (not r.get("dry_run") or self.dry_run)]

    ORIGINAL_AUTHOR_STAGES = ("write_v1", "gate_fix")

    def writer_family(self):
        """Family of the model that last wrote the current text (writer, gate_fix, reviser or link_fix)."""
        rows = self._author_rows()
        return rows[-1]["family"] if rows else None

    def original_writer_family(self):
        """(family, source): the family that wrote the text before any revision. source is "stage_log" (a write_v1 or
        gate_fix row of this package), "config" (judge config writer_family, for a package written outside the
        orchestrator) or "unknown" with family None. A reviser row never counts: after a revision the last author is the
        reviser, which says nothing about who wrote the draft."""
        rows = [r for r in self._author_rows() if str(r.get("stage", "")).split("_r")[0] in self.ORIGINAL_AUTHOR_STAGES]
        if rows:
            return rows[-1]["family"], "stage_log"
        if self.judge_cfg.get("writer_family"):
            return self.judge_cfg["writer_family"], "config"
        return None, "unknown"

    def author_families(self):
        """Every family that wrote or revised this text in this package (plus the configured original writer)."""
        fams = set(r["family"] for r in self._author_rows())
        fam, src = self.original_writer_family()
        if src == "config":
            fams.add(fam)
        return fams

    # ----- hashing / resume
    def input_hash(self, sid):
        """Hash of what the stage reads: its definition, prompt, roles, extra inputs and the output files of its
        dependencies. A dependency on the gate stands for the article the gate checked (the gate's own inputs),
        so a later regate does not invalidate the judge. The gate and package_gate also hash the current article."""
        s = self.stages[sid]
        parts = {"stage": sid, "def": s, "extra": self.extra_inputs, "deps": {}}
        for d in s.get("needs", []):
            srcs = self.stages[d].get("needs", []) if d in (GATE_STAGE, HERO_GATE_STAGE) else [d]
            if d == RESEARCH_GATE_STAGE:
                srcs = [d] + [x for x in self.stages[d].get("needs", []) if x in self.stages]  # the gate report and the sources it bound
            files = {}
            for src in srcs:
                for pat in self.stages[src].get("outputs", []):
                    for p in sorted(glob.glob(os.path.join(self.pkg, pat))):
                        with open(p, "rb") as fh:
                            raw = fh.read()
                        if bodies.ARTICLE_RE.match(os.path.basename(p)):
                            # the hero block is added after the article was written; it must not change what a
                            # stage upstream of it counts as its input
                            raw = hero.strip_hero(raw.decode("utf-8", "replace")).encode("utf-8")
                        files[os.path.relpath(p, self.pkg)] = hashlib.sha256(raw).hexdigest()
            if d == HERO_GATE_STAGE:
                files["_hero_binding"] = hero.hero_binding(self.pkg)  # the image bytes, not only the sidecar's claim
            parts["deps"][d] = files
        if s.get("prompt"):
            try:
                with open(os.path.join(HERE, s["prompt"]), "rb") as fh:
                    parts["prompt"] = hashlib.sha256(fh.read()).hexdigest()
            except OSError:
                parts["prompt"] = None
        if s["kind"] == "model":
            parts["role"] = self.roles["roles"].get(s.get("role"))
        if sid == HERO_GATE_STAGE:
            parts["hero"] = hero.hero_binding(self.pkg)
        if sid in (GATE_STAGE, "package_gate", HERO_GATE_STAGE):
            parts["article"] = self.article_hash()
        if s.get("body", sid) == "preview":
            # a shadow (--allow-low-rating) preview is another result than a normal one, and a preview built into another site root too
            parts["preview_mode"] = {"shadow_preview": bool(self.shadow_preview), "site_root": os.path.abspath(self.site_root) if self.site_root else None}
        if s.get("body", sid) == "title_gate":
            try:
                with open(os.path.join(self.pkg, "brief.yaml"), "rb") as fh:
                    parts["brief"] = hashlib.sha256(fh.read()).hexdigest()  # the candidates the record scored
            except OSError:
                parts["brief"] = None
        if s.get("body", sid) == "prepublish":
            # the review belongs to the exact final text and to the sources and snapshots it was checked against
            parts["article"] = self.article_hash()
            parts["sources"] = research.gate_binding(self.pkg)
            parts["evidence_inputs"] = evidence.input_hashes(self.pkg)  # the transcript, metadata and ledger the evidence table searches
        if s.get("body", sid) in rounds.JUDGE_STAGE_BASES:
            # a judge result belongs to the exact pre-revision and revised texts: another article must not resume it
            parts["judge_texts"] = rounds.judge_text_hashes(self.pkg, sid, s)
        return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()

    def _outputs_marked_dry(self, sid):
        for pat in self.stages[sid].get("outputs", []):
            for p in glob.glob(os.path.join(self.pkg, pat)):
                if not p.endswith(".json"):
                    continue
                try:
                    with open(p) as fh:
                        if (json.load(fh) or {}).get("dryRun") is True:
                            return True
                except (OSError, ValueError, AttributeError):
                    continue
        return False

    def outputs_exist(self, sid):
        outs = self.stages[sid].get("outputs", [])
        return all(glob.glob(os.path.join(self.pkg, p)) for p in outs)

    def resumable(self, sid, ihash):
        if not self.resume or self.stages[sid].get("trigger") or self.stages[sid].get("fallback_only") \
                or self.stages[sid].get("always_run"):
            return None
        rows = [r for r in self.read_log() if r.get("stage") == sid and r.get("status") in ("ok", "fallback_used", "skipped_resume")
                and (not r.get("dry_run") or self.dry_run)]
        if not self.dry_run and self._outputs_marked_dry(sid):  # a dry run overwrote this stage's record: a real run never takes it
            return None
        if rows and rows[-1].get("input_hash") == ihash and self.stages[sid].get("outputs") and self.outputs_exist(sid):
            return rows[-1]
        return None

    # ----- body resolution
    def body_for(self, sid):
        s = self.stages[sid]
        if sid in self.body_overrides:
            return self.body_overrides[sid]
        if s.get("cmd"):
            return self._cmd_body(s)
        table = bodies.DRY if self.dry_run else bodies.REAL
        key = s.get("body", sid)
        if key in table:
            return table[key]
        if key in rounds.BODIES:
            return rounds.BODIES[key]
        if self.dry_run:
            return bodies.dry_generic

        def not_configured(ctx):
            raise bodies.NotConfigured("stage %s is not configured in this slice" % sid)
        return not_configured

    def _cmd_body(self, s):
        def body(ctx):
            argv = [a.replace("{pkg}", ctx.pkg) for a in s["cmd"]]
            rc, out, err = ctx.run(argv)
            if rc != 0:
                return {"ok": False, "reason": s.get("fail_reason", "exit_%s" % rc), "exit_code": rc, "stderr": err}
            return {"exit_code": rc, "stderr": err}
        return body

    # ----- executing one stage
    def _attempt(self, sid, body, invocation, ihash, provider_only=None, exclude=(), after_fallback=False,
                 timeout_override=None):
        s = self.stages[sid]
        ctx = StageCtx(self, sid, s, time.monotonic() + (timeout_override or s["timeout_s"]), invocation,
                       provider_only, exclude, after_fallback)
        ctx.input_hash = ihash
        t0, w0 = time.monotonic(), time.time()
        status, reason, res, exc = "ok", None, {}, None
        try:
            out = self._run_body(body, ctx)
            res = out if isinstance(out, dict) else {}
            if time.monotonic() > ctx.deadline:
                raise procutil.ProcTimeout("stage body finished after its %ss deadline" % (timeout_override or s["timeout_s"]))
            if res.get("ok") is False:
                status, reason = "failed", res.get("reason") or "failed"
            else:
                missing = [p for p in s.get("outputs", []) if not glob.glob(os.path.join(self.pkg, p))]
                if missing:
                    status, reason = "failed", "missing_outputs: " + ", ".join(missing)
        except procutil.ProcTimeout as ex:
            status, reason, exc = "timeout", "Timeout", ex
        except GateRefused as ex:
            status, reason, exc = "failed", ex.reason + ": " + str(ex), ex
        except bodies.NotConfigured as ex:
            status, reason, exc = "failed", "not_configured", ex
        except model_call.ModelError as ex:
            status, reason, exc = "failed", ex.reason + ": " + str(ex)[:200], ex
        except Exception as ex:  # a broken body must not kill the pool
            status, reason, exc = "failed", "exception: %s" % ex, ex
            res = {"stderr": traceback.format_exc()}
        # rows: model attempts logged themselves; write one for code stages or when the stage failed after an ok call
        last = ctx.rows[-1] if ctx.rows else None
        need_row = (not ctx.rows) or (status != "ok" and last in ("ok", "fallback_used")) \
            or (status != "ok" and getattr(exc, "stage_row", False))  # typed outage: the stage's own verdict row
        if need_row:
            end = model_call.now_iso()
            row_status = status
            if status == "ok" and after_fallback:
                row_status = "fallback_used"
            self.log_row(sid, invocation, start=model_call.now_iso(w0), end=end,
                         seconds=round(time.monotonic() - t0, 3), status=row_status,
                         provider=res.get("provider"), model=res.get("model"), family=res.get("family"),
                         usage_reason=res.get("usage_reason"),
                         exit_code=res.get("exit_code", 124 if status == "timeout" else None),
                         stderr=res.get("stderr") or (getattr(exc, "stderr", "") if exc else "") or (str(exc) if exc and status == "failed" else ""),
                         reason=reason, input_hash=ihash, extra=res.get("extra") or getattr(exc, "extra", None),
                         article_hash=res.get("article_hash"), hero_binding=res.get("hero_binding"))
        elif ctx.rows and status == "ok":
            pass
        return {"status": status, "reason": reason, "ctx": ctx, "res": res, "article_hash": res.get("article_hash")}

    def _run_body(self, body, ctx):
        """Run a stage body in a worker thread so a body that never returns (or ignores the deadline) is
        abandoned STAGE_GRACE_S after the deadline and logged as a timeout, never ok. Subprocesses started
        through ctx.run are killed by their own deadline; a pure-Python body that hangs keeps its daemon
        thread (Python cannot kill a thread) but can no longer block the run."""
        box = {}

        def target():
            try:
                box["out"] = body(ctx)
            except BaseException as ex:  # re-raised in the caller thread
                box["exc"] = ex
        t = threading.Thread(target=target, daemon=True)
        t.start()
        t.join(max(0.0, ctx.deadline - time.monotonic()) + STAGE_GRACE_S)
        if t.is_alive():
            raise procutil.ProcTimeout("stage body did not return within %ss of its deadline; abandoned" % STAGE_GRACE_S)
        if "exc" in box:
            raise box["exc"]
        return box.get("out")

    def execute_stage(self, sid):
        s = self.stages[sid]
        invocation = self._next_invocation(sid)
        ihash = self.input_hash(sid)
        if s.get("trigger") and self.repair_runs(sid) >= min(s.get("max_runs", GATE_FIX_CAP), GATE_FIX_CAP):
            now = model_call.now_iso()
            self.log_row(sid, invocation, start=now, end=now, seconds=0.0, status="failed",
                         reason="repair_cap_reached: %s already ran %d times" % (sid, self.repair_runs(sid)), input_hash=ihash)
            return {"status": "failed", "reason": "repair_cap_reached"}
        if s["kind"] == "model":
            try:
                self.assert_inputs_ready(sid)
            except GateRefused as ex:
                now = model_call.now_iso()
                self.log_row(sid, invocation, start=now, end=now, seconds=0.0, status="failed",
                             reason=ex.reason + ": " + str(ex), input_hash=ihash)
                return {"status": "failed", "reason": ex.reason}
        if self.is_gated(sid):
            stale = self.ensure_fresh_gates(sid)
            if stale is not None:
                now = model_call.now_iso()
                self.log_row(sid, invocation, start=now, end=now, seconds=0.0, status="failed", reason=stale["reason"], input_hash=ihash)
                return stale
            ihash = self.input_hash(sid)  # the gates may have changed the text this stage reads
            try:
                self.assert_review_allowed(sid)
            except GateRefused as ex:
                now = model_call.now_iso()
                self.log_row(sid, invocation, start=now, end=now, seconds=0.0, status="failed",
                             reason=ex.reason + ": " + str(ex), input_hash=ihash)
                return {"status": "failed", "reason": ex.reason}
        hit = self.resumable(sid, ihash)
        if hit:
            now = model_call.now_iso()
            self.log_row(sid, invocation, start=now, end=now, seconds=0.0, status="skipped_resume",
                         provider=hit.get("provider"), model=hit.get("model"), family=hit.get("family"),
                         hero_binding=hit.get("hero_binding"),
                         extra=hit.get("extra") if sid in (INTAKE_STAGE, RESEARCH_GATE_STAGE) else None,
                         input_hash=ihash, article_hash=hit.get("article_hash"), reason="outputs exist, input hash matches")
            return {"status": "ok", "reason": "skipped_resume"}
        body = self.body_for(sid)
        r = self._attempt(sid, body, invocation, ihash)
        if r["status"] == "timeout" and s.get("on_timeout") == "fallback":
            fb = s.get("fallback")
            if isinstance(fb, list):
                r2 = self._attempt(sid, body, invocation, ihash, provider_only=fb, exclude=r["ctx"].tried,
                                   after_fallback=True)
            else:
                r2 = self._attempt(sid, self.body_for(fb), invocation, ihash, after_fallback=True,
                                   timeout_override=self.stages[fb]["timeout_s"])
            r = r2
        return {"status": "ok" if r["status"] == "ok" else "failed", "reason": r["reason"]}

    def run_with_repair(self, sid):
        """Run a stage; on a gate failure run its repair stage (cap 2, runner-enforced) and re-run it."""
        s = self.stages[sid]
        res = self.execute_stage(sid)
        repair = self.repair_for.get(sid)
        while res["status"] == "failed" and repair and (res["reason"] or "").startswith("gate_failed"):
            cap = min(self.stages[repair].get("max_runs", GATE_FIX_CAP), GATE_FIX_CAP)
            if self.repair_runs(repair) >= cap:
                reason = (s.get("stop_reason") or "gate_failed_after_{cap}_{repair}_runs").format(cap=cap, repair=repair)
                self.needs_human = {"stage": sid, "reason": reason,
                                    "gate_report": os.path.join(self.pkg, s.get("gate_report") or "evals/pre-review-gate.json")}
                return {"status": "needs_human", "reason": reason}
            fx = self.execute_stage(repair)
            if fx["status"] != "ok":
                return fx
            res = self.execute_stage(sid)
        if res["status"] == "ok" and _regates(s) and not res.get("reason") == "skipped_resume":
            for g in _regates(s):
                res = self.run_with_repair(g)
                if res["status"] != "ok":
                    return res
        return res

    # ----- whole run
    def run(self):
        os.makedirs(os.path.join(self.pkg, "evals"), exist_ok=True)
        t_start = time.time()
        try:
            self.independence = model_call.check_independence(self.roles, self.allow_degraded)
        except model_call.IndependenceError as ex:
            self.independence = {"independence": "failed", "reason": str(ex)}
            now = model_call.now_iso()
            self.log_row("_independence", 1, start=now, end=now, seconds=0.0, status="failed", reason=str(ex))
            return self._finish("failed", t_start, "independence_failed: %s" % ex)
        self.degraded = self.independence["independence"] == "degraded"
        if self.degraded:
            now = model_call.now_iso()
            self.log_row("_independence", 1, start=now, end=now, seconds=0.0, status="ok",
                         reason="independence: degraded: %s" % self.independence["reason"])
        order = [sid for sid in self.stages if not self.stages[sid].get("trigger") and not self.stages[sid].get("fallback_only")]
        targets = [self.only] if self.only else order
        disabled = set()
        for sid in targets:
            if self.stages[sid].get("off_in_shadow") and self.shadow and not self.with_preview and self.only != sid:
                disabled.add(sid)
        done, failed, started = set(disabled), {}, set()
        if not self.dry_run and self.only != "preflight":
            # every real entry path (whole run, --resume, --only, a custom graph) checks the host before any other stage
            pre = self.run_with_repair("preflight")
            self.results["preflight"] = pre
            if pre["status"] != "ok":
                return self._finish("failed", t_start, "preflight: %s" % pre.get("reason"), disabled=sorted(disabled),
                                    unreached=[t for t in targets if t != "preflight"])
            done.add("preflight")
        elif self.dry_run and self.only and self.only != "preflight":
            self.preflight_note = "skipped: dry run with --only %s" % self.only
        if self.only:
            done |= set(order) - set(targets)
        running = {}
        stop = False
        with cf.ThreadPoolExecutor(max_workers=self.max_workers) as pool:
            while True:
                if not stop:
                    for sid in targets:
                        if sid in started or sid in done:
                            continue
                        if all(d in done for d in self.stages[sid].get("needs", [])):
                            started.add(sid)
                            running[pool.submit(self.run_with_repair, sid)] = sid
                if not running:
                    break
                fin, _ = cf.wait(list(running), return_when=cf.FIRST_COMPLETED)
                for f in fin:
                    sid = running.pop(f)
                    try:
                        res = f.result()
                    except Exception as ex:  # pragma: no cover
                        res = {"status": "failed", "reason": "exception: %s" % ex}
                    self.results[sid] = res
                    if res["status"] == "ok":
                        done.add(sid)
                    elif sid == "preview" and str(res.get("reason") or "").startswith(bodies.NOT_PUBLISHABLE_PREFIX):
                        self.not_publishable = res  # the exporter refused: the package is complete, not publishable
                        done.add(sid)
                    elif self.is_soft_failure(sid, res):
                        self.soft_failures[sid] = res
                        done.add(sid)
                    else:
                        failed[sid] = res
                        stop = True
        status = "ok"
        if self.needs_human:
            status = "needs_human"
        elif failed:
            status = "failed"
        elif self.not_publishable:
            status = "complete_not_publishable"
        unreached = [s for s in targets if s not in done and s not in failed]
        detail = "; ".join("%s: %s" % (k, v["reason"]) for k, v in failed.items())
        return self._finish(status, t_start, detail, disabled=sorted(disabled), unreached=unreached)

    def is_soft_failure(self, sid, res):
        """A measurement stage (stages.json soft: true) does not stop the run while judge_blocks_publish is false only when
        it failed with a typed judge-route outage (SOFT_REASON_PREFIXES): the judge result is recorded as no_verdict, not a
        publish gate. Every other failure stays fatal: a code error, missing outputs, a refused gate, an independence
        breach, a forbidden credential. Once judge_blocks_publish is true an outage is fatal too."""
        if not self.stages[sid].get("soft") or self.judge_cfg["judge_blocks_publish"]:
            return False
        reason = str(res.get("reason") or "")
        return res.get("status") == "failed" and reason.startswith(SOFT_REASON_PREFIXES)

    def pick_summary(self):
        """What the pick did to the playlist's run state, from sources/pick.json: the video, whether it was named with --video-id, and
        whether the pick was recorded (attempt count and today's marker, which keep the weekly job off the same video). A shadow or
        dry pick is never recorded and the summary says so. None when the package has no pick."""
        try:
            with open(os.path.join(self.pkg, "sources", "pick.json")) as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict) or not data.get("videoId"):
            return None
        quiet = bool(self.shadow or self.dry_run)
        recorded = False if quiet else (data.get("recorded") if data.get("requested") else data.get("attempt") is not None)
        if quiet:
            note = "not recorded in the playlist state (%s mode): the weekly job can still pick this video" % ("dry-run" if self.dry_run else "--shadow")
        elif recorded:
            note = "recorded in the playlist state (attempt %s): the weekly job will not pick it again within the attempt budget" % data.get("attempt")
        else:
            note = "not recorded in the playlist state (the pick was an earlier one for today)"
        return {"video_id": data["videoId"], "requested": bool(data.get("requested")), "recorded": bool(recorded), "note": note}

    def _finish(self, status, t_start, detail="", disabled=(), unreached=()):
        summary = {"run_id": self.run_id, "status": status, "detail": detail, "package": self.pkg,
                   "dry_run": self.dry_run, "shadow": self.shadow, "independence": self.independence,
                   "stages": {k: v for k, v in self.results.items()}, "disabled": list(disabled),
                   "not_reached": list(unreached), "needs_human": self.needs_human,
                   "soft_failures": {k: v.get("reason") for k, v in self.soft_failures.items()},
                   "not_publishable": (self.not_publishable or {}).get("reason"), "preflight_note": self.preflight_note,
                   "pick": self.pick_summary(),
                   "wall_s": round(time.time() - t_start, 3), "stage_log": self.log_path}
        os.makedirs(os.path.join(self.pkg, "evals"), exist_ok=True)
        summary = redact_obj(json.loads(json.dumps(summary, default=str)))
        with open(os.path.join(self.pkg, "evals", "orchestrator-run.json"), "w") as fh:
            json.dump(summary, fh, indent=2, default=str)
            fh.write("\n")
        return summary


# ---------------------------------------------------------------- cli

def live_root(repo_root=REPO):
    return os.path.join(os.environ.get("ARTICLE_WORKSPACE_DIR") or os.path.join(repo_root, "data", "article-workspace"), "articles")


def _inside(path, root):
    return bodies._inside(path, root)  # real paths, inode, and case-insensitive where the file system is


def resolve_package(article_id, root, live=None, shadow=True):
    """Return the real package path, or raise ValueError.

    The id must match ARTICLE_ID_RE (one path segment, no separators, no leading dot). With a shadow root the
    root itself must not be a symlink, must not equal, contain or sit inside the live article workspace, and the
    final package path (realpath, so a symlinked package dir is caught) must lie strictly inside the real root
    and outside the live workspace. Without a shadow root the package must be inside the live workspace.
    """
    live = os.path.realpath(live or live_root())
    if not isinstance(article_id, str) or not ARTICLE_ID_RE.match(article_id) or ".." in article_id.split("/"):
        raise ValueError("article id %r must match %s" % (article_id, ARTICLE_ID_RE.pattern))
    if not shadow:
        pkg = os.path.join(live, article_id)
        if os.path.islink(pkg) or not _inside(os.path.realpath(pkg), live) or os.path.realpath(pkg) == live:
            raise ValueError("package path %s escapes the live workspace" % pkg)
        return os.path.realpath(pkg)
    if os.path.islink(os.path.abspath(root)):
        raise ValueError("shadow root %s is a symlink" % root)
    real_root = os.path.realpath(root)
    if _inside(real_root, live) or _inside(live, real_root):
        raise ValueError("shadow root %s equals, contains or sits inside the live workspace %s" % (real_root, live))
    for f in bodies.forbidden_roots(REPO):  # this checkout, the workspace, the social-poster checkout, the live site root, config additions
        if _inside(real_root, f) or _inside(f, real_root):
            raise ValueError("shadow root %s equals, contains or sits inside the protected root %s" % (real_root, f))
    pkg = os.path.join(real_root, article_id)
    if os.path.islink(pkg):
        raise ValueError("package dir %s is a symlink" % pkg)
    real_pkg = os.path.realpath(pkg)
    if real_pkg == real_root or not _inside(real_pkg, real_root) or _inside(real_pkg, live) or any(_inside(real_pkg, f) for f in bodies.forbidden_roots(REPO)):
        raise ValueError("package path %s is not strictly inside the shadow root or reaches the live workspace" % real_pkg)
    return real_pkg


def main(argv=None):
    ap = argparse.ArgumentParser(description="Personal Medium article stage runner (slice 1).")
    ap.add_argument("--article-id", required=True, help="package directory name, [A-Za-z0-9._-] only")
    ap.add_argument("--shadow-root", help="write the package under this root, never the live article workspace")
    ap.add_argument("--live", action="store_true", help="explicitly allow writing into the live article workspace")
    ap.add_argument("--graph")
    ap.add_argument("--roles")
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--only")
    ap.add_argument("--dry-run", action="store_true", help="fake providers, no network, never the live workspace")
    ap.add_argument("--with-preview", action="store_true", help="run the preview stage even under --shadow-root")
    ap.add_argument("--allow-degraded-independence", action="store_true")
    ap.add_argument("--judge-config", help="JSON file: feedback_rounds (1 or 2), judge_blocks_publish, rubric_runs, rubrics")
    ap.add_argument("--research-config", help="JSON file replacing research_providers.json (cap, provider order, gate numbers)")
    ap.add_argument("--intake-config", help="JSON file replacing intake_config.json")
    ap.add_argument("--video-id", help="run this video (11 characters, [A-Za-z0-9_-]) instead of the playlist's next one")
    ap.add_argument("--shadow", action="store_true", dest="shadow_preview",
                    help="shadow preview mode (off by default): the preview passes --allow-low-rating to the exporter, builds only into "
                         "a package-local or safe configured root and is stamped not publishable")
    ap.add_argument("--site-root", help="site root the preview builds into (public/medium/<slug>/); default <package>/preview-site")
    ap.add_argument("--tools-config", help="JSON file replacing entries of tools.json (tool paths, fallback dirs)")
    a = ap.parse_args(argv)
    if a.video_id is not None and not VIDEO_ID_RE.match(a.video_id):
        print("refusing: --video-id %r must match %s" % (a.video_id[:20], VIDEO_ID_RE.pattern), file=sys.stderr)
        return 2
    shadow_root = a.shadow_root
    if a.dry_run and not shadow_root:
        shadow_root = tempfile.mkdtemp(prefix="orch-dry-")
    if a.shadow_preview and (a.live or not shadow_root):
        print("refusing: shadow_preview_needs_shadow_root: --shadow needs --shadow-root (or --dry-run) and cannot be combined with --live",
              file=sys.stderr)
        return 2
    if a.live and (shadow_root or a.dry_run):
        print("refusing: --live cannot be combined with --shadow-root or --dry-run", file=sys.stderr)
        return 2
    if not shadow_root and not a.live:
        print("refusing: pass --shadow-root DIR (or --dry-run), or --live to write the live workspace", file=sys.stderr)
        return 2
    try:
        pkg = resolve_package(a.article_id, shadow_root, shadow=bool(shadow_root))
    except ValueError as ex:
        print("refusing: %s" % ex, file=sys.stderr)
        return 2
    try:
        research.load_config(a.research_config)
        intake.load_config(a.intake_config)
        tools.load_config(a.tools_config)
        runner = Runner(pkg, graph=load_graph(a.graph), roles=model_call.load_roles(a.roles), dry_run=a.dry_run,
                        resume=a.resume, only=a.only, shadow=bool(shadow_root), with_preview=a.with_preview, shadow_preview=a.shadow_preview,
                        allow_degraded=a.allow_degraded_independence,
                        extra_inputs={"article_id": a.article_id, "video_id": a.video_id},
                        judge_config=a.judge_config, research_config=a.research_config, intake_config=a.intake_config,
                        video_id=a.video_id, site_root=a.site_root, tools_config=a.tools_config)
    except (GraphError, model_call.RolesError, rounds.ConfigError, research.ResearchConfigError, tools.ToolsConfigError,
            ValueError, OSError) as ex:
        print("config error: %s" % ex, file=sys.stderr)
        return 2
    summary = runner.run()
    print(json.dumps(summary, indent=2, default=str))
    return {"ok": 0, "failed": 1, "needs_human": 3, "complete_not_publishable": 4}[summary["status"]]


if __name__ == "__main__":
    sys.exit(main())
