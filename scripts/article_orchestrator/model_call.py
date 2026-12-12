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
import threading
import time

try:
    from . import procutil, tools
    from .redact import redact
except ImportError:  # pragma: no cover
    import procutil
    import tools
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


class ProviderMismatch(ModelError):
    """The provider or model that answered is not the one requested (silent substitution)."""
    reason = "ProviderMismatch"


class UnverifiedProvider(ProviderMismatch):
    """The provider cannot report what it ran; refused for judge, taste and verifier roles."""
    reason = "unverified_provider"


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


class GatewayTransport(ProviderFailed):
    """One Hermes call died because the Hermes gateway could not be reached (retried by run_exec_retrying)."""
    reason = "gateway_transport"


class GatewayUnreachable(ProviderFailed):
    """The Hermes gateway stayed unreachable for every allowed attempt, or the stage deadline left no room to wait."""

    def __init__(self, message="", provider=None, stderr="", exit_code=None, attempts=0, extra=None):
        ProviderFailed.__init__(self, message, provider, stderr, exit_code)
        self.attempts = attempts
        self.reason = "hermes_gateway_unreachable_after_%d_attempts" % attempts
        self.extra = extra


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


# ---------------------------------------------------------------- hermes gateway transport failures
# One table decides what counts as a gateway transport failure. A failure is transport only when the call exited
# non-zero AND a line of stderr (or of a short stdout) matches. Seen on the mini 2026-12-11 (proof run 5, the gateway
# process restarted mid-run): exit 1, stderr `Error: Gateway inaccessible: incomplete_control_response`.
# Anything else (model timeout, empty reply, schema failure, other exits) is not transport and is never retried.
# A refused or reset connection counts only on a line that also names the gateway or its local address: a reset by an
# upstream model provider is not a gateway drop.
GATEWAY_CONTEXT = r"(?:\bgateway\b|127\.0\.0\.1|\blocalhost\b|\[::1\])"
# Strings the Hermes CLI prints (hermes_cli/gateway_client.py connect_gateway, read on the mini 2026-12-11):
#   Gateway <state>: <reason_code or not_ready>   state = draining | starting | absent | conflict | incompatible | inaccessible
#   Gateway could not start: <startup report>     Gateway disconnected; turn outcome is unknown ...
#   Gateway disconnected before the request was sent; nothing was sent.   Gateway connection failed; no local fallback
# Retried: draining and starting/absent (the gateway is exiting, restarting or not up yet; seen: `Gateway draining: not_ready`),
# `Gateway inaccessible` only with the transient reasons incomplete_control_response (seen) and control_timeout.
# Left out on purpose: the "nothing was sent" disconnect (NOT_SENT is raised per RPC, so a follow-up RPC can print it while the
# turn is already running and a retry could bill the turn twice); inaccessible with any other reason (profile_mismatch, authorization,
# unsafe_* and invalid_* are configuration or auth faults), conflict and incompatible (need an operator or an update),
# `could not start` (the daemon crashed on startup: not transient), `outcome is unknown` (the request may have been
# processed), `connection failed; no local fallback` (also raised for OSErrors after the request was sent).
GATEWAY_TRANSPORT_PATTERNS = (
    # anchored to the start of a stderr line (the CLI prints `Error: Gateway <state>: <reason>`), so quoted text mid-line never matches
    ("gateway_inaccessible", re.compile(r"^(?:Error: )?Gateway inaccessible: (?:incomplete_control_response|control_timeout)\b", re.I)),
    ("gateway_draining", re.compile(r"^(?:Error: )?Gateway draining: ", re.I)),
    ("gateway_starting", re.compile(r"^(?:Error: )?Gateway (?:starting|absent): ", re.I)),
    ("connection_refused", re.compile(GATEWAY_CONTEXT + r".*(?:\bconnection refused\b|\bECONNREFUSED\b)|"
                                      r"(?:\bconnection refused\b|\bECONNREFUSED\b).*" + GATEWAY_CONTEXT, re.I)),
    ("connection_reset", re.compile(GATEWAY_CONTEXT + r".*(?:\bconnection reset\b|\bECONNRESET\b)|"
                                    r"(?:\bconnection reset\b|\bECONNRESET\b).*" + GATEWAY_CONTEXT, re.I)),
    ("gateway_unreachable", re.compile(r"\bgateway\b.{0,40}\b(?:unreachable|not reachable|unavailable|not running)\b", re.I)),
)
GATEWAY_RETRY_WAITS = (20, 60)  # seconds before retry 1 and retry 2: at most 3 attempts in all
GATEWAY_MIN_ATTEMPT_S = 10  # a retry needs this much budget left after its wait, or the call fails now
_sleep = time.sleep  # tests replace this and the waits so they never sleep


