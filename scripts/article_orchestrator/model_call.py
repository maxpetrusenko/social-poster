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
    from .redact import redact
except ImportError:  # pragma: no cover
    import procutil
    from redact import redact

HERE = os.path.dirname(os.path.abspath(__file__))
FORBIDDEN_ENV = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY",
                 "GOOGLE_GENERATIVE_AI_API_KEY")
DEEPSEEK_ENV = ("DEEPSEEK_API_KEY",)
ALLOW_ENV_ONLY = ("DEEPSEEK_API_KEY",)
API_KEY_VAR = re.compile(r"(?:^|_)API_?KEY$", re.I)
SHORT_STDOUT = 300  # stdout up to this many chars may be an error message instead of content


class ModelError(Exception):
    reason = "model_error"

    def __init__(self, message="", provider=None, stderr="", exit_code=None):
        Exception.__init__(self, redact(message))
        self.provider = provider
        self.stderr = redact(stderr)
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
        prefix = data.get("prefix", "^")
        out = {}
        for cls in ("QuotaExceeded", "AuthRequired"):
            out[cls] = {"line": [re.compile(prefix + "(?:" + p + ")", re.I) for p in data[cls]["line"]],
                        "structured": [re.compile(p, re.I) for p in data[cls]["structured"]]}
        _PATTERN_CACHE[path] = out
    return _PATTERN_CACHE[path]


def classify(stderr="", stdout="", structured="", patterns=None):
    """Return QuotaExceeded, AuthRequired or None.

    Only places an error can appear are scanned: stderr lines, stdout when it is short (a whole-output error
    message, never an article), and a structured error field. Line patterns are anchored to the start of a line.
    """
    patterns = patterns or load_patterns()
    lines = [l.strip() for l in (stderr or "").splitlines()]
    if stdout and len(stdout.strip()) <= SHORT_STDOUT:
        lines += [l.strip() for l in stdout.splitlines()]
    for name, cls in (("QuotaExceeded", QuotaExceeded), ("AuthRequired", AuthRequired)):
        for line in lines:
            if line and len(line) <= 400 and any(rx.search(line) for rx in patterns[name]["line"]):
                return cls
        if structured and any(rx.search(structured) for rx in patterns[name]["structured"]):
            return cls
    return None


def provider_env(provider, base_env=None):
    """Child env for a provider call (provider is the config dict with a name).

    Refuses when a metered API key is present (subscription routes only). Any other *_API_KEY variable is
    removed unless the provider lists it in allow_env, which is accepted only as ["DEEPSEEK_API_KEY"] on a
    provider whose billing is api_backup. No provider is trusted by its name.
    """
    if isinstance(provider, str):
        provider = {"name": provider}
    name = provider.get("name")
    env = dict(os.environ if base_env is None else base_env)
    if provider.get("env"):
        env.update(provider["env"])
    present = [k for k in FORBIDDEN_ENV if env.get(k)]
    if present:
        raise ForbiddenCredential("refusing provider call: %s set in the environment (subscription routes only)"
                                  % ", ".join(present), provider=name)
    allow = list(provider.get("allow_env") or [])
    if allow and (provider.get("billing") != "api_backup" or any(a not in ALLOW_ENV_ONLY for a in allow)):
        raise ForbiddenCredential("allow_env %s is only valid as %s on a billing api_backup provider"
                                  % (allow, list(ALLOW_ENV_ONLY)), provider=name)
    for k in list(env):
        if API_KEY_VAR.search(k) and k not in allow:
            env.pop(k, None)
    return env


# ---------------------------------------------------------------- roles

class RolesError(Exception):
    pass


def validate_roles(roles):
    """Every provider declares billing and evidence; the first enabled provider of every role is subscription."""
    for name, p in roles["providers"].items():
        if p.get("billing") not in ("subscription", "api_backup"):
            raise RolesError("provider %s: billing must be subscription or api_backup" % name)
        if not p.get("billing_evidence"):
            raise RolesError("provider %s: billing_evidence is required" % name)
        for a in p.get("allow_env") or []:
            if a not in ALLOW_ENV_ONLY or p["billing"] != "api_backup":
                raise RolesError("provider %s: allow_env only [DEEPSEEK_API_KEY] on api_backup" % name)
        if p.get("kind") == "exec" and any("{prompt}" in a for a in p.get("cmd", [])):
            raise RolesError("provider %s: the prompt must not go on argv; use {prompt_file} or stdin" % name)
    for role, names in roles["roles"].items():
        enabled = [roles["providers"][n] for n in names if roles["providers"][n].get("enabled")]
        if enabled and enabled[0]["billing"] != "subscription":
            raise RolesError("role %s: first enabled provider must be billing subscription" % role)
    return roles


def load_roles(path=None):
    return validate_roles(load_json(path or os.path.join(HERE, "roles.json")))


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
        ps = role_providers(roles, role) if role in roles["roles"] else []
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


def _usage_from(mapping, keys):
    """Dict of the four usage fields, None where absent (never 0), plus a reason when anything is missing."""
    usage = {}
    for key in keys:
        out, names = key[0], key[1:]
        val = None
        for n in names:
            if mapping.get(n) is not None:
                try:
                    val = int(mapping[n])
                    break
                except (TypeError, ValueError):
                    pass
        usage[out] = val
    missing = [k for k, v in usage.items() if v is None]
    if len(missing) == len(usage):
        return None, "provider reported no usage fields"
    return usage, ("usage fields missing: %s" % ", ".join(missing)) if missing else None


