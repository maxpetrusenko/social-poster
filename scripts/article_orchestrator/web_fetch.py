"""Deterministic page fetch for the research stage: no model, no browser, no API key. One GET per page, read-only.

Why this exists: the research_sources gate needs the fetched text of every source (a snapshot stored in the package) so a
quote can be checked as a verbatim substring. `rx web open` returns only a 300 character excerpt and no page text, so it
cannot back that check; this module returns the page text.

SSRF guards, in order, on every request and on every redirect hop:
  1. urlpolicy.url_problem (http/https only, no userinfo, default ports, public-looking dotted host, no IP literal)
  2. DNS resolution of the host: every returned address must be globally routable (urlpolicy.ip_is_public)
  3. the connection goes to the validated address (pinned), with the original host in the Host header and in TLS SNI,
     so a second DNS answer cannot redirect the request (no rebinding window)
Time: every fetch has ONE absolute deadline (monotonic clock, `timeout` seconds from the start of the call, which the caller
already clamps to what is left of the shared research budget). DNS, connect, every hop and every body read are bounded by
what is left of it; the body is read in chunks and the deadline is checked between reads, so a server that drips a byte
at a time cannot outlive it. A fetch past its deadline raises FetchError("fetch_deadline_exceeded").
Also: at most MAX_REDIRECTS hops, MAX_BYTES of body, text content types only, no cookies, no auth headers.

The transport and the resolver are injectable, so the tests run without a network.
"""
import datetime
import html
import http.client
import re
import socket
import ssl
import threading
import time
import urllib.parse
from html.parser import HTMLParser

try:
    from . import urlpolicy
except ImportError:  # pragma: no cover
    import urlpolicy

MAX_BYTES = 2000000
MAX_REDIRECTS = 4
UA = "Mozilla/5.0 (compatible; article-orchestrator-research/1; read-only)"
TEXT_TYPES = ("text/html", "application/xhtml+xml", "text/plain", "text/markdown")
MIN_TEXT_CHARS = 200
BLOCK_PAGE = re.compile(r"captcha|are you a robot|access denied|verify you are human|enable javascript|just a moment", re.I)


class FetchError(Exception):
    def __init__(self, code, detail=""):
        Exception.__init__(self, "%s %s" % (code, detail))
        self.code, self.detail = code, detail


def utc_now_iso(now=None):
    return (now or datetime.datetime.now(datetime.timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")


def norm_ws(s):
    return re.sub(r"\s+", " ", s or "").strip()


# ---------------------------------------------------------------- resolution and transport

def default_resolver(host, port):
    return sorted({ai[4][0] for ai in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)})


def resolve_public(host, port, resolver=None):
    """The addresses of `host`, all of which must be public; FetchError otherwise."""
    try:
        addrs = list((resolver or default_resolver)(host, port))
    except (OSError, UnicodeError) as ex:
        raise FetchError("dns_failed", str(ex)[:80])
    if not addrs:
        raise FetchError("dns_failed", "no address")
    for a in addrs:
        try:
            ok = urlpolicy.ip_is_public(a)
        except ValueError:
            ok = False
        if not ok:
            raise FetchError("non_public_address", "%s resolves to a non-public address" % host)
    return addrs


def resolve_within(host, port, resolver, remaining):
    """resolve_public under a time limit. getaddrinfo cannot be interrupted, so it runs in a daemon thread that is
    abandoned (never joined) when the limit passes."""
    if remaining <= 0:
        raise FetchError("fetch_deadline_exceeded", "before dns")
    box = {}

    def work():
        try:
            box["addrs"] = resolve_public(host, port, resolver)
        except FetchError as ex:
            box["err"] = ex
        except Exception as ex:  # a resolver bug is a failed lookup, never a crash of the stage
            box["err"] = FetchError("dns_failed", "%s: %s" % (type(ex).__name__, str(ex)[:60]))
    t = threading.Thread(target=work, daemon=True)
    t.start()
    t.join(remaining)
    if t.is_alive():
        raise FetchError("fetch_deadline_exceeded", "dns for %s" % host)
    if "err" in box:
        raise box["err"]
    return box["addrs"]


class _PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self, host, ip, **kw):
        http.client.HTTPSConnection.__init__(self, host, **kw)
        self._ip = ip

    def connect(self):
        sock = socket.create_connection((self._ip, self.port), self.timeout)
        self.sock = ssl.create_default_context().wrap_socket(sock, server_hostname=self.host)


class _PinnedHTTP(http.client.HTTPConnection):
    def __init__(self, host, ip, **kw):
        http.client.HTTPConnection.__init__(self, host, **kw)
        self._ip = ip

    def connect(self):
        self.sock = socket.create_connection((self._ip, self.port), self.timeout)


