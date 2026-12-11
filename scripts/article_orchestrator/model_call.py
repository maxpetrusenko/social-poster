"""One place for every model call.

Providers: claude_cli (`claude -p --output-format json`), exec (any command template from roles.json),
fake (dry-run). Typed failures: QuotaExceeded, AuthRequired, Timeout, Malformed (plus ProviderUnavailable,
ProviderFailed, ForbiddenCredential). QuotaExceeded, AuthRequired and ProviderUnavailable move to the next
provider of the role and the call is logged `fallback_used`; nothing retries the same provider blindly.

Usage parsing for claude_cli is copied from manager scripts/bizops/bizops-owner-tick (parse_llm_output,
lines 446-480): usage.input_tokens, output_tokens, cache_read_input_tokens, cache_creation_input_tokens.
"""
import json
import os
import re
import shutil
import tempfile
import time

try:
    from . import procutil
except ImportError:  # pragma: no cover
    import procutil

HERE = os.path.dirname(os.path.abspath(__file__))
FORBIDDEN_ENV = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY",
                 "GOOGLE_GENERATIVE_AI_API_KEY")
DEEPSEEK_ENV = ("DEEPSEEK_API_KEY",)


class ModelError(Exception):
    reason = "model_error"

    def __init__(self, message="", provider=None, stderr="", exit_code=None):
        Exception.__init__(self, message)
        self.provider = provider
        self.stderr = stderr
        self.exit_code = exit_code


class QuotaExceeded(ModelError):
    reason = "QuotaExceeded"


class AuthRequired(ModelError):
    reason = "AuthRequired"


class Malformed(ModelError):
    reason = "Malformed"


class ProviderUnavailable(ModelError):
    reason = "ProviderUnavailable"


class ProviderFailed(ModelError):
    reason = "ProviderFailed"


class ForbiddenCredential(ModelError):
    reason = "ForbiddenCredential"


class IndependenceError(ModelError):
    reason = "IndependenceError"


class Timeout(ModelError, procutil.ProcTimeout):
    reason = "Timeout"

    def __init__(self, message="", provider=None, stderr="", exit_code=None, seconds=None):
        ModelError.__init__(self, message, provider, stderr, exit_code)
        self.stdout = ""
        self.seconds = seconds


class AllProvidersFailed(ModelError):
    reason = "AllProvidersFailed"


def load_json(path):
    with open(path) as fh:
        return json.load(fh)


_PATTERN_CACHE = {}


def load_patterns(path=None):
    path = path or os.path.join(HERE, "failure_patterns.json")
    if path not in _PATTERN_CACHE:
        data = load_json(path)
        _PATTERN_CACHE[path] = {k: [re.compile(p, re.I) for p in v] for k, v in data.items() if not k.startswith("_")}
    return _PATTERN_CACHE[path]


def classify(text, patterns=None):
    """Return QuotaExceeded, AuthRequired or None for the text of a failed call."""
    patterns = patterns or load_patterns()
    for name, cls in (("QuotaExceeded", QuotaExceeded), ("AuthRequired", AuthRequired)):
        for rx in patterns.get(name, []):
            if rx.search(text or ""):
                return cls
    return None


def provider_env(provider_name, base_env=None, extra=None):
    """Child env for a provider call; refuses when a metered API key is present (subscription routes only)."""
    env = dict(os.environ if base_env is None else base_env)
    if extra:
        env.update(extra)
    present = [k for k in FORBIDDEN_ENV if env.get(k)]
    if present:
        raise ForbiddenCredential("refusing provider call: %s set in the environment (subscription routes only)"
                                  % ", ".join(present), provider=provider_name)
    if provider_name != "deepseek":
        for k in DEEPSEEK_ENV:
            env.pop(k, None)
    return env


# ---------------------------------------------------------------- roles

def load_roles(path=None):
    return load_json(path or os.path.join(HERE, "roles.json"))


def role_providers(roles, role, only=None, exclude=()):
    """Ordered enabled provider dicts (with name) for a role."""
    if role not in roles["roles"]:
        raise KeyError("unknown role %s" % role)
    out = []
    for name in roles["roles"][role]:
        p = dict(roles["providers"][name])
        p["name"] = name
        if not p.get("enabled", False):
            continue
        if only is not None and name not in only:
            continue
        if name in exclude:
            continue
        out.append(p)
    return out


