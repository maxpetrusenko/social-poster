"""Public-host policy for URLs taken from untrusted text (research sources, links found in community threads, model
candidates). Static, no DNS: the fetch step adds a resolved-address check on top (web_fetch.py).

A URL passes when it is http or https, has no userinfo, uses the default port (80 or 443), and its host is a dotted
registered-looking name: not an IP literal of any kind (loopback, private, link-local, CGNAT, reserved or public: a
research source is an article, never a bare address), not `localhost`, not a single label, not an internal or reserved
suffix (.local .internal .lan .localhost .home .corp .intranet .private .localdomain .invalid .test .example .arpa
.onion), and its last label is alphabetic, so decimal, octal and hex address forms (`2130706433`, `0x7f.1`) fail.

Standard library only, Python 3.9.
"""
import ipaddress
import re
import urllib.parse

BLOCKED_SUFFIXES = ("localhost", "local", "internal", "lan", "home", "corp", "intranet", "private", "localdomain",
                    "invalid", "test", "example", "arpa", "onion", "home.arpa")
CGNAT = ipaddress.ip_network("100.64.0.0/10")
_LABEL = re.compile(r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)$")
_TLD = re.compile(r"^(?:[a-z][a-z0-9-]*[a-z0-9]|xn--[a-z0-9-]+)$")
_CTRL = re.compile(r"[\x00-\x20\x7f\\]")


def ip_is_public(ip):
    """True only for a globally routable address (ipaddress.is_global) outside the CGNAT range. IPv4-mapped IPv6 is unwrapped."""
    if isinstance(ip, str):
        ip = ipaddress.ip_address(ip.split("%")[0])
    if getattr(ip, "ipv4_mapped", None) is not None:
        ip = ip.ipv4_mapped
    if ip.version == 4 and ip in CGNAT:
        return False
    return bool(ip.is_global) and not (ip.is_multicast or ip.is_loopback or ip.is_link_local or ip.is_private
                                       or ip.is_reserved or ip.is_unspecified)


def host_problem(host):
    """None when `host` may be fetched, else a short reason."""
    if not isinstance(host, str) or not host:
        return "empty_host"
    h = host.strip().lower().rstrip(".")
    if not h:
        return "empty_host"
    try:
        ipaddress.ip_address(h.strip("[]").split("%")[0])
        return "ip_literal"
    except ValueError:
        pass
    if h.startswith("[") or ":" in h:
        return "ip_literal"
    if h == "localhost" or "." not in h:
        return "single_label_or_localhost"
    try:
        ascii_host = h.encode("idna").decode("ascii") if not h.isascii() else h
    except UnicodeError:
        return "bad_host"
    labels = ascii_host.split(".")
    if any(not _LABEL.match(l) for l in labels) or len(ascii_host) > 253:
        return "bad_host"
    if not _TLD.match(labels[-1]):
        return "numeric_or_odd_tld"
    for suf in BLOCKED_SUFFIXES:
        if ascii_host == suf or ascii_host.endswith("." + suf):
            return "internal_suffix"
    return None


def url_problem(url):
    """None when the URL may be fetched or cited, else a reason code: invalid_url, non_http_url, userinfo_in_url,
    non_default_port, non_public_host."""
    if not isinstance(url, str) or not url or url != url.strip() or _CTRL.search(url) or len(url) > 2048:
        return "invalid_url"
    try:
        p = urllib.parse.urlsplit(url)
        host, port = p.hostname, p.port
    except ValueError:
        return "invalid_url"
    scheme = p.scheme.lower()
    if scheme not in ("http", "https"):
        return "non_http_url" if scheme else "invalid_url"
    if "@" in p.netloc or p.username is not None or p.password is not None:
        return "userinfo_in_url"
    if port not in (None, 80, 443):
        return "non_default_port"
    if not host:
        return "invalid_url"
    if host_problem(host):
        return "non_public_host"
    return None