def read_body(resp, deadline, clock, limit=None, chunk=16384, set_timeout=None):
    """Read `resp` in chunks until EOF or `limit` bytes. The absolute `deadline` (on `clock`) is checked before every read and
    bounds the socket timeout of the next one (`set_timeout(seconds)`), so total time is bounded, not just each operation."""
    limit = MAX_BYTES + 1 if limit is None else limit
    buf = []
    got = 0
    read = getattr(resp, "read1", None) or resp.read  # read1: ONE socket read; read(n) would loop until n bytes arrived, however slowly
    while got < limit:
        left = deadline - clock()
        if left <= 0:
            raise FetchError("fetch_deadline_exceeded", "while reading the body (%d bytes)" % got)
        if set_timeout:
            set_timeout(left)
        part = read(min(chunk, limit - got))
        if not part:
            break
        buf.append(part)
        got += len(part)
    return b"".join(buf)


def http_transport(parts, ip, timeout, clock=time.monotonic):
    """One GET to the validated address `ip` inside `timeout` seconds in total (connect, request, headers and body).
    Returns (status, lowercase header dict, body bytes up to MAX_BYTES + 1)."""
    deadline = clock() + timeout
    https = parts.scheme.lower() == "https"
    port = parts.port or (443 if https else 80)
    cls = _PinnedHTTPS if https else _PinnedHTTP
    conn = cls(parts.hostname, ip, port=port, timeout=max(timeout, 0.1))
    path = (parts.path or "/") + (("?" + parts.query) if parts.query else "")

    def set_timeout(sec):
        if conn.sock is not None:
            conn.sock.settimeout(max(sec, 0.05))
    try:
        conn.request("GET", path, headers={"User-Agent": UA, "Accept": "text/html,application/xhtml+xml,text/plain;q=0.8",
                                           "Accept-Language": "en-US,en;q=0.9", "Accept-Encoding": "identity",
                                           "Host": parts.hostname if not parts.port else "%s:%d" % (parts.hostname, parts.port)})
        if deadline - clock() <= 0:
            raise FetchError("fetch_deadline_exceeded", "after connect")
        set_timeout(deadline - clock())
        resp = conn.getresponse()
        body = read_body(resp, deadline, clock, set_timeout=set_timeout)
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, body
    except socket.timeout:
        raise FetchError("fetch_deadline_exceeded", "socket timeout inside the fetch deadline")
    finally:
        conn.close()


# ---------------------------------------------------------------- html to text

class _Text(HTMLParser):
    SKIP = frozenset(("script", "style", "noscript", "svg", "nav", "footer", "header", "aside", "form", "template", "iframe"))
    BREAK = frozenset(("p", "div", "br", "li", "ul", "ol", "tr", "table", "section", "article", "blockquote", "pre",
                       "h1", "h2", "h3", "h4", "h5", "h6", "main", "dd", "dt"))

    def __init__(self):
        HTMLParser.__init__(self, convert_charrefs=True)
        self.parts, self.skip, self.title, self.in_title, self.og_title = [], 0, [], False, ""

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip += 1
        elif tag == "title":
            self.in_title = True
        elif tag == "meta":
            d = {k.lower(): (v or "") for k, v in attrs}
            if d.get("property", d.get("name", "")).lower() in ("og:title", "twitter:title") and d.get("content"):
                self.og_title = self.og_title or d["content"]
        if tag in self.BREAK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.skip:
            self.skip -= 1
        elif tag == "title":
            self.in_title = False
        if tag in self.BREAK:
            self.parts.append("\n")

    def handle_data(self, data):
        if self.in_title:
            self.title.append(data)
        elif not self.skip:
            self.parts.append(data)


def html_to_text(page):
    """(title, text). Text keeps paragraph breaks as newlines; whitespace inside a line is collapsed."""
    p = _Text()
    try:
        p.feed(page)
        p.close()
    except Exception:  # a broken page yields what was parsed so far
        pass
    raw = "".join(p.parts)
    lines = [norm_ws(l) for l in raw.split("\n")]
    text = "\n".join(l for l in lines if l)
    title = norm_ws(html.unescape(p.og_title or "".join(p.title)))
    return title, text


def _decode(body, headers):
    m = re.search(r"charset=([\w-]+)", headers.get("content-type", ""), re.I) or re.search(rb"<meta[^>]+charset=[\"']?([\w-]+)", body[:4096], re.I)
    enc = m.group(1) if m and isinstance(m.group(1), str) else (m.group(1).decode("ascii", "ignore") if m else "utf-8")
    try:
        return body.decode(enc, errors="replace")
    except LookupError:
        return body.decode("utf-8", errors="replace")


# ---------------------------------------------------------------- fetch

