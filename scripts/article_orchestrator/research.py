"""Research stage: provider chain under one time cap, typed adapter results, source normalisation, and the
research_sources gate.

Chain order comes from research_providers.json: Gemini Deep Research through the signed-in web app (allowed browser
lane only), then the fleet research CLIs (research-plan, rx routes, research-validate). Every adapter returns a
ProviderResult whose status is ok, unavailable (typed reason), error, or timeout (partial sources kept). One monotonic
budget (research_cap_seconds) covers the stage; a provider with `share` may use at most that part of the cap, so the
fallback always has time left. Subprocesses run in their own process group (procutil.run_group) and are killed on the
deadline. The clock is injectable, so tests run the whole chain on a fake clock.

Standard library only, Python 3.9. No model call, no API key.
"""
import concurrent.futures as cf
import datetime
import hashlib
import json
import os
import re
import shutil
import threading
import time
import urllib.parse

try:
    from . import procutil
except ImportError:  # pragma: no cover
    import procutil

HERE = os.path.dirname(os.path.abspath(__file__))
SOURCES_REL = "research/sources.json"
BATCH_REL = "research/batch1.json"
QUESTION_REL = "research/question.json"
GATE_REL = "evals/research-sources-gate.json"
WORK_REL = "research/.work"
SCHEMA = "research-sources.v1"

OK, UNAVAILABLE, ERROR, TIMEOUT = "ok", "unavailable", "error", "timeout"
UNAVAILABLE_REASONS = ("signed_out", "consent_required", "lane_unavailable", "desktop_reserved", "not_installed",
                       "not_reachable_from_host", "disabled", "quota", "cap_exhausted")
ENV_KEEP = ("PATH", "HOME", "LANG", "TMPDIR")
FORBIDDEN_ENV = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENERATIVE_AI_API_KEY")
LANE_DENYLIST = (9333, 9334, 9335, 9336, 9337, 9338, 9339, 9444)  # guarded profiles: never connected to


class ResearchConfigError(Exception):
    pass


class ProviderResult(object):
    def __init__(self, status, provider, reason=None, detail="", sources=None, partial=False, extra=None):
        if status not in (OK, UNAVAILABLE, ERROR, TIMEOUT):
            raise ValueError("bad research status %s" % status)
        if status == UNAVAILABLE and reason not in UNAVAILABLE_REASONS:
            raise ValueError("bad unavailable reason %s" % reason)
        self.status, self.provider, self.reason, self.detail = status, provider, reason, detail
        self.sources, self.partial, self.extra = list(sources or []), bool(partial), dict(extra or {})


def ok(provider, sources, detail="", extra=None):
    return ProviderResult(OK, provider, detail=detail, sources=sources, extra=extra)


def unavailable(provider, reason, detail=""):
    return ProviderResult(UNAVAILABLE, provider, reason=reason, detail=detail)


def error(provider, detail, sources=None):
    return ProviderResult(ERROR, provider, reason="error", detail=detail, sources=sources)


def timeout(provider, detail, sources=None):
    return ProviderResult(TIMEOUT, provider, reason="timeout", detail=detail, sources=sources, partial=True)


def load_config(path=None):
    with open(path or os.path.join(HERE, "research_providers.json")) as fh:
        cfg = json.load(fh)
    cap = cfg.get("research_cap_seconds")
    if not isinstance(cap, (int, float)) or isinstance(cap, bool) or cap <= 0:
        raise ResearchConfigError("research_cap_seconds must be a positive number")
    g = cfg.get("gate") or {}
    for k in ("min_sources", "min_domains", "min_quote_chars"):
        if not isinstance(g.get(k), int) or g[k] < 1:
            raise ResearchConfigError("gate.%s must be a positive integer" % k)
    names = [p["name"] for p in cfg.get("providers", [])]
    if not names or len(set(names)) != len(names):
        raise ResearchConfigError("providers missing or duplicate names")
    for p in cfg["providers"]:
        sh = p.get("share")
        if sh is not None and not (0 < sh <= 1):
            raise ResearchConfigError("provider %s: share must be in (0, 1]" % p["name"])
        if not p.get("enabled", True) and not (p.get("disabled_reason") and p.get("reenable_after")):
            raise ResearchConfigError("disabled provider %s needs disabled_reason and reenable_after" % p["name"])
        for port in p.get("allowed_ports", []):
            if port in LANE_DENYLIST:
                raise ResearchConfigError("provider %s: port %s is a guarded profile port" % (p["name"], port))
    return cfg


