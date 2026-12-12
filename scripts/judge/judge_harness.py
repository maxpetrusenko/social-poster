#!/usr/bin/env python3
"""Deterministic judge harness: how much does one feedback round improve a Medium draft?

Protocol (see scripts/judge/README.md):
  gates(v0) -> feedback(F) -> revise(R, one round) -> gates(v1) + link-retention check
  each verifier V scores v0 and v1 with a frozen rubric (N runs, same shuffled criterion order for v0 and v1
  within a run index, every score backed by verbatim quotes), plus a blind pairwise v0 vs v1, order-swapped,
  counted only when both orders agree. Gain is computed inside one verifier. A verifier of the same family as
  the feedback giver is marked same_family and left out of that arm's headline number.

Python 3.9+ standard library only. Model calls go through Provider objects (CLI wrappers or a fake in tests).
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
import traceback
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

HERE = Path(__file__).resolve().parent
DEFAULT_RUBRIC = HERE / "rubric.v2.json"
DEFAULT_V6_CHECKER = Path(os.environ.get("JUDGE_V6_CHECKER", "/Users/maxsmacmini/Desktop/Projects/medium-automation/scripts/verify-medium-v6.py"))

JUDGE_SYSTEM = "You are a careful text judge. Follow the output format exactly. Output only what is asked."
MIN_QUOTE_CHARS = 20
BLOCKED_STATUSES = (401, 403, 429)


# --------------------------------------------------------------------------- errors


class RubricHashMismatch(Exception):
    pass


class HeaderMismatch(Exception):
    pass


class RoleViolation(Exception):
    pass


class BudgetExceeded(Exception):
    pass


class QuoteError(ValueError):
    """A score reply with quotes that are not in the text. `bad` = [(criterion id, quote)]; the message is the same
    "invalid criteria: ..." text a plain ValueError carried, so callers that catch ValueError behave as before."""

    def __init__(self, message: str, bad: List[Tuple[str, str]]):
        ValueError.__init__(self, message)
        self.bad = bad


# --------------------------------------------------------------------------- rubric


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


def criterion_counts(c: Dict[str, Any]) -> Tuple[int, int]:
    counts = c.get("counts") or {}
    return int(counts.get("2", 1)), int(counts.get("1", 1))


def seeded_order(ids: Sequence[str], seed: str) -> List[str]:
    """Deterministic shuffle: same seed string -> same order, on any machine."""
    rng = random.Random(int(hashlib.sha256(seed.encode("utf-8")).hexdigest(), 16))
    order = list(ids)
    rng.shuffle(order)
    return order


def score_order_seed(seed: str, draft: str, run: int) -> str:
    """The criterion order depends on the draft and the run index only, never on the version."""
    return f"{seed}|{draft}|{run}"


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
        n2, n1 = criterion_counts(c)
        lines.append(f"{cid}. {c['text']}\n   2 = {a['2']} (needs {n2} distinct quotes)\n   1 = {a['1']} (needs {n1} distinct quotes)\n   0 = {a['0']}")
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


_QUOTE_LINK = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)[^)]*\)")
_QUOTE_LABEL = re.compile(r"\b(?:TITLE|SUBTITLE|SECTION): ")
_QUOTE_DASHES = dict.fromkeys(map(ord, "\u2010\u2011\u2012\u2013\u2014\u2015\u2212"), "-")
_QUOTE_SPACES = dict.fromkeys(map(ord, "\u00a0\u2009\u202f\u2007"), " ")
_QUOTE_ZERO = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff\u00ad"), None)


def _quote_link(m: "re.Match[str]") -> str:
    host = re.sub(r"^https?://(www\.)?", "", m.group(2)).split("/")[0]
    return f"{m.group(1)} [source: {host}]"


def norm_for_quote(s: str) -> str:
    """Comparison form of a quote or of the text it is looked up in. Only typographic variants and markup are folded, the
    same way on both sides: curly quotes, dashes, no-break and zero-width spaces, markdown emphasis, heading and quote
    markers, a markdown link written out ([text](url) reads as the stripped form `text [source: host]`) and the
    TITLE:/SUBTITLE:/SECTION: labels of the stripped text. A quote with other words, other numbers or a clause the article
    does not contain stays different and fails."""
    s = s.replace("‘", "'").replace("’", "'").replace("“", '"').replace("”", '"')
    s = s.translate(_QUOTE_DASHES).translate(_QUOTE_SPACES).translate(_QUOTE_ZERO)
    s = _QUOTE_LINK.sub(_quote_link, s)
    s = _QUOTE_LABEL.sub("", s)
    s = re.sub(r"[*_`>#]", "", s)
    return re.sub(r"\s+", " ", s).strip()


def _quote_urls_in_text(quote: str, text: str) -> bool:
    """A markdown link written out in a quote must name a URL the text links to, path and query included (the stripped form only
    keeps the host). Text without any markdown link (the format-stripped article) carries no URL to compare, so only the host is checked."""
    have = {m.group(2) for m in _QUOTE_LINK.finditer(text)}
    if not have:
        return True
    return all(m.group(2) in have for m in _QUOTE_LINK.finditer(quote))


def quote_in_text(quote: str, text: str) -> bool:
    q = norm_for_quote(quote).strip(" .…")
    return bool(q) and q in norm_for_quote(text) and _quote_urls_in_text(quote, text)


def verify_quote(quote: Any, text: str) -> bool:
    """Evidence rule: a string of at least MIN_QUOTE_CHARS characters that appears verbatim (whitespace-normalized)."""
    if not isinstance(quote, str):
        return False
    q = norm_for_quote(quote).strip(" .…")
    return len(q) >= MIN_QUOTE_CHARS and q in norm_for_quote(text) and _quote_urls_in_text(quote, text)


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

# Patterns follow FRAMEWORK V6 lists. They are heuristics; the checker is the authority for structure.
BANNED_PATTERNS: List[Tuple[str, str]] = [
    # "This is not X. It is Y." / "The problem isn't X; it's Y." (subject is a generic pronoun or abstract noun)
    ("corrective_contrast", r"\b(?:this|that|it|these|those|the (?:problem|issue|story|question|point))\s+(?:isn't|is not|wasn't|was not|aren't|are not)\s+(?:about\s+)?[^.?!;]{2,80}[;.]\s+(?:it|this|that|the (?:real|actual))\b"),
    ("corrective_contrast", r"\bless about\b[^.?!]{0,80}\bmore about\b"),
    ("corrective_contrast", r"\bforget\b[^.?!]{1,60}[.!]\s+(?:focus|think|look)\b"),
    ("corrective_contrast", r"\bwas never the issue\b"),
    ("corrective_contrast", r"\b(?:not|isn't|wasn't|aren't)\b[^.?!]{0,80}[.;,]\s+(?:the )?real (?:problem|story|issue|question|point)\b"),
    ("corrective_contrast", r"\bnot (?:just |only |merely )?[^.?!]{2,60},? but rather\b"),
    ("announcing_phrase", r"\b(?:the key fact is|here'?s the twist|the lesson is (?:simple|clear)|the important takeaway|the useful framing|the uncomfortable truth|a better way to think about|the important thing is)\b"),
    ("ai_tell", r"\b(?:in a world where|it is worth noting|it'?s worth noting|tapestry|delve|game-?changer)\b"),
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
FIRST_PERSON_RE = re.compile(r"\b(?:I|I'm|I've|I'd|we|we've|my|our|me|us)\b")
VERSION_RE = re.compile(r"\b(?:python|node|java|version|v|ios|android|windows|macos)\s?\d+(?:\.\d+)*\b", re.I)
NUM_RE = re.compile(r"(?<![\w/.])(?:[$€£]\s?)?\d[\d,]*(?:\.\d+)?\s?(?:%|percent|million|billion|trillion|thousand|bn|m|k)?(?![\w/])", re.I)


def _real_numbers(sentence: str) -> List[str]:
    s = re.sub(r"\]\(https?://[^)]*\)", "]", sentence)
    s = VERSION_RE.sub(" ", s)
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
    """A sentence with a number needs a link in its paragraph or an attribution word in the sentence itself.
    First-person measurements are exempt (they need a stated method, which the rubric judges)."""
    items = []
    total = 0
    for line, par in split_paragraphs(md):
        if re.match(r"^\s*(#{1,6}\s|!\[)", par):
            continue
        par_has_link = bool(re.search(r"\]\(https?://", par))
        for s in split_sentences(par):
            nums = _real_numbers(s)
            if not nums:
                continue
            total += 1
            if FIRST_PERSON_RE.search(s) or par_has_link or ATTRIB_RE.search(s):
                continue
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


def fetch_link(url: str, timeout: int = 10, _depth: int = 0) -> Dict[str, Any]:
    """HEAD then GET. Returns {"status": final status, "redirected": bool}. Follows 308 by hand (urllib < 3.11 does not)."""
    headers = {"User-Agent": "Mozilla/5.0 (compatible; judge-harness link check)"}
    last = 0
    for method in ("HEAD", "GET"):
        try:
            req = urllib.request.Request(url, method=method, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                code, final = r.getcode(), r.geturl()
            if code == 200:
                return {"status": 200, "redirected": final.rstrip("/") != url.rstrip("/")}
            last = code
        except urllib.error.HTTPError as e:
            last = e.code
            loc = e.headers.get("Location") if e.headers else None
            if e.code == 308 and loc and _depth < 5:
                sub = fetch_link(urllib.parse.urljoin(url, loc), timeout, _depth + 1)
                sub["redirected"] = True
                return sub
        except Exception:
            last = 0
    return {"status": last, "redirected": False}


def http_status(url: str, timeout: int = 10) -> int:
    return fetch_link(url, timeout)["status"]


def _as_link_result(v: Any) -> Dict[str, Any]:
    if isinstance(v, dict):
        return {"status": int(v.get("status", 0)), "redirected": bool(v.get("redirected", False))}
    return {"status": int(v), "redirected": False}


def _cacheable(res: Dict[str, Any]) -> bool:
    """Timeouts, DNS failures (status 0) and 5xx are transient and never cached."""
    return res["status"] != 0 and res["status"] < 500


def classify_link(res: Dict[str, Any]) -> str:
    s = res["status"]
    if s == 200:
        return "redirect" if res["redirected"] else "ok"
    if 300 <= s < 400:
        return "redirect"
    if s in BLOCKED_STATUSES:
        return "blocked"
    return "failed"


def check_links(md: str, cache_path: Optional[Path] = None, fetch: Callable[[str], Any] = fetch_link) -> Dict[str, Any]:
    """Only definite failures (404, 410, 5xx, no response) count. 401/403/429 are `blocked`, redirects are `redirect`."""
    cache: Dict[str, Any] = {}
    if cache_path and cache_path.exists():
        try:
            cache = json.loads(cache_path.read_text())
        except ValueError:
            cache = {}
    urls = extract_urls(md)
    failed: Dict[str, int] = {}
    blocked: List[str] = []
    redirect: Dict[str, int] = {}
    for u in urls:
        res = _as_link_result(cache[u]) if u in cache else None
        if res is None:
            res = _as_link_result(fetch(u))
            if _cacheable(res):
                cache[u] = res
        kind = classify_link(res)
        if kind == "failed":
            failed[u] = res["status"]
        elif kind == "blocked":
            blocked.append(u)
        elif kind == "redirect":
            redirect[u] = res["status"]
    if cache_path:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(cache, indent=1, sort_keys=True))
    return {"total": len(urls), "failed": failed, "non_200": failed, "blocked": blocked, "redirect": redirect, "count": len(failed)}


def _norm_url(u: str) -> str:
    return u.split("#")[0].rstrip("/").lower()


def check_links_kept(md0: str, md1: str, defects: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Every source link in v0 must remain in v1 unless a feedback item cites that span (the URL or its anchor text)."""
    anchors = {_norm_url(u): norm_for_quote(a) for a, u in re.findall(r"\[([^\]]+)\]\((https?://[^)\s]+)", md0)}
    kept = {_norm_url(u) for u in extract_urls(md1)}
    quotes = [norm_for_quote(d.get("quote", "")).lower() for d in defects]
    removed = []
    for u in extract_urls(md0):
        n = _norm_url(u)
        if n in kept:
            continue
        a = anchors.get(n, "").lower()
        cited = any(n in q or u.lower() in q or (len(a) >= 4 and a in q) for q in quotes)
        removed.append({"url": u, "anchor": anchors.get(n, ""), "cited": cited})
    uncited = [r for r in removed if not r["cited"]]
    return {"removed": removed, "count": len(uncited)}


