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
# Explicit lists: nothing here depends on how `ipaddress.is_global` and friends behave in a given Python version (they differ
# between 3.9 and 3.13 for 6to4, site-local and several documentation ranges).
V4_DENY = tuple(ipaddress.ip_network(n) for n in (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12", "192.0.0.0/24", "192.0.2.0/24",
    "192.88.99.0/24", "192.168.0.0/16", "198.18.0.0/15", "198.51.100.0/24", "203.0.113.0/24", "224.0.0.0/4", "240.0.0.0/4"))
V6_DENY = tuple(ipaddress.ip_network(n) for n in (
    "::/128", "::1/128", "fe80::/10", "fec0::/10", "fc00::/7", "ff00::/8", "2001:db8::/32", "3fff::/20", "100::/64",
    "2001::/23", "2001:db8::/32", "5f00::/16"))
V6_GLOBAL = ipaddress.ip_network("2000::/3")
NET_6TO4 = ipaddress.ip_network("2002::/16")
NET_TEREDO = ipaddress.ip_network("2001::/32")
NET_MAPPED = ipaddress.ip_network("::ffff:0:0/96")
NET_COMPAT = ipaddress.ip_network("::/96")
NET_NAT64 = ipaddress.ip_network("64:ff9b::/96")
NET_NAT64_LOCAL = ipaddress.ip_network("64:ff9b:1::/48")


def _v4(n):
    return ipaddress.IPv4Address(n & 0xFFFFFFFF)


def ip_is_public(ip):
    """True only for a globally routable address. IPv6 forms that embed an IPv4 address are decoded and the IPv4 rule applies
    to the embedded address(es): IPv4-mapped ::ffff:0:0/96, IPv4-compatible ::/96, NAT64 64:ff9b::/96, 6to4 2002::/16 (the
    address after the prefix) and Teredo 2001::/32 (the server and the obfuscated client address); the local-use NAT64
    prefix 64:ff9b:1::/48 is refused. Every other IPv6 address must be in 2000::/3 and outside the explicit deny list
    (loopback, unspecified, link-local, site-local, unique-local, multicast, documentation, discard, protocol assignments).
    IPv4: the explicit deny list (private, loopback, link-local, CGNAT, reserved, documentation, benchmarking, multicast)."""
    if isinstance(ip, str):
        ip = ipaddress.ip_address(ip.split("%")[0])
    if ip.version == 4:
        return not any(ip in n for n in V4_DENY)
    n = int(ip)
    if ip in NET_MAPPED or ip in NET_NAT64:
        return ip_is_public(_v4(n))
    if ip in NET_6TO4:
        return ip_is_public(_v4(n >> 80))
    if ip in NET_TEREDO:
        return ip_is_public(_v4(n >> 64)) and ip_is_public(_v4(~n))
    if ip in NET_NAT64_LOCAL:
        return False
    if ip in NET_COMPAT:
        return False  # ::/96 holds :: and ::1 and the deprecated IPv4-compatible form: never a public host
    return ip in V6_GLOBAL and not any(ip in d for d in V6_DENY)


_LABEL = re.compile(r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)$")
_TLD = re.compile(r"^(?:[a-z][a-z0-9-]*[a-z0-9]|xn--[a-z0-9-]+)$")
_CTRL = re.compile(r"[\x00-\x20\x7f\\]")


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
