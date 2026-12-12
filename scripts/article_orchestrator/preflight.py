"""Preflight stage: every tool and route the enabled graph needs, checked before any model call.

Deterministic, no network, no model. For each stage of the graph that will run, the tools it starts must resolve
(tools.py: config, PATH, fallback dirs) and every model role that an enabled model stage uses must have at least one
enabled provider whose command resolves. Failures are collected, not raised one at a time: the stage writes
evals/preflight.json with a machine-readable `problems` list (id, kind, stages, detail, tried) and fails with
`preflight_failed: <ids>`. A "route" here means the provider command can be started (hermes, claude); whether the
provider answers is only known by calling it, and that is a model call this stage must not make.
"""
import json
import os

try:
    from . import intake as intake_mod, research as research_mod, tools
except ImportError:  # pragma: no cover
    import intake as intake_mod
    import research as research_mod
    import tools

REPORT_REL = "evals/preflight.json"
# stage body -> tools the body starts. python3 is the V6 format verifier the node gate starts.
GATE_BODIES = ("pre_review_gate", "hero_gate", "package_gate")
FRAMEWORK_DEFAULT = "~/Desktop/Projects/medium-automation/FRAMEWORK.md"
V6_DEFAULT = "~/Desktop/Projects/medium-automation/scripts/verify-medium-v6.py"


def problem(pid, kind, stages, detail, tried=None):
    return {"id": pid, "kind": kind, "stages": sorted(set(stages)), "detail": detail, "tried": tried or []}


def _tried(name, cfg):
    ent = cfg["tools"].get(name, {})
    return [os.path.expanduser(c) for c in ent.get("candidates", [])] + ["PATH"] + tools.fallback_dirs(cfg)


def provider_exe(p):
    """The command a provider starts: claude for claude_cli, the first word of cmd for exec."""
    if p.get("kind") == "claude_cli":
        return "claude"
    cmd = p.get("cmd") or []
    return cmd[0] if cmd else None


def active_stage_bodies(runner):
    """{body key: [stage ids]} of the stages this run will start (off_in_shadow preview excluded unless asked for)."""
    out = {}
    only = runner.only
    for sid, s in runner.stages.items():
        if s.get("off_in_shadow") and runner.shadow and not runner.with_preview and only != sid:
            continue
        if only and sid != only:
            continue
        out.setdefault(s.get("body", sid), []).append(sid)
    return out  # repair stages (gate_fix, link_fix) and the links gate run on demand and count with the graph