# --- reader-visible links (article_orchestrator links_retained gate) -------------------------------------------------
# check_links_kept above is the 8-draft run's check and stays as it was for old run data (set semantics, lower-cased
# URLs, links in comments or code fences count). The strict functions below compare what a reader can see and click.

_FENCE_RE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})[^\n]*\n.*?(?:^[ \t]{0,3}\1[`~]*[ \t]*$|\Z)", re.M | re.S)
_COMMENT_RE = re.compile(r"<!--.*?(?:-->|\Z)", re.S)
_INLINE_CODE_RE = re.compile(r"(`+)(?!`).+?(?<!`)\1(?!`)", re.S)
_IMG_IN_LINK = r"!\[[^\]]*\]\([^)\s]*\)"  # a linked image: [![alt](img)](target); the image URL is not a source link
_MD_LINK_RE = re.compile(r"(?<!!)\[((?:[^\[\]]|" + _IMG_IN_LINK + r")*)\]\((https?://(?:[^()\s]|\([^()\s]*\))+)(?:\s+(?:\"[^\"]*\"|'[^']*'))?\)")
_AUTOLINK_RE = re.compile(r"<(https?://[^>\s]+)>")
_BARE_RE = re.compile(r"https?://[^\s<>\"'`\[\]]+")


def visible_text(md: str) -> str:
    """Markdown with HTML comments, fenced code blocks and inline code removed: what a reader can see as prose."""
    t = md.replace("\r\n", "\n")
    t = _COMMENT_RE.sub("", t)
    t = _FENCE_RE.sub("", t)
    t = _INLINE_CODE_RE.sub("", t)
    return t


def norm_link_url(u: str) -> str:
    """Scheme and host are case-insensitive, everything else (path, query, fragment) is case-sensitive. A trailing
    slash on the path is not a difference (same tolerance as _norm_url)."""
    u = u.strip().rstrip(".,;:!?")
    parts = urllib.parse.urlsplit(u)
    host = (parts.hostname or "").lower()
    netloc = host + ((":%d" % parts.port) if parts.port else "")
    path = parts.path.rstrip("/")
    return urllib.parse.urlunsplit((parts.scheme.lower(), netloc, path, parts.query, parts.fragment))


def visible_links(md: str) -> List[Dict[str, Any]]:
    """Links a reader sees: [{url, key, anchor, kind}] in order. kind is "markdown" (inline link or <autolink>, clickable)
    or "bare" (a URL typed into the prose, not a link). Images are not source links."""
    t = visible_text(md)
    out: List[Dict[str, Any]] = []
    spans: List[Any] = []
    for m in _MD_LINK_RE.finditer(t):
        anchor = re.sub(r"!\[([^\]]*)\]\([^)\s]*\)", r"\1", m.group(1)).strip()
        out.append({"pos": m.start(), "url": m.group(2), "anchor": anchor, "kind": "markdown"})
        spans.append((m.start(), m.end()))
    for m in _AUTOLINK_RE.finditer(t):
        out.append({"pos": m.start(), "url": m.group(1), "anchor": "", "kind": "markdown"})
        spans.append((m.start(), m.end()))
    for m in _BARE_RE.finditer(t):
        if any(a <= m.start() < b for a, b in spans):
            continue
        if t[max(0, m.start() - 2):m.start()] == "](":  # an image target or a link the pattern above did not take
            continue
        out.append({"pos": m.start(), "url": m.group(0).rstrip(".,;:!?)"), "anchor": "", "kind": "bare"})
    out.sort(key=lambda x: x["pos"])
    for x in out:
        x["key"] = norm_link_url(x["url"])
        del x["pos"]
    return out


def check_links_retained(md0: str, md1: str, allowed_new: Sequence[str] = ()) -> Dict[str, Any]:
    """Strict, reader-visible link check of a revision.

    missing: a link visible in md0 that is not visible in md1 (reason removed | hidden | url_changed), or that was a
             clickable markdown link and is now a bare URL (reason not_clickable).
    added:   a visible link of md1 that md0 did not show and that is not in allowed_new (the package's source list).
    Links in HTML comments, code fences and inline code count on neither side; host is case-insensitive, path, query
    and fragment are case-sensitive."""
    before, after = visible_links(md0), visible_links(md1)
    raw1 = {norm_link_url(m.group(0).rstrip(").")) for m in _BARE_RE.finditer(md1)}  # anywhere in the file, comments and code too
    loose1 = {k.lower() for k in raw1}
    after_keys = {x["key"] for x in after}
    after_clickable = {x["key"] for x in after if x["kind"] == "markdown"}
    after_loose = {x["key"].lower() for x in after}
    missing: List[Dict[str, Any]] = []
    seen = set()
    for x in before:
        k = x["key"]
        if k in seen:
            continue
        seen.add(k)
        if k in after_keys:
            if x["kind"] == "markdown" and k not in after_clickable:
                missing.append({"url": x["url"], "anchor": x["anchor"], "reason": "not_clickable"})
            continue
        if k.lower() in after_loose:
            reason = "url_changed"
        elif k in raw1 or k.lower() in loose1:
            reason = "hidden"  # still in the file, but inside a comment or a code span
        else:
            reason = "removed"
        missing.append({"url": x["url"], "anchor": x["anchor"], "reason": reason})
    before_keys = {x["key"] for x in before}
    allowed = {norm_link_url(u) for u in allowed_new}
    added: List[Dict[str, Any]] = []
    seen = set()
    for x in after:
        k = x["key"]
        if k in seen or k in before_keys or k in allowed:
            continue
        seen.add(k)
        added.append({"url": x["url"], "anchor": x["anchor"], "kind": x["kind"]})
    return {"missing": missing, "added": added, "before": len(before_keys), "after": len(after_keys)}


def run_v6_checker(path: Path, checker: Optional[Path] = DEFAULT_V6_CHECKER) -> Dict[str, Any]:
    if checker is None or not Path(checker).exists():
        return {"available": False, "ok": None, "errors": []}
    try:
        r = subprocess.run([sys.executable, str(checker), str(path)], capture_output=True, text=True, timeout=60)
        data = json.loads(r.stdout.strip().splitlines()[-1])
        return {"available": True, "ok": bool(data.get("ok")), "errors": data.get("errors", [])}
    except Exception as e:  # checker crash is reported, never hidden
        return {"available": True, "ok": None, "errors": [{"code": "checker_crash", "message": str(e)}]}


def word_count(md: str) -> int:
    return len(re.findall(r"\w+", prose_only(md)))


def prose_ban_score(report: Dict[str, Any], md: str) -> Dict[str, Any]:
    """Deterministic prose-ban sub-score reported beside the judge score: bans counted by code, 10 - 2 per hit per 1000 words."""
    v6_errors = len(report["v6_format"].get("errors", [])) if report["v6_format"].get("ok") is False else 0
    n = report["em_dash"]["count"] + report["banned_patterns"]["count"] + v6_errors
    words = max(word_count(md), 1)
    per_k = round(n / words * 1000, 3)
    return {"hits": n, "words": words, "hits_per_1000_words": per_k, "score10": round(max(0.0, 10 - 2 * per_k), 2)}


def run_gates(md: str, path: Optional[Path] = None, cache_path: Optional[Path] = None,
              fetch: Callable[[str], Any] = fetch_link, checker: Optional[Path] = DEFAULT_V6_CHECKER,
              check_net: bool = True) -> Dict[str, Any]:
    report: Dict[str, Any] = {}
    if path is not None:
        report["v6_format"] = run_v6_checker(path, checker)
    else:
        report["v6_format"] = {"available": False, "ok": None, "errors": []}
    report["em_dash"] = check_em_dash(md)
    report["banned_patterns"] = check_banned(md)
    report["numbers_attributed"] = check_numbers_attributed(md)
    report["links_200"] = check_links(md, cache_path, fetch) if check_net else {"total": 0, "failed": {}, "non_200": {}, "blocked": [], "redirect": {}, "count": 0, "skipped": True}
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
    report["prose_bans"] = prose_ban_score(report, md)
    return report


def gate_summary_for_prompt(report: Dict[str, Any], limit: int = 12) -> str:
    """Definite failures only. Blocked (401/403/429) and redirected links are not defects and are not shown."""
    lines = []
    if report["v6_format"].get("ok") is False:
        for e in report["v6_format"]["errors"][:5]:
            lines.append(f"- v6 format: {e.get('code')}: {e.get('message')}")
    if report["em_dash"]["count"]:
        lines.append(f"- em dashes in prose: {report['em_dash']['count']} (lines {report['em_dash']['lines'][:8]})")
    for h in report["banned_patterns"]["hits"][:limit]:
        lines.append(f"- banned pattern {h['pattern']} line {h['line']}: \"{h['excerpt']}\"")
    for h in report["numbers_attributed"]["unattributed"][:limit]:
        lines.append(f"- number without link in paragraph or attribution in sentence, line {h['line']}: \"{h['excerpt']}\"")
    for u, c in list(report["links_200"]["failed"].items())[:limit]:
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
    fallback: bool = False   # used only because a subscription route failed; logged as fallback


def parse_route(name: str, spec: str) -> Route:
    fallback = spec.endswith(",fallback")
    spec = spec.replace(",fallback", "")
    parts = spec.split(":")
    if parts[0] == "claude" and len(parts) == 2:
        return Route(name, spec, "claude", parts[1], fallback)
    if parts[0] == "hermes" and len(parts) == 3:
        fam = FAMILY_OF_PROVIDER.get(parts[1])
        if fam is None:
            raise ValueError(f"unknown hermes provider family: {parts[1]}")
        return Route(name, spec, fam, parts[2], fallback)
    raise ValueError(f"bad route spec: {spec}")


def check_roles(reviser: str, feedback: str, verifier: str, available_verifier_families: Sequence[str] = (),
                allow_degraded: bool = False, writer: Optional[str] = None) -> Dict[str, Any]:
    """Families must differ pairwise: reviser != feedback != verifier (and reviser != verifier).

    A violation is 'avoidable' when another available verifier family would satisfy the constraint.
    Avoidable verifier violations raise RoleViolation; a feedback giver sharing the reviser family needs allow_degraded.
    Result independence: full | degraded | unknown (writer family not recorded; never reported as full).
    """
    violations = []
    if feedback == reviser:
        violations.append(f"feedback family == reviser family ({feedback})")
    if feedback == verifier:
        violations.append(f"feedback family == verifier family ({feedback})")
    if reviser == verifier:
        violations.append(f"reviser family == verifier family ({verifier})")
    writer_known = bool(writer) and writer != "unknown"
    if writer_known and writer == verifier:
        violations.append(f"writer family == verifier family ({verifier})")
    if violations:
        alt = [f for f in available_verifier_families if f not in (reviser, feedback, writer)]
        verifier_violation = feedback == verifier or reviser == verifier or (writer_known and writer == verifier)
        if verifier_violation and alt:
            raise RoleViolation("; ".join(violations) + f"; an independent verifier family is available: {alt}")
        if not verifier_violation and not allow_degraded:
            raise RoleViolation("; ".join(violations))
        reasons = violations + ([] if writer_known else ["writer family unknown"])
        return {"independence": "degraded", "reasons": reasons}
    if not writer_known:
        return {"independence": "unknown", "reasons": ["writer family unknown"]}
    return {"independence": "full", "reasons": []}


def arm_independence(writer: Optional[str], reviser: str, feedback: str, verifiers: Dict[str, str],
                     allow_degraded: bool) -> Dict[str, Any]:
    """Per-arm roles. verifiers: name -> family. A verifier of the feedback family is a same_family cell, not an error."""
    cells: Dict[str, str] = {}
    reasons: List[str] = []
    if feedback == reviser:
        if not allow_degraded:
            raise RoleViolation(f"feedback family == reviser family ({feedback})")
        reasons.append(f"feedback family == reviser family ({feedback})")
    writer_known = bool(writer) and writer != "unknown"
    for name, fam in verifiers.items():
        if fam == reviser:
            raise RoleViolation(f"verifier {name} family == reviser family ({fam})")
        cells[name] = "same_family" if fam == feedback else "ok"
        if writer_known and fam == writer:
            reasons.append(f"verifier {name} family == writer family ({fam})")
    if not writer_known:
        reasons.append("writer family unknown")
    independence = "degraded" if (feedback == reviser or any("== writer" in r for r in reasons)) else ("unknown" if not writer_known else "full")
    return {"independence": independence, "reasons": reasons, "cells": cells}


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


def claude_cmd(model: str) -> List[str]:
    return ["claude", "-p", "--model", model, "--tools", "", "--disable-slash-commands", "--no-session-persistence",
            "--setting-sources", "", "--system-prompt", JUDGE_SYSTEM, "--output-format", "json"]


def hermes_cmd(provider: str, model: str, prompt: str, usage_path: str) -> List[str]:
    # --ignore-user-config drops the config.yaml fallback chain: without it a rate-limited provider is silently
    # replaced by the next provider (observed: openai-codex calls were answered by deepseek-flash).
    return ["hermes", "-z", prompt, "--provider", provider, "-m", model, "--usage-file", usage_path, "--ignore-user-config", "--ignore-rules"]


class ClaudeCli(Provider):
    def __init__(self, model: str, workdir: Path):
        self.model, self.workdir = model, workdir

    def call(self, prompt: str, timeout: int = 600) -> CallResult:
        env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}
        t0 = time.time()
        try:
            r = subprocess.run(claude_cmd(self.model), input=prompt, capture_output=True, text=True, timeout=timeout, cwd=str(self.workdir), env=env)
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
        if self.model.lower() not in model_id.lower():
            return CallResult(data.get("result", ""), secs, {"served_provider": "claude"}, error=f"fallback: requested model {self.model}, served model {model_id}", model_id=model_id)
        return CallResult(data.get("result", ""), secs, {
            "input_tokens": usage.get("input_tokens"), "output_tokens": usage.get("output_tokens"),
            "cache_read_tokens": usage.get("cache_read_input_tokens"), "cache_write_tokens": usage.get("cache_creation_input_tokens"),
            "cost_usd_list": data.get("total_cost_usd"), "served_provider": "claude"}, None, model_id)