def fetch_page(url, timeout, transport=None, resolver=None, now=None, clock=None):
    """Fetch one public page inside `timeout` seconds in total (one absolute deadline across DNS, every redirect hop and every
    read; `clock` is injectable). Returns {url, final_url, redirects, title, text, fetched_at, status, bytes, method}, where
    `redirects` is the chain of URLs requested, first to last (the last is final_url). Raises FetchError."""
    transport = transport or http_transport
    clock = clock or time.monotonic
    deadline = clock() + float(timeout)
    cur = url
    chain = []
    for hop in range(MAX_REDIRECTS + 1):
        bad = urlpolicy.url_problem(cur)
        if bad:
            raise FetchError(bad, cur[:120])
        chain.append(cur)
        parts = urllib.parse.urlsplit(cur)
        port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
        ips = resolve_within(parts.hostname, port, resolver, deadline - clock())
        last = None
        for ip in ips[:3]:  # every address was validated; try the next one when a connection fails
            left = deadline - clock()
            if left <= 0:
                raise FetchError("fetch_deadline_exceeded", "before connecting to %s" % parts.hostname)
            try:
                status, headers, body = transport(parts, ip, left)
                break
            except FetchError:
                raise
            except (OSError, http.client.HTTPException, ssl.SSLError, UnicodeError) as ex:
                last = ex
        else:
            raise FetchError("fetch_failed", "%s: %s" % (type(last).__name__, str(last)[:80]))
        if clock() > deadline:
            raise FetchError("fetch_deadline_exceeded", "after the response of %s" % parts.hostname)
        if status in (301, 302, 303, 307, 308):
            loc = headers.get("location")
            if not loc:
                raise FetchError("bad_redirect", "no Location")
            cur = urllib.parse.urljoin(cur, loc)
            continue
        if status != 200:
            raise FetchError("http_%d" % status, cur[:120])
        if len(body) > MAX_BYTES:
            raise FetchError("too_large", ">%d bytes" % MAX_BYTES)
        ctype = headers.get("content-type", "").split(";")[0].strip().lower()
        if ctype not in TEXT_TYPES:
            raise FetchError("content_type", ctype or "none")
        page = _decode(body, headers)
        title, text = (html_to_text(page) if ctype != "text/plain" and ctype != "text/markdown" else ("", "\n".join(norm_ws(l) for l in page.split("\n") if l.strip())))
        if len(text) < MIN_TEXT_CHARS or (BLOCK_PAGE.search(text[:4000]) and len(text) < 3000):
            raise FetchError("no_content", "%d chars" % len(text))
        return {"url": url, "final_url": cur, "redirects": chain, "title": title or urllib.parse.urlsplit(cur).hostname, "text": text,
                "fetched_at": utc_now_iso(now), "status": status, "bytes": len(body), "method": "web_fetch.v1"}
    raise FetchError("too_many_redirects", url[:120])


# ---------------------------------------------------------------- quote from the snapshot

_SENT = re.compile(r"(?<=[.!?])\s+|\n")
_TOK = re.compile(r"[a-z0-9$%][a-z0-9$%.-]{2,}")


BOILERPLATE = re.compile(r"cookies?\b|\bconsent\b|privacy (policy|notice|settings)|accept all|manage preferences|"
                         r"terms of (use|service)|subscribe (to|for) (our|the) newsletter|sign up|sign in|log in|skip to (main )?content|"
                         r"all rights reserved|enable javascript|we use (cookies|technologies)", re.I)
BOILERPLATE_HEAD_CHARS = 600  # a navigation or cookie block sits at the top of the page text


def quote_long_enough(quote, min_chars, min_words=None):
    """The quote rule of the gate: at least `min_chars` characters or `min_words` words, after whitespace normalisation."""
    q = norm_ws(quote)
    return len(q) >= int(min_chars) or (min_words is not None and len(q.split()) >= int(min_words))


def quote_is_boilerplate(quote, text, normalized=False):
    """True when the quote is navigation or cookie-banner text: it matches the boilerplate patterns AND lies inside the first
    BOILERPLATE_HEAD_CHARS characters of the snapshot (the nav/cookie block of a page). A sentence about cookies deeper in an
    article passes. This is a heuristic the code can apply; it does not claim to catch every banner."""
    q, t = norm_ws(quote), (text if normalized else norm_ws(text))
    if not q or not BOILERPLATE.search(q):
        return False
    at = t.find(q[:80])
    return 0 <= at < BOILERPLATE_HEAD_CHARS


def pick_quote(text, claim, min_chars=20, max_chars=300, min_words=None):
    """A verbatim substring of `text` (whitespace-normalised) chosen by overlap with the claim: the best sentence that is at
    least max(min_chars, 40) characters or min_words words, cut at a word boundary when longer than max_chars, never a
    navigation or cookie block (quote_is_boilerplate). Returns "" when no sentence qualifies. Code picks it; no model
    ever writes a quote."""
    claim_toks = set(_TOK.findall((claim or "").lower()))
    best, best_score = "", -1
    head = norm_ws(text)[:BOILERPLATE_HEAD_CHARS + 400]
    for s in _SENT.split(text or ""):
        s = norm_ws(s)
        long_enough = len(s) >= max(min_chars, 40) or (min_words is not None and len(s.split()) >= int(min_words))
        if not long_enough or not re.search(r"[A-Za-z]{3}", s) or quote_is_boilerplate(s, head, True):
            continue
        score = len(claim_toks & set(_TOK.findall(s.lower()))) * 10 + min(len(s), max_chars) / 100.0
        if score > best_score:
            best, best_score = s, score
    if not best:
        return ""
    if len(best) > max_chars:
        cut = best[:max_chars]
        best = cut[:cut.rfind(" ")] if " " in cut[60:] else cut
    return best