def check(runner, cfg=None, locate=None):
    """-> report dict. cfg = tools config (default: the process-wide one). locate = test double for intake_mod.locate."""
    cfg = cfg or tools.current()
    bodies_map = active_stage_bodies(runner)
    wanted = {}  # tool name -> stages that need it
    probs, warns, resolved = [], [], {}

    def need(tool, stage_ids):
        wanted.setdefault(tool, set()).update(stage_ids)

    def stages_of(*bodies):
        ids = []
        for b in bodies:
            ids += bodies_map.get(b, [])
        return ids

    # --- tools by stage body
    video_id = getattr(runner, "video_id", None)
    if "pick" in bodies_map:
        need("node", stages_of("pick"))
    if "intake" in bodies_map:
        located = None
        if video_id:
            try:
                located = (locate or intake_mod.locate)(video_id, (intake_mod.load_config(runner.intake_config) or {}).get("locate_roots"))
            except Exception:  # an unreadable root is the intake stage's problem, not a reason to demand yt-dlp twice
                located = None
        if not located:
            need("yt-dlp", stages_of("intake"))
    gate_ids = stages_of(*GATE_BODIES) + stages_of("links_retained")
    if gate_ids:
        need("node", gate_ids)
        need("python3", stages_of(*GATE_BODIES))
    if "hero_image" in bodies_map:
        need("post-media", stages_of("hero_image"))
        need("ffprobe", stages_of("hero_image"))
        need("ffmpeg", stages_of("hero_image"))
        need("node", stages_of("hero_image"))
    if "preview" in bodies_map:
        need("node", stages_of("preview"))

    for name in sorted(wanted):
        r = tools.resolve(name, cfg)
        if r is None:
            probs.append(problem("tool:%s" % name, "tool_not_found", wanted[name],
                                 "%s not found in config candidates, PATH or fallback dirs" % name, _tried(name, cfg)))
        else:
            resolved[name] = {"path": r["path"], "how": r["how"]}

    # --- post-media is a skill directory: its template deps must be installed
    pm = resolved.get("post-media")
    need_dir = cfg["tools"].get("post-media", {}).get("needs_dir")
    if pm and need_dir:
        d = os.path.join(tools.skill_dir(pm["path"]), need_dir)
        if not os.path.isdir(d):
            probs.append(problem("post-media:deps", "skill_deps_missing", wanted["post-media"],
                                 "%s is missing: run `npm install` once in %s" % (d, os.path.dirname(d))))

    # --- gate files
    if gate_ids:
        v6 = os.path.expanduser(os.environ.get("MEDIUM_V6_VERIFIER") or V6_DEFAULT)
        if not os.path.isfile(v6):
            probs.append(problem("file:v6_verifier", "file_not_found", stages_of(*GATE_BODIES),
                                 "V6 format verifier not found at %s (MEDIUM_V6_VERIFIER)" % v6))
        if "preview" in bodies_map or "package_gate" in bodies_map:
            fw = os.path.expanduser(os.environ.get("MEDIUM_FRAMEWORK_PATH") or FRAMEWORK_DEFAULT)
            if not os.path.isfile(fw):
                probs.append(problem("file:framework", "file_not_found", stages_of("package_gate"),
                                     "FRAMEWORK.md not found at %s (MEDIUM_FRAMEWORK_PATH); the package gate records its sha256" % fw))

    # --- intake helper (vtt2md.py), needed with yt-dlp
    if "yt-dlp" in wanted:
        icfg = intake_mod.load_config(runner.intake_config)
        if not intake_mod._first_existing(icfg.get("vtt2md_candidates"), which=False):
            probs.append(problem("file:vtt2md", "file_not_found", wanted["yt-dlp"], "none of %s exists" % icfg.get("vtt2md_candidates")))

    # --- research: at least one provider chain must be runnable
    if "research" in bodies_map:
        try:
            rcfg = research_mod.load_config(runner.research_config)
        except Exception as ex:
            probs.append(problem("config:research", "config_unreadable", stages_of("research"), str(ex)))
            rcfg = None
        if rcfg:
            runnable, notes = [], []
            for p in rcfg["providers"]:
                if not p.get("enabled", True):
                    continue
                if p.get("adapter") == "fleet_research":
                    miss = [t for t in ("research-plan", "rx", "research-validate") if not tools.which(t, cfg)]
                    (notes if miss else runnable).append((p["name"], miss))
                elif p.get("adapter") == "web_discovery":
                    miss = [] if tools.which("claude", cfg) else ["claude"]
                    (notes if miss else runnable).append((p["name"], miss))
                else:
                    runnable.append((p["name"], []))
            for n, miss in notes:
                warns.append({"id": "research:%s" % n, "detail": "not runnable here: missing %s" % ", ".join(miss)})
            if not runnable:
                probs.append(problem("research:no_provider", "no_runnable_provider", stages_of("research"),
                                     "no enabled research provider can start on this host"))

    # --- model roles: one enabled provider per role of an enabled model stage must start
    roles_used = {}
    for sid, s in runner.stages.items():
        if s.get("kind") != "model" or sid not in {i for ids in bodies_map.values() for i in ids}:
            continue
        roles_used.setdefault(s["role"], []).append(sid)
    for role, sids in sorted(roles_used.items()):
        provs = [p for n in runner.roles["roles"][role] for p in [dict(runner.roles["providers"][n], name=n)] if p.get("enabled")]
        usable, missing = [], []
        for p in provs:
            exe = provider_exe(p)
            if exe and tools.which(exe, cfg):
                usable.append(p["name"])
                if exe in ("claude", "hermes") and exe not in resolved:
                    r = tools.resolve(exe, cfg)
                    if r:
                        resolved[exe] = {"path": r["path"], "how": r["how"]}
            else:
                missing.append("%s (%s)" % (p["name"], exe))
        if not usable:
            probs.append(problem("role:%s" % role, "no_usable_route", sids,
                                 "no enabled %s provider starts on this host; missing: %s" % (role, ", ".join(missing) or "none enabled"),
                                 [p["name"] for p in provs]))
        elif missing:
            warns.append({"id": "role:%s" % role, "detail": "providers that do not start here: %s" % ", ".join(missing)})
    return {"ok": not probs, "dryRun": False, "tools": resolved, "problems": probs, "warnings": warns,
            "stages": sorted({i for ids in bodies_map.values() for i in ids})}


def write_report(pkg, report):
    p = os.path.join(pkg, REPORT_REL)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as fh:
        json.dump(report, fh, indent=2)
        fh.write("\n")