class HermesCli(Provider):
    def __init__(self, provider: str, model: str, workdir: Path):
        self.provider, self.model, self.workdir = provider, model, workdir

    def call(self, prompt: str, timeout: int = 600) -> CallResult:
        fd, usage_path = tempfile.mkstemp(prefix="hermes-usage-", suffix=".json", dir=str(self.workdir))
        os.close(fd)
        t0 = time.time()
        try:
            r = subprocess.run(hermes_cmd(self.provider, self.model, prompt, usage_path), capture_output=True, text=True, timeout=timeout, cwd=str(self.workdir))
        except subprocess.TimeoutExpired:
            return CallResult("", time.time() - t0, {}, error=f"timeout {timeout}s", model_id=self.model)
        secs = time.time() - t0
        usage: Dict[str, Any] = {}
        raw_u: Dict[str, Any] = {}
        try:
            raw_u = json.loads(Path(usage_path).read_text())
            usage = {"input_tokens": raw_u.get("input_tokens"), "output_tokens": raw_u.get("output_tokens"),
                     "cache_read_tokens": raw_u.get("cache_read_tokens"), "cache_write_tokens": raw_u.get("cache_write_tokens"),
                     "reasoning_tokens": raw_u.get("reasoning_tokens"), "cost_usd_est": raw_u.get("estimated_cost_usd"),
                     "served_provider": raw_u.get("provider"), "served_model": raw_u.get("model")}
        except Exception:
            pass
        finally:
            try:
                os.unlink(usage_path)
            except OSError:
                pass
        served = usage.get("served_provider")
        if r.returncode != 0 or not r.stdout.strip() or raw_u.get("failed"):
            return CallResult(r.stdout, secs, usage, error=f"rc={r.returncode} failed={raw_u.get('failed')} {(r.stderr or r.stdout)[-300:]}", model_id=self.model)
        if served != self.provider:
            return CallResult(r.stdout, secs, usage, error=f"fallback: requested provider {self.provider}, served by {served}", model_id=usage.get("served_model") or self.model)
        served_model = usage.get("served_model")
        if served_model != self.model:
            return CallResult(r.stdout, secs, usage, error=f"fallback: requested model {self.model}, served model {served_model}", model_id=served_model or self.model)
        return CallResult(r.stdout.strip(), secs, usage, None, usage.get("served_model") or self.model)


