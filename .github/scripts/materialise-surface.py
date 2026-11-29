#!/usr/bin/env python3
"""Fetch every sitemap URL (and robots/sitemap/llms files) from a locally running build into a
directory laid out the way web-seo-check.py --dir expects (<route>/index.html).

Fails closed (exit 2) when the server serves no sitemap or fewer pages than --min-pages, so a run
that measured nothing can never be green.
Usage: materialise-surface.py --server http://127.0.0.1:3000 --canonical https://smmagent.app --out /tmp/seo-surface
"""
import argparse, pathlib, re, sys, urllib.request, urllib.error


def get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "seo-surface/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--server", required=True)
    ap.add_argument("--canonical", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--min-pages", type=int, default=5)
    a = ap.parse_args()
    out = pathlib.Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    for f in ("robots.txt", "sitemap.xml", "llms.txt"):
        code, body = get(f"{a.server}/{f}")
        if code == 200:
            (out / f).write_bytes(body)
        elif f != "llms.txt":
            print(f"::error::/{f} returned {code}", file=sys.stderr)
            return 2
    locs = re.findall(r"<loc>(.*?)</loc>", (out / "sitemap.xml").read_text())
    canon = a.canonical.rstrip("/")
    n = 0
    for loc in locs:
        if not loc.startswith(canon):
            continue
        path = loc[len(canon):].strip("/")
        code, body = get(f"{a.server}/{path}")
        if code != 200:
            print(f"::error::{loc} served {code} by the build", file=sys.stderr)
            return 1
        dest = out / path / "index.html" if path else out / "index.html"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(body)
        n += 1
    print(f"materialised {n} pages from {len(locs)} sitemap urls")
    if n < a.min_pages:
        print(f"::error::only {n} pages materialised (< {a.min_pages}); the gate would read nothing", file=sys.stderr)
        return 2
    return 0


sys.exit(main())
