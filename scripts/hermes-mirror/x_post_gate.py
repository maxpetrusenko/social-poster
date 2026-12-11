#!/usr/bin/env python3
"""x-post-gate: the one deterministic pre-publish gate for X posts from @petrusenko_max (mini side).

Python twin of social-poster's TypeScript engine (src/lib/x-post-gate). Same rules file, same verdict shape:
  {"verdict": "pass"|"block", "failures": [{"rule_id","detail"}], "warnings": [...]}
No network, no LLM: same input + same history -> same verdict. Parity with the TS engine is pinned by the shared
golden vectors (x-post-gate-vectors.json, see test_x_post_gate.py).

Rules:   ~/.hermes/config/x-post-rules.json  (mirror of social-poster/config/x-post-rules.json, scripts/sync-x-post-rules.sh)
Ledger:  ~/.hermes/state/x_post_gate/ledger.jsonl  (one JSON line per successful Hermes publish)
Mode:    ~/.hermes/state/x_post_gate/mode  enforce | warn | off  (env X_POST_GATE_MODE wins; default enforce since 2026-12-07)
         warn = log would-block rows to decisions.jsonl, never block. enforce = block.

CLI:  x-post-gate check --kind original|reply|quote --text ... [--text-file F] [--media] [--link] [--self-reply]
                        [--scheduled-at ISO] [--lane NAME] [--author HANDLE] [--phase publish|schedule] [--smm]
      x-post-gate ledger-append --kind K --text T [--url U] [--author A] [--lane L]
      x-post-gate ledger-seed            (one-off backfill from the reply engine and xr ledgers)
      x-post-gate mode [enforce|warn|off]
Exit: 0 pass, 1 block, 2 usage/runtime error.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

HOME = Path.home()
SCRIPTS = HOME / ".hermes/scripts"
RULES_PATH = Path(os.environ.get("X_POST_GATE_RULES", HOME / ".hermes/config/x-post-rules.json"))
STATE_DIR = Path(os.environ.get("X_POST_GATE_STATE_DIR", HOME / ".hermes/state/x_post_gate"))
LEDGER = Path(os.environ.get("X_POST_GATE_LEDGER", STATE_DIR / "ledger.jsonl"))
MODE_FILE = STATE_DIR / "mode"
DECISIONS = STATE_DIR / "decisions.jsonl"
KINDS = ("original", "reply", "quote")
DAY_MS = 86_400_000
COLLAPSE_MS = 15 * 60_000

URL_RE = re.compile(r"https?://\S+", re.I)
LEADING_MENTIONS_RE = re.compile(r"^(?:\s*@[A-Za-z0-9_]+)+\s*")


# ---------------------------------------------------------------- text (mirror of text.ts)
def normalize_tokens(text: str) -> list:
    s = unicodedata.normalize("NFKC", text).lower()
    s = URL_RE.sub(" ", s)
    s = LEADING_MENTIONS_RE.sub("", s)
    s = re.sub("['‘’]", "", s)
    return [t for t in re.split(r"[\W_]+", s) if t]


def normalized_key(text: str) -> str:
    return " ".join(normalize_tokens(text))


def jaccard(a: list, b: list) -> float:
    sa, sb = set(a), set(b)
    if not sa or not sb:
        return 0.0
    inter = len(sa & sb)
    return inter / (len(sa) + len(sb) - inter)


def strip_urls(text: str) -> str:
    return re.sub(r"\s+", " ", URL_RE.sub(" ", text)).strip()


def normalize_author(author: Optional[str]) -> str:
    return (author or "").strip().lstrip("@").lower()


def url_host(url: str) -> str:
    try:
        host = urlparse(re.sub(r"[)\].,;!?]+$", "", url)).hostname or ""
    except ValueError:
        return ""
    host = host.lower()
    return host[4:] if host.startswith("www.") else host


def js_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def local_parts(epoch_ms: float, tz: str) -> tuple:
    d = datetime.fromtimestamp(epoch_ms / 1000, ZoneInfo(tz))
    return d.strftime("%Y-%m-%d"), d.hour


def parse_iso_ms(value: str) -> Optional[float]:
    try:
        v = value.strip()
        if v.endswith("Z"):
            v = v[:-1] + "+00:00"
        d = datetime.fromisoformat(v)
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return d.timestamp() * 1000
    except (ValueError, AttributeError):
        return None


# ---------------------------------------------------------------- engine (mirror of engine.ts)
def merge_history(entries: list) -> list:
    out: list = []
    for e in sorted(entries, key=lambda x: (x["ts"], x.get("source", ""))):
        key = normalized_key(e["text"])
        twin = None
        for kept in out:
            if kept["kind"] == e["kind"] and abs(kept["ts"] - e["ts"]) <= COLLAPSE_MS and (
                (e.get("id") and kept.get("id") and e["id"] == kept["id"])
                # same text across two sources is one post seen twice; two rows of one source are distinct posts
                or (kept.get("source") != e.get("source") and key != "" and normalized_key(kept["text"]) == key)
            ):
                twin = kept
                break
        if twin is None:
            out.append(e)
    return out


def _num(rule: dict, key: str, fallback: float) -> float:
    v = rule.get(key)
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else fallback


def _kinds(rule: dict, key: str, fallback: list) -> list:
    v = rule.get(key)
    return v if isinstance(v, list) else fallback


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{int(ts % 1000):03d}Z"


def _windowed(ctx: dict, rule: dict) -> list:
    kinds = _kinds(rule, "history_kinds", list(KINDS))
    since = ctx["now"] - _num(rule, "window_days", 30) * DAY_MS
    return [h for h in ctx["history"] if h["kind"] in kinds and h["ts"] >= since]


def _fmt(x: float) -> str:
    return f"{x:.1f}"


ARTICLE_MAX_CHARS = 25000


def _run_rule(rule: dict, inp: dict, ctx: dict) -> list:
    t = rule.get("type")
    tz = ctx["config"]["timezone"]
    text = inp["text"]
    if t == "max_per_day":
        limit = _num(rule, "limit", float("inf"))
        kinds = _kinds(rule, "count_kinds", rule.get("kinds") or [inp["kind"]])
        hours = rule.get("hours") if isinstance(rule.get("hours"), list) else None
        day, hour = local_parts(ctx["at"], tz)
        if hours is not None and hour not in hours:
            return []
        same = []
        for h in ctx["history"]:
            if h["kind"] not in kinds:
                continue
            d, hr = local_parts(h["ts"], tz)
            if d == day and (hours is None or hr in hours):
                same.append(h)
        scope = f" in hours {','.join(str(x) for x in hours)}" if hours is not None else ""
        if len(same) + 1 > limit:
            return [f"{len(same)} {'/'.join(kinds)} already on {day}{scope}, limit {_jsnum(limit)}/day"]
        return []
    if t == "max_per_rolling":
        limit = _num(rule, "limit", float("inf"))
        minutes = _num(rule, "minutes", 60)
        kinds = _kinds(rule, "count_kinds", rule.get("kinds") or [inp["kind"]])
        recent = [h for h in ctx["history"] if h["kind"] in kinds and h["ts"] <= ctx["at"] and h["ts"] > ctx["at"] - minutes * 60_000]
        if len(recent) + 1 > limit:
            return [f"{len(recent)} {'/'.join(kinds)} in the last {_jsnum(minutes)} min, limit {_jsnum(limit)}"]
        return []
    if t == "max_per_author_per_day":
        excl = rule.get("exclude_lanes")
        if isinstance(excl, list) and inp.get("lane") in excl:
            return []
        author = normalize_author(inp.get("author"))
        if not author:
            return []
        limit = _num(rule, "limit", 1)
        hours = rule.get("hours")
        if isinstance(hours, (int, float)) and not isinstance(hours, bool) and hours > 0:
            since = ctx["at"] - hours * 3_600_000
            same = [h for h in ctx["history"] if normalize_author(h.get("author")) == author
                    and (not isinstance(excl, list) or h.get("lane") not in excl)
                    and since <= h["ts"] <= ctx["at"]]
            if len(same) + 1 > limit:
                return [f"{len(same)} already to @{author} in last {_jsnum(hours)}h, limit {_jsnum(limit)}/{_jsnum(hours)}h"]
            return []
        day, _ = local_parts(ctx["at"], tz)
        same = [h for h in ctx["history"] if normalize_author(h.get("author")) == author and local_parts(h["ts"], tz)[0] == day]
        if len(same) + 1 > limit:
            return [f"{len(same)} already to @{author} on {day}, limit {_jsnum(limit)}/day"]
        return []
    if t == "min_gap_minutes":
        minutes = _num(rule, "minutes", 0)
        kinds = _kinds(rule, "count_kinds", rule.get("kinds") or [inp["kind"]])
        nearest = None
        for h in ctx["history"]:
            if h["kind"] not in kinds:
                continue
            if nearest is None or abs(h["ts"] - ctx["at"]) < abs(nearest["ts"] - ctx["at"]):
                nearest = h
        if nearest is None:
            return []
        gap = abs(nearest["ts"] - ctx["at"]) / 60_000
        if gap < minutes:
            return [f"{_fmt(gap)} min from a {nearest['status']} {nearest['kind']} at {_iso(nearest['ts'])}, need {_jsnum(minutes)}"]
        return []
    if t == "exact_duplicate":
        key = normalized_key(text)
        if not key:
            return []
        for h in _windowed(ctx, rule):
            if normalized_key(h["text"]) == key:
                return [f"identical to a {h['kind']} from {_iso(h['ts'])}"]
        return []
    if t == "near_duplicate":
        tokens = normalize_tokens(text)
        if len(tokens) < _num(rule, "min_tokens", 1):
            return []
        threshold = _num(rule, "threshold", 0.8)
        best, entry = 0.0, None
        for h in _windowed(ctx, rule):
            s = jaccard(tokens, normalize_tokens(h["text"]))
            if s > best:
                best, entry = s, h
        if entry is not None and best >= threshold:
            return [f"jaccard {best:.2f} >= {_jsnum(threshold)} vs a {entry['kind']} from {_iso(entry['ts'])}"]
        return []
    if t == "canned_reply":
        tokens = normalize_tokens(text)
        if len(tokens) < _num(rule, "min_tokens", 1):
            return []
        threshold = _num(rule, "threshold", 0.7)
        replies = sorted((h for h in ctx["history"] if h["kind"] == "reply"), key=lambda h: -h["ts"])[: int(_num(rule, "last_n", 50))]
        best = 0.0
        for h in replies:
            best = max(best, jaccard(tokens, normalize_tokens(h["text"])))
        if best >= threshold:
            return [f"jaccard {best:.2f} >= {_jsnum(threshold)} vs the last {len(replies)} replies"]
        return []
    if t == "regex_block":
        flags = re.I if "i" in str(rule.get("flags", "i")) else 0
        return [f"matches /{p}/" for p in (rule.get("patterns") or []) if re.search(p, text, flags)]
    if t == "regex_per_day":
        flags = re.I if "i" in str(rule.get("flags", "i")) else 0
        pats = [re.compile(p, flags) for p in (rule.get("patterns") or [])]
        matches = lambda s: any(p.search(s) for p in pats)  # noqa: E731
        if not matches(text):
            return []
        limit = _num(rule, "limit", 1)
        kinds = rule.get("kinds") or [inp["kind"]]
        day, _ = local_parts(ctx["at"], tz)
        same = [h for h in ctx["history"] if h["kind"] in kinds and local_parts(h["ts"], tz)[0] == day and matches(h["text"])]
        if len(same) + 1 > limit:
            return [f"template used {len(same)}x on {day}, limit {_jsnum(limit)}/day"]
        return []
    if t == "min_text_chars":
        if rule.get("only_self_reply") and not inp.get("selfReply"):
            return []
        limit = _num(rule, "limit", 0)
        n = js_len(strip_urls(text))
        return [f"{n} non-URL chars, need {_jsnum(limit)}"] if n < limit else []
    if t == "link_relay_shape":
        urls = URL_RE.findall(text)
        if len(urls) != 1:
            return []
        rest = strip_urls(text)
        words = len(rest.split())
        fp = re.search(r"\b(?:i|i'm|i've|i'll|my|me|we|our|us)\b", re.sub("[‘’]", "'", rest), re.I)
        if words < _num(rule, "max_words", 12) and not fp and "?" not in rest:
            return [f"one link with {words} words, no first person, no question (news relay shape)"]
        return []
    if t == "max_links":
        ignore = rule.get("ignore_domains") or []
        external = []
        for u in URL_RE.findall(text):
            h = url_host(u)
            if h and not any(h == d or h.endswith("." + d) for d in ignore):
                external.append(u)
        count = len(external) + (1 if inp.get("link") and not external else 0)
        limit = _num(rule, "limit", 1)
        return [f"{count} external links, limit {_jsnum(limit)}"] if count > limit else []
    if t == "quiet_hours":
        start, end = _num(rule, "start_hour", 0), _num(rule, "end_hour", 0)
        if start == end:
            return []  # empty window, not all day
        hour = local_parts(ctx["at"], tz)[1]
        inside = (start <= hour < end) if start < end else (hour >= start or hour < end)
        return [f"local hour {hour} is inside quiet hours {_jsnum(start)}:00-{_jsnum(end)}:00 {tz}"] if inside else []
    if t == "max_length":
        limit = _num(rule, "limit", float("inf"))
        if rule.get("id") == "long_post_length" and inp.get("lane") == "article":
            limit = ARTICLE_MAX_CHARS   # long-form X article profile (Max 2026-12-08): length is allowed
        n = js_len(text)
        return [f"{n} chars, limit {_jsnum(limit)}"] if n > limit else []
    if t == "builtin_lint":
        name = str(rule.get("name", ""))
        fn = ctx["lints"].get(name)
        if fn is None:
            raise ValueError(f'unknown builtin lint "{name}"')
        return list(fn(inp, rule, ctx))
    raise ValueError(f'unknown rule type "{t}"')


def _jsnum(x: float) -> str:
    return str(int(x)) if float(x).is_integer() else str(x)


KNOWN_TYPES = {
    "max_per_day", "max_per_rolling", "max_per_author_per_day", "regex_per_day", "min_text_chars", "link_relay_shape",
    "min_gap_minutes", "exact_duplicate", "near_duplicate", "canned_reply", "regex_block", "max_links", "quiet_hours",
    "max_length", "builtin_lint",
}


def _handle(value: Optional[str]) -> str:
    return (value or "").strip().lstrip("@").lower()


def applies_to_account(config: dict, inp: dict) -> bool:
    """Mirror of appliesToAccount: rules are Max-specific; other accounts pass untouched; an unknown handle keeps them on."""
    target = _handle((inp.get("account") or {}).get("handle") or inp.get("accountHandle"))
    own = _handle(config.get("handle")) if isinstance(config.get("handle"), str) else ""
    if not target or not own:
        return True
    aliases = config.get("handle_aliases") if isinstance(config.get("handle_aliases"), list) else []
    return target in [own] + [_handle(a) for a in aliases if isinstance(a, str)]


def _note(trace: Optional[list], rule_id: str, outcome: str, reason: Optional[str] = None) -> None:
    """Per-rule telemetry: append (rule_id, outcome, reason) to the caller's trace list. Never alters a verdict."""
    if trace is not None:
        trace.append((rule_id, outcome, reason))