def is_hermes(provider):
    cmd = provider.get("cmd") or []
    return provider.get("kind") == "exec" and bool(cmd) and os.path.basename(str(cmd[0])) == "hermes"


def note_gateway_down(ctx, ex, p):
    """Record on the stage context that provider p's call failed because the Hermes gateway stayed unreachable."""
    if isinstance(ex, GatewayUnreachable):
        with _GATEWAY_MARK:
            ctx.gateway_down_by = p["name"]


_GATEWAY_MARK = threading.Lock()  # guards only the read-modify-write of a stage context's marker; the state is per context


def clear_gateway_down(ctx):
    """A Hermes call of this stage succeeded: the gateway is back, other Hermes routes may run again."""
    with _GATEWAY_MARK:
        if isinstance(getattr(ctx, "gateway_down_by", None), str):
            ctx.gateway_down_by = None


def is_gateway_probe(ctx, p):
    """The route p already ended hermes_gateway_unreachable_* in this stage: its next call is one probe, no waits."""
    return is_hermes(p) and getattr(ctx, "gateway_down_by", None) == p["name"]


def skip_for_gateway(ctx, p):
    """True for a Hermes route other than the one that found the gateway down: it would only wait on the same dead gateway,
    and a paid fallback route must not be reached merely because the gateway was down."""
    by = getattr(ctx, "gateway_down_by", None)
    return isinstance(by, str) and by != p["name"] and is_hermes(p)


def gateway_transport_reason(rc, stderr=""):
    """Name of the matching transport pattern, or None. rc 0 is never transport. stderr only, never stdout."""
    if rc in (0, None):
        return None
    lines = [l.strip() for l in (stderr or "").splitlines()]
    for name, rx in GATEWAY_TRANSPORT_PATTERNS:
        if any(l and len(l) <= 400 and rx.search(l) for l in lines):
            return name
    return None


BASE_ENV = ("PATH", "HOME", "LANG", "TMPDIR")


def provider_env(provider, base_env=None):
    """Child env for a provider call: an allowlist, built from nothing.

    Passes PATH, HOME, LANG, TMPDIR and the names the provider lists in allow_env (and nothing else, so
    FOO_TOKEN, AWS_SECRET_ACCESS_KEY and every *_API_KEY stay behind). Refuses when a metered API key is present
    in the parent environment (subscription routes only). allow_env may not name a forbidden key, and
    DEEPSEEK_API_KEY only on a provider with billing api_backup. No provider is trusted by its name.
    """
    if isinstance(provider, str):
        provider = {"name": provider}
    name = provider.get("name")
    parent = dict(os.environ if base_env is None else base_env)
    present = [k for k in FORBIDDEN_ENV if parent.get(k)]
    if present:
        raise ForbiddenCredential("refusing provider call: %s set in the environment (subscription routes only)"
                                  % ", ".join(present), provider=name)
    allow = list(provider.get("allow_env") or [])
    bad = check_allow_env(provider)
    if bad:
        raise ForbiddenCredential(bad, provider=name)
    env = {k: parent[k] for k in BASE_ENV if k in parent}
    for k in allow:
        if k in parent:
            env[k] = parent[k]
    if provider.get("env"):
        env.update({k: v for k, v in provider["env"].items() if k not in FORBIDDEN_ENV})
    return env