def now_iso(now=None):
    return (now or datetime.datetime.now(datetime.timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def write_atomic(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "%s.tmp-%d-%d" % (path, os.getpid(), threading.get_ident())
    try:
        with open(tmp, "w") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def base_env(extra=None):
    env = {k: os.environ[k] for k in ENV_KEEP if k in os.environ}
    home = os.environ.get("HOME", "")
    env["PATH"] = os.pathsep.join(p for p in [os.path.join(home, ".local", "bin"), env.get("PATH", "")] if p)
    for k, v in (extra or {}).items():
        if k not in FORBIDDEN_ENV:
            env[k] = v
    return env


def find_tool(name, which=None):
    if which is not None:  # an injected lookup (tests, or a host with its own layout) is the only authority
        return which(name)
    found = shutil.which(name)
    if found:
        return found
    cand = os.path.join(os.path.expanduser("~"), ".local", "bin", name)
    return cand if os.path.isfile(cand) and os.access(cand, os.X_OK) else None


# ---------------------------------------------------------------- URLs

TRACKING_PARAMS = re.compile(r"^(utm_.*|fbclid|gclid|dclid|msclkid|mc_cid|mc_eid|ref|ref_src|ref_url|source|igshid|share|"
                             r"s|t|si|feature|cmpid|ocid|_hsenc|_hsmi|spm)$", re.I)
TWO_LEVEL_TLDS = frozenset(("co.uk", "org.uk", "ac.uk", "gov.uk", "com.au", "net.au", "org.au", "co.jp", "co.nz", "com.br",
                            "com.cn", "co.in", "co.kr", "com.mx", "com.tr", "co.za", "com.sg", "com.hk", "com.tw"))
SEARCH_HOSTS = frozenset(("google.com", "bing.com", "duckduckgo.com", "search.yahoo.com", "yahoo.com", "baidu.com",
                          "yandex.com", "ecosia.org", "brave.com", "hn.algolia.com", "kagi.com", "search.brave.com"))
REDIRECT_HOSTS = frozenset(("vertexaisearch.cloud.google.com", "t.co", "bit.ly", "tinyurl.com", "goo.gl", "ow.ly",
                            "lnkd.in", "l.facebook.com", "out.reddit.com", "href.li"))
LISTING_PATH = re.compile(r"(^|/)(search|results?|tag|tags|topics?|category|categories|archive|archives|feed|rss|"
                          r"explore|hashtag|trending|latest|new|top|hot|best|rising|controversial|newest|front|"
                          r"page/\d+|index)(/|$)", re.I)
SEARCH_QUERY_KEYS = frozenset(("q", "query", "s", "search", "k", "keyword", "keywords", "term", "terms", "text"))


def parse_http(url):
    """urlsplit result for a syntactically valid http(s) URL with a dotted host, else None."""
    if not isinstance(url, str) or not url or url != url.strip() or re.search(r"\s", url):
        return None
    try:
        p = urllib.parse.urlsplit(url)
        host = p.hostname
        p.port  # raises ValueError on a bad port
    except ValueError:
        return None
    if p.scheme.lower() not in ("http", "https") or not host or "." not in host or host.endswith("."):
        return None
    if not re.match(r"^[a-z0-9.-]+$", host.lower().encode("idna").decode("ascii") if not host.isascii() else host.lower()):
        return None
    return p


def host_of(url):
    p = parse_http(url)
    return (p.hostname or "").lower() if p else ""


def domain_of(url):
    """Registrable domain, heuristic (last two labels, three for a short list of two-level suffixes)."""
    h = host_of(url)
    if not h:
        return ""
    labels = h.split(".")
    if len(labels) >= 3 and ".".join(labels[-2:]) in TWO_LEVEL_TLDS:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def canonical_url(url):
    """Dedup key: scheme dropped, host lowercase without www, old/np reddit and twitter.com folded, tracking parameters
    and the fragment removed, query sorted, trailing slash removed."""
    p = parse_http(url)
    if not p:
        return ""
    host = (p.hostname or "").lower()
    host = re.sub(r"^(www|m|mobile|amp|old|np|new)\.", "", host)
    if host == "twitter.com":
        host = "x.com"
    q = sorted((k, v) for k, v in urllib.parse.parse_qsl(p.query, keep_blank_values=True) if not TRACKING_PARAMS.match(k))
    port = (":%d" % p.port) if p.port and p.port not in (80, 443) else ""
    return host + port + (p.path.rstrip("/") or "") + (("?" + urllib.parse.urlencode(q)) if q else "")


def listing_reason(url):
    """Why this URL is a search, listing or redirect page and not an item page, or None."""
    p = parse_http(url)
    if not p:
        return None
    host = (p.hostname or "").lower()
    dom = domain_of(url)
    path = p.path or "/"
    if host in REDIRECT_HOSTS or dom in ("bit.ly", "tinyurl.com"):
        return "redirect_url"
    if re.search(r"/url$|/aclk$|/grounding-api-redirect/", path) and ("google." in host):
        return "redirect_url"
    if dom in SEARCH_HOSTS and (path in ("/", "") or re.search(r"/(search|url|s)$", path) or p.query):
        return "search_result_url"
    keys = {k.lower() for k, _ in urllib.parse.parse_qsl(p.query)}
    if keys & SEARCH_QUERY_KEYS:
        return "search_result_url"
    if re.search(r"(^|/)search(/|$)", path, re.I):
        return "search_result_url"
    if dom == "reddit.com" and not re.search(r"/comments/", path):
        return "listing_url"
    if dom == "x.com" and not re.search(r"/status(es)?/\d+", path):
        return "listing_url"
    if dom == "news.ycombinator.com" and not re.search(r"^/item$", path):
        return "listing_url"
    if dom == "github.com" and not re.search(r"^/[^/]+/[^/]+(/(issues|pull|pulls|discussions|blob|tree|releases|commit)/[^/]+.*)?$", path):
        return "listing_url"
    if dom == "github.com" and re.search(r"/(issues|pulls|discussions)$", path):
        return "listing_url"
    if dom == "youtube.com" and (path.startswith("/results") or path.startswith("/@") or path.startswith("/channel")
                                 or path.startswith("/c/") or path.startswith("/playlist") or path.startswith("/user/")):
        return "listing_url"
    if dom == "linkedin.com" and re.search(r"^/(search|feed|jobs/search|company/[^/]+/?$|in/[^/]+/?$)", path):
        return "listing_url"
    if path in ("/", "") and not p.query:
        return "listing_url"  # a site's front page is not an item
    if LISTING_PATH.search(path):
        return "listing_url"
    return None


# ---------------------------------------------------------------- sources

def validate_source(s, min_quote_chars=20, now=None):
    """Problem codes for one source dict (empty list = usable)."""
    bad = []
    if not isinstance(s, dict):
        return ["not_an_object"]
    url = s.get("url")
    if not isinstance(url, str) or not url.strip():
        bad.append("missing_url")
    elif parse_http(url) is None:
        scheme = re.match(r"^([a-z][a-z0-9+.-]*):", url, re.I)
        bad.append("non_http_url" if scheme and scheme.group(1).lower() not in ("http", "https") else "invalid_url")
    else:
        why = listing_reason(url)
        if why:
            bad.append(why)
    if not isinstance(s.get("title"), str) or not s["title"].strip():
        bad.append("missing_title")
    fa = s.get("fetched_at")
    if not isinstance(fa, str) or not fa.strip():
        bad.append("missing_fetched_at")
    else:
        try:
            when = datetime.datetime.strptime(fa.strip().replace("+00:00", "Z"), "%Y-%m-%dT%H:%M:%SZ")
            if when > (now or datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)) + datetime.timedelta(days=1):
                bad.append("fetched_at_in_future")
        except ValueError:
            bad.append("invalid_fetched_at")
    q = s.get("quote")
    if not isinstance(q, str) or not q.strip():
        bad.append("missing_quote")
    elif len(q.strip()) < min_quote_chars:
        bad.append("quote_too_short")
    return bad


def check_sources(doc, gate_cfg, now=None):
    """The research_sources gate over a parsed sources document. Returns {ok, reasons[], failures{reason: [source ids]},
    counts{}}. Reason codes: sources_not_a_list, too_few_sources, too_few_domains, duplicate_canonical_url and every
    code of validate_source."""
    reasons, failures = [], {}
    srcs = doc.get("sources") if isinstance(doc, dict) else None
    if not isinstance(srcs, list):
        return {"ok": False, "reasons": ["sources_not_a_list"], "failures": {},
                "counts": {"sources": 0, "domains": 0, "usable": 0}}
    seen, domains, usable = {}, set(), 0
    for i, s in enumerate(srcs):
        sid = (s.get("id") if isinstance(s, dict) else None) or "#%d" % (i + 1)
        probs = validate_source(s, gate_cfg["min_quote_chars"], now)
        key = canonical_url(s.get("url")) if isinstance(s, dict) and isinstance(s.get("url"), str) else ""
        if key and key in seen:
            probs.append("duplicate_canonical_url")
        elif key:
            seen[key] = sid
        for p in probs:
            failures.setdefault(p, []).append(sid)
        if not probs:
            usable += 1
            domains.add(domain_of(s["url"]))
    if len(srcs) < gate_cfg["min_sources"] or usable < gate_cfg["min_sources"]:
        failures.setdefault("too_few_sources", [])
    if len(domains) < gate_cfg["min_domains"]:
        failures.setdefault("too_few_domains", [])
    reasons = sorted(failures)
    return {"ok": not reasons, "reasons": reasons, "failures": failures,
            "counts": {"sources": len(srcs), "usable": usable, "domains": len(domains),
                       "min_sources": gate_cfg["min_sources"], "min_domains": gate_cfg["min_domains"]}}


def merge_sources(existing, new, min_quote_chars=20, rejected=None):
    """Append usable, new-canonical-URL sources from `new` to `existing`; the rest goes to `rejected` (list of dicts)."""
    out = list(existing)
    seen = {canonical_url(s["url"]) for s in out}
    for s in new:
        probs = validate_source(s, min_quote_chars)
        key = canonical_url(s.get("url")) if isinstance(s, dict) and isinstance(s.get("url"), str) else ""
        if probs:
            if rejected is not None:
                rejected.append({"url": (s.get("url") if isinstance(s, dict) else None), "reasons": probs,
                                 "provider": s.get("provider") if isinstance(s, dict) else None})
            continue
        if key in seen:
            continue
        seen.add(key)
        out.append(s)
    return out


def number_sources(srcs):
    for i, s in enumerate(srcs):
        s["id"] = "S%d" % (i + 1)
        s["canonical_url"] = canonical_url(s["url"])
        s["domain"] = domain_of(s["url"])
    return srcs


# ---------------------------------------------------------------- the question (topic and the transcript's claims)

_SENT = re.compile(r"(?<=[.!?])\s+")
_STAMP = re.compile(r"^\s*\[\d{1,2}:\d{2}(?::\d{2})?\]\s*")
_HEADERISH = re.compile(r"^(#|source\s*:|url\s*:|videoid\s*:|youtube id|source url|original title|channel|upload date|"
                        r"captured at|method|raw captions|caption coverage)", re.I)
_QSTOP = frozenset("the a an and or of to in on for with is are was were be been it this that these those at by from as "
                   "you your we our they their he she his her i my me so if but not just then than into out up about "
                   "what when which who how can will would could should have has had do does did like really very "
                   "going gonna kind sort thing things".split())


def transcript_sentences(text):
    out = []
    for line in text.splitlines():
        line = _STAMP.sub("", line).strip()
        if not line or _HEADERISH.match(line):
            continue
        out.extend(s.strip() for s in _SENT.split(line) if s.strip())
    return out


def extract_claims(text, k=6):
    """Up to k claim-like sentences, deterministic: 50-240 chars, scored on numbers, money, percentages and proper nouns,
    best one per equal slice of the transcript so the claims cover all of it."""
    sents = [s for s in transcript_sentences(text) if 50 <= len(s) <= 240]
    if not sents or k < 1:
        return []

    def score(s):
        words = s.split()
        caps = sum(1 for w in words[1:] if w[:1].isupper() and w.lower().strip(".,;:!?'\"") not in _QSTOP)
        return 2 * len(re.findall(r"\d[\d,.]*", s)) + 2 * len(re.findall(r"[$%€£]", s)) + caps
    size = max(1, len(sents) // k)
    picked = []
    for i in range(0, len(sents), size):
        best = max(sents[i:i + size], key=score)
        if score(best) > 0 and best not in picked:
            picked.append(best)
    return picked[:k]


def keywords(sentence, n=4):
    """A short search query from a claim: the first n proper nouns and numbers in order (hn and github search match every
    word, so a long query returns nothing), padded with the first plain words when fewer than two were found."""
    toks = [t.strip(".,;:!?'’\"()-") for t in re.findall(r"[A-Za-z0-9$][A-Za-z0-9$%.,'’-]*", sentence)]
    toks = [t for t in toks if len(t) > 1 and t.lower() not in _QSTOP]
    strong = [t for i, t in enumerate(toks) if t[:1].isupper() or re.search(r"\d", t)]
    out, seen = [], set()
    for t in strong + [t for t in toks if t not in strong]:
        if t.lower() not in seen and (len(out) < n if t in strong else len(out) < 2):
            seen.add(t.lower())
            out.append(t)
    return " ".join(out) or sentence[:60]


def build_request(pkg, max_claims=6):
    """Question, claims, search queries and the Deep Research prompt from the gated intake files."""
    meta, text = {}, ""
    try:
        with open(os.path.join(pkg, "sources/youtube/metadata.json")) as fh:
            meta = json.load(fh)
    except (OSError, ValueError):
        pass
    try:
        with open(os.path.join(pkg, "sources/youtube/transcript.md"), errors="replace") as fh:
            text = fh.read()
    except OSError:
        pass
    title = str(meta.get("title") or "").strip()
    claims = extract_claims(text, max_claims)
    queries, seen = [], set()
    for q in [title] + [keywords(c) for c in claims]:
        q = re.sub(r"\s+", " ", q).strip()
        if q and q.lower() not in seen:
            seen.add(q.lower())
            queries.append(q)
    question = title or "article topic"
    prompt = ("Research this topic for a magazine-quality article and cite every claim with the URL of the page you read. "
              "Prefer primary and official sources, independent reporting and first-hand accounts, and include sources "
              "that challenge the thesis.\n\nTopic: %s\n\nClaims to verify, correct or challenge:\n%s\n\nReturn a report "
              "where every fact carries an inline link to the original page (no search-result or redirect links)."
              % (title, "\n".join("- " + c for c in claims) or "- (none extracted)"))
    return {"title": title, "question": question, "claims": claims, "queries": queries, "prompt": prompt}


# ---------------------------------------------------------------- chain

def run_chain(cfg, request, out_dir, cap_s, adapters, clock=time.monotonic, on_attempt=None):
    """Try providers in config order inside ONE budget of cap_s seconds (clock is injectable).

    A provider with `share` may use at most share * cap_s; every other provider gets what is left. When less than
    min_attempt_seconds is left a provider is recorded as unavailable:cap_exhausted without being started. Sources of
    every provider are merged (duplicates by canonical URL dropped, unusable ones listed in `rejected`); the chain stops
    early once the merged sources pass the gate. Returns dict(sources, rejected, attempts, partial, sufficient, seconds,
    cap). `partial` is true when any provider timed out or the chain ended without enough sources."""
    gate_cfg = cfg["gate"]
    min_attempt = float(cfg.get("min_attempt_seconds", 5))
    t0 = clock()
    end = t0 + cap_s
    collected, rejected, attempts = [], [], []
    timed_out = False
    sufficient = False
    for entry, adapter in adapters:
        t_in = clock()
        left = end - t_in
        budget = None
        if not entry.get("enabled", True):
            res = unavailable(entry["name"], "disabled", "%s; re-enable after %s" % (
                entry.get("disabled_reason"), entry.get("reenable_after")))
        elif left < min_attempt:
            res = unavailable(entry["name"], "cap_exhausted", "%.1fs left of the %.0fs research cap" % (max(left, 0.0), cap_s))
        else:
            budget = left
            if entry.get("share"):
                budget = min(left, cap_s * float(entry["share"]))
            try:
                res = adapter.run(request, out_dir, budget, clock)
            except Exception as ex:  # an adapter bug must not stop the chain
                res = error(entry["name"], "adapter raised %s: %s" % (type(ex).__name__, ex))
            if res.provider != entry["name"]:
                res = error(entry["name"], "adapter reported provider %s under config entry %s" % (res.provider, entry["name"]))
        used = clock() - t_in
        if budget is not None and used > budget + 2.0 and res.status != TIMEOUT:
            res = ProviderResult(TIMEOUT, entry["name"], reason="timeout", partial=True, sources=res.sources,
                                 detail="adapter returned after %.1fs, its budget was %.1fs" % (used, budget))
        before = len(collected)
        for s in res.sources:
            s.setdefault("provider", entry["name"])
        collected = merge_sources(collected, res.sources, gate_cfg["min_quote_chars"], rejected)
        if res.status == TIMEOUT:
            timed_out = True
        rec = {"provider": entry["name"], "status": res.status, "reason": res.reason, "detail": (res.detail or "")[:300],
               "seconds": round(used, 3), "budget_seconds": round(budget, 3) if budget is not None else None,
               "sources_returned": len(res.sources), "sources_added": len(collected) - before, "partial": res.partial,
               "extra": res.extra}
        attempts.append(rec)
        if on_attempt:
            on_attempt(rec)
        if collected and check_sources({"sources": collected}, gate_cfg)["ok"]:
            sufficient = True
            break
    seconds = clock() - t0
    return {"sources": collected, "rejected": rejected, "attempts": attempts, "partial": timed_out or not sufficient,
            "sufficient": sufficient, "seconds": round(seconds, 3), "cap": cap_s}


def sources_document(request, chain, now=None):
    srcs = number_sources([dict(s) for s in chain["sources"]])
    return {"schema": SCHEMA, "question": request.get("question"), "queries": request.get("queries"),
            "generated_at": now_iso(now), "partial": bool(chain["partial"]), "cap_seconds": chain["cap"],
            "seconds_used": chain["seconds"],
            "providers": [{k: a[k] for k in ("provider", "status", "reason", "seconds", "budget_seconds", "sources_added", "partial")}
                          for a in chain["attempts"]],
            "rejected": chain["rejected"], "sources": srcs}


def batch_mirror(doc):
    """research/batch1.json in the shape the older packages use (url, class, ok, error, title, chars, excerpt), extended
    with fetched_at and quote, so strategy_brief, stage-report and the links gate read it unchanged."""
    return [{"url": s["url"], "class": s.get("platform") or s.get("provider"), "ok": True, "error": None, "title": s["title"],
             "chars": len(s["quote"]), "excerpt": s["quote"], "fetched_at": s["fetched_at"], "quote": s["quote"],
             "id": s["id"], "provider": s.get("provider")} for s in doc["sources"]]


def write_sources(pkg, doc):
    write_atomic(os.path.join(pkg, SOURCES_REL), json.dumps(doc, indent=2) + "\n")
    write_atomic(os.path.join(pkg, BATCH_REL), json.dumps(batch_mirror(doc), indent=2) + "\n")


def gate_package(pkg, cfg, now=None):
    """Run the research_sources gate on pkg/research/sources.json, write evals/research-sources-gate.json bound to the
    sha256 of the file, return the report."""
    path = os.path.join(pkg, SOURCES_REL)
    report = {"phase": "research_sources", "sourcesFile": SOURCES_REL, "sourcesSha256": "",
              "checkedAt": now_iso(now), "config": cfg["gate"]}
    doc = None
    try:
        if os.path.islink(path):
            raise OSError("sources file is a symlink")
        report["sourcesSha256"] = sha256_file(path)
        with open(path) as fh:
            doc = json.load(fh)
        if not isinstance(doc, dict):
            raise ValueError("sources file is not a JSON object")
    except OSError as ex:
        report.update(ok=False, reasons=["sources_file_missing"], failures={}, counts={}, detail=str(ex))
    except ValueError as ex:
        report.update(ok=False, reasons=["sources_file_unreadable"], failures={}, counts={}, detail=str(ex))
    if doc is not None:
        report.update(check_sources(doc, cfg["gate"]))
        report["partial"] = bool(doc.get("partial"))
    write_atomic(os.path.join(pkg, GATE_REL), json.dumps(report, indent=2) + "\n")
    return report


def gate_binding(pkg):
    """sha256 of the sources file on disk now, or None."""
    p = os.path.join(pkg, SOURCES_REL)
    try:
        if os.path.islink(p) or not os.path.isfile(p):
            return None
        return {"sources_sha256": sha256_file(p)}
    except OSError:
        return None


def allowed_source_urls(pkg):
    """URLs a draft may link: the gated sources file plus the video's own page. Used by the write_v1 check."""
    urls = set()
    try:
        with open(os.path.join(pkg, SOURCES_REL)) as fh:
            for s in json.load(fh).get("sources", []):
                if isinstance(s, dict) and isinstance(s.get("url"), str):
                    urls.add(s["url"])
    except (OSError, ValueError):
        pass
    try:
        with open(os.path.join(pkg, "sources/youtube/metadata.json")) as fh:
            meta = json.load(fh)
        for k in ("webpage_url",):
            if isinstance(meta.get(k), str):
                urls.add(meta[k])
    except (OSError, ValueError):
        pass
    return sorted(urls)


def sources_prompt_text(pkg, limit_quote=240):
    """Compact list of the gated sources for a model prompt: id, url, title, quote."""
    try:
        with open(os.path.join(pkg, SOURCES_REL)) as fh:
            srcs = json.load(fh).get("sources", [])
    except (OSError, ValueError):
        return ""
    return "\n".join("[%s] %s | %s | %s" % (s.get("id"), s.get("url"), s.get("title"),
                                            re.sub(r"\s+", " ", s.get("quote", ""))[:limit_quote]) for s in srcs)


# ---------------------------------------------------------------- adapter: fleet research

RX_URL = re.compile(r"https?://[^\s<>\"'`\[\]\\)]+")
SKIP_EXPAND_DOMAINS = frozenset(("reddit.com", "redd.it", "ycombinator.com", "github.com", "x.com", "twitter.com", "youtube.com",
                                 "youtu.be", "t.co", "imgur.com", "giphy.com", "gstatic.com", "googleusercontent.com"))


def parse_rx_rows(stdout):
    """Ledger rows (JSON lines with a url) and error signatures of an rx run. Event lines (stderr) carry no url."""
    rows, errs = [], []
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        if d.get("event"):
            if d.get("event") == "error" and d.get("error_sig"):
                errs.append(str(d["error_sig"]))
            continue
        if d.get("url"):
            rows.append(d)
    return rows, errs


def row_to_source(row, provider):
    return {"url": str(row.get("url") or "").strip(), "title": str(row.get("title") or "").strip(),
            "fetched_at": row.get("fetched_at"), "quote": str(row.get("quote") or "").strip(), "provider": provider,
            "platform": row.get("platform"), "date": row.get("date"), "verified_via": row.get("verified_via"),
            "evidence": row.get("status")}


class FleetResearchAdapter(object):
    """research-plan, then rx search routes in parallel (one thread per platform, queries in order), then `rx web open` on
    the outbound links the community rows quote, then research-validate on the run directory. Everything inside the budget:
    every call gets min(per-call limit, time left) and is killed with its process group at the deadline (rx alone has only
    a 120 s per-route limit and no global cap). What was collected is kept on a timeout."""

    def __init__(self, entry, runner=None, which=None):
        self.entry = entry
        self.name = entry["name"]
        self.proc = runner or procutil.run_group
        self.which = which

    def run(self, request, out_dir, budget_s, clock):
        name, entry = self.name, self.entry
        t_end = clock() + budget_s
        tools = {t: find_tool(t, self.which) for t in ("research-plan", "rx", "research-validate")}
        missing = [t for t, p in tools.items() if not p]
        if missing:
            return unavailable(name, "not_installed", "%s not found on this host" % ", ".join(missing))
        runs_root = os.path.join(out_dir, "fleet-runs")
        os.makedirs(runs_root, exist_ok=True)
        env = base_env({"RESEARCH_RUNS_DIR": runs_root})
        routes, queries = entry.get("routes") or [], request.get("queries") or []
        if not routes or not queries:
            return error(name, "no routes or no queries to run")
        per_call = float(entry.get("per_call_timeout_seconds", 120))
        lock = threading.Lock()
        notes, collected, web_rows = [], [], []
        killed = {"n": 0}

        def left():
            return t_end - clock()

        def call(argv, cap=None):
            t = min(left(), cap or per_call)
            if t <= 0.5:
                raise procutil.ProcTimeout("research budget exhausted", seconds=0.0)
            return self.proc(argv, t, env=env)

        try:
            rc, out, err = call([tools["research-plan"], "--question", request["question"], "--mode", entry.get("mode", "standard"),
                                 "--platforms", ",".join(r["platform"] for r in routes), "--json", "--no-health", "--no-history"], 30)
        except procutil.ProcTimeout:
            return timeout(name, "research-plan did not finish inside the budget")
        try:
            plan = json.loads(out)
            run_dir, run_id = plan["run_dir"], plan.get("run_id") or "medium"
        except (ValueError, KeyError, TypeError):
            return error(name, "research-plan gave no run_dir (exit %s): %s" % (rc, (err or out or "")[-200:].strip()))
        if rc != 0:
            return error(name, "research-plan exit %s: %s" % (rc, (err or "")[-200:].strip()))

        def rx_job(route):
            rows_all = []
            for q in queries[:int(entry.get("queries_per_platform", 3))]:
                try:
                    rc2, so, se = call([tools["rx"], "--run-id", run_id] + [a.replace("{q}", q) for a in route["args"]])
                except procutil.ProcTimeout:
                    with lock:
                        killed["n"] += 1
                        notes.append("%s: killed at the deadline" % route["platform"])
                    break
                rows, errs = parse_rx_rows(so + "\n" + se)
                rows_all.extend(rows)
                if rc2 != 0:
                    with lock:
                        notes.append("%s: exit %s %s" % (route["platform"], rc2, (errs[:1] or [""])[0][:80]))
            with lock:
                collected.extend(rows_all)

        with cf.ThreadPoolExecutor(max_workers=max(1, min(int(entry.get("parallel", 4)), len(routes)))) as pool:
            for f in [pool.submit(rx_job, r) for r in routes]:
                f.result()

        # deepen: the comments under the top community items are where outbound links to articles and primary sources live
        dp = entry.get("deepen") or {}
        if dp and left() > 10:
            jobs = []
            for r in list(collected):
                cfg_d = dp.get(r.get("platform"))
                m = re.search(r"[?&]id=(\d+)", r["url"]) if r.get("platform") == "hn" else re.search(r"/comments/([a-z0-9]+)", r["url"])
                if cfg_d and m and len([j for j in jobs if j[0] == r["platform"]]) < int(cfg_d.get("max", 4)) \
                        and (r["platform"], m.group(1)) not in [(j[0], j[1]) for j in jobs]:
                    jobs.append((r["platform"], m.group(1), [a.replace("{id}", m.group(1)) for a in cfg_d["args"]]))

            def deepen_job(job):
                try:
                    _, so, se = call([tools["rx"], "--run-id", run_id] + job[2], 60)
                except procutil.ProcTimeout:
                    with lock:
                        killed["n"] += 1
                    return
                rows, _ = parse_rx_rows(so + "\n" + se)
                with lock:
                    collected.extend(rows)
            if jobs:
                with cf.ThreadPoolExecutor(max_workers=max(1, min(int(entry.get("parallel", 4)), len(jobs)))) as pool:
                    for f in [pool.submit(deepen_job, j) for j in jobs]:
                        f.result()

        ex = entry.get("expand_links") or {}
        if ex.get("enabled") and left() > 5:
            seen, urls = set(), []
            for r in collected:
                for u in RX_URL.findall(str(r.get("quote") or "") + " " + str(r.get("title") or "")):
                    u = u.rstrip(".,;:!?")
                    key = canonical_url(u)
                    if not key or key in seen or domain_of(u) in SKIP_EXPAND_DOMAINS or listing_reason(u):
                        continue
                    seen.add(key)
                    urls.append(u)

            def open_job(u):
                try:
                    _, so, _ = call([tools["rx"], "--run-id", run_id, "web", "open", u], 60)
                except procutil.ProcTimeout:
                    with lock:
                        killed["n"] += 1
                    return
                rows, _ = parse_rx_rows(so)
                with lock:
                    web_rows.extend(rows)
            urls = urls[:int(ex.get("max", 16))]
            if urls:
                with cf.ThreadPoolExecutor(max_workers=max(1, int(ex.get("parallel", 4)))) as pool:
                    for f in [pool.submit(open_job, u) for u in urls]:
                        f.result()

        rows_all, seen_rows = [], set()  # the fleet validator rejects duplicate canonical URLs, and queries overlap
        for r in collected + web_rows:
            key = canonical_url(r.get("url"))
            if key and key not in seen_rows:
                seen_rows.add(key)
                rows_all.append(r)
        verified = [r for r in rows_all if r.get("status") == "verified"]
        validate = {"ran": False}
        try:  # the fleet ledger and its own validator (needs report.md next to ledger.jsonl)
            with open(os.path.join(run_dir, "ledger.jsonl"), "a") as fh:
                for r in rows_all:
                    fh.write(json.dumps(r) + "\n")
            with open(os.path.join(run_dir, "report.md"), "w") as fh:
                fh.write("# Research report (written by the article orchestrator)\n\n| URL | date | engagement | quote |\n|---|---|---|---|\n")
                for r in verified:
                    fh.write("| %s | %s | %s | %s |\n" % (r.get("url"), r.get("date") or "", json.dumps(r.get("engagement")) if r.get("engagement") else "",
                                                           re.sub(r"[|\n]", " ", str(r.get("quote") or ""))[:200]))
            if left() > 1:
                rc4, so, _ = call([tools["research-validate"], run_dir, "--json"], 30)
                try:
                    v = json.loads(so)
                    validate = {"ran": True, "exit": rc4, "ok": v.get("ok"), "violations": (v.get("violations") or [])[:5],
                                "counts": v.get("counts")}
                except ValueError:
                    validate = {"ran": True, "exit": rc4, "ok": None}
        except procutil.ProcTimeout:
            notes.append("research-validate did not finish inside the budget")
        except OSError as ex2:
            notes.append("ledger write failed: %s" % ex2)

        # web-open rows are pages this adapter opened: their verbatim extract counts although rx grades the host "snippet"
        srcs = [row_to_source(r, name) for r in rows_all if r.get("status") == "verified" or r.get("platform") == "web"]
        detail = "plan %s; %d rows (%d verified, %d from opened pages); %s" % (
            run_id, len(rows_all), len(verified), len(web_rows), "; ".join(notes) or "no route errors")
        extra = {"run_dir": run_dir, "fleet_validate": validate, "route_notes": notes[:10]}
        if killed["n"] or left() <= 0:
            return ProviderResult(TIMEOUT, name, reason="timeout", partial=True, sources=srcs, extra=extra,
                                  detail="killed %d call(s) at the deadline; %s" % (killed["n"], detail))
        if not srcs:
            return ProviderResult(ERROR, name, reason="error", detail="no usable rows; " + detail, extra=extra)
        return ok(name, srcs, detail=detail, extra=extra)


# ---------------------------------------------------------------- adapter: Gemini Deep Research (signed-in web app)

# Page probes run through `agent-browser eval` in the leased lane. PROBE is the signed-in check and is proven against the
# signed-out page (2026-12-11). Everything after it (JS_SELECT, JS_FILL, JS_SUBMIT, JS_STATE, JS_CLICK_START, JS_EXTRACT)
# is UNPROVEN: the lane has no Google session, so these selectors were written from the page structure and never ran
# against a signed-in Gemini.
JS_PROBE = r"""(() => {
  const t = (e) => ((e && (e.innerText || e.getAttribute('aria-label'))) || '').trim();
  const signin = [...document.querySelectorAll('a,button')].filter((e) => /^sign in$/i.test(t(e))).length;
  const acct = !!document.querySelector('a[href*="accounts.google.com/SignOutOptions"],[aria-label^="Google Account"],[aria-label^="Google account"]');
  const head = (document.body ? document.body.innerText : '').slice(0, 800);
  return JSON.stringify({url: location.href, title: document.title, signin: signin, account: acct,
    consent: /consent\.google\.com/.test(location.href) || /before you continue|accept all|reject all/i.test(head),
    textbox: !!document.querySelector('rich-textarea, div.ql-editor[contenteditable=true]')});
})()"""
JS_SELECT = r"""(() => {
  const click = (re, sel) => { const e = [...document.querySelectorAll(sel)].find((x) => re.test((x.innerText || x.getAttribute('aria-label') || '').trim())); if (e) { e.click(); return true; } return false; };
  const tools = click(/^tools$/i, 'button,[role=button]');
  return JSON.stringify({tools: tools, deep: click(/deep research/i, 'button,[role=menuitem],[role=option],li,div[role=button]')});
})()"""
JS_FILL = r"""((p) => { const e = document.querySelector('rich-textarea .ql-editor, div.ql-editor[contenteditable=true]');
  if (!e) return JSON.stringify({ok: false}); e.focus(); document.execCommand('insertText', false, p);
  return JSON.stringify({ok: (e.innerText || '').length > 0}); })(%s)"""
JS_SUBMIT = r"""(() => { const b = [...document.querySelectorAll('button')].find((x) => /^send/i.test((x.getAttribute('aria-label') || x.innerText || '').trim()));
  if (!b || b.disabled) return JSON.stringify({ok: false}); b.click(); return JSON.stringify({ok: true}); })()"""
JS_STATE = r"""(() => { const bs = [...document.querySelectorAll('button')].map((x) => (x.innerText || x.getAttribute('aria-label') || '').trim());
  return JSON.stringify({start: bs.some((b) => /^start research/i.test(b)), done: bs.some((b) => /export to docs|share & export|^export$/i.test(b)),
    working: /researching|working on it|thinking/i.test((document.body.innerText || '').slice(0, 4000))}); })()"""
JS_CLICK_START = r"""(() => { const b = [...document.querySelectorAll('button')].find((x) => /^start research/i.test((x.innerText || x.getAttribute('aria-label') || '').trim()));
  if (!b) return JSON.stringify({ok: false}); b.click(); return JSON.stringify({ok: true}); })()"""
JS_EXTRACT = r"""(() => { const root = document.querySelector('deep-research-immersive-panel, [data-test-id=report], .report-container, message-content') || document.body;
  const links = [...root.querySelectorAll('a[href^="http"]')].map((a) => { const p = a.closest('p,li,td,div') || a;
    return {href: a.href, text: (a.innerText || '').trim(), ctx: (p.innerText || '').trim().slice(0, 600)}; });
  return JSON.stringify({text: (root.innerText || '').slice(0, 200000), links: links}); })()"""
GOOGLE_HOSTS = ("google.com", "gstatic.com", "googleusercontent.com", "gemini.google.com", "withgoogle.com")


def parse_eval(out):
    """agent-browser eval prints the JS result as a JSON string; the page probes return JSON text, so decode up to twice."""
    try:
        v = json.loads((out or "").strip())
        if isinstance(v, str):
            v = json.loads(v)
        return v if isinstance(v, dict) else {}
    except ValueError:
        return {}


def report_to_sources(links, provider, now=None):
    out, seen = [], set()
    fetched = now_iso(now)
    for l in links or []:
        href = str(l.get("href") or "").strip()
        if not href or (domain_of(href) in GOOGLE_HOSTS and host_of(href) not in REDIRECT_HOSTS):
            continue
        key = canonical_url(href)
        if key in seen:
            continue
        seen.add(key)
        ctx = re.sub(r"\s+", " ", str(l.get("ctx") or "")).strip()
        out.append({"url": href, "title": (str(l.get("text") or "").strip() or domain_of(href)), "fetched_at": fetched,
                    "quote": ctx, "provider": provider, "platform": "web", "verified_via": "gemini_deep_research report citation",
                    "evidence": "report_extract"})
    return out


class GeminiDeepResearchAdapter(object):
    """Gemini Deep Research in the signed-in web app, driven only through the fleet browser wrappers: research-lease
    (lane `general`, port 9341) for the lease and agent-browser attached to that lane's port. Never a login, never a
    credential, never a consent click, never a port outside entry.allowed_ports, never the guarded profile ports.

    Order: tools present -> desktop not reserved -> lease -> open the app -> signed-in probe. Anything but a positive
    signed-in answer returns unavailable (signed_out / consent_required) and the chain falls through. Only past that
    point does it submit, wait and export (UNPROVEN, see JS_* above)."""
    name = "gemini_deep_research"

    def __init__(self, entry, runner=None, which=None, sleep=time.sleep, reserve=6.0):
        self.entry = entry
        self.name = entry["name"]
        self.proc = runner or procutil.run_group
        self.which = which
        self.sleep = sleep
        self.reserve = float(reserve)

    def run(self, request, out_dir, budget_s, clock):
        name, entry = self.name, self.entry
        reserve = self.reserve
        t_end = clock() + max(budget_s - reserve, 0.0)
        lease_tool, ab = find_tool("research-lease", self.which), find_tool("agent-browser", self.which)
        if not lease_tool or not ab:
            return unavailable(name, "not_installed", "research-lease or agent-browser not found on this host")
        env = base_env()
        cmd_cap = float(entry.get("command_timeout_seconds", 45))
        state = {"lease": None, "session": None}

        def run_cmd(argv, cap=None):
            t = min(t_end - clock(), cap or cmd_cap)
            if t <= 0.5:
                raise procutil.ProcTimeout("deep research budget exhausted", seconds=0.0)
            return self.proc(argv, t, env=env)

        def page(js, cap=None):
            rc, out, err = run_cmd([ab, "--session", state["session"], "eval", js], cap)
            return parse_eval(out) if rc == 0 else {"_rc": rc, "_err": (err or out or "")[-160:]}

        reserved = find_tool("fleet-reserve", self.which)
        try:
            if reserved:
                rc, out, _ = run_cmd([reserved, "status"], 10)
                if re.search(r"reserved\s*[=:]\s*true", out or "", re.I) or re.search(r'"reserved"\s*:\s*true', out or ""):
                    return unavailable(name, "desktop_reserved", "the desktop is reserved by its owner")
            ttl = int(budget_s + 60)
            rc, out, err = run_cmd([lease_tool, "acquire", "--lane", entry.get("lane", "general"), "--worker", "medium-deep-research",
                                    "--ttl", str(ttl), "--json"], 20)
            lease = parse_eval(out) if out.strip().startswith("{") else {}
            if rc != 0 or not lease.get("ok") or not lease.get("lease_id"):
                return unavailable(name, "lane_unavailable", "lease not acquired: %s" % ((lease.get("error") or err or out or "")[-160:]))
            state["lease"] = lease["lease_id"]
            port = lease.get("port")
            if port not in entry.get("allowed_ports", []) or port in LANE_DENYLIST:
                return error(name, "lease returned port %r, allowed %s" % (port, entry.get("allowed_ports")))
            state["session"] = "medium-dr-%d-%s" % (os.getpid(), str(state["lease"])[:6])
            for argv in ([ab, "--session", state["session"], "connect", str(port)],
                         [ab, "--session", state["session"], "open", entry["app_url"]],
                         [ab, "--session", state["session"], "wait", "2500"]):
                rc, out, err = run_cmd(argv)
                if rc != 0:
                    return error(name, "browser step %s failed: %s" % (argv[3], (err or out or "")[-160:]))
            probe = page(JS_PROBE)
            host = host_of(str(probe.get("url") or ""))
            if probe.get("consent"):
                return unavailable(name, "consent_required", "a consent screen is showing; this adapter never accepts one")
            signed_in = (host == "gemini.google.com" and probe.get("signin") == 0 and probe.get("account") is True
                         and probe.get("textbox") is True)
            if not signed_in:
                return unavailable(name, "signed_out", "signed-in check failed: url=%s signin_controls=%s account=%s textbox=%s" % (
                    probe.get("url"), probe.get("signin"), probe.get("account"), probe.get("textbox")))
            # ---- UNPROVEN from here: the lane has never been signed in
            prompt = request["prompt"][:int(entry.get("prompt_max_chars", 3500))]
            if not page(JS_SELECT).get("deep"):
                return error(name, "Deep Research control not found in the signed-in page (selectors unproven)")
            if not page(JS_FILL % json.dumps(prompt)).get("ok") or not page(JS_SUBMIT).get("ok"):
                return error(name, "could not fill or submit the prompt (selectors unproven)")
            started = False
            poll = float(entry.get("poll_seconds", 15))
            while True:
                st = page(JS_STATE)
                if st.get("start") and not started:
                    started = bool(page(JS_CLICK_START).get("ok"))
                elif st.get("done"):
                    break
                if t_end - clock() <= poll:
                    return timeout(name, "Deep Research not finished inside its %.0fs sub-budget" % budget_s)
                self.sleep(poll)
            rep = page(JS_EXTRACT, 60)
            srcs = report_to_sources(rep.get("links"), name)
            if not srcs:
                return error(name, "report finished but carried no usable links")
            return ok(name, srcs, detail="report with %d links, %d chars" % (len(srcs), len(str(rep.get("text") or ""))))
        except procutil.ProcTimeout:
            return timeout(name, "Deep Research stopped at its %.0fs sub-budget; process group killed" % budget_s)
        finally:
            for argv in ([ab, "--session", state["session"], "close"] if state["session"] else None,
                         [lease_tool, "release", state["lease"]] if state["lease"] else None):
                if argv:
                    try:
                        self.proc(argv, 5, env=env)
                    except Exception:
                        pass


def build_adapters(cfg, runner=None, which=None, sleep=time.sleep):
    """(config entry, adapter) pairs in config order. Disabled entries are kept so the chain logs why they were skipped."""
    out = []
    for entry in cfg["providers"]:
        kind = entry["adapter"]
        if kind == "fleet_research":
            a = FleetResearchAdapter(entry, runner, which)
        elif kind == "gemini_deep_research":
            a = GeminiDeepResearchAdapter(entry, runner, which, sleep, cfg.get("cleanup_reserve_seconds", 6))
        else:
            raise ResearchConfigError("unknown research adapter %s" % kind)
        out.append((entry, a))
    return out
