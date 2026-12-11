#!/usr/bin/env python3
"""Deterministic judge harness: how much does one feedback round improve a Medium draft?

Protocol (see scripts/judge/README.md):
  gates(v0) -> feedback(F) -> revise(R, one round) -> gates(v1)
  verifier V scores v0 and v1 with a frozen rubric (N runs, shuffled criterion order, median + range)
  plus a blind pairwise v0 vs v1, order-swapped, counted only when both orders agree.

Python 3 standard library only. Model calls go through Provider objects (CLI wrappers or a fake in tests).
"""

from __future__ import annotations

import abc
import argparse
import concurrent.futures
import difflib
import hashlib
import json
import os
import random
import re
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

HERE = Path(__file__).resolve().parent
DEFAULT_RUBRIC = HERE / "rubric.v1.json"
DEFAULT_V6_CHECKER = Path("/Users/maxsmacmini/Desktop/Projects/medium-automation/scripts/verify-medium-v6.py")

JUDGE_SYSTEM = "You are a careful text judge. Follow the output format exactly. Output only what is asked."


# --------------------------------------------------------------------------- rubric


class RubricHashMismatch(Exception):
    pass


class RoleViolation(Exception):
    pass


class BudgetExceeded(Exception):
    pass


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def load_rubric(path: Path = DEFAULT_RUBRIC) -> Tuple[Dict[str, Any], str]:
    raw = Path(path).read_bytes()
    return json.loads(raw.decode("utf-8")), sha256_bytes(raw)


def flat_criteria(rubric: Dict[str, Any]) -> List[Dict[str, Any]]:
    out = []
    for cat in rubric["categories"]:
        for c in cat["criteria"]:
            item = dict(c)
            item["category"] = cat["id"]
            item["category_name"] = cat["name"]
            out.append(item)
    return out


def seeded_order(ids: Sequence[str], seed: str) -> List[str]:
    """Deterministic shuffle: same seed string -> same order, on any machine."""
    rng = random.Random(int(hashlib.sha256(seed.encode("utf-8")).hexdigest(), 16))
    order = list(ids)
    rng.shuffle(order)
    return order


def scale_scores(scores: Dict[str, int], rubric: Dict[str, Any]) -> Dict[str, Any]:
    """Total scaled to 10 plus per-category subscores scaled to 10."""
    crit = flat_criteria(rubric)
    total = sum(scores[c["id"]] for c in crit)
    cats: Dict[str, float] = {}
    for cat in rubric["categories"]:
        ids = [c["id"] for c in cat["criteria"]]
        cats[cat["id"]] = round(sum(scores[i] for i in ids) / (2.0 * len(ids)) * 10, 3)
    return {"total10": round(total / (2.0 * len(crit)) * 10, 3), "categories": cats}


def median_range(values: Sequence[float]) -> Dict[str, Any]:
    if not values:
        return {"median": None, "min": None, "max": None, "n": 0}
    return {"median": round(statistics.median(values), 3), "min": min(values), "max": max(values), "n": len(values)}


def render_rubric_for_prompt(rubric: Dict[str, Any], order: Sequence[str]) -> str:
    by_id = {c["id"]: c for c in flat_criteria(rubric)}
    lines = []
    for cid in order:
        c = by_id[cid]
        a = c["anchors"]
        lines.append(f"{cid}. {c['text']}\n   0 = {a['0']}\n   1 = {a['1']}\n   2 = {a['2']}")
    return "\n".join(lines)


# --------------------------------------------------------------------------- text helpers


def strip_format(md: str) -> str:
    """Format-stripped text for the judge: no markdown markup, links reduced to a source marker."""
    text = md.replace("\r\n", "\n")
    text = re.sub(r"^\s*(```|~~~).*$", "", text, flags=re.M)
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)

    def link(m: "re.Match[str]") -> str:
        host = re.sub(r"^https?://(www\.)?", "", m.group(2)).split("/")[0]
        return f"{m.group(1)} [source: {host}]"

    text = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)[^)]*\)", link, text)
    out: List[str] = []
    seen_title = False
    expect_sub = False
    for line in text.split("\n"):
        s = line.rstrip()
        m = re.match(r"^\s{0,3}(#{1,6})\s+(.*)$", s)
        if m:
            level, body = len(m.group(1)), m.group(2).strip()
            if not seen_title and level <= 2:
                out.append(f"TITLE: {body}")
                seen_title = True
                expect_sub = True
                continue
            if expect_sub and level == 3:
                out.append(f"SUBTITLE: {body}")
                expect_sub = False
                continue
            out.append(f"SECTION: {body}")
            expect_sub = False
            continue
        if s.strip():
            expect_sub = False
        s = re.sub(r"^\s*>\s?", "", s)
        s = re.sub(r"^\s*([-*+]|\d+\.)\s+", "- ", s)
        if re.match(r"^\s*(-{3,}|\*{3,}|_{3,})\s*$", s):
            continue
        s = re.sub(r"(\*\*|__)(.+?)\1", r"\2", s)
        s = re.sub(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])", r"\1", s)
        s = re.sub(r"(?<![\w_])_(?!\s)(.+?)(?<!\s)_(?![\w_])", r"\1", s)
        s = s.replace("`", "")
        out.append(s)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip() + "\n"


def norm_for_quote(s: str) -> str:
    s = s.replace("‘", "'").replace("’", "'").replace("“", '"').replace("”", '"')
    s = re.sub(r"[*_`>#]", "", s)
    return re.sub(r"\s+", " ", s).strip()


def quote_in_text(quote: str, text: str) -> bool:
    q = norm_for_quote(quote).strip(" .…")
    return bool(q) and q in norm_for_quote(text)