def evaluate(inp: dict, config: dict, history: list, now_ms: float, lints: Optional[dict] = None,
             trace: Optional[list] = None) -> dict:
    lints = DEFAULT_LINTS if lints is None else lints
    phase = inp.get("phase") or "publish"
    if not applies_to_account(config, inp):
        for rule in config["rules"]:
            _note(trace, rule["id"], "skipped", "account")
        return {"verdict": "pass", "failures": [], "warnings": []}
    scheduled = parse_iso_ms(inp["scheduledAt"]) if inp.get("scheduledAt") else None
    # Schedule phase judges the slot; publish judges the real time, except quiet_hours (slot_at, skipped when slotApproved).
    at = scheduled if (phase == "schedule" and scheduled is not None) else now_ms
    # a due slot (late cron, retry) is judged at its slot; an early manual publish at now
    slot_at = scheduled if (scheduled is not None and (phase == "schedule" or scheduled <= now_ms)) else now_ms
    ctx = {"config": config, "history": merge_history(history), "at": at, "now": now_ms, "lints": lints}
    failures, warnings = [], []
    for rule in config["rules"]:
        if rule.get("runtimes") and "py" not in rule["runtimes"]:
            _note(trace, rule["id"], "skipped", "runtime")
            continue
        if rule.get("kinds") and inp["kind"] not in rule["kinds"]:
            _note(trace, rule["id"], "skipped", "kind")
            continue
        if rule.get("phases") and phase not in rule["phases"]:
            _note(trace, rule["id"], "skipped", "phase")
            continue
        if isinstance(rule.get("lanes"), list) and not (inp.get("lane") and inp["lane"] in rule["lanes"]):
            _note(trace, rule["id"], "skipped", "lane")
            continue
        if rule.get("type") not in KNOWN_TYPES:
            warnings.append({"rule_id": "gate_error", "detail": f'rule {rule["id"]}: unknown rule type "{rule.get("type")}", skipped'})
            _note(trace, rule["id"], "skipped", "unknown_type")
            continue
        if rule["type"] == "quiet_hours" and phase == "publish" and inp.get("slotApproved"):
            _note(trace, rule["id"], "skipped", "slot_approved")
            continue
        rule_ctx = dict(ctx, at=slot_at) if rule["type"] == "quiet_hours" else ctx
        try:
            details = _run_rule(rule, inp, rule_ctx)
        except Exception as exc:  # noqa: BLE001 - a broken rule is a config problem: warn, never block
            warnings.append({"rule_id": "gate_error", "detail": f'rule {rule["id"]}: {exc}, skipped'})
            _note(trace, rule["id"], "skipped", "error")
            continue
        warn_only = rule.get("severity") == "warn"
        sink = warnings if warn_only else failures
        for detail in details:
            sink.append({"rule_id": rule["id"], "detail": detail})
        _note(trace, rule["id"], ("warn" if warn_only else "block") if details else "pass")
    return {"verdict": "block" if failures else "pass", "failures": failures, "warnings": warnings}