def check_independence(roles, allow_degraded=False, gated=("judge", "verifier")):
    """Writer family must differ from judge and verifier family (first enabled provider of each)."""
    def family(role):
        ps = role_providers(roles, role)
        return ps[0]["family"] if ps else None
    writer = family("writer")
    clashes = []
    if writer is None:
        clashes.append("writer has no enabled provider")
    for r in gated:
        f = family(r)
        if f is None:
            clashes.append("%s has no enabled provider" % r)
        elif f == writer:
            clashes.append("writer family %s equals %s family" % (writer, r))
    if not clashes:
        return {"independence": "full", "reason": None}
    reason = "; ".join(clashes)
    if allow_degraded:
        return {"independence": "degraded", "reason": reason}
    raise IndependenceError("independence check failed: " + reason)


# ---------------------------------------------------------------- results

class ModelResult(object):
    def __init__(self, text, provider, model, family, usage, usage_reason, exit_code, stderr, attempts):
        self.text = text
        self.provider = provider
        self.model = model
        self.family = family
        self.usage = usage
        self.usage_reason = usage_reason
        self.exit_code = exit_code
        self.stderr = stderr
        self.attempts = attempts


def parse_claude_envelope(stdout):
    """-> (text, usage dict or None, error string). Copied logic: bizops-owner-tick parse_llm_output."""
    try:
        outer = json.loads(stdout)
    except ValueError:
        return None, None, "output is not JSON"
    if not isinstance(outer, dict):
        return None, None, "output is not a JSON object"
    u = outer.get("usage") or {}
    usage = None
    if u:
        usage = {"input": int(u.get("input_tokens") or 0), "output": int(u.get("output_tokens") or 0),
                 "cache_read": int(u.get("cache_read_input_tokens") or 0),
                 "cache_creation": int(u.get("cache_creation_input_tokens") or 0)}
    if outer.get("is_error"):
        return None, usage, "claude reported error: %s" % str(outer.get("result"))[:300]
    text = outer.get("result")
    if not isinstance(text, str) or not text.strip():
        return None, usage, "no result text"
    return text, usage, ""


def _read_usage_file(path):
    try:
        d = load_json(path)
    except Exception:
        return None
    if not isinstance(d, dict):
        return None
    def pick(*keys):
        for k in keys:
            if d.get(k) is not None:
                try:
                    return int(d[k])
                except (TypeError, ValueError):
                    pass
        return None
    out = {"input": pick("input_tokens", "prompt_tokens", "input"),
           "output": pick("output_tokens", "completion_tokens", "output"),
           "cache_read": pick("cache_read_tokens", "cache_read_input_tokens", "cache_read"),
           "cache_creation": pick("cache_write_tokens", "cache_creation_input_tokens", "cache_creation")}
    return out if any(v is not None for v in out.values()) else None


def _fail_from_output(provider, rc, out, err, patterns):
    text = (err or "") + "\n" + (out or "")
    cls = classify(text, patterns)
    if cls:
        return cls("%s: %s" % (cls.reason, text.strip()[:200]), provider["name"], err, rc)
    return ProviderFailed("exit %s: %s" % (rc, text.strip()[:200]), provider["name"], err, rc)


def run_claude_cli(provider, prompt, timeout, env, cwd, patterns):
    exe = os.environ.get("ORCH_CLAUDE_BIN") or provider.get("bin") or shutil.which("claude") \
        or os.path.expanduser("~/.local/bin/claude")
    argv = [exe, "-p", "--output-format", "json", "--model", provider["model"], "--tools", "",
            "--no-session-persistence", "--disable-slash-commands", "--strict-mcp-config"] + list(provider.get("extra_args", []))
    try:
        rc, out, err = procutil.run_group(argv, timeout, input_text=prompt, env=env, cwd=cwd)
    except procutil.ProcTimeout as ex:
        raise Timeout(str(ex), provider["name"], ex.stderr, 124, ex.seconds)
    except OSError as ex:
        raise ProviderUnavailable("cannot run claude: %s" % ex, provider["name"], str(ex), 127)
    text, usage, perr = parse_claude_envelope(out) if out.strip() else (None, None, "empty output")
    if rc != 0 or (perr and perr.startswith("claude reported error")):
        raise _fail_from_output(provider, rc, out, err, patterns)
    if perr:
        raise Malformed(perr, provider["name"], err, rc)
    return text, usage, None if usage else "claude json envelope carried no usage", rc, err


