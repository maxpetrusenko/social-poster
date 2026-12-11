"""Deterministic page fetch for the research stage: no model, no browser, no API key. One GET per page, read-only.

Why this exists: the research_sources gate needs the fetched text of every source (a snapshot stored in the package) so a
quote can be checked as a verbatim substring. `rx web open` returns only a 300 character excerpt and no page text, so it
cannot back that check; this module returns the page text.

SSRF guards, in order, on every request and on every redirect hop:
  1. urlpolicy.url_problem (http/https only, no userinfo, default ports, public-looking dotted host, no IP literal)
  2. DNS resolution of the host: every returned address must be globally routable (urlpolicy.ip_is_public)
  3. the connection goes to the validated address (pinned), with the original host in the Host header and in TLS SNI,
     so a second DNS answer cannot redirect the request (no rebinding window)
Also: at most MAX_REDIRECTS hops, MAX_BYTES of body, text content types only, no cookies, no auth headers.

The transport and the resolver are injectable, so the tests run without a network.
"""
import datetime
import html
import http.client
import re
import socket
import ssl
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


def http_transport(parts, ip, timeout):
    """One GET to the validated address `ip`. Returns (status, lowercase header dict, body bytes up to MAX_BYTES + 1)."""
    https = parts.scheme.lower() == "https"
    port = parts.port or (443 if https else 80)
    cls = _PinnedHTTPS if https else _PinnedHTTP
    conn = cls(parts.hostname, ip, port=port, timeout=timeout)
    path = (parts.path or "/") + (("?" + parts.query) if parts.query else "")
    try:
        conn.request("GET", path, headers={"User-Agent": UA, "Accept": "text/html,application/xhtml+xml,text/plain;q=0.8",
                                           "Accept-Language": "en-US,en;q=0.9", "Accept-Encoding": "identity",
                                           "Host": parts.hostname if not parts.port else "%s:%d" % (parts.hostname, parts.port)})
        resp = conn.getresponse()
        body = resp.read(MAX_BYTES + 1)
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, body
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

def fetch_page(url, timeout, transport=None, resolver=None, now=None):
    """Fetch one public page. Returns {url, final_url, title, text, fetched_at, status, bytes, method}. Raises FetchError."""
    transport = transport or http_transport
    cur = url
    for hop in range(MAX_REDIRECTS + 1):
        bad = urlpolicy.url_problem(cur)
        if bad:
            raise FetchError(bad, cur[:120])
        parts = urllib.parse.urlsplit(cur)
        port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
        ips = resolve_public(parts.hostname, port, resolver)
        last = None
        for ip in ips[:3]:  # every address was validated; try the next one when a connection fails
            try:
                status, headers, body = transport(parts, ip, timeout)
                break
            except FetchError:
                raise
            except (OSError, http.client.HTTPException, ssl.SSLError, UnicodeError) as ex:
                last = ex
        else:
            raise FetchError("fetch_failed", "%s: %s" % (type(last).__name__, str(last)[:80]))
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
        return {"url": url, "final_url": cur, "title": title or urllib.parse.urlsplit(cur).hostname, "text": text,
                "fetched_at": utc_now_iso(now), "status": status, "bytes": len(body), "method": "web_fetch.v1"}
    raise FetchError("too_many_redirects", url[:120])


# ---------------------------------------------------------------- quote from the snapshot

_SENT = re.compile(r"(?<=[.!?])\s+|\n")
_TOK = re.compile(r"[a-z0-9$%][a-z0-9$%.-]{2,}")


def pick_quote(text, claim, min_chars=20, max_chars=300):
    """A verbatim substring of `text` (whitespace-normalised) chosen by overlap with the claim: the best sentence of
    min_chars..max_chars, cut at a word boundary when longer. Returns "" when no sentence qualifies. Code picks it; no model
    ever writes a quote."""
    claim_toks = set(_TOK.findall((claim or "").lower()))
    best, best_score = "", -1
    for s in _SENT.split(text or ""):
        s = norm_ws(s)
        if len(s) < max(min_chars, 40) or not re.search(r"[A-Za-z]{3}", s):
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