# ---------------------------------------------------------------- reused mini checks
def _lint_x_voice(inp: dict, rule: dict, ctx: dict) -> list:
    sys.path.insert(0, str(SCRIPTS / "x-routines"))
    try:
        import xr_voice  # the regex unslop + explainer-structure lint used by Max's X lanes
    except ImportError:
        return []
    return list(xr_voice.lint(inp["text"], "article" if inp.get("lane") == "article" else "post"))


def _lint_reply(inp: dict, rule: dict, ctx: dict) -> list:
    sys.path.insert(0, str(SCRIPTS / "x-replies"))
    try:
        import x_reply_core as core
    except ImportError:
        return []
    recent = [h["text"] for h in sorted((h for h in ctx["history"] if h["kind"] == "reply"), key=lambda h: -h["ts"])[:50]]
    return list(core.lint_reply(inp["text"], recent))


def _xr(name: str):
    """Import one x-routines module (xr_style, xr_confidential). None when it is missing: the caller blocks, never passes."""
    path = str(SCRIPTS / "x-routines")
    if path not in sys.path:
        sys.path.insert(0, path)
    try:
        return __import__(name)
    except ImportError:
        return None


def _lint_confidential(inp: dict, rule: dict, ctx: dict) -> list:
    """Block list ported from the TS bookmark-lints (Project Dawn -> "our recorder", Tantra -> "Wellness", host names -> "my server")."""
    mod = _xr("xr_confidential")
    return mod.hits(inp["text"]) if mod else ["xr_confidential.py missing on the mini: cannot clear the post, blocking"]