def check_allow_env(provider):
    """Error text if allow_env names something it may not, else None."""
    for a in provider.get("allow_env") or []:
        if a in FORBIDDEN_ENV:
            return "allow_env may not name %s" % a
        if a in ALLOW_ENV_ONLY and provider.get("billing") != "api_backup":
            return "allow_env %s is only valid on a billing api_backup provider" % a
        if API_KEY_VAR.search(a) and a not in ALLOW_ENV_ONLY:
            return "allow_env may not name the API key variable %s" % a
    return None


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
        err = check_allow_env(p)
        if err:
            raise RolesError("provider %s: %s" % (name, err))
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
    """Config-time check, scoped to what call time can enforce.

    A judge or verifier role needs at least one enabled provider outside the first enabled writer provider's family and
    outside every enabled reviser family (a judge is never the reviser's family). "full" means such a route exists. It
    does NOT mean the first route of the role is independent: call time skips the families that wrote or revised the text
    and, in the feedback round, the feedback family, but only for authors the stage log knows. When the writer family
    is not in the stage log (a package written outside the orchestrator) the writer part is unchecked, and the result
    says so in `notes`. The feedback family is unknown until the round runs and is checked per call (rounds.py)."""
    def families(role):
        ps = role_providers(roles, role) if role in roles["roles"] else []
        return [p["family"] for p in ps]
    wf = families("writer")
    writer = wf[0] if wf else None
    revisers = set(families("reviser"))
    clashes, notes = [], []
    if writer is None:
        clashes.append("writer has no enabled provider")
    for r in gated:
        fs = families(r)
        if not fs:
            clashes.append("%s has no enabled provider" % r)
            continue
        if all(f == writer for f in fs):
            clashes.append("writer family %s equals %s family" % (writer, r))
        elif all(f == writer or f in revisers for f in fs):
            clashes.append("writer family %s or reviser family %s equals every %s family" % (writer, ",".join(sorted(revisers)), r))
        elif fs[0] == writer or fs[0] in revisers:
            notes.append("first %s route is family %s (writer or reviser): skipped at call time, only when the writer family "
                         "is known from the stage log" % (r, fs[0]))
    if not clashes:
        return {"independence": "full", "reason": None, "notes": notes}
    reason = "; ".join(clashes)
    if allow_degraded:
        return {"independence": "degraded", "reason": reason, "notes": notes}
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
    """-> (usage, reason, reported {provider, model}) from a Hermes --usage-file report."""
    try:
        d = load_json(path)
    except Exception:
        return None, "usage file unreadable", {}
    if not isinstance(d, dict):
        return None, "usage file not an object", {}
    reported = {"provider": d.get("provider"), "model": d.get("model"), "cost_usd_est": d.get("estimated_cost_usd")}
    usage, reason = _usage_from(d, (("input", "input_tokens", "prompt_tokens"), ("output", "output_tokens", "completion_tokens"),
                           ("cache_read", "cache_read_tokens", "cache_read_input_tokens"),
                           ("cache_creation", "cache_write_tokens", "cache_creation_input_tokens")))
    return usage, reason, reported


def verify_served(p, reported, role):
    """Compare what the call reports it ran with what was requested.

    Returns "verified" or "unverified" (writer role only); raises ProviderMismatch on a different provider or
    model, and UnverifiedProvider when nothing is reported and the role is not the writer.
    """
    req_model = p.get("model")
    req_provider = "claude" if p.get("kind") == "claude_cli" else p.get("expect_provider")
    rp = "claude" if p.get("kind") == "claude_cli" and reported.get("model") else reported.get("provider")
    rm = reported.get("model")
    if rp is None or rm is None or req_provider is None:
        if role != "writer":
            raise UnverifiedProvider("provider %s cannot report what it ran (provider %s, model %s); refused for role %s"
                                     % (p["name"], rp, rm, role), p["name"])
        return "unverified"
    models = [m for m in str(rm).split(",") if m]
    model_ok = any(req_model == m or (p.get("kind") == "claude_cli" and req_model in m) for m in models)
    if rp != req_provider or not model_ok:
        raise ProviderMismatch("requested provider %s model %s, reported provider %s model %s"
                               % (req_provider, req_model, rp, rm), p["name"])
    return "verified"


def _fail(provider, rc, out, err, patterns, structured=""):
    cls = classify(err, out, structured, patterns)
    msg = ((err or "").strip() or (out or "").strip() or structured)[:200]
    if cls:
        return cls("%s: %s" % (cls.reason, msg), provider["name"], err, rc)
    return ProviderFailed("exit %s: %s" % (rc, msg), provider["name"], err, rc)


