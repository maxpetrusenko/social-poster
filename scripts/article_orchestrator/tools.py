"""One place that resolves external tools (node, python3, ffprobe, ffmpeg, yt-dlp, hermes, claude, post-media).

Order, for every tool: candidates from tools.json (or the --tools-config file), then the PATH of this process, then the
documented fallback dirs (/opt/homebrew/bin, /usr/local/bin, ~/.local/bin, ~/.bun/bin). Child processes get a PATH that
holds the dirs of the tools resolved from the config, then the PATH they were given, then the fallback dirs that exist
(procutil.run_group applies it to every command the orchestrator starts), so a tool found by a fallback dir is also found
by the commands that tool starts itself (post-media runs ffprobe, a hermes call finds its own helpers).

Standard library only, Python 3.9. No process is started here.
"""
import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "tools.json")
_ALLOWED_KEYS = ("candidates", "needs_dir")


class ToolsConfigError(Exception):
    pass


_STATE = {"cfg": None}


def _expand(p):
    return os.path.expanduser(str(p))


def load_config(src=None):
    """src: None (tools.json next to this file), a path, or a dict. Keys of a user file replace the defaults per tool."""
    with open(CONFIG_PATH) as fh:
        cfg = json.load(fh)
    if src is not None:
        if isinstance(src, dict):
            user = src
        else:
            try:
                with open(src) as fh:
                    user = json.load(fh)
            except (OSError, ValueError) as ex:
                raise ToolsConfigError("tools config %s unreadable: %s" % (src, ex))
        if "fallback_dirs" in user:
            cfg["fallback_dirs"] = user["fallback_dirs"]
        for name, ent in (user.get("tools") or {}).items():
            cfg["tools"].setdefault(name, {}).update(ent)
    if not isinstance(cfg.get("fallback_dirs"), list) or not all(isinstance(d, str) for d in cfg["fallback_dirs"]):
        raise ToolsConfigError("fallback_dirs must be a list of paths")
    for name, ent in cfg["tools"].items():
        extra = set(ent) - set(_ALLOWED_KEYS)
        if extra:
            raise ToolsConfigError("tool %s: unknown keys %s" % (name, ", ".join(sorted(extra))))
        if not isinstance(ent.get("candidates", []), list):
            raise ToolsConfigError("tool %s: candidates must be a list" % name)
    return cfg


def configure(src=None):
    """Load a config and make it the process-wide one (procutil reads it for every child PATH). Returns it."""
    cfg = load_config(src)
    _STATE["cfg"] = cfg
    return cfg


def current():
    if _STATE["cfg"] is None:
        _STATE["cfg"] = load_config(None)
    return _STATE["cfg"]


def fallback_dirs(cfg=None):
    return [d for d in (_expand(x) for x in (cfg or current())["fallback_dirs"]) if os.path.isdir(d)]


def _is_exec(p):
    return os.path.isfile(p) and os.access(p, os.X_OK)


def _on_path(name, path_str):
    for d in (path_str or "").split(os.pathsep):
        if d:
            c = os.path.join(d, name)
            if _is_exec(c):
                return c
    return None


def resolve(name, cfg=None, path_str=None):
    """{"name", "path", "how"} (how: config | path | fallback) or None. A config candidate may be a file that is not
    executable (post-media.mjs): it counts when the file exists, and argv_for() starts it with node."""
    cfg = cfg or current()
    ent = cfg["tools"].get(name, {})
    for c in ent.get("candidates", []):
        p = _expand(c)
        if os.path.isabs(p) and os.path.isfile(p):
            return {"name": name, "path": p, "how": "config"}
    found = _on_path(name, os.environ.get("PATH", "") if path_str is None else path_str)
    if found:
        return {"name": name, "path": found, "how": "path"}
    for d in fallback_dirs(cfg):
        c = os.path.join(d, name)
        if _is_exec(c):
            return {"name": name, "path": c, "how": "fallback"}
    return None


def which(name, cfg=None):
    """Path of the tool, or None. Absolute paths are returned as they are when they exist."""
    if os.path.isabs(name):
        return name if os.path.isfile(name) else None
    r = resolve(name, cfg)
    return r["path"] if r else None


def argv_for(path, args=()):
    """argv that starts a resolved tool: a .mjs/.js file that is not executable runs under node."""
    if path.endswith((".mjs", ".js")) and not _is_exec(path):
        node = which("node") or "node"
        return [node, path] + list(args)
    return [path] + list(args)


def skill_dir(path):
    """The skill directory of a resolved post-media path: <skill>/bin/post-media.mjs -> <skill>."""
    return os.path.dirname(os.path.dirname(os.path.realpath(path)))


def configured_dirs(cfg=None):
    """Directories of the tools the config names and that exist (the dirs a child PATH leads with)."""
    cfg = cfg or current()
    out = []
    for name, ent in cfg["tools"].items():
        for c in ent.get("candidates", []):
            p = _expand(c)
            if os.path.isabs(p) and os.path.isfile(p):
                d = os.path.dirname(p)
                if d not in out:
                    out.append(d)
                break
    return out


def augment_path(path_str, cfg=None):
    """configured tool dirs, then the given PATH, then the fallback dirs that exist and are not in it yet."""
    cfg = cfg or current()
    given = [d for d in (path_str or "").split(os.pathsep) if d]
    lead = [d for d in configured_dirs(cfg) if d not in given]
    tail = [d for d in fallback_dirs(cfg) if d not in given and d not in lead]
    return os.pathsep.join(lead + given + tail)


def child_env(env):
    """env with an augmented PATH. env None = a copy of this process's environment. An env without PATH is left alone
    (a caller that builds an environment from nothing keeps what it built)."""
    out = dict(os.environ if env is None else env)
    if "PATH" in out:
        out["PATH"] = augment_path(out["PATH"])
    return out