def _lint_confidential_plain(inp: dict, rule: dict, ctx: dict) -> list:
    mod = _xr("xr_confidential")
    return mod.soft_hits(inp["text"]) if mod else []


_FALLBACK_SECRET_RX = re.compile(
    r"(?:\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{12,}|\bgh[pousr]_[A-Za-z0-9]{20,}|\bxox[baprs]-[A-Za-z0-9-]{10,}|"
    r"\bAIza[0-9A-Za-z_-]{20,}|\bAKIA[0-9A-Z]{16}\b|\bBearer\s+[A-Za-z0-9._~+/=-]{12,}|"
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|/Users/|~/.hermes|~/.ssh|\b173\.249\.52\.27\b|"
    r"\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b)"
)


def _lint_secret_and_private_data(inp: dict, rule: dict, ctx: dict) -> list:
    sys.path.insert(0, str(SCRIPTS / "x-replies"))
    try:
        import x_reply_core as core
        return list(core.security_problems(inp["text"]))
    except ImportError:
        return ["security_secret_or_private_data"] if _FALLBACK_SECRET_RX.search(inp["text"]) else []


def _style_lint(rule_id: str) -> Callable:
    def run(inp: dict, rule: dict, ctx: dict) -> list:
        mod = _xr("xr_style")
        if mod is None:
            return ["xr_style.py missing on the mini: cannot lint the post, blocking"]
        return list(mod.lint(inp["text"], inp["kind"], "article" if inp.get("lane") == "article" else "post").get(rule_id, []))
    return run