def run_claude_cli(provider, prompt, timeout, env, cwd, patterns):
    exe = os.environ.get("ORCH_CLAUDE_BIN") or provider.get("bin") or tools.which("claude") \
        or os.path.expanduser("~/.local/bin/claude")
    # --setting-sources "" keeps the user's hooks, CLAUDE.md and memory out of the call (found on the mini: a Stop hook
    # replaced the revised article with its own status text), the same flag the judge harness uses
    argv = [exe, "-p", "--output-format", "json", "--model", provider["model"], "--tools", "",
            "--no-session-persistence", "--disable-slash-commands", "--strict-mcp-config",
            "--setting-sources", ""] + list(provider.get("extra_args", []))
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
    reported = {}
    try:
        mu = json.loads(out).get("modelUsage") or {}
        reported = {"provider": "claude" if mu else None, "model": ",".join(mu) or None}
    except Exception:
        pass
    return text, usage, ureason, rc, err, reported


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
            fail = _fail(provider, rc, out, err, patterns)
            if is_hermes(provider) and type(fail) is ProviderFailed:  # quota and auth keep their own handling
                which = gateway_transport_reason(rc, err)
                if which:
                    fail = GatewayTransport(str(fail), provider["name"], err, rc)
                    fail.pattern = which
            raise fail
        # exit 0 can still be an error message as the whole output
        cls = classify(err, out, "", patterns)
        if cls:
            raise cls("%s with exit 0: %s" % (cls.reason, ((err or "") + (out or "")).strip()[:200]), provider["name"], err, rc)
        if not (out or "").strip():
            raise Malformed("empty output", provider["name"], err, rc)
        usage, reason, reported = None, "provider reported no usage file", {}
        if os.path.exists(usage_file):
            usage, reason, reported = _read_usage_file(usage_file)
        elif "{usage_file}" not in " ".join(provider["cmd"]):
            reason = "exec provider %s has no usage_file support" % provider["name"]
        return out.strip(), usage, reason, rc, err, reported
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def run_exec_retrying(provider, prompt, deadline, env, cwd, patterns, record=None, probe=False):
    """run_exec, plus a bounded retry of Hermes gateway transport failures only.

    deadline is a time.monotonic() value. After a transport failure it waits GATEWAY_RETRY_WAITS[n] and tries again, at
    most len(GATEWAY_RETRY_WAITS) more times, and never waits past the deadline: when the remaining budget is not larger
    than the wait it fails now. record(ex, attempt, wait_s) is called before each wait and record(None, next_attempt, 0) after it. Every other outcome, including
    a model timeout, is exactly run_exec's. probe=True (the route already found the gateway down earlier in this stage):
    exactly one attempt, no waits."""
    attempt = 0
    while True:
        attempt += 1
        try:
            return run_exec(provider, prompt, deadline - time.monotonic(), env, cwd, patterns)
        except GatewayTransport as ex:
            waits = () if probe else GATEWAY_RETRY_WAITS
            wait = waits[attempt - 1] if attempt <= len(waits) else None
            if wait is None or deadline - time.monotonic() <= wait + GATEWAY_MIN_ATTEMPT_S:
                why = ("probe after a known outage in this stage" if probe else "retries exhausted") if wait is None else "stage deadline leaves no room for the %ss wait plus a %ss attempt" % (wait, GATEWAY_MIN_ATTEMPT_S)
                raise GatewayUnreachable("hermes gateway unreachable after %d attempt(s), %s; last: %s" % (attempt, why, ex),
                                         provider["name"], ex.stderr, ex.exit_code, attempts=attempt,
                                         extra={"gateway_retry": {"attempt": attempt, "reason": "gateway_transport",
                                                                  "pattern": getattr(ex, "pattern", None), "wait_s": 0,
                                                                  "gave_up": why, "probe": bool(probe) or None}})
            if record:
                record(ex, attempt, wait)
            _sleep(wait)
            if record:
                record(None, attempt + 1, 0)


def run_fake(provider, prompt, timeout, fake_text):
    delay = float(provider.get("delay_s", 0) or 0)
    if delay:
        time.sleep(delay)
    text = fake_text if fake_text is not None else "fake output for %s" % provider["name"]
    return text, None, "fake provider (dry run), no tokens", 0, "", None


def now_iso(ts=None):
    ts = time.time() if ts is None else ts
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ts)) + ".%03dZ" % int((ts % 1) * 1000)