def run_exec(provider, prompt, timeout, env, cwd, patterns):
    tmp = tempfile.mkdtemp(prefix="orch-call-")
    try:
        prompt_file = os.path.join(tmp, "prompt.txt")
        usage_file = os.path.join(tmp, "usage.json")
        with open(prompt_file, "w") as fh:
            fh.write(prompt)
        subs = {"{prompt_file}": prompt_file, "{prompt}": prompt, "{model}": provider.get("model", ""),
                "{usage_file}": usage_file}
        argv = []
        for a in provider["cmd"]:
            for k, v in subs.items():
                a = a.replace(k, v)
            argv.append(a)
        via = provider.get("prompt_via", "stdin")
        try:
            rc, out, err = procutil.run_group(argv, timeout, input_text=prompt if via == "stdin" else None, env=env, cwd=cwd)
        except procutil.ProcTimeout as ex:
            raise Timeout(str(ex), provider["name"], ex.stderr, 124, ex.seconds)
        except OSError as ex:
            raise ProviderUnavailable("cannot run %s: %s" % (argv[0], ex), provider["name"], str(ex), 127)
        if rc != 0:
            raise _fail_from_output(provider, rc, out, err, patterns)
        if not (out or "").strip():
            raise Malformed("empty output", provider["name"], err, rc)
        usage = _read_usage_file(usage_file) if os.path.exists(usage_file) else None
        reason = None if usage else "exec provider %s reported no usage" % provider["name"]
        return out.strip(), usage, reason, rc, err
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def run_fake(provider, prompt, timeout, fake_text):
    delay = float(provider.get("delay_s", 0) or 0)
    if delay:
        time.sleep(delay)
    text = fake_text if fake_text is not None else "fake output for %s" % provider["name"]
    return text, None, "fake provider (dry run), no tokens", 0, ""


def now_iso(ts=None):
    ts = time.time() if ts is None else ts
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ts)) + ".%03dZ" % int((ts % 1) * 1000)


def call_role(roles, role, prompt, deadline, on_attempt=None, only=None, exclude=(), skip_families=(),
              fake=False, fake_text=None, cwd=None, patterns=None, after_fallback=False, providers=None):
    """Call the first working provider of a role. deadline is a time.monotonic() value.

    on_attempt(dict) gets one dict per provider attempt: provider, model, family, start, end, seconds, status,
    usage, usage_reason, exit_code, stderr, reason, error.
    """
    patterns = patterns or load_patterns()
    plist = providers if providers is not None else role_providers(roles, role, only=only, exclude=exclude)
    if skip_families:
        plist = [p for p in plist if p.get("family") not in skip_families]
    if not plist:
        raise AllProvidersFailed("no enabled provider for role %s" % role)
    attempts = []
    failed_before = bool(after_fallback)
    last = None
    for p in plist:
        t0, w0 = time.monotonic(), time.time()
        row = {"provider": ("fake/" if fake else "") + p["name"], "model": p.get("model"), "family": p.get("family"), "start": now_iso(w0),
               "usage": None, "usage_reason": None, "exit_code": None, "stderr": "", "reason": None}

        def finish(status, **kw):
            row.update(kw)
            row["status"] = status
            row["end"] = now_iso()
            row["seconds"] = round(time.monotonic() - t0, 3)
            attempts.append(row)
            if on_attempt:
                on_attempt(row)

        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise Timeout("stage deadline reached before call", p["name"], "", 124, 0.0)
            if fake or p.get("kind") == "fake":
                text, usage, ureason, rc, err = run_fake(p, prompt, remaining, fake_text)
            else:
                env = provider_env(p["name"], extra=p.get("env"))
                if p["kind"] == "claude_cli":
                    text, usage, ureason, rc, err = run_claude_cli(p, prompt, remaining, env, cwd, patterns)
                elif p["kind"] == "exec":
                    text, usage, ureason, rc, err = run_exec(p, prompt, remaining, env, cwd, patterns)
                else:
                    raise ProviderFailed("unknown provider kind %s" % p.get("kind"), p["name"])
        except (QuotaExceeded, AuthRequired, ProviderUnavailable) as ex:
            finish("failed", reason=ex.reason, exit_code=ex.exit_code, stderr=ex.stderr or str(ex), error=str(ex))
            failed_before = True
            last = ex
            continue
        except Timeout as ex:
            finish("timeout", reason="Timeout", exit_code=124, stderr=ex.stderr or str(ex), error=str(ex))
            raise
        except ModelError as ex:
            finish("failed", reason=ex.reason, exit_code=ex.exit_code, stderr=ex.stderr or str(ex), error=str(ex))
            raise
        finish("fallback_used" if failed_before else "ok", usage=usage, usage_reason=ureason, exit_code=rc,
               stderr=err or "")
        return ModelResult(text, p["name"], p.get("model"), p.get("family"), usage, ureason, rc, err, attempts)
    raise AllProvidersFailed("every provider of role %s failed (last: %s)" % (role, last), stderr=str(last or ""))