STYLE_RULE_IDS = ("style_no_negations", "style_lowercase", "style_punctuation", "style_question_ending", "style_prefix",
                  "style_bare_link", "style_quote_shape")
DEFAULT_LINTS: dict = {"x_voice": _lint_x_voice, "reply_lint": _lint_reply, "confidential_terms": _lint_confidential,
                       "confidential_plain_words": _lint_confidential_plain,
                       "secret_and_private_data": _lint_secret_and_private_data,
                       **{r: _style_lint(r) for r in STYLE_RULE_IDS}}


# ---------------------------------------------------------------- config, history, ledger
_LAST_GOOD: Optional[dict] = None


def load_config(path: Optional[Path] = None) -> dict:
    cfg = json.loads(Path(path or RULES_PATH).read_text(encoding="utf-8"))
    if not isinstance(cfg, dict) or not isinstance(cfg.get("rules"), list) or not isinstance(cfg.get("timezone"), str):
        raise ValueError("x-post-rules config is malformed")
    try:
        ZoneInfo(cfg["timezone"])
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f'x-post-rules config has an invalid timezone "{cfg["timezone"]}"') from exc
    if not all(isinstance(r, dict) and isinstance(r.get("id"), str) and isinstance(r.get("type"), str) for r in cfg["rules"]):
        raise ValueError("x-post-rules config has a rule without string id and type")
    if "handle" in cfg and not isinstance(cfg["handle"], str):
        raise ValueError("x-post-rules config handle must be a string")
    if "handle_aliases" in cfg and not (isinstance(cfg["handle_aliases"], list) and all(isinstance(a, str) for a in cfg["handle_aliases"])):
        raise ValueError("x-post-rules config handle_aliases must be an array of strings")
    for r in cfg["rules"]:
        for k in ("runtimes", "kinds", "phases", "lanes"):
            if k in r and not isinstance(r[k], list):
                raise ValueError(f"x-post-rules rule {r['id']} has a non-array {k}")
    return cfg