def parse_claude_envelope(stdout):
    """-> (text, usage dict or None, usage_reason, error string, structured error text).

    Usage parsing follows bizops-owner-tick parse_llm_output, except an absent field is None, not 0."""
    try:
        outer = json.loads(stdout)
    except ValueError:
        return None, None, "no usage (output not JSON)", "output is not JSON", ""
    if not isinstance(outer, dict):
        return None, None, "no usage (output not an object)", "output is not a JSON object", ""
    usage, reason = _usage_from(outer.get("usage") or {}, (
        ("input", "input_tokens"), ("output", "output_tokens"), ("cache_read", "cache_read_input_tokens"),
        ("cache_creation", "cache_creation_input_tokens")))
    if outer.get("is_error"):
        return None, usage, reason, "claude reported error", str(outer.get("result") or "")
    text = outer.get("result")
    if not isinstance(text, str) or not text.strip():
        return None, usage, reason, "no result text", ""
    return text, usage, reason, "", ""


def _read_usage_file(path):
    try:
        d = load_json(path)
    except Exception:
        return None, "usage file unreadable"
    if not isinstance(d, dict):
        return None, "usage file not an object"
    return _usage_from(d, (("input", "input_tokens", "prompt_tokens"), ("output", "output_tokens", "completion_tokens"),
                           ("cache_read", "cache_read_tokens", "cache_read_input_tokens"),
                           ("cache_creation", "cache_write_tokens", "cache_creation_input_tokens")))


def _fail(provider, rc, out, err, patterns, structured=""):
    cls = classify(err, out, structured, patterns)
    msg = ((err or "").strip() or (out or "").strip() or structured)[:200]
    if cls:
        return cls("%s: %s" % (cls.reason, msg), provider["name"], err, rc)
    return ProviderFailed("exit %s: %s" % (rc, msg), provider["name"], err, rc)


def run_claude_cli(provider, prompt, timeout, env, cwd, patterns):
    exe = os.environ.get("ORCH_CLAUDE_BIN") or provider.get("bin") or shutil.which("claude") \
        or os.path.expanduser("~/.local/bin/claude")
    argv = [exe, "-p", "--output-format", "json", "--model", provider["model"], "--tools", "",
            "--no-session-persistence", "--disable-slash-commands", "--strict-mcp-config"] + list(provider.get("extra_args", []))
    scratch = tempfile.mkdtemp(prefix="orch-call-")
    try:
        try:
            rc, out, err = procutil.run_group(argv, timeout, input_text=prompt, env=env, cwd=scratch)
        except procutil.ProcTimeout as ex:
            raise Timeout(str(ex), provider["name"], ex.stderr, 124, ex.seconds)
        except OSError as ex:
            raise ProviderUnavailable("cannot run claude: %s" % ex, provider["name"], str(ex), 127)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    text, usage, ureason, perr, structured = parse_claude_envelope(out) if out.strip() else (None, None, "no usage (empty output)", "empty output", "")
    if rc != 0 or perr == "claude reported error":
        raise _fail(provider, rc, "", err, patterns, structured or out[:300])
    cls = classify(err, "", "", patterns)
    if cls:
        raise cls("%s on stderr: %s" % (cls.reason, (err or "").strip()[:200]), provider["name"], err, rc)
    if perr:
        raise Malformed(perr, provider["name"], err, rc)
    return text, usage, ureason, rc, err


def run_exec(provider, prompt, timeout, env, cwd, patterns):
    tmp = tempfile.mkdtemp(prefix="orch-call-")
    try:
        prompt_file = os.path.join(tmp, "prompt.txt")
        usage_file = os.path.join(tmp, "usage.json")
        with open(prompt_file, "w") as fh:
            fh.write(prompt)
        subs = {"{prompt_file}": prompt_file, "{model}": provider.get("model", ""), "{usage_file}": usage_file}
        argv = []
        for a in provider["cmd"]:
            if "{prompt}" in a:
                raise ProviderFailed("prompt placeholder on argv is not allowed", provider["name"])
            for k, v in subs.items():
                a = a.replace(k, v)
            argv.append(a)
        via = provider.get("prompt_via", "stdin")
        try:
            rc, out, err = procutil.run_group(argv, timeout, input_text=prompt if via == "stdin" else None, env=env, cwd=tmp)
        except procutil.ProcTimeout as ex:
            raise Timeout(str(ex), provider["name"], ex.stderr, 124, ex.seconds)
        except OSError as ex:
            raise ProviderUnavailable("cannot run %s: %s" % (argv[0], ex), provider["name"], str(ex), 127)
        if rc != 0:
            raise _fail(provider, rc, out, err, patterns)
        # exit 0 can still be an error message as the whole output
        cls = classify(err, out, "", patterns)
        if cls:
            raise cls("%s with exit 0: %s" % (cls.reason, ((err or "") + (out or "")).strip()[:200]), provider["name"], err, rc)
        if not (out or "").strip():
            raise Malformed("empty output", provider["name"], err, rc)
        usage, reason = (None, "provider reported no usage file")
        if os.path.exists(usage_file):
            usage, reason = _read_usage_file(usage_file)
        elif "{usage_file}" not in " ".join(provider["cmd"]):
            reason = "exec provider %s has no usage_file support" % provider["name"]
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

    on_attempt(dict) gets one dict per provider attempt: provider, model, family, billing, start, end, seconds,
    status, usage, usage_reason, exit_code, stderr, reason, error. Text fields are redacted.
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
        row = {"provider": ("fake/" if fake else "") + p["name"], "model": p.get("model"), "family": p.get("family"),
               "billing": "fake" if fake else p.get("billing"), "start": now_iso(w0),
               "usage": None, "usage_reason": None, "exit_code": None, "stderr": "", "reason": None}

        def finish(status, **kw):
            kw = {k: (redact(v) if isinstance(v, str) else v) for k, v in kw.items()}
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
                env = provider_env(p)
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