def make_provider(route: Route, workdir: Path) -> Provider:
    parts = route.spec.split(":")
    if parts[0] == "claude":
        return ClaudeCli(parts[1], workdir)
    return HermesCli(parts[1], parts[2], workdir)


# --------------------------------------------------------------------------- store (results.jsonl)


class ExperimentStore:
    """Append-only results.jsonl; one rubric hash per experiment; call and wall-time budgets."""

    def __init__(self, out_dir: Path, rubric_hash: str, max_calls: int = 130, max_wall_seconds: float = 3600.0):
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
        self.header: Optional[Dict[str, Any]] = None
        if self.path.exists():
            for row in self.rows():
                if row.get("rubric_hash") not in (None, rubric_hash):
                    raise RubricHashMismatch(f"results.jsonl holds rubric {row.get('rubric_hash')}, current {rubric_hash}")
                if row.get("kind") == "model_call":
                    self.calls += 1
                if row.get("kind") == "header":
                    self.header = row.get("header")

    def ensure_header(self, header: Dict[str, Any]) -> None:
        """Seed, verifiers and runs are part of the experiment identity: refuse to resume with different ones."""
        if self.header is not None:
            if self.header != header:
                raise HeaderMismatch(f"experiment header differs: stored {self.header}, now {header}")
            return
        self.header = header
        self.append({"kind": "header", "header": header})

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

    def add_seconds(self, s: float) -> None:
        with self.lock:
            self.model_seconds += s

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

    def _row(self, n: int, role: str, route: Route, res: CallResult, raw_path: str, draft: str, version: str, run: int, attempt: int) -> Dict[str, Any]:
        return {"kind": "model_call", "call_no": n, "role": role, "route": route.name, "model": res.model_id or route.model,
                "family": route.family, "route_kind": "fallback" if route.fallback else "primary",
                "served_provider": (res.usage or {}).get("served_provider"),
                "draft": draft, "version": version, "run": run, "attempt": attempt,
                "seconds": round(res.seconds, 2), "usage": res.usage, "raw_path": raw_path}

    def call_json(self, role: str, route_name: str, prompt: str, validator: Callable[[Any, str], Any], *,
                  draft: str, version: str, run: int, extra: Optional[Dict[str, Any]] = None) -> Tuple[Optional[Any], Dict[str, Any]]:
        """One logical call: up to 2 attempts (retry once on provider error or malformed/invalid output). Never guesses."""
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
                    perr = f"invalid: {e}"
            row = self._row(n, role, route, res, raw_path, draft, version, run, attempt)
            row.update({"status": "ok" if (res.error is None and perr is None) else "error", "error": res.error or perr, "parsed": parsed})
            if extra:
                row.update(extra)
            self.store.append(row)
            self.store.add_seconds(res.seconds)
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
        row = self._row(n, role, route, res, raw_path, draft, version, run, 1)
        ok = res.error is None and bool(res.text.strip())
        row.update({"status": "ok" if ok else "error", "error": res.error or (None if res.text.strip() else "empty output"), "parsed": None})
        if extra:
            row.update(extra)
        self.store.append(row)
        self.store.add_seconds(res.seconds)
        return (res.text if ok else None), row