def load_config_safe(path: Optional[Path] = None) -> tuple:
    """(config, errors). A bad config falls back to the last config that parsed; with none, the error propagates and guard() fails open."""
    global _LAST_GOOD
    try:
        cfg = load_config(path)
        _LAST_GOOD = cfg
        return cfg, []
    except Exception as exc:  # noqa: BLE001
        if _LAST_GOOD is None:
            raise
        print(f"x-post-gate: config load failed, using last-known-good config: {exc}", file=sys.stderr)
        return _LAST_GOOD, [f"config load failed ({exc}), using last-known-good config"]


def history_window_ms(config: dict) -> float:
    days = [r.get("window_days", 0) for r in config["rules"] if isinstance(r.get("window_days"), (int, float))]
    return (max([1] + days) + 1) * DAY_MS


def read_ledger(path: Optional[Path], since_ms: float) -> list:
    out = []
    try:
        lines = Path(path or LEDGER).read_text(encoding="utf-8").split("\n")
    except OSError:
        return []
    for line in lines:
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        ts = parse_iso_ms(str(row.get("ts", ""))) if isinstance(row, dict) else None
        if ts is None or ts < since_ms or row.get("kind") not in KINDS or not isinstance(row.get("text"), str):
            continue
        out.append({"ts": ts, "kind": row["kind"], "text": row["text"], "status": "published", "source": "ledger",
                    "id": row.get("url") if isinstance(row.get("url"), str) else (row.get("id") if isinstance(row.get("id"), str) else None),
                    "author": row.get("author") if isinstance(row.get("author"), str) else None})
    return out


def read_smm_history(hours: int) -> list:
    """Opt-in (--smm): published and pending X originals from SMM's DB over the same ssh path the fallback gate uses."""
    sys.path.insert(0, str(SCRIPTS))
    import x_grokbot_fallback_gate as fb
    out = []
    for p in fb.fetch_smm_posts(hours):
        if not p.get("text"):
            continue
        out.append({"ts": float(p["at"]) * 1000, "kind": "original", "text": p["text"],
                    "status": "published" if p.get("st") == "published" else "scheduled", "source": "smm",
                    "id": p.get("url") or p.get("id")})
    return out