def call_role(roles, role, prompt, deadline, on_attempt=None, only=None, exclude=(), skip_families=(),
              fake=False, fake_text=None, cwd=None, patterns=None, after_fallback=False, providers=None, gateway_ctx=None):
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
        def new_row():
            return {"provider": ("fake/" if fake else "") + p["name"], "model": p.get("model"), "family": p.get("family"),
                   "billing": "fake" if fake else p.get("billing"), "start": now_iso(w0),
                   "requested_provider": "claude" if p.get("kind") == "claude_cli" else p.get("expect_provider"),
                   "requested_model": p.get("model"), "reported_provider": None, "reported_model": None,
                   "provider_verified": None, "cost_usd_est": None,
                   "route_kind": "fallback" if p.get("billing") == "api_backup" else "primary",
                   "usage": None, "usage_reason": None, "exit_code": None, "stderr": "", "reason": None}

        row = new_row()

        def finish(status, **kw):
            kw = {k: (redact(v) if isinstance(v, str) else v) for k, v in kw.items()}
            row.update(kw)
            row["status"] = status
            row["end"] = now_iso()
            row["seconds"] = round(time.monotonic() - t0, 3)
            attempts.append(row)
            if on_attempt:
                on_attempt(row)

        def record_retry(ex, n, wait):
            """A transport failure that will be retried: its own failed row (no usage, so nothing is counted twice)."""
            nonlocal row, t0, w0
            if ex is None:  # the wait is over: the next attempt's clock starts now
                t0, w0 = time.monotonic(), time.time()
                row = new_row()
                return
            finish("failed", reason="gateway_transport", exit_code=ex.exit_code, stderr=ex.stderr or str(ex), error=str(ex),
                   extra={"gateway_retry": {"attempt": n, "of": len(GATEWAY_RETRY_WAITS) + 1, "reason": "gateway_transport",
                                            "pattern": getattr(ex, "pattern", None), "wait_s": wait}})

        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise Timeout("stage deadline reached before call", p["name"], "", 124, 0.0)
            if fake or p.get("kind") == "fake":
                text, usage, ureason, rc, err, reported = run_fake(p, prompt, remaining, fake_text)
            else:
                env = provider_env(p)
                if p["kind"] == "claude_cli":
                    text, usage, ureason, rc, err, reported = run_claude_cli(p, prompt, remaining, env, cwd, patterns)
                elif p["kind"] == "exec":
                    text, usage, ureason, rc, err, reported = run_exec_retrying(p, prompt, deadline, env, cwd, patterns,
                                                                                record=record_retry,
                                                                                probe=gateway_ctx is not None and is_gateway_probe(gateway_ctx, p))
                    if gateway_ctx is not None and is_hermes(p):
                        clear_gateway_down(gateway_ctx)
                else:
                    raise ProviderFailed("unknown provider kind %s" % p.get("kind"), p["name"])
                if reported is not None:
                    row["reported_provider"], row["reported_model"] = reported.get("provider"), reported.get("model")
                    row["cost_usd_est"] = reported.get("cost_usd_est")
                    row["usage"], row["usage_reason"] = usage, ureason  # tokens were spent even if the reply is discarded
                    row["provider_verified"] = verify_served(p, reported, role) == "verified"
        except (QuotaExceeded, AuthRequired, ProviderUnavailable, ProviderMismatch) as ex:
            finish("failed", reason=ex.reason, exit_code=ex.exit_code, stderr=ex.stderr or str(ex), error=str(ex))
            failed_before = True
            last = ex
            continue
        except Timeout as ex:
            finish("timeout", reason="Timeout", exit_code=124, stderr=ex.stderr or str(ex), error=str(ex))
            raise
        except ModelError as ex:
            finish("failed", reason=ex.reason, exit_code=ex.exit_code, stderr=ex.stderr or str(ex), error=str(ex),
                   **({"extra": ex.extra} if getattr(ex, "extra", None) else {}))
            raise
        finish("fallback_used" if failed_before else "ok", usage=usage, usage_reason=ureason, exit_code=rc,
               stderr=err or "")
        return ModelResult(text, p["name"], p.get("model"), p.get("family"), usage, ureason, rc, err, attempts)
    raise AllProvidersFailed("every provider of role %s failed (last: %s)" % (role, last), stderr=str(last or ""))