# --------------------------------------------------------------------------- prompts + validators


def score_prompt(rubric: Dict[str, Any], order: Sequence[str], stripped_text: str) -> str:
    ex = ", ".join(f'"{i}": {{"score": 0, "quotes": ["<verbatim passage>"]}}' for i in order[:2]) + ", ..."
    rules = "\n".join(f"- {r}" for r in rubric["rules"])
    return (
        "You are an independent editor scoring one Medium article against a fixed rubric.\n"
        "Score every criterion 0, 1, or 2 using its anchors and quote counts.\n\n"
        f"Rules:\n{rules}\n\n"
        f"CRITERIA (score all {len(order)}):\n{render_rubric_for_prompt(rubric, order)}\n\n"
        "ARTICLE (format-stripped plain text; TITLE, SUBTITLE and SECTION label the headings, [source: host] marks a link):\n"
        "<<<ARTICLE\n" + stripped_text + "ARTICLE>>>\n\n"
        "Return one JSON object and nothing else, shaped exactly like:\n"
        '{"criteria": {' + ex + "}}\n"
        'Use every criterion id once. "quotes" is a list of verbatim passages from the article, each at least 20 characters, with no ellipses.\n'
        'Every string in "quotes" is checked by code against the article text and a reply with one that is not there is rejected. '
        'A criterion that asks for a clause stating what the reader learns (or any comment of your own) takes it in an optional '
        '"note" string next to "quotes", never inside "quotes".\n'
    )


def make_score_validator(rubric: Dict[str, Any], stripped_text: str) -> Callable[[Any, str], Any]:
    crit_list = flat_criteria(rubric)
    ids = [c["id"] for c in crit_list]

    def validate(obj: Any, raw: str) -> Dict[str, Any]:
        if not isinstance(obj, dict) or not isinstance(obj.get("criteria"), dict):
            raise ValueError("no criteria object")
        crit = obj["criteria"]
        invalid: List[str] = []
        unverified: List[Tuple[str, str]] = []
        scores: Dict[str, int] = {}
        detail: Dict[str, Any] = {}
        capped = 0
        for c in crit_list:
            cid = c["id"]
            e = crit.get(cid)
            if not isinstance(e, dict):
                invalid.append(f"{cid}:missing")
                continue
            s = e.get("score")
            if isinstance(s, bool) or not isinstance(s, int) or s not in (0, 1, 2):
                invalid.append(f"{cid}:score")
                continue
            qs = e.get("quotes")
            if isinstance(qs, str):
                qs = [qs]
            if not isinstance(qs, list) or not qs:
                invalid.append(f"{cid}:no_quote")
                continue
            bad = [q for q in qs if not verify_quote(q, stripped_text)]
            if bad:
                invalid.append(f"{cid}:unverified_quote")
                unverified.extend((cid, q if isinstance(q, str) else repr(q)) for q in bad)
                continue
            n2, n1 = criterion_counts(c)
            distinct = len({norm_for_quote(q).strip(" .…") for q in qs})
            cap = 2 if distinct >= n2 else (1 if distinct >= n1 else 0)
            eff = min(s, cap)
            if eff < s:
                capped += 1
            scores[cid] = eff
            detail[cid] = {"model_score": s, "score": eff, "quotes": len(qs), "distinct": distinct}
        if invalid:
            msg = "invalid criteria: " + ", ".join(invalid)
            if unverified:
                raise QuoteError(msg, unverified)
            raise ValueError(msg)
        scaled = scale_scores(scores, rubric)
        return {"scores": scores, "detail": detail, "total10": scaled["total10"], "categories": scaled["categories"], "capped_by_quote_count": capped}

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
        'Return one JSON object and nothing else: {"defects": [{"rank": 1, "criterion": "A1", "quote": "...", "fix": "..."}]}\n'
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
        "Leave every other line byte-for-byte unchanged. Do not add new facts, numbers or quotes that are not already in the draft. "
        "Keep every existing link unless a defect cites that exact span. "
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
    cited += [norm_for_quote(h["excerpt"]) for h in gate_report["banned_patterns"]["hits"]]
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