def extract_json(text: str) -> Optional[Any]:
    """First balanced JSON object in text (handles code fences and chatter around it)."""
    if not text:
        return None
    start = text.find("{")
    while start != -1:
        depth, in_str, esc = 0, False, False
        for i in range(start, len(text)):
            ch = text[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(text[start : i + 1])
                    except ValueError:
                        break
        start = text.find("{", start + 1)
    return None


# --------------------------------------------------------------------------- deterministic gates

BANNED_PATTERNS: List[Tuple[str, str]] = [
    ("corrective_contrast", r"\b(?:isn't|is not|wasn't|was not|aren't|are not|weren't|were not)\s+(?:about\s+)?[^.?!;]{2,80}[;.]\s+(?:it|this|that|the (?:real|actual))\b"),
    ("corrective_contrast", r"\bless about\b[^.?!]{0,80}\bmore about\b"),
    ("corrective_contrast", r"\bforget\b[^.?!]{1,60}[.!]\s+(?:focus|think|look)\b"),
    ("corrective_contrast", r"\bnever (?:the issue|about)\b"),
    ("corrective_contrast", r"\bthe real (?:problem|story|issue|question|point|lesson)\b"),
    ("corrective_contrast", r"\bnot (?:just |only |merely )?[^.?!]{2,60},? but rather\b"),
    ("announcing_phrase", r"\b(?:the key fact is|here'?s the twist|the lesson is|the important takeaway|the useful framing|the uncomfortable truth|a better way to think about|the important thing is|here'?s the thing|the truth is|what matters is)\b"),
    ("ai_tell", r"\b(?:in a world where|at the end of the day|it is worth noting|it'?s worth noting|tapestry|delve|game-?changer|gradually, then suddenly)\b"),
]


def split_paragraphs(md: str) -> List[Tuple[int, str]]:
    """(1-based start line, paragraph text) skipping fenced code."""
    paras: List[Tuple[int, str]] = []
    buf: List[str] = []
    start = 0
    in_fence = False
    for n, line in enumerate(md.replace("\r\n", "\n").split("\n"), start=1):
        if re.match(r"^\s{0,3}(```|~~~)", line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if line.strip():
            if not buf:
                start = n
            buf.append(line.strip())
        elif buf:
            paras.append((start, " ".join(buf)))
            buf = []
    if buf:
        paras.append((start, " ".join(buf)))
    return paras


def split_sentences(par: str) -> List[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+(?=[A-Z\"“$\d\[])", par) if s.strip()]


def prose_only(md: str) -> str:
    """Markdown with fenced and inline code removed (editorial prose)."""
    text = re.sub(r"(```|~~~).*?\1", "", md, flags=re.S)
    return re.sub(r"`[^`\n]*`", "", text)


ATTRIB_RE = re.compile(
    r"\b(?:according to|said|says|reported|reports|reporting|told|data from|figures from|estimates?|estimated|study|survey|filings?|filed|statement|announced|per the|found that|wrote|writes|published|analysis|poll)\b",
    re.I,
)
NUM_RE = re.compile(r"(?<![\w/.])(?:[$€£]\s?)?\d[\d,]*(?:\.\d+)?\s?(?:%|percent|million|billion|trillion|thousand|bn|m|k)?(?![\w/])", re.I)


def _real_numbers(sentence: str) -> List[str]:
    s = re.sub(r"\]\(https?://[^)]*\)", "]", sentence)
    found = []
    for m in NUM_RE.finditer(s):
        tok = m.group(0).strip()
        digits = re.sub(r"\D", "", tok)
        if re.fullmatch(r"(19|20)\d\d", tok):  # bare year
            continue
        if not digits or (len(digits) == 1 and not re.search(r"[%$]|percent|million|billion|trillion|thousand", tok, re.I)):
            continue
        found.append(tok)
    return found


def check_numbers_attributed(md: str) -> Dict[str, Any]:
    """Every sentence with a number must carry a link or attribution in the sentence or an adjacent one."""
    items = []
    total = 0
    for line, par in split_paragraphs(md):
        if re.match(r"^\s*(#{1,6}\s|!\[)", par):
            continue
        sents = split_sentences(par)
        for i, s in enumerate(sents):
            nums = _real_numbers(s)
            if not nums:
                continue
            total += 1
            window = sents[max(0, i - 1) : i + 2]
            ok = any(re.search(r"\]\(https?://", w) or ATTRIB_RE.search(w) for w in window)
            if not ok:
                items.append({"line": line, "numbers": nums, "excerpt": s[:160]})
    return {"sentences_with_numbers": total, "unattributed": items, "count": len(items)}


def check_banned(md: str) -> Dict[str, Any]:
    hits: List[Dict[str, Any]] = []
    prose = prose_only(md)
    for line, par in split_paragraphs(prose):
        for name, pat in BANNED_PATTERNS:
            for m in re.finditer(pat, par, re.I):
                hits.append({"pattern": name, "line": line, "excerpt": par[max(0, m.start() - 20) : m.end() + 40]})
        sents = split_sentences(par)
        for i, s in enumerate(sents[:-1]):
            if s.endswith("?") and 0 < len(sents[i + 1].split()) <= 12 and not sents[i + 1].endswith("?"):
                hits.append({"pattern": "rhetorical_question_answered", "line": line, "excerpt": (s + " " + sents[i + 1])[:160]})
        run = 0
        for s in sents:
            run = run + 1 if len(s.split()) <= 5 else 0
            if run == 3:
                hits.append({"pattern": "fragment_stack", "line": line, "excerpt": par[:120]})
        if re.match(r"^\s*#{1,6}\s+.*\?\s*$", par):
            hits.append({"pattern": "question_heading", "line": line, "excerpt": par[:120]})
    for n, ln in enumerate(prose.split("\n"), start=1):
        if re.match(r"^\s*\|.*\|\s*$", ln) and re.search(r"\|\s*:?-{3,}", prose):
            hits.append({"pattern": "table", "line": n, "excerpt": ln[:120]})
            break
    return {"count": len(hits), "hits": hits}


def check_em_dash(md: str) -> Dict[str, Any]:
    prose = prose_only(md)
    lines = [n for n, ln in enumerate(prose.split("\n"), start=1) if "—" in ln]
    return {"count": prose.count("—"), "lines": lines[:20]}


def check_duplicates(md: str) -> Dict[str, Any]:
    seen: Dict[str, int] = {}
    dups = []
    dup_lines = set()
    for line, par in split_paragraphs(md):
        key = re.sub(r"\W+", " ", par.lower()).strip()
        if len(key.split()) < 8:
            continue
        if key in seen:
            dups.append({"line": line, "first_line": seen[key], "excerpt": par[:100]})
            dup_lines.add(line)
        else:
            seen[key] = line
    sent_seen: Dict[str, int] = {}
    for line, par in split_paragraphs(md):
        if line in dup_lines:
            continue
        for s in split_sentences(par):
            key = re.sub(r"\W+", " ", s.lower()).strip()
            if len(key.split()) < 10:
                continue
            if key in sent_seen and sent_seen[key] != line:
                dups.append({"line": line, "first_line": sent_seen[key], "excerpt": s[:100], "kind": "sentence"})
            else:
                sent_seen.setdefault(key, line)
    return {"count": len(dups), "items": dups}


def extract_urls(md: str) -> List[str]:
    urls = re.findall(r"\]\((https?://[^)\s]+)", md) + re.findall(r"(?<![\](])(https?://[^\s)>\]]+)", md)
    seen, out = set(), []
    for u in urls:
        u = u.rstrip(".,;")
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


def http_status(url: str, timeout: int = 10, _depth: int = 0) -> int:
    """HEAD then GET; follows 308 by hand (Python < 3.11 urllib does not)."""
    headers = {"User-Agent": "Mozilla/5.0 (compatible; judge-harness link check)"}
    last = 0
    for method in ("HEAD", "GET"):
        try:
            req = urllib.request.Request(url, method=method, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                code = r.getcode()
            if code == 200:
                return 200
            last = code
        except urllib.error.HTTPError as e:
            last = e.code
            loc = e.headers.get("Location") if e.headers else None
            if e.code == 308 and loc and _depth < 5:
                return http_status(urllib.parse.urljoin(url, loc), timeout, _depth + 1)
        except Exception:
            last = 0
    return last


def check_links(md: str, cache_path: Optional[Path] = None, fetch: Callable[[str], int] = http_status) -> Dict[str, Any]:
    cache: Dict[str, int] = {}
    if cache_path and cache_path.exists():
        try:
            cache = json.loads(cache_path.read_text())
        except ValueError:
            cache = {}
    urls = extract_urls(md)
    results = {}
    for u in urls:
        if u not in cache:
            cache[u] = fetch(u)
        results[u] = cache[u]
    if cache_path:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(cache, indent=1, sort_keys=True))
    bad = {u: c for u, c in results.items() if c != 200}
    blocked = sorted(u for u, c in bad.items() if c in (401, 403, 429))  # likely bot blocks; still counted as non-200
    return {"total": len(urls), "non_200": bad, "count": len(bad), "bot_blocked_subset": blocked}


def run_v6_checker(path: Path, checker: Optional[Path] = DEFAULT_V6_CHECKER) -> Dict[str, Any]:
    if checker is None or not Path(checker).exists():
        return {"available": False, "ok": None, "errors": []}
    try:
        r = subprocess.run([sys.executable, str(checker), str(path)], capture_output=True, text=True, timeout=60)
        data = json.loads(r.stdout.strip().splitlines()[-1])
        return {"available": True, "ok": bool(data.get("ok")), "errors": data.get("errors", [])}
    except Exception as e:  # checker crash is reported, never hidden
        return {"available": True, "ok": None, "errors": [{"code": "checker_crash", "message": str(e)}]}


HARD_GATES = ("v6_format", "em_dash", "banned_patterns", "numbers_attributed", "links_200", "duplicate_paragraphs")


def run_gates(md: str, path: Optional[Path] = None, cache_path: Optional[Path] = None,
              fetch: Callable[[str], int] = http_status, checker: Optional[Path] = DEFAULT_V6_CHECKER,
              check_net: bool = True) -> Dict[str, Any]:
    report: Dict[str, Any] = {}
    if path is not None:
        report["v6_format"] = run_v6_checker(path, checker)
    else:
        report["v6_format"] = {"available": False, "ok": None, "errors": []}
    report["em_dash"] = check_em_dash(md)
    report["banned_patterns"] = check_banned(md)
    report["numbers_attributed"] = check_numbers_attributed(md)
    report["links_200"] = check_links(md, cache_path, fetch) if check_net else {"total": 0, "non_200": {}, "count": 0, "skipped": True}
    report["duplicate_paragraphs"] = check_duplicates(md)
    failed = []
    if report["v6_format"]["ok"] is False:
        failed.append("v6_format")
    for k in ("em_dash", "banned_patterns", "numbers_attributed", "links_200", "duplicate_paragraphs"):
        if report[k]["count"] > 0:
            failed.append(k)
    report["failed_gates"] = failed
    report["failed_count"] = len(failed)
    report["hard_pass"] = not failed
    return report


def gate_summary_for_prompt(report: Dict[str, Any], limit: int = 12) -> str:
    lines = []
    if report["v6_format"].get("ok") is False:
        for e in report["v6_format"]["errors"][:5]:
            lines.append(f"- v6 format: {e.get('code')}: {e.get('message')}")
    if report["em_dash"]["count"]:
        lines.append(f"- em dashes in prose: {report['em_dash']['count']} (lines {report['em_dash']['lines'][:8]})")
    for h in report["banned_patterns"]["hits"][:limit]:
        lines.append(f"- banned pattern {h['pattern']} line {h['line']}: \"{h['excerpt']}\"")
    for h in report["numbers_attributed"]["unattributed"][:limit]:
        lines.append(f"- number without nearby link or attribution line {h['line']}: \"{h['excerpt']}\"")
    for u, c in list(report["links_200"]["non_200"].items())[:limit]:
        lines.append(f"- link returned {c}: {u}")
    for d in report["duplicate_paragraphs"]["items"][:limit]:
        lines.append(f"- duplicate text line {d['line']} (first at {d['first_line']}): \"{d['excerpt']}\"")
    return "\n".join(lines) if lines else "- no deterministic gate failures"


# --------------------------------------------------------------------------- routes and roles

FAMILY_OF_PROVIDER = {"claude": "claude", "google-ai-ultra": "gemini", "gemini": "gemini", "openai-codex": "gpt", "deepseek": "deepseek"}


@dataclass
class Route:
    name: str            # short label used in rows, e.g. "opus"
    spec: str            # "claude:opus" | "hermes:<provider>:<model>"
    family: str
    model: str


def parse_route(name: str, spec: str) -> Route:
    parts = spec.split(":")
    if parts[0] == "claude" and len(parts) == 2:
        return Route(name, spec, "claude", parts[1])
    if parts[0] == "hermes" and len(parts) == 3:
        fam = FAMILY_OF_PROVIDER.get(parts[1])
        if fam is None:
            raise ValueError(f"unknown hermes provider family: {parts[1]}")
        return Route(name, spec, fam, parts[2])
    raise ValueError(f"bad route spec: {spec}")


def check_roles(reviser: str, feedback: str, verifier: str, available_verifier_families: Sequence[str] = (),
                allow_degraded: bool = False, writer: Optional[str] = None) -> Dict[str, Any]:
    """Families must differ pairwise: reviser != feedback != verifier (and reviser != verifier).

    A violation is 'avoidable' when another available verifier family would satisfy the constraint.
    Avoidable violations raise RoleViolation unless allow_degraded; unavoidable ones are recorded as degraded.
    """
    violations = []
    if feedback == reviser:
        violations.append(f"feedback family == reviser family ({feedback})")
    if feedback == verifier:
        violations.append(f"feedback family == verifier family ({feedback})")
    if reviser == verifier:
        violations.append(f"reviser family == verifier family ({verifier})")
    if writer and writer != "unknown" and writer == verifier:
        violations.append(f"writer family == verifier family ({verifier})")
    if not violations:
        return {"independence": "full", "reasons": []}
    alt = [f for f in available_verifier_families if f not in (reviser, feedback, writer)]
    verifier_violation = feedback == verifier or reviser == verifier or bool(writer and writer != "unknown" and writer == verifier)
    if verifier_violation and alt:
        raise RoleViolation("; ".join(violations) + f"; an independent verifier family is available: {alt}")
    if not verifier_violation and not allow_degraded:
        raise RoleViolation("; ".join(violations))
    return {"independence": "degraded", "reasons": violations}


# --------------------------------------------------------------------------- providers


@dataclass
class CallResult:
    text: str
    seconds: float
    usage: Dict[str, Any] = field(default_factory=dict)
    error: Optional[str] = None
    model_id: Optional[str] = None


class Provider(abc.ABC):
    @abc.abstractmethod
    def call(self, prompt: str, timeout: int = 600) -> CallResult:
        """Send one prompt, return text, seconds, usage."""


class FakeProvider(Provider):
    """Test double: `responder(prompt, n)` returns text (or raises) for the n-th call."""

    def __init__(self, responder: Callable[[str, int], str], model_id: str = "fake"):
        self.responder, self.model_id, self.n = responder, model_id, 0
        self._lock = threading.Lock()

    def call(self, prompt: str, timeout: int = 600) -> CallResult:
        with self._lock:
            self.n += 1
            n = self.n
        try:
            text = self.responder(prompt, n)
        except Exception as e:
            return CallResult("", 0.0, {}, error=str(e), model_id=self.model_id)
        return CallResult(text, 0.01, {"input_tokens": len(prompt) // 4, "output_tokens": len(text) // 4}, None, self.model_id)


class ClaudeCli(Provider):
    def __init__(self, model: str, workdir: Path):
        self.model, self.workdir = model, workdir

    def call(self, prompt: str, timeout: int = 600) -> CallResult:
        cmd = ["claude", "-p", "--model", self.model, "--tools", "", "--disable-slash-commands", "--no-session-persistence",
               "--setting-sources", "", "--system-prompt", JUDGE_SYSTEM, "--output-format", "json"]
        env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}
        t0 = time.time()
        try:
            r = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=timeout, cwd=str(self.workdir), env=env)
        except subprocess.TimeoutExpired:
            return CallResult("", time.time() - t0, {}, error=f"timeout {timeout}s", model_id=self.model)
        secs = time.time() - t0
        try:
            data = json.loads(r.stdout)
        except ValueError:
            return CallResult("", secs, {}, error=f"rc={r.returncode} non-json stdout: {(r.stdout + r.stderr)[:300]}", model_id=self.model)
        if data.get("is_error") or r.returncode != 0:
            return CallResult(data.get("result") or "", secs, data.get("usage", {}), error=f"rc={r.returncode} {str(data.get('result'))[:300]}", model_id=self.model)
        usage = data.get("usage", {})
        model_id = next(iter(data.get("modelUsage", {}) or {self.model: 1}))
        return CallResult(data.get("result", ""), secs, {
            "input_tokens": usage.get("input_tokens"), "output_tokens": usage.get("output_tokens"),
            "cache_read_tokens": usage.get("cache_read_input_tokens"), "cache_write_tokens": usage.get("cache_creation_input_tokens"),
            "cost_usd_list": data.get("total_cost_usd")}, None, model_id)


class HermesCli(Provider):
    def __init__(self, provider: str, model: str, workdir: Path):
        self.provider, self.model, self.workdir = provider, model, workdir

    def call(self, prompt: str, timeout: int = 600) -> CallResult:
        fd, usage_path = tempfile.mkstemp(prefix="hermes-usage-", suffix=".json", dir=str(self.workdir))
        os.close(fd)
        cmd = ["hermes", "-z", prompt, "--provider", self.provider, "-m", self.model, "--usage-file", usage_path, "--ignore-rules"]
        t0 = time.time()
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=str(self.workdir))
        except subprocess.TimeoutExpired:
            return CallResult("", time.time() - t0, {}, error=f"timeout {timeout}s", model_id=self.model)
        secs = time.time() - t0
        usage: Dict[str, Any] = {}
        try:
            u = json.loads(Path(usage_path).read_text())
            usage = {"input_tokens": u.get("input_tokens"), "output_tokens": u.get("output_tokens"),
                     "cache_read_tokens": u.get("cache_read_tokens"), "cache_write_tokens": u.get("cache_write_tokens"),
                     "reasoning_tokens": u.get("reasoning_tokens"), "cost_usd_est": u.get("estimated_cost_usd")}
        except Exception:
            pass
        finally:
            try:
                os.unlink(usage_path)
            except OSError:
                pass
        if r.returncode != 0 or not r.stdout.strip():
            return CallResult(r.stdout, secs, usage, error=f"rc={r.returncode} {(r.stderr or r.stdout)[-300:]}", model_id=self.model)
        return CallResult(r.stdout.strip(), secs, usage, None, self.model)


def make_provider(route: Route, workdir: Path) -> Provider:
    parts = route.spec.split(":")
    if parts[0] == "claude":
        return ClaudeCli(parts[1], workdir)
    return HermesCli(parts[1], parts[2], workdir)


# --------------------------------------------------------------------------- store (results.jsonl)


class ExperimentStore:
    """Append-only results.jsonl; one rubric hash per experiment; call and wall-time budgets."""

    def __init__(self, out_dir: Path, rubric_hash: str, max_calls: int = 80, max_wall_seconds: float = 2700.0):
        self.dir = Path(out_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / "raw").mkdir(exist_ok=True)
        self.path = self.dir / "results.jsonl"
        self.rubric_hash = rubric_hash
        self.max_calls, self.max_wall = max_calls, max_wall_seconds
        self.lock = threading.Lock()
        self.calls = 0
        self.t_start = time.time()
        self.model_seconds = 0.0
        if self.path.exists():
            for row in self.rows():
                if row.get("rubric_hash") not in (None, rubric_hash):
                    raise RubricHashMismatch(f"results.jsonl holds rubric {row.get('rubric_hash')}, current {rubric_hash}")
                if row.get("kind") == "model_call":
                    self.calls += 1

    def rows(self) -> List[Dict[str, Any]]:
        if not self.path.exists():
            return []
        return [json.loads(ln) for ln in self.path.read_text().splitlines() if ln.strip()]

    def reserve_call(self) -> int:
        with self.lock:
            if self.calls >= self.max_calls:
                raise BudgetExceeded(f"call cap {self.max_calls} reached")
            if time.time() - self.t_start > self.max_wall:
                raise BudgetExceeded(f"wall-time cap {self.max_wall}s reached")
            self.calls += 1
            return self.calls

    def append(self, row: Dict[str, Any]) -> None:
        if row.get("rubric_hash") not in (None, self.rubric_hash):
            raise RubricHashMismatch("row rubric hash differs from experiment hash")
        row = dict(row)
        row["rubric_hash"] = self.rubric_hash
        row["ts"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        with self.lock:
            with self.path.open("a") as f:
                f.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")

    def write_raw(self, call_no: int, label: str, text: str) -> str:
        p = self.dir / "raw" / f"{call_no:03d}-{re.sub(r'[^A-Za-z0-9_.-]+', '_', label)}.txt"
        p.write_text(text)
        return str(p)


# --------------------------------------------------------------------------- model calls with parsing/retry


class Caller:
    def __init__(self, store: ExperimentStore, providers: Dict[str, Provider], routes: Dict[str, Route], timeout: int = 600):
        self.store, self.providers, self.routes, self.timeout = store, providers, routes, timeout

    def call_json(self, role: str, route_name: str, prompt: str, validator: Callable[[Any, str], Any], *,
                  draft: str, version: str, run: int, extra: Optional[Dict[str, Any]] = None) -> Tuple[Optional[Any], Dict[str, Any]]:
        """One logical call: up to 2 attempts (retry once on provider error or malformed output). Never guesses."""
        route = self.routes[route_name]
        last_row: Dict[str, Any] = {}
        for attempt in (1, 2):
            n = self.store.reserve_call()
            res = self.providers[route_name].call(prompt, self.timeout)
            raw_path = self.store.write_raw(n, f"{role}-{draft}-{version}-r{run}-a{attempt}", res.text or (res.error or ""))
            parsed, perr = None, None
            if res.error is None:
                try:
                    parsed = validator(extract_json(res.text), res.text)
                except ValueError as e:
                    perr = f"malformed: {e}"
            row = {
                "kind": "model_call", "call_no": n, "role": role, "route": route.name, "model": res.model_id or route.model,
                "family": route.family, "draft": draft, "version": version, "run": run, "attempt": attempt,
                "seconds": round(res.seconds, 2), "usage": res.usage, "raw_path": raw_path,
                "status": "ok" if (res.error is None and perr is None) else "error",
                "error": res.error or perr, "parsed": parsed,
            }
            if extra:
                row.update(extra)
            self.store.append(row)
            self.store.model_seconds += res.seconds
            last_row = row
            if row["status"] == "ok":
                return parsed, row
        return None, last_row

    def call_text(self, role: str, route_name: str, prompt: str, *, draft: str, version: str, run: int = 0,
                  extra: Optional[Dict[str, Any]] = None) -> Tuple[Optional[str], Dict[str, Any]]:
        route = self.routes[route_name]
        n = self.store.reserve_call()
        res = self.providers[route_name].call(prompt, self.timeout)
        raw_path = self.store.write_raw(n, f"{role}-{draft}-{version}-r{run}", res.text or (res.error or ""))
        row = {
            "kind": "model_call", "call_no": n, "role": role, "route": route.name, "model": res.model_id or route.model,
            "family": route.family, "draft": draft, "version": version, "run": run, "attempt": 1,
            "seconds": round(res.seconds, 2), "usage": res.usage, "raw_path": raw_path,
            "status": "ok" if (res.error is None and res.text.strip()) else "error",
            "error": res.error or (None if res.text.strip() else "empty output"), "parsed": None,
        }
        if extra:
            row.update(extra)
        self.store.append(row)
        self.store.model_seconds += res.seconds
        return (res.text if row["status"] == "ok" else None), row


# --------------------------------------------------------------------------- prompts + validators


def score_prompt(rubric: Dict[str, Any], order: Sequence[str], stripped_text: str) -> str:
    ids_example = ", ".join(f'"{i}": {{"score": 0, "quote": ""}}' for i in order[:2]) + ", ..."
    rules = "\n".join(f"- {r}" for r in rubric["rules"])
    return (
        "You are an independent editor scoring one Medium article against a fixed rubric.\n"
        "Score every criterion 0, 1, or 2 using its anchors.\n\n"
        f"Rules:\n{rules}\n\n"
        f"CRITERIA (score all {len(order)}):\n{render_rubric_for_prompt(rubric, order)}\n\n"
        "ARTICLE (format-stripped plain text; TITLE, SUBTITLE and SECTION label the headings, [source: host] marks a link):\n"
        "<<<ARTICLE\n" + stripped_text + "ARTICLE>>>\n\n"
        "Return one JSON object and nothing else, shaped exactly like:\n"
        '{"criteria": {' + ids_example + "}}\n"
        'Use every criterion id once. "quote" is a verbatim excerpt from the article; it is required when score is 0 or 1.\n'
    )


def make_score_validator(rubric: Dict[str, Any], stripped_text: str) -> Callable[[Any, str], Any]:
    ids = [c["id"] for c in flat_criteria(rubric)]

    def validate(obj: Any, raw: str) -> Dict[str, Any]:
        if not isinstance(obj, dict) or not isinstance(obj.get("criteria"), dict):
            raise ValueError("no criteria object")
        crit = obj["criteria"]
        scores: Dict[str, int] = {}
        quotes: Dict[str, Any] = {}
        for cid in ids:
            e = crit.get(cid)
            if not isinstance(e, dict):
                raise ValueError(f"missing criterion {cid}")
            s = e.get("score")
            if isinstance(s, bool) or not isinstance(s, int) or s not in (0, 1, 2):
                raise ValueError(f"bad score for {cid}: {s!r}")
            q = e.get("quote") or ""
            if s < 2 and not str(q).strip():
                raise ValueError(f"missing quote for {cid}")
            scores[cid] = s
            quotes[cid] = {"quote": q, "found": (quote_in_text(q, stripped_text) if q else None)}
        scaled = scale_scores(scores, rubric)
        return {"scores": scores, "quotes": quotes, "total10": scaled["total10"], "categories": scaled["categories"],
                "quotes_unverified": sum(1 for v in quotes.values() if v["found"] is False)}

    return validate


def pairwise_prompt(a_text: str, b_text: str) -> str:
    return (
        "You are an independent editor comparing two versions of the same Medium article.\n"
        "Judge which version is the better article for a general reader who wants an accurate, specific, well-sourced, plainly written piece "
        "without rhetorical devices, recap, or unsupported claims. Do not prefer a version for length or markup.\n\n"
        "<<<VERSION A\n" + a_text + "VERSION A>>>\n\n<<<VERSION B\n" + b_text + "VERSION B>>>\n\n"
        'Return one JSON object and nothing else: {"winner": "A" | "B" | "tie", "reason": "<one sentence>"}\n'
    )


def validate_pairwise(obj: Any, raw: str) -> Dict[str, Any]:
    if not isinstance(obj, dict) or obj.get("winner") not in ("A", "B", "tie"):
        raise ValueError("winner must be A, B or tie")
    return {"winner": obj["winner"], "reason": str(obj.get("reason", ""))[:300]}


def pairwise_verdict(first: Optional[str], second: Optional[str]) -> str:
    """first = winner when v0 shown as A (v1 as B); second = winner when v1 shown as A.

    Counted only when both orders agree on the same underlying version; otherwise 'inconclusive'.
    """
    if first not in ("A", "B", "tie") or second not in ("A", "B", "tie"):
        return "error"
    pick1 = {"A": "v0", "B": "v1", "tie": "tie"}[first]
    pick2 = {"A": "v1", "B": "v0", "tie": "tie"}[second]
    if pick1 == pick2 and pick1 != "tie":
        return f"{pick1}_wins"
    if pick1 == pick2 == "tie":
        return "tie"
    return "inconclusive"


def feedback_prompt(rubric: Dict[str, Any], md: str, gate_text: str) -> str:
    order = [c["id"] for c in flat_criteria(rubric)]
    return (
        "You are an editor with no emotional investment in this draft. Say what is not working. Do not rewrite the article.\n"
        "Review the Medium draft below against the rubric criteria and the deterministic gate report. "
        "Return a ranked list of the most damaging defects, worst first, at most 10.\n"
        "Each defect needs: the rubric criterion id it violates, a VERBATIM quoted span copied exactly from the draft markdown "
        "(3 to 40 words), and one concrete fix describing the edit to make to that span.\n\n"
        f"CRITERIA:\n{render_rubric_for_prompt(rubric, order)}\n\n"
        f"GATE REPORT (deterministic checks already run on this draft):\n{gate_text}\n\n"
        "<<<DRAFT\n" + md + "\nDRAFT>>>\n\n"
        'Return one JSON object and nothing else: {"defects": [{"rank": 1, "criterion": "E1", "quote": "...", "fix": "..."}]}\n'
    )


def make_feedback_validator(md: str) -> Callable[[Any, str], Any]:
    def validate(obj: Any, raw: str) -> Dict[str, Any]:
        if not isinstance(obj, dict) or not isinstance(obj.get("defects"), list) or not obj["defects"]:
            raise ValueError("no defects list")
        out = []
        for i, d in enumerate(obj["defects"][:10], start=1):
            if not isinstance(d, dict) or not all(isinstance(d.get(k), str) and d.get(k).strip() for k in ("criterion", "quote", "fix")):
                raise ValueError(f"defect {i} needs criterion, quote, fix")
            out.append({"rank": i, "criterion": d["criterion"].strip(), "quote": d["quote"], "fix": d["fix"],
                        "quote_found": quote_in_text(d["quote"], md)})
        return {"defects": out, "quotes_found": sum(1 for d in out if d["quote_found"]), "n": len(out)}

    return validate


def revise_prompt(md: str, defects: List[Dict[str, Any]], gate_text: str) -> str:
    items = "\n".join(f'{d["rank"]}. [{d["criterion"]}] span: "{d["quote"]}"\n   fix: {d["fix"]}' for d in defects)
    return (
        "You are revising a Medium draft once. Edit ONLY the spans cited in the defect list and the spans flagged in the gate report. "
        "Leave every other line byte-for-byte unchanged. Do not add new facts, numbers, quotes or links that are not already in the draft. "
        "Keep the markdown structure (title, H3 subtitle directly under it, headings, links, image line).\n"
        "Write prose with no em dashes, no corrective contrast (not X, but Y), no rhetorical question answered by the writer, "
        "no announcing phrases, no aphorisms.\n\n"
        f"DEFECTS (cited spans):\n{items}\n\nGATE REPORT (also edit these):\n{gate_text}\n\n"
        "<<<DRAFT\n" + md + "\nDRAFT>>>\n\n"
        "Output the complete revised article markdown only, with no commentary and no code fence.\n"
    )


def clean_revision(text: str) -> str:
    t = text.strip()
    m = re.match(r"^```(?:markdown|md)?\s*\n(.*)\n```$", t, re.S)
    if m:
        t = m.group(1)
    return t.strip() + "\n"


def diff_report(old: str, new: str, defects: List[Dict[str, Any]], gate_report: Dict[str, Any]) -> Dict[str, Any]:
    old_l, new_l = old.split("\n"), new.split("\n")
    sm = difflib.SequenceMatcher(a=old_l, b=new_l, autojunk=False)
    cited = [norm_for_quote(d["quote"]) for d in defects if d.get("quote")]
    for key in ("banned_patterns",):
        cited += [norm_for_quote(h["excerpt"]) for h in gate_report[key]["hits"]]
    cited += [norm_for_quote(h["excerpt"]) for h in gate_report["numbers_attributed"]["unattributed"]]
    cited += [norm_for_quote(h["excerpt"]) for h in gate_report["duplicate_paragraphs"]["items"]]
    blocks = out_of_scope = changed = 0
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        blocks += 1
        changed += max(i2 - i1, j2 - j1)
        old_txt = norm_for_quote(" ".join(old_l[i1:i2]))
        in_scope = False
        if tag != "insert" and old_txt:
            in_scope = any(c and (c in old_txt or old_txt in c or _overlap(c, old_txt)) for c in cited)
        elif tag == "insert":
            in_scope = True
        if not in_scope:
            out_of_scope += 1
    unified = "".join(difflib.unified_diff([l + "\n" for l in old_l], [l + "\n" for l in new_l], "v0", "v1", n=1))
    return {"blocks": blocks, "changed_lines": changed, "out_of_scope_blocks": out_of_scope, "total_lines": len(old_l), "unified": unified}


def _overlap(a: str, b: str) -> bool:
    """True when a and b share a run of 6+ words."""
    wa = a.split()
    wb = " " + b + " "
    return any(" " + " ".join(wa[i : i + 6]) + " " in wb for i in range(max(0, len(wa) - 5)))


# --------------------------------------------------------------------------- experiment


@dataclass
class DraftSpec:
    name: str
    path: Path


def score_version(caller: Caller, rubric: Dict[str, Any], verifier: str, draft: str, version: str, md: str,
                  runs: int, seed: str) -> Dict[str, Any]:
    stripped = strip_format(md)
    ids = [c["id"] for c in flat_criteria(rubric)]
    validator = make_score_validator(rubric, stripped)
    results: List[Optional[Dict[str, Any]]] = [None] * runs
    errors = 0
    for run in range(1, runs + 1):
        order = seeded_order(ids, f"{seed}|{draft}|{version}|{run}")
        parsed, row = caller.call_json("verifier_score", verifier, score_prompt(rubric, order, stripped), validator,
                                       draft=draft, version=version, run=run, extra={"criterion_order": order})
        if parsed is None:
            errors += 1
        results[run - 1] = parsed
    return summarise_scores([r for r in results if r], rubric, errors)


def summarise_scores(runs: List[Dict[str, Any]], rubric: Dict[str, Any], errors: int = 0) -> Dict[str, Any]:
    out: Dict[str, Any] = {"runs_ok": len(runs), "runs_error": errors, "totals": [r["total10"] for r in runs]}
    out["total"] = median_range(out["totals"])
    cats = {}
    for cat in rubric["categories"]:
        cats[cat["id"]] = median_range([r["categories"][cat["id"]] for r in runs])
    out["categories"] = cats
    out["quotes_unverified"] = sum(r["quotes_unverified"] for r in runs)
    return out


def run_feedback_arm(caller: Caller, rubric: Dict[str, Any], cfg: Dict[str, Any], draft: DraftSpec, md0: str, gate0: Dict[str, Any],
                     v0_scores: Dict[str, Any], fb_name: str, fb_route: str, expected_degraded: bool) -> Dict[str, Any]:
    reviser, verifier = cfg["reviser"], cfg["verifier"]
    routes = caller.routes
    out_dir: Path = caller.store.dir
    arm: Dict[str, Any] = {"draft": draft.name, "feedback": fb_name, "feedback_route": fb_route, "status": "started"}
    role = check_roles(routes[reviser].family, routes[fb_route].family, routes[verifier].family,
                       cfg.get("available_verifier_families", []), allow_degraded=expected_degraded, writer=cfg.get("writer_family"))
    arm["independence"] = role
    caller.store.append({"kind": "arm", "draft": draft.name, "feedback": fb_name, "independence": role["independence"], "reasons": role["reasons"]})
    gate_text = gate_summary_for_prompt(gate0)
    version = f"v1-{fb_name}"
    fb, row = caller.call_json("feedback", fb_route, feedback_prompt(rubric, md0, gate_text), make_feedback_validator(md0),
                               draft=draft.name, version="v0", run=0, extra={"feedback": fb_name})
    arm["feedback_seconds"] = row.get("seconds")
    if fb is None:
        arm["status"] = "feedback_error"
        return arm
    arm["defects"] = fb["defects"]
    text, row = caller.call_text("revise", reviser, revise_prompt(md0, fb["defects"], gate_text), draft=draft.name, version=version,
                                 extra={"feedback": fb_name})
    arm["revise_seconds"] = row.get("seconds")
    if text is None:
        arm["status"] = "revise_error"
        return arm
    md1 = clean_revision(text)
    (out_dir / f"{draft.name}.{version}.md").write_text(md1)
    d = diff_report(md0, md1, fb["defects"], gate0)
    (out_dir / f"{draft.name}.{version}.diff").write_text(d["unified"])
    arm["diff"] = {k: v for k, v in d.items() if k != "unified"}
    gate1 = run_gates(md1, out_dir / f"{draft.name}.{version}.md", out_dir / "links-cache.json", cfg.get("fetch", http_status),
                      cfg.get("checker", DEFAULT_V6_CHECKER), cfg.get("check_net", True))
    (out_dir / f"{draft.name}.{version}.gates.json").write_text(json.dumps(gate1, indent=1, ensure_ascii=False))
    arm["gates_v1"] = {"failed_gates": gate1["failed_gates"], "counts": gate_counts(gate1)}
    v1_scores = score_version(caller, rubric, verifier, draft.name, version, md1, cfg["runs"], cfg["seed"])
    arm["v1"] = v1_scores
    arm["gain"] = _gain(v0_scores, v1_scores)
    p1, _ = caller.call_json("verifier_pairwise", verifier, pairwise_prompt(strip_format(md0), strip_format(md1)), validate_pairwise,
                             draft=draft.name, version=version, run=1, extra={"order": "v0=A,v1=B", "feedback": fb_name})
    p2, _ = caller.call_json("verifier_pairwise", verifier, pairwise_prompt(strip_format(md1), strip_format(md0)), validate_pairwise,
                             draft=draft.name, version=version, run=2, extra={"order": "v1=A,v0=B", "feedback": fb_name})
    arm["pairwise"] = {"v0_first": p1 and p1["winner"], "v1_first": p2 and p2["winner"],
                       "verdict": pairwise_verdict(p1 and p1["winner"], p2 and p2["winner"])}
    arm["status"] = "done"
    return arm


def gate_counts(g: Dict[str, Any]) -> Dict[str, Any]:
    return {"v6_format_ok": g["v6_format"]["ok"], "em_dash": g["em_dash"]["count"], "banned": g["banned_patterns"]["count"],
            "numbers_unattributed": g["numbers_attributed"]["count"], "links_non200": g["links_200"]["count"],
            "duplicates": g["duplicate_paragraphs"]["count"]}


def _gain(v0: Dict[str, Any], v1: Dict[str, Any]) -> Dict[str, Any]:
    if v0["total"]["median"] is None or v1["total"]["median"] is None:
        return {"total": None, "categories": {}}
    cats = {}
    for k, v in v0["categories"].items():
        a, b = v["median"], v1["categories"][k]["median"]
        cats[k] = None if a is None or b is None else round(b - a, 3)
    return {"total": round(v1["total"]["median"] - v0["total"]["median"], 3), "categories": cats}


def run_experiment(cfg: Dict[str, Any], rubric: Dict[str, Any], caller: Caller, drafts: List[DraftSpec],
                   feedback_arms: List[Dict[str, Any]], workers: int = 5) -> Dict[str, Any]:
    out_dir = caller.store.dir
    summary: Dict[str, Any] = {"rubric_hash": caller.store.rubric_hash, "drafts": {}, "arms": [], "stopped": None}
    md0s: Dict[str, str] = {}
    gates0: Dict[str, Dict[str, Any]] = {}
    for d in drafts:
        md = d.path.read_text()
        md0s[d.name] = md
        g = run_gates(md, d.path, out_dir / "links-cache.json", cfg.get("fetch", http_status), cfg.get("checker", DEFAULT_V6_CHECKER),
                      cfg.get("check_net", True))
        gates0[d.name] = g
        (out_dir / f"{d.name}.v0.gates.json").write_text(json.dumps(g, indent=1, ensure_ascii=False))
        caller.store.append({"kind": "gate", "draft": d.name, "version": "v0", "failed_gates": g["failed_gates"], "counts": gate_counts(g)})
    v0: Dict[str, Dict[str, Any]] = {}

    def score0(d: DraftSpec) -> Tuple[str, Dict[str, Any]]:
        return d.name, score_version(caller, rubric, cfg["verifier"], d.name, "v0", md0s[d.name], cfg["runs"], cfg["seed"])

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            for name, sc in ex.map(score0, drafts):
                v0[name] = sc
    except BudgetExceeded as e:
        summary["stopped"] = str(e)
    for d in drafts:
        summary["drafts"][d.name] = {"gates_v0": {"failed_gates": gates0[d.name]["failed_gates"], "counts": gate_counts(gates0[d.name])},
                                     "v0": v0.get(d.name)}
    jobs = [(d, a) for d in drafts for a in feedback_arms]

    def job(item: Tuple[DraftSpec, Dict[str, Any]]) -> Dict[str, Any]:
        d, a = item
        try:
            return run_feedback_arm(caller, rubric, cfg, d, md0s[d.name], gates0[d.name], v0[d.name], a["name"], a["route"], a.get("expected_degraded", False))
        except BudgetExceeded as e:
            return {"draft": d.name, "feedback": a["name"], "status": "budget_stop", "error": str(e)}
        except RoleViolation as e:
            return {"draft": d.name, "feedback": a["name"], "status": "role_violation", "error": str(e)}

    if not summary["stopped"]:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            summary["arms"] = list(ex.map(job, jobs))
    summary["calls"] = caller.store.calls
    summary["model_seconds_sum"] = round(caller.store.model_seconds, 1)
    summary["wall_seconds"] = round(time.time() - caller.store.t_start, 1)
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=1, ensure_ascii=False))
    return summary


def build_report(out_dir: Path) -> str:
    """Markdown tables from summary.json + results.jsonl."""
    summ = json.loads((out_dir / "summary.json").read_text())
    rows = [json.loads(l) for l in (out_dir / "results.jsonl").read_text().splitlines() if l.strip()]
    calls = [r for r in rows if r.get("kind") == "model_call"]
    L: List[str] = []
    L.append("## Scores per draft and feedback model (verifier median of runs, 0-10)")
    L.append("| draft | feedback | independence | v0 median (range) | v1 median (range) | gain | pairwise | gates v0 -> v1 (failed gates) | out-of-scope edit blocks |")
    L.append("|---|---|---|---|---|---|---|---|---|")
    for a in summ["arms"]:
        d = summ["drafts"].get(a["draft"], {})
        v0 = (d.get("v0") or {}).get("total", {})
        v1 = (a.get("v1") or {}).get("total", {})
        g0 = d.get("gates_v0", {}).get("failed_gates", [])
        g1 = (a.get("gates_v1") or {}).get("failed_gates", [])
        L.append("| {} | {} | {} | {} ({}-{}) | {} ({}-{}) | {} | {} | {} -> {} | {} |".format(
            a["draft"], a["feedback"], (a.get("independence") or {}).get("independence", "-"),
            v0.get("median"), v0.get("min"), v0.get("max"), v1.get("median"), v1.get("min"), v1.get("max"),
            (a.get("gain") or {}).get("total"), (a.get("pairwise") or {}).get("verdict", a.get("status")),
            len(g0), len(g1), (a.get("diff") or {}).get("out_of_scope_blocks")))
    L.append("")
    L.append("## Per-category gain (v1 median minus v0 median, scale 0-10)")
    cats = sorted({c for a in summ["arms"] for c in ((a.get("gain") or {}).get("categories") or {})})
    L.append("| draft | feedback | " + " | ".join(cats) + " |")
    L.append("|---|---|" + "---|" * len(cats))
    for a in summ["arms"]:
        g = (a.get("gain") or {}).get("categories") or {}
        L.append("| {} | {} | {} |".format(a["draft"], a["feedback"], " | ".join(str(g.get(c)) for c in cats)))
    L.append("")
    L.append("## Seconds and tokens per call, by role and model")
    L.append("| role | route | model | calls | ok | mean s | mean in tok | mean out tok | mean cache-read tok |")
    L.append("|---|---|---|---|---|---|---|---|---|")
    groups: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = {}
    for r in calls:
        groups.setdefault((r["role"], r["route"], r["model"]), []).append(r)

    def mean(rs: List[Dict[str, Any]], key: str) -> Any:
        v = [x["usage"].get(key) for x in rs if x.get("usage") and x["usage"].get(key) is not None]
        return round(sum(v) / len(v)) if v else "n/a"

    for (role, route, model), rs in sorted(groups.items()):
        L.append("| {} | {} | {} | {} | {} | {} | {} | {} | {} |".format(
            role, route, model, len(rs), sum(1 for x in rs if x["status"] == "ok"), round(sum(x["seconds"] for x in rs) / len(rs), 1),
            mean(rs, "input_tokens"), mean(rs, "output_tokens"), mean(rs, "cache_read_tokens")))
    L.append("")
    L.append("## Totals")
    L.append("- model calls: {} (errors: {}); sum of call seconds: {}; wall seconds: {}; stopped: {}".format(
        len(calls), sum(1 for c in calls if c["status"] != "ok"), summ.get("model_seconds_sum"), summ.get("wall_seconds"), summ.get("stopped")))
    tin = sum((c["usage"].get("input_tokens") or 0) for c in calls if c.get("usage"))
    tout = sum((c["usage"].get("output_tokens") or 0) for c in calls if c.get("usage"))
    L.append(f"- tokens: input {tin}, output {tout} (Hermes input includes its cached agent prefix; Claude input excludes cache read/write)")
    return "\n".join(L) + "\n"


# --------------------------------------------------------------------------- CLI


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("gates", help="run the deterministic gates on one markdown file")
    g.add_argument("article", type=Path)
    g.add_argument("--no-net", action="store_true")
    g.add_argument("--cache", type=Path)
    g.add_argument("--checker", type=Path, default=DEFAULT_V6_CHECKER)
    rp = sub.add_parser("report", help="markdown tables from a finished run directory")
    rp.add_argument("out", type=Path)
    r = sub.add_parser("run", help="run an experiment")
    r.add_argument("--out", type=Path, required=True)
    r.add_argument("--rubric", type=Path, default=DEFAULT_RUBRIC)
    r.add_argument("--draft", action="append", required=True, help="name=path")
    r.add_argument("--reviser", default="sonnet=claude:sonnet", help="name=route spec")
    r.add_argument("--verifier", default="ds=hermes:deepseek:deepseek-flash", help="name=route spec")
    r.add_argument("--feedback", action="append", required=True, help="name=route spec[,degraded]; route SELF reuses the reviser")
    r.add_argument("--runs", type=int, default=3)
    r.add_argument("--seed", default="judge-v1")
    r.add_argument("--max-calls", type=int, default=80)
    r.add_argument("--max-wall-minutes", type=float, default=45.0)
    r.add_argument("--workers", type=int, default=5)
    r.add_argument("--writer-family", default="unknown")
    r.add_argument("--timeout", type=int, default=600)
    a = ap.parse_args(argv)
    if a.cmd == "gates":
        md = a.article.read_text()
        rep = run_gates(md, a.article, a.cache, checker=a.checker, check_net=not a.no_net)
        print(json.dumps(rep, indent=1, ensure_ascii=False))
        return 0 if rep["hard_pass"] else 1
    if a.cmd == "report":
        print(build_report(a.out))
        return 0
    rubric, rhash = load_rubric(a.rubric)
    a.out.mkdir(parents=True, exist_ok=True)
    work = a.out / "work"
    work.mkdir(exist_ok=True)
    routes: Dict[str, Route] = {}
    rev_name, rev_spec = a.reviser.split("=", 1)
    ver_name, ver_spec = a.verifier.split("=", 1)
    routes[rev_name] = parse_route(rev_name, rev_spec)
    routes[ver_name] = parse_route(ver_name, ver_spec)
    arms = []
    for item in a.feedback:
        name, spec = item.split("=", 1)
        degraded = spec.endswith(",degraded")
        spec = spec.replace(",degraded", "")
        if spec == "SELF":
            arms.append({"name": name, "route": rev_name, "expected_degraded": True})
            continue
        routes[name] = parse_route(name, spec)
        arms.append({"name": name, "route": name, "expected_degraded": degraded})
    providers = {n: make_provider(r_, work) for n, r_ in routes.items()}
    store = ExperimentStore(a.out, rhash, a.max_calls, a.max_wall_minutes * 60)
    caller = Caller(store, providers, routes, a.timeout)
    cfg = {"reviser": rev_name, "verifier": ver_name, "runs": a.runs, "seed": a.seed, "writer_family": a.writer_family,
           "available_verifier_families": sorted({r_.family for r_ in routes.values()} | {"deepseek"})}
    drafts = [DraftSpec(*(x.split("=", 1)[0], Path(x.split("=", 1)[1]))) for x in a.draft]
    summary = run_experiment(cfg, rubric, caller, drafts, arms, a.workers)
    print(json.dumps({k: summary[k] for k in ("calls", "model_seconds_sum", "wall_seconds", "stopped")}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