def append_ledger(kind: str, text: str, url: str = "", author: str = "", lane: str = "", path: Optional[Path] = None) -> None:
    """Record one successful publish. Never raises: a ledger problem must not turn a live post into an error."""
    try:
        target = Path(path or LEDGER)
        target.parent.mkdir(parents=True, exist_ok=True)
        row = {"ts": datetime.now(timezone.utc).isoformat(), "kind": kind, "text": text, "url": url or None,
               "author": author or None, "lane": lane or None}
        with target.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError as exc:
        print(f"x-post-gate: ledger append failed: {exc}", file=sys.stderr)


def read_mode() -> str:
    env = os.environ.get("X_POST_GATE_MODE", "").strip().lower()
    if env in ("enforce", "warn", "off"):
        return env
    try:
        m = MODE_FILE.read_text().strip()
    except OSError:
        return "enforce"
    return m if m in ("enforce", "warn", "off") else "enforce"


def check(inp: dict, now_ms: Optional[float] = None, config: Optional[dict] = None, smm: bool = False,
          ledger_path: Optional[Path] = None, trace: Optional[list] = None) -> dict:
    errors: list = []
    if config is None:
        cfg, errors = load_config_safe()
    else:
        cfg = config
    now = now_ms if now_ms is not None else datetime.now(timezone.utc).timestamp() * 1000
    history = read_ledger(ledger_path, now - history_window_ms(cfg))
    if smm:
        history += read_smm_history(int(history_window_ms(cfg) / 3_600_000))
    verdict = evaluate(inp, cfg, history, now, trace=trace)
    for detail in errors:
        verdict["warnings"].append({"rule_id": "gate_error", "detail": detail})
    return verdict


class GateBlocked(RuntimeError):
    pass


def guard(kind: str, text: str, lane: str = "", author: str = "", media: bool = False, smm: bool = False) -> dict:
    """Call-site helper for Hermes wrappers. enforce: raises GateBlocked on block; warn: logs, never blocks; off: skips.
    A gate error (bad config with no last-known-good, unreadable state) fails open: loud stderr log plus a gate_error warning.
    Content rules (duplicates, lints, bait) still block."""
    mode = read_mode()
    if mode == "off":
        return {"verdict": "pass", "failures": [], "warnings": [], "mode": "off"}
    inp = {"kind": kind, "text": text, "media": media, "lane": lane or None, "author": author or None, "phase": "publish"}
    trace: list = []
    try:
        verdict = check(inp, smm=smm, trace=trace)
    except Exception as exc:  # noqa: BLE001 - infra failure: fail open, loudly
        print(f"x-post-gate: gate error, failing open: {exc}", file=sys.stderr)
        verdict = {"verdict": "pass", "failures": [], "warnings": [{"rule_id": "gate_error", "detail": str(exc)[:200]}]}
        trace = []  # a partial trace would log a misleading fail-open "pass" row
    verdict["mode"] = mode
    _record_evals(inp, verdict, mode, trace)
    if verdict["verdict"] == "block":
        _log_decision(inp, verdict)
        if mode == "enforce":
            raise GateBlocked("x_post_gate blocked: " + "; ".join(f"{f['rule_id']} ({f['detail']})" for f in verdict["failures"]))
    return verdict


_EVALS_WARNED = False


def _record_evals(inp: dict, verdict: dict, mode: str, trace: list) -> None:
    """Append one rule_evals.jsonl row (rule ids and outcomes only, no post text). Best effort: never raises, never
    changes the verdict. Lives next to decisions.jsonl; tests that repoint DECISIONS repoint this too.
    A missing x_post_gate_evals.py (only x_post_gate.py was deployed) prints one stderr line per process."""
    global _EVALS_WARNED
    try:
        import x_post_gate_evals as E
    except ImportError as exc:
        if not _EVALS_WARNED:
            _EVALS_WARNED = True
            try:
                print(f"x-post-gate: rule telemetry off, x_post_gate_evals.py not importable ({exc})", file=sys.stderr)
            except Exception:  # noqa: BLE001
                pass
        return
    try:
        E.append_row(DECISIONS.with_name(E.FILENAME), inp, verdict["verdict"], mode, trace)
    except Exception:  # noqa: BLE001 - telemetry must not break publishing
        pass