def summarise_scores(runs: List[Dict[str, Any]], rubric: Dict[str, Any], expected: int, errors: int = 0) -> Dict[str, Any]:
    """Median and range over ok runs. With fewer ok runs than `expected` the cell is `insufficient` and no gain is taken from it."""
    out: Dict[str, Any] = {"n_ok": len(runs), "expected": expected, "runs_error": errors,
                           "status": "ok" if len(runs) >= expected else "insufficient", "totals": [r["total10"] for r in runs]}
    out["total"] = median_range(out["totals"])
    out["categories"] = {cat["id"]: median_range([r["categories"][cat["id"]] for r in runs]) for cat in rubric["categories"]}
    out["capped_by_quote_count"] = sum(r.get("capped_by_quote_count", 0) for r in runs)
    # headroom: criteria at the maximum (2) in every ok run
    ids = [c["id"] for c in flat_criteria(rubric)]
    out["criteria_at_max_all_runs"] = [i for i in ids if runs and all(r["scores"][i] == 2 for r in runs)]
    return out


def score_version(caller: Caller, rubric: Dict[str, Any], verifier: str, draft: str, version: str, md: str,
                  runs: int, seed: str) -> Dict[str, Any]:
    stripped = strip_format(md)
    ids = [c["id"] for c in flat_criteria(rubric)]
    validator = make_score_validator(rubric, stripped)
    ok_runs: List[Dict[str, Any]] = []
    errors = 0
    for run in range(1, runs + 1):
        order = seeded_order(ids, score_order_seed(seed, draft, run))
        parsed, row = caller.call_json("verifier_score", verifier, score_prompt(rubric, order, stripped), validator,
                                       draft=draft, version=version, run=run, extra={"criterion_order": order, "verifier": verifier})
        if parsed is None:
            errors += 1
        else:
            ok_runs.append(parsed)
    return summarise_scores(ok_runs, rubric, runs, errors)


def gate_counts(g: Dict[str, Any]) -> Dict[str, Any]:
    return {"v6_format_ok": g["v6_format"]["ok"], "em_dash": g["em_dash"]["count"], "banned": g["banned_patterns"]["count"],
            "numbers_unattributed": g["numbers_attributed"]["count"], "links_failed": g["links_200"]["count"],
            "links_blocked": len(g["links_200"].get("blocked", [])), "links_redirect": len(g["links_200"].get("redirect", {})),
            "duplicates": g["duplicate_paragraphs"]["count"], "prose_ban_score10": g["prose_bans"]["score10"], "prose_ban_hits": g["prose_bans"]["hits"]}


def _gain(v0: Dict[str, Any], v1: Dict[str, Any]) -> Dict[str, Any]:
    if v0.get("status") != "ok" or v1.get("status") != "ok" or v0["total"]["median"] is None or v1["total"]["median"] is None:
        return {"total": None, "categories": {}, "status": "insufficient"}
    cats = {k: round(v1["categories"][k]["median"] - v["median"], 3) for k, v in v0["categories"].items()}
    return {"total": round(v1["total"]["median"] - v0["total"]["median"], 3), "categories": cats, "status": "ok"}


def run_verifier_cell(caller: Caller, rubric: Dict[str, Any], cfg: Dict[str, Any], vname: str, draft: str, version: str,
                      md0: str, md1: str, v0: Dict[str, Any], fb_name: str, same_family: bool) -> Dict[str, Any]:
    v1 = score_version(caller, rubric, vname, draft, version, md1, cfg["runs"], cfg["seed"])
    cell: Dict[str, Any] = {"same_family": same_family, "v0": v0, "v1": v1, "gain": _gain(v0, v1)}
    p1, _ = caller.call_json("verifier_pairwise", vname, pairwise_prompt(strip_format(md0), strip_format(md1)), validate_pairwise,
                             draft=draft, version=version, run=1, extra={"order": "v0=A,v1=B", "feedback": fb_name, "verifier": vname})
    p2, _ = caller.call_json("verifier_pairwise", vname, pairwise_prompt(strip_format(md1), strip_format(md0)), validate_pairwise,
                             draft=draft, version=version, run=2, extra={"order": "v1=A,v0=B", "feedback": fb_name, "verifier": vname})
    cell["pairwise"] = {"v0_first": p1 and p1["winner"], "v1_first": p2 and p2["winner"],
                        "verdict": pairwise_verdict(p1 and p1["winner"], p2 and p2["winner"])}
    return cell


def headline_gain(cells: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """Mean gain over verifiers that are not same_family and have enough ok runs."""
    used = {k: c["gain"]["total"] for k, c in cells.items() if not c["same_family"] and c["gain"].get("total") is not None}
    if not used:
        return {"value": None, "verifiers": []}
    return {"value": round(sum(used.values()) / len(used), 3), "verifiers": sorted(used)}


def run_feedback_arm(caller: Caller, rubric: Dict[str, Any], cfg: Dict[str, Any], draft: DraftSpec, md0: str, gate0: Dict[str, Any],
                     v0_by_verifier: Dict[str, Dict[str, Any]], fb_name: str, fb_route: str, expected_degraded: bool) -> Dict[str, Any]:
    reviser = cfg["reviser"]
    routes = caller.routes
    out_dir: Path = caller.store.dir
    arm: Dict[str, Any] = {"draft": draft.name, "feedback": fb_name, "feedback_route": fb_route, "status": "started", "hard_fail": []}
    verifier_fams = {v: routes[v].family for v in cfg["verifiers"]}
    role = arm_independence(cfg.get("writer_family"), routes[reviser].family, routes[fb_route].family, verifier_fams, expected_degraded)
    arm["independence"] = role
    caller.store.append({"kind": "arm", "draft": draft.name, "feedback": fb_name, "independence": role["independence"], "reasons": role["reasons"], "cells": role["cells"]})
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
    gate1 = run_gates(md1, out_dir / f"{draft.name}.{version}.md", out_dir / "links-cache.json", cfg.get("fetch", fetch_link),
                      cfg.get("checker", DEFAULT_V6_CHECKER), cfg.get("check_net", True))
    (out_dir / f"{draft.name}.{version}.gates.json").write_text(json.dumps(gate1, indent=1, ensure_ascii=False))
    arm["gates_v1"] = {"failed_gates": gate1["failed_gates"], "counts": gate_counts(gate1)}
    kept = check_links_kept(md0, md1, fb["defects"])
    arm["links_removed"] = kept
    if kept["count"] > 0:
        arm["hard_fail"].append("links_removed")
    cells: Dict[str, Dict[str, Any]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(cfg["verifiers"])) as ex:
        futs = {v: ex.submit(run_verifier_cell, caller, rubric, cfg, v, draft.name, version, md0, md1, v0_by_verifier[v], fb_name,
                             role["cells"][v] == "same_family") for v in cfg["verifiers"]}
        for v, f in futs.items():
            cells[v] = f.result()
    arm["verifiers"] = cells
    arm["headline"] = headline_gain(cells)
    arm["status"] = "done"
    return arm


def run_experiment(cfg: Dict[str, Any], rubric: Dict[str, Any], caller: Caller, drafts: List[DraftSpec],
                   feedback_arms: List[Dict[str, Any]], workers: int = 8) -> Dict[str, Any]:
    out_dir = caller.store.dir
    summary: Dict[str, Any] = {"rubric_hash": caller.store.rubric_hash, "drafts": {}, "arms": [], "stopped": None, "errors": [],
                               "v6_checker_available": None, "verifiers": {v: {"family": caller.routes[v].family, "model": caller.routes[v].model,
                                                                               "fallback": caller.routes[v].fallback} for v in cfg["verifiers"]}}
    caller.store.ensure_header({"seed": cfg["seed"], "verifiers": sorted(cfg["verifiers"]), "runs": cfg["runs"],
                                "reviser": cfg["reviser"], "arms": sorted(a["name"] for a in feedback_arms)})
    try:
        md0s: Dict[str, str] = {}
        gates0: Dict[str, Dict[str, Any]] = {}
        for d in drafts:
            md = d.path.read_text()
            md0s[d.name] = md
            g = run_gates(md, d.path, out_dir / "links-cache.json", cfg.get("fetch", fetch_link), cfg.get("checker", DEFAULT_V6_CHECKER),
                          cfg.get("check_net", True))
            gates0[d.name] = g
            summary["v6_checker_available"] = g["v6_format"].get("available")
            (out_dir / f"{d.name}.v0.gates.json").write_text(json.dumps(g, indent=1, ensure_ascii=False))
            caller.store.append({"kind": "gate", "draft": d.name, "version": "v0", "failed_gates": g["failed_gates"], "counts": gate_counts(g)})
        v0: Dict[str, Dict[str, Dict[str, Any]]] = {d.name: {} for d in drafts}

        def score0(item: Tuple[DraftSpec, str]) -> Tuple[str, str, Optional[Dict[str, Any]], Optional[str]]:
            d, v = item
            try:
                return d.name, v, score_version(caller, rubric, v, d.name, "v0", md0s[d.name], cfg["runs"], cfg["seed"]), None
            except BudgetExceeded as e:
                return d.name, v, None, str(e)
            except Exception as e:
                return d.name, v, None, f"{type(e).__name__}: {e}"

        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            for name, v, sc, err in ex.map(score0, [(d, v) for d in drafts for v in cfg["verifiers"]]):
                if sc is not None:
                    v0[name][v] = sc
                    if sc["status"] != "ok":
                        summary["errors"].append({"stage": "v0", "draft": name, "verifier": v, "error": f"insufficient runs {sc['n_ok']}/{sc['expected']}"})
                else:
                    summary["errors"].append({"stage": "v0", "draft": name, "verifier": v, "error": err})
        for d in drafts:
            summary["drafts"][d.name] = {"gates_v0": {"failed_gates": gates0[d.name]["failed_gates"], "counts": gate_counts(gates0[d.name])},
                                         "v0": v0[d.name]}

        def job(item: Tuple[DraftSpec, Dict[str, Any]]) -> Dict[str, Any]:
            d, a = item
            if set(v0[d.name]) != set(cfg["verifiers"]) or any(v0[d.name][v]["status"] != "ok" for v in cfg["verifiers"]):
                return {"draft": d.name, "feedback": a["name"], "status": "skipped_v0_missing"}
            try:
                return run_feedback_arm(caller, rubric, cfg, d, md0s[d.name], gates0[d.name], v0[d.name], a["name"], a["route"], a.get("expected_degraded", False))
            except BudgetExceeded as e:
                return {"draft": d.name, "feedback": a["name"], "status": "budget_stop", "error": str(e)}
            except RoleViolation as e:
                return {"draft": d.name, "feedback": a["name"], "status": "role_violation", "error": str(e)}
            except Exception as e:  # one failed job never loses the others or summary.json
                return {"draft": d.name, "feedback": a["name"], "status": "error", "error": f"{type(e).__name__}: {e}",
                        "trace": traceback.format_exc()[-800:]}

        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            summary["arms"] = list(ex.map(job, [(d, a) for d in drafts for a in feedback_arms]))
    except Exception as e:
        summary["errors"].append({"stage": "run", "error": f"{type(e).__name__}: {e}", "trace": traceback.format_exc()[-800:]})
    finally:
        summary["calls"] = caller.store.calls
        summary["model_seconds_sum"] = round(caller.store.model_seconds, 1)
        summary["wall_seconds"] = round(time.time() - caller.store.t_start, 1)
        if any(a.get("status") == "budget_stop" for a in summary["arms"]):
            summary["stopped"] = "budget"
        (out_dir / "summary.json").write_text(json.dumps(summary, indent=1, ensure_ascii=False))
    return summary


# --------------------------------------------------------------------------- report


def _cell(sc: Optional[Dict[str, Any]]) -> str:
    if not sc:
        return "n/a"
    t = sc["total"]
    if sc["status"] != "ok":
        return f"insufficient ({sc['n_ok']}/{sc['expected']} ok)"
    return f"{t['median']} ({t['min']}-{t['max']}, {sc['n_ok']}/{sc['expected']} ok)"


def build_report(out_dir: Path) -> str:
    """Markdown tables from summary.json + results.jsonl."""
    summ = json.loads((out_dir / "summary.json").read_text())
    rows = [json.loads(l) for l in (out_dir / "results.jsonl").read_text().splitlines() if l.strip()]
    calls = [r for r in rows if r.get("kind") == "model_call"]
    verifiers = list(summ.get("verifiers", {}))
    L: List[str] = []
    L.append("## Scores per draft, feedback model and verifier (median of ok runs, 0-10; range; n_ok/expected)")
    L.append("| draft | feedback | independence | verifier | cell | v0 | v1 | gain | pairwise (v0 first / v1 first) | verdict |")
    L.append("|---|---|---|---|---|---|---|---|---|---|")
    for a in summ["arms"]:
        for v in verifiers:
            c = (a.get("verifiers") or {}).get(v)
            if c is None:
                L.append(f"| {a['draft']} | {a['feedback']} | - | {v} | - | - | - | - | - | {a.get('status')} |")
                continue
            pw = c["pairwise"]
            g = c["gain"]
            L.append("| {} | {} | {} | {} | {} | {} | {} | {} | {} / {} | {} |".format(
                a["draft"], a["feedback"], a["independence"]["independence"], v, "same_family" if c["same_family"] else "ok",
                _cell(c["v0"]), _cell(c["v1"]), g["total"] if g["status"] == "ok" else "insufficient",
                pw["v0_first"], pw["v1_first"], pw["verdict"]))
    L.append("")
    L.append("## Headline per arm (mean gain over non-same_family verifiers), gates and link retention")
    L.append("| draft | feedback | headline gain | verifiers used | hard fail | links removed (uncited) | gate fails v0 -> v1 | prose-ban score v0 -> v1 (hits) | edit blocks outside cited spans |")
    L.append("|---|---|---|---|---|---|---|---|---|")
    for a in summ["arms"]:
        d = summ["drafts"].get(a["draft"], {})
        g0 = d.get("gates_v0", {})
        g1 = a.get("gates_v1") or {}
        h = a.get("headline") or {}
        L.append("| {} | {} | {} | {} | {} | {} | {} -> {} | {} -> {} ({} -> {}) | {} |".format(
            a["draft"], a["feedback"], h.get("value"), ",".join(h.get("verifiers", [])) or "-", ",".join(a.get("hard_fail", [])) or "-",
            (a.get("links_removed") or {}).get("count"), len(g0.get("failed_gates", [])), len(g1.get("failed_gates", [])),
            g0.get("counts", {}).get("prose_ban_score10"), (g1.get("counts") or {}).get("prose_ban_score10"),
            g0.get("counts", {}).get("prose_ban_hits"), (g1.get("counts") or {}).get("prose_ban_hits"),
            (a.get("diff") or {}).get("out_of_scope_blocks")))
    L.append("")
    L.append("## v0 per verifier (headroom = criteria at 2 in every ok run)")
    L.append("| draft | verifier | v0 median (range, n_ok) | criteria at max in all runs |")
    L.append("|---|---|---|---|")
    for dn, d in summ["drafts"].items():
        for v, sc in d["v0"].items():
            L.append(f"| {dn} | {v} | {_cell(sc)} | {len(sc['criteria_at_max_all_runs'])}: {' '.join(sc['criteria_at_max_all_runs'])} |")
    L.append("")
    L.append("## Per-category gain (v1 median minus own v0 median, scale 0-10), by verifier")
    cats: List[str] = []
    for a in summ["arms"]:
        for c in (a.get("verifiers") or {}).values():
            cats = sorted(set(cats) | set(c["gain"].get("categories", {})))
    L.append("| draft | feedback | verifier | " + " | ".join(cats) + " |")
    L.append("|---|---|---|" + "---|" * len(cats))
    for a in summ["arms"]:
        for v, c in (a.get("verifiers") or {}).items():
            g = c["gain"].get("categories", {})
            L.append("| {} | {} | {} | {} |".format(a["draft"], a["feedback"], v, " | ".join(str(g.get(k)) for k in cats)))
    L.append("")
    L.append("## Seconds and tokens per call, by role, model and served provider")
    L.append("| role | route | model | served by | kind | calls | ok | mean s | mean in tok | mean out tok | mean cache-read tok |")
    L.append("|---|---|---|---|---|---|---|---|---|---|---|")
    groups: Dict[Tuple[str, str, str, str, str], List[Dict[str, Any]]] = {}
    for r in calls:
        groups.setdefault((r["role"], r["route"], r["model"], str(r.get("served_provider")), r.get("route_kind", "primary")), []).append(r)

    def mean(rs: List[Dict[str, Any]], key: str) -> Any:
        v = [x["usage"].get(key) for x in rs if x.get("usage") and x["usage"].get(key) is not None]
        return round(sum(v) / len(v)) if v else "n/a"

    for (role, route, model, served, kind), rs in sorted(groups.items()):
        L.append("| {} | {} | {} | {} | {} | {} | {} | {} | {} | {} | {} |".format(
            role, route, model, served, kind, len(rs), sum(1 for x in rs if x["status"] == "ok"), round(sum(x["seconds"] for x in rs) / len(rs), 1),
            mean(rs, "input_tokens"), mean(rs, "output_tokens"), mean(rs, "cache_read_tokens")))
    L.append("")
    L.append("## Errors, retries, position bias")
    errs = [c for c in calls if c["status"] != "ok"]
    L.append(f"- call rows with error: {len(errs)}; retried (attempt 2) calls: {sum(1 for c in calls if c['attempt'] > 1)}")
    for c in errs[:12]:
        L.append(f"  - call {c['call_no']} {c['role']} {c['route']} {c['draft']} {c['version']} run {c['run']}: {str(c.get('error'))[:160]}")
    slot = {"A": 0, "B": 0, "tie": 0}
    for c in calls:
        if c["role"] == "verifier_pairwise" and c["status"] == "ok":
            slot[c["parsed"]["winner"]] += 1
    L.append(f"- pairwise slot wins over all verifier calls: A {slot['A']}, B {slot['B']}, tie {slot['tie']}")
    L.append(f"- score runs capped by quote count: {sum((c['parsed'] or {}).get('capped_by_quote_count', 0) for c in calls if c['role'] == 'verifier_score' and c['status'] == 'ok')} criteria")
    L.append("")
    L.append("## Totals")
    L.append("- model calls: {} (error rows: {}); sum of call seconds: {}; wall seconds: {}; stopped: {}; v6 checker available: {}".format(
        len(calls), len(errs), summ.get("model_seconds_sum"), summ.get("wall_seconds"), summ.get("stopped"), summ.get("v6_checker_available")))
    tin = sum((c["usage"].get("input_tokens") or 0) for c in calls if c.get("usage"))
    tout = sum((c["usage"].get("output_tokens") or 0) for c in calls if c.get("usage"))
    L.append(f"- tokens: input {tin}, output {tout} (Hermes input includes its cached agent prefix; Claude input excludes cache read/write)")
    if summ.get("errors"):
        L.append(f"- run errors: {json.dumps(summ['errors'])[:600]}")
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
    r.add_argument("--verifier", action="append", required=True, help="name=route spec[,fallback] (repeatable)")
    r.add_argument("--feedback", action="append", required=True, help="name=route spec[,degraded]; route SELF reuses the reviser")
    r.add_argument("--runs", type=int, default=3)
    r.add_argument("--seed", default="judge-v2")
    r.add_argument("--max-calls", type=int, default=130)
    r.add_argument("--max-wall-minutes", type=float, default=60.0)
    r.add_argument("--workers", type=int, default=8)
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
    work = Path(tempfile.mkdtemp(prefix="judge-cwd-"))  # empty cwd outside --out for the model CLIs
    routes: Dict[str, Route] = {}
    rev_name, rev_spec = a.reviser.split("=", 1)
    routes[rev_name] = parse_route(rev_name, rev_spec)
    verifier_names = []
    for item in a.verifier:
        vn, vs = item.split("=", 1)
        routes[vn] = parse_route(vn, vs)
        verifier_names.append(vn)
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
    cfg = {"reviser": rev_name, "verifiers": verifier_names, "runs": a.runs, "seed": a.seed, "writer_family": a.writer_family}
    drafts = [DraftSpec(x.split("=", 1)[0], Path(x.split("=", 1)[1])) for x in a.draft]
    summary = run_experiment(cfg, rubric, caller, drafts, arms, a.workers)
    print(json.dumps({k: summary[k] for k in ("calls", "model_seconds_sum", "wall_seconds", "stopped", "errors")}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