def _log_decision(inp: dict, verdict: dict) -> None:
    try:
        DECISIONS.parent.mkdir(parents=True, exist_ok=True)
        with DECISIONS.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": datetime.now(timezone.utc).isoformat(), "mode": verdict.get("mode"), "kind": inp["kind"],
                                 "lane": inp.get("lane"), "text": inp["text"][:300], "failures": verdict["failures"]},
                                ensure_ascii=False) + "\n")
    except OSError:
        pass


def seed_ledger() -> int:
    """Backfill from the reply engine ledger (posted replies/quotes) and the xr ledger (posted originals)."""
    have = {(r["kind"], r["text"]) for r in read_ledger(None, 0)}
    added = 0
    sources = [(HOME / ".hermes/state/x_reply_engine/ledger.jsonl", "reply"), (HOME / ".hermes/state/x_routines/ledger.jsonl", "original")]
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    with LEDGER.open("a", encoding="utf-8") as out:
        for path, default_kind in sources:
            try:
                lines = path.read_text(encoding="utf-8").split("\n")
            except OSError:
                continue
            for line in lines:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(r, dict) or r.get("status") != "posted" or not r.get("text"):
                    continue
                kind = "quote" if r.get("kind") == "quote" else default_kind
                if (kind, r["text"]) in have:
                    continue
                url = r.get("url") or (r.get("urls") or [None])[0]
                out.write(json.dumps({"ts": r.get("at"), "kind": kind, "text": r["text"], "url": url, "author": r.get("author"),
                                      "lane": r.get("routine") or r.get("kind"), "seeded": True}, ensure_ascii=False) + "\n")
                have.add((kind, r["text"]))
                added += 1
    return added


# ---------------------------------------------------------------- CLI
def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(prog="x-post-gate")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check")
    c.add_argument("--kind", required=True, choices=KINDS)
    c.add_argument("--text")
    c.add_argument("--text-file")
    c.add_argument("--media", action="store_true")
    c.add_argument("--link", action="store_true")
    c.add_argument("--self-reply", action="store_true")
    c.add_argument("--scheduled-at")
    c.add_argument("--lane")
    c.add_argument("--author")
    c.add_argument("--phase", choices=("publish", "schedule"))
    c.add_argument("--account-handle")
    c.add_argument("--slot-approved", action="store_true")
    c.add_argument("--smm", action="store_true")
    c.add_argument("--rules")
    c.add_argument("--ledger")
    c.add_argument("--now")
    a = sub.add_parser("ledger-append")
    a.add_argument("--kind", required=True, choices=KINDS)
    a.add_argument("--text", required=True)
    a.add_argument("--url", default="")
    a.add_argument("--author", default="")
    a.add_argument("--lane", default="")
    sub.add_parser("ledger-seed")
    m = sub.add_parser("mode")
    m.add_argument("value", nargs="?", choices=("enforce", "warn", "off"))
    args = ap.parse_args(argv)

    if args.cmd == "ledger-append":
        append_ledger(args.kind, args.text, args.url, args.author, args.lane)
        return 0
    if args.cmd == "ledger-seed":
        print(f"x-post-gate: seeded {seed_ledger()} rows into {LEDGER}")
        return 0
    if args.cmd == "mode":
        if args.value:
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            MODE_FILE.write_text(args.value + "\n")
        print(read_mode())
        return 0

    text = args.text if args.text is not None else (Path(args.text_file).read_text(encoding="utf-8") if args.text_file else None)
    if text is None:
        print("x-post-gate: --text or --text-file required", file=sys.stderr)
        return 2
    now = parse_iso_ms(args.now) if args.now else None
    try:
        cfg = load_config(Path(args.rules)) if args.rules else load_config()
        verdict = check({"kind": args.kind, "text": text, "media": args.media, "link": args.link, "selfReply": args.self_reply,
                         "scheduledAt": args.scheduled_at, "lane": args.lane, "author": args.author,
                         "account": {"handle": args.account_handle}, "slotApproved": args.slot_approved,
                         "phase": args.phase or ("schedule" if args.scheduled_at else "publish")},
                        now_ms=now, config=cfg, smm=args.smm, ledger_path=Path(args.ledger) if args.ledger else None)
    except Exception as exc:  # noqa: BLE001
        print(f"x-post-gate: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(verdict, ensure_ascii=False))
    return 1 if verdict["verdict"] == "block" else 0


if __name__ == "__main__":
    raise SystemExit(main())
