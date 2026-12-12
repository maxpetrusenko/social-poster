"""Hero image stage: provider chain, typed adapter results, sidecar writer.

Chain order comes from hero_providers.json (gemini via Antigravity, then GPT via Codex imagegen, then the Claude
route: claude -p writes the brief, post-media/HyperFrames renders the PNG). Every adapter returns a HeroResult
whose status is ok, unavailable (reason: quota, not_installed, not_reachable_from_host, disabled) or error.
Unavailable and error results go to the stage log and the chain moves on. The chain never substitutes one
provider's name for another: the sidecar records the provider that produced the file, and an adapter that
reports a different name than the config entry it ran under is turned into an error.

Standard library only. No paid API keys: adapters run subscription CLIs or local tools with an allowlisted env.
"""
import datetime
import hashlib
import json
import os
import re
import shutil
import struct
import tempfile
import time
import zlib

try:
    from . import model_call, procutil, tools
except ImportError:  # pragma: no cover
    import model_call
    import procutil
    import tools

HERE = os.path.dirname(os.path.abspath(__file__))

OK, UNAVAILABLE, ERROR = "ok", "unavailable", "error"
MIN_ATTEMPT_S = 1.0  # below this much budget an attempt is not started
UNAVAILABLE_REASONS = ("quota", "not_installed", "not_reachable_from_host", "disabled")
AI_DISCLOSURE = "Image made with AI"
CAPTION_MAX = 200  # keep in step with HERO_CAPTION_MAX in scripts/lib/article-package-gate.mjs
HERO_REL_DIR = "assets"
SIDECAR_REL = "assets/hero.json"
BRIEF_REL = "assets/hero-brief.json"
PROVIDER_LABELS = {"gemini_antigravity": "Gemini", "gpt_codex_imagegen": "GPT", "claude_post_media": "Claude and HyperFrames",
                   "dry_run": "dry run placeholder"}


class HeroResult(object):
    """Typed adapter result. For status ok: path, provider, model, route, width, height, c2pa are set."""

    def __init__(self, status, provider, reason=None, detail="", path=None, model=None, route=None, width=None,
                 height=None, c2pa="unknown", seconds=None):
        if status not in (OK, UNAVAILABLE, ERROR):
            raise ValueError("bad hero status %s" % status)
        if status == UNAVAILABLE and reason not in UNAVAILABLE_REASONS:
            raise ValueError("bad unavailable reason %s" % reason)
        self.status, self.provider, self.reason, self.detail = status, provider, reason, detail
        self.path, self.model, self.route = path, model, route
        self.width, self.height, self.c2pa, self.seconds = width, height, c2pa, seconds


def ok(provider, path, model, route, c2pa="unknown", detail=""):
    w, h = image_size(path)
    return HeroResult(OK, provider, path=path, model=model, route=route, width=w, height=h, c2pa=c2pa, detail=detail)


def unavailable(provider, reason, detail=""):
    return HeroResult(UNAVAILABLE, provider, reason=reason, detail=detail)


def error(provider, detail):
    return HeroResult(ERROR, provider, reason="error", detail=detail)


# ---------------------------------------------------------------- image helpers

def image_size(path):
    """(width, height) read from the PNG or JPEG header; (None, None) when it is neither."""
    with open(path, "rb") as fh:
        data = fh.read()
    if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
        return struct.unpack(">II", data[16:24])
    if data[:2] == b"\xff\xd8":
        i = 2
        while i + 9 < len(data):
            if data[i] != 0xFF:
                i += 1
                continue
            marker = data[i + 1]
            if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                i += 2
                continue
            seg = struct.unpack(">H", data[i + 2:i + 4])[0]
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                h, w = struct.unpack(">HH", data[i + 5:i + 9])
                return w, h
            i += 2 + seg
    return None, None


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def has_c2pa(path):
    """True when a C2PA/JUMBF marker is in the file, False when not. Rendered PNGs carry none."""
    with open(path, "rb") as fh:
        data = fh.read()
    return b"c2pa" in data or b"jumb" in data


def write_png(path, width, height, rgb=(240, 236, 226)):
    """Plain solid PNG, stdlib only. Used by the dry run and tests, never as a real hero."""
    row = b"\x00" + bytes(rgb) * width
    raw = row * height

    def chunk(tag, body):
        c = struct.pack(">I", len(body)) + tag + body
        return c + struct.pack(">I", zlib.crc32(tag + body) & 0xFFFFFFFF)
    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))
    with open(path, "wb") as fh:
        fh.write(png)


# ---------------------------------------------------------------- brief and caption

class BriefError(Exception):
    pass


MARKDOWN_CHARS = re.compile(r"[\[\]()*_`<>\\]")


def plain_text(value):
    """One line with no markdown link, emphasis, code or HTML characters (used for alt text and the caption)."""
    return re.sub(r"\s+", " ", MARKDOWN_CHARS.sub(" ", str(value or ""))).strip()


def parse_brief(text):
    """The hero_brief model reply: one JSON object with headline, sub, image_prompt, caption."""
    t = (text or "").strip()
    m = re.match(r"^```[a-zA-Z]*\n(.*)\n```$", t, re.S)
    if m:
        t = m.group(1).strip()
    try:
        data = json.loads(t)
    except ValueError:
        raise BriefError("hero brief is not valid JSON")
    if not isinstance(data, dict):
        raise BriefError("hero brief must be a JSON object")
    out = {}
    for key in ("headline", "image_prompt", "caption"):
        v = str(data.get(key) or "").strip()
        if not v:
            raise BriefError("hero brief lacks %s" % key)
        out[key] = v
    out["sub"] = str(data.get("sub") or "").strip()
    for key in list(out):
        out[key] = out[key].replace("—", ", ").replace("–", ", ")
    for key in ("headline", "caption"):  # these land in markdown (alt text, italic caption): no link or emphasis syntax
        out[key] = plain_text(out[key])
        if not out[key]:
            raise BriefError("hero brief %s is empty after removing markdown characters" % key)
    if len(out["headline"]) > 90:
        raise BriefError("headline is %d chars, limit is 90" % len(out["headline"]))
    return out


TYPESET_PROVIDERS = ("claude_post_media", "dry_run")  # render text on a card; they draw no scene


def final_caption(brief_caption, provider, headline=""):
    """Model caption plus the code-owned AI disclosure naming the provider that really made the file.
    A typeset card is captioned as a title card (the model's scene caption would describe a picture that is
    not there)."""
    if provider in TYPESET_PROVIDERS and headline:
        brief_caption = "Title card for this article: " + headline
    suffix = " %s (%s)." % (AI_DISCLOSURE, PROVIDER_LABELS.get(provider, provider))
    base = re.sub(r"\s+", " ", brief_caption).strip().rstrip(".")
    room = CAPTION_MAX - len(suffix) - 1
    if len(base) > room:
        base = base[:room].rstrip(" ,;:")
    return (base + "." + suffix) if base else suffix.strip()


# ---------------------------------------------------------------- adapters

class Adapter(object):
    name = ""
    model = ""
    route = ""

    """Subclasses define generate(brief, out_dir, deadline_s) -> HeroResult."""

    def __init__(self, cfg):
        self.cfg = cfg


def _run(argv, timeout, env, cwd=None, input_text=None):
    """Run in its own process group; on timeout the whole group is killed (procutil.run_group) and
    procutil.ProcTimeout is raised, so a provider's child processes (chromium, HyperFrames) do not outlive it."""
    return procutil.run_group(argv, timeout, input_text=input_text, env=env, cwd=cwd)


def _base_env(extra=()):
    keep = ("PATH", "HOME", "LANG", "TMPDIR") + tuple(extra)
    return {k: os.environ[k] for k in keep if k in os.environ}


def check_env_names(names):
    """Error text when an allow_env list names a key the other providers may not pass (same rule as model_call)."""
    return model_call.check_allow_env({"allow_env": list(names or ())})


QUOTA_RE = re.compile(r"(quota|usage limit|rate limit|limit reached|exhausted|resets? (at|on|in))", re.I)


class ExecImageAdapter(Adapter):
    """Runs a configured subscription CLI that writes one image file.

    cmd placeholders: {prompt_file}, {out}. With no cmd configured the route cannot be invoked from this host
    (the Gemini route exists only through Orca on the pro machine, so it ships with no cmd)."""

    def __init__(self, cfg, name, model, route, binary=None):
        Adapter.__init__(self, cfg)
        self.name, self.model, self.route, self.binary = name, model, route, binary

    def generate(self, brief, out_dir, deadline_s):
        cmd = self.cfg.get("cmd")
        if not cmd:
            return unavailable(self.name, "not_reachable_from_host",
                               "no command for this route on the pipeline host (%s)" % self.cfg.get("note", self.route))
        exe = cmd[0]
        if not tools.which(exe):
            return unavailable(self.name, "not_installed", "%s not found (config, PATH or fallback dirs)" % exe)
        os.makedirs(out_dir, exist_ok=True)
        out = os.path.join(out_dir, "hero-raw.png")
        # a file left by an earlier or crashed attempt must never be taken for this attempt's output
        try:
            if os.path.islink(out) or os.path.isfile(out):
                os.unlink(out)
            elif os.path.lexists(out):
                return error(self.name, "%s exists and is not a file; refusing to run" % out)
        except OSError as ex:
            return error(self.name, "cannot clear the stale output %s: %s" % (out, ex))
        pf = os.path.join(out_dir, "hero-prompt.txt")
        with open(pf, "w") as fh:
            fh.write(brief["image_prompt"])
        argv = [a.replace("{prompt_file}", pf).replace("{out}", out) for a in cmd]
        bad = check_env_names(self.cfg.get("allow_env"))
        if bad:
            return error(self.name, bad)
        try:
            rc, so, se = _run(argv, deadline_s, _base_env(self.cfg.get("allow_env", ())))
        except procutil.ProcTimeout:
            return error(self.name, "timeout after %.0fs" % deadline_s)
        tail = (se or "")[-400:] + (so or "")[-200:] if rc else ""
        if rc != 0:
            if QUOTA_RE.search(tail):
                return unavailable(self.name, "quota", tail.strip()[-200:])
            return error(self.name, "exit %s: %s" % (rc, tail.strip()[-200:]))
        if os.path.islink(out) or not os.path.isfile(out) or image_size(out) == (None, None):
            return error(self.name, "command exited 0 but wrote no readable PNG or JPEG")
        return ok(self.name, out, self.model, self.route, c2pa=has_c2pa(out))


POST_MEDIA_ATTEMPTS = 2
POST_MEDIA_FIRST_CAP_S = 120.0


class ClaudePostMediaAdapter(Adapter):
    """claude -p wrote the brief (hero_brief stage); post-media renders the 1600x900 PNG still from it."""
    name = "claude_post_media"
    model = "claude (brief) + hyperframes (render)"
    route = "claude -p brief, post-media stills still-wide"

    def generate(self, brief, out_dir, deadline_s):
        pm = tools.which("post-media")
        if not pm:
            return unavailable(self.name, "not_installed",
                               "post-media not found: set a candidate in tools.json or --tools-config (a skill dir, bin/post-media.mjs)")
        home = tempfile.mkdtemp(prefix="hero-pm-")
        try:
            slug = "hero-" + hashlib.sha256(brief["headline"].encode()).hexdigest()[:8]
            proj = os.path.join(home, slug)
            os.makedirs(proj)
            post = {"hook": brief["headline"], "hookSub": brief.get("sub") or None,
                    "beats": [{"text": brief["headline"], "sub": brief.get("sub") or None}],
                    "end": {"name": "Max Petrusenko", "url": "medium.com/@maxpetrusenko"},
                    "still": {"headline": brief["headline"], "footer": brief.get("footer") or "medium.com/@maxpetrusenko"},
                    "formats": ["1600x900"]}
            post = json.loads(json.dumps(post), object_pairs_hook=lambda p: {k: v for k, v in p if v is not None})
            with open(os.path.join(proj, "post.json"), "w") as fh:
                json.dump(post, fh, indent=2)
            env = _base_env(("POST_MEDIA_HOME",))
            env["POST_MEDIA_HOME"] = home
            # A render takes about 5 s. On a loaded host one run hung for 185 s and then failed ("snapshot failed for still-wide") while
            # the next one took 5 s, so a failed or timed-out render is tried once more, with the budget that is left.
            made = os.path.join(proj, "stills", "%s-1600x900.png" % slug)
            t0, failure = time.monotonic(), error(self.name, "post-media: no time left for an attempt")
            for attempt in range(POST_MEDIA_ATTEMPTS):
                left = deadline_s - (time.monotonic() - t0)
                if left <= 1.0:
                    break
                cap = left if attempt == POST_MEDIA_ATTEMPTS - 1 else max(5.0, min(left / 2.0, POST_MEDIA_FIRST_CAP_S))
                try:
                    os.remove(made)  # a still left by an earlier (hung) attempt must never stand for this one
                except FileNotFoundError:
                    pass
                started_ns = time.time_ns()
                try:
                    rc, so, se = _run(tools.argv_for(pm, ["stills", slug, "--formats", "still-wide"]), cap, env)
                except procutil.ProcTimeout:
                    failure = error(self.name, "post-media timeout after %.0fs (attempt %d)" % (cap, attempt + 1))
                    continue
                if rc != 0:
                    failure = error(self.name, "post-media exit %s (attempt %d): %s" % (rc, attempt + 1, (se or so)[-300:].strip()))
                    continue
                try:
                    fresh = os.path.isfile(made) and os.stat(made).st_mtime_ns >= started_ns
                except OSError:
                    fresh = False
                if not fresh:
                    failure = error(self.name, "post-media wrote no still at the expected path (attempt %d)" % (attempt + 1))
                    continue
                failure = None
                break
            if failure is not None:
                return failure
            os.makedirs(out_dir, exist_ok=True)
            dest = os.path.join(out_dir, "hero-raw.png")
            shutil.copyfile(made, dest)
            return ok(self.name, dest, self.model, self.route, c2pa=False,
                      detail="typographic card from the brief headline; no generative image model")
        finally:
            shutil.rmtree(home, ignore_errors=True)


def build_adapters(cfg):
    """Adapters in config order. Config-disabled entries still appear so the chain logs why they were skipped."""
    out = []
    for entry in cfg["providers"]:
        kind = entry["adapter"]
        if kind == "gemini_antigravity":
            a = ExecImageAdapter(entry, entry["name"], "gemini image (Antigravity)", "antigravity via Orca on pro")
        elif kind == "gpt_codex_imagegen":
            a = ExecImageAdapter(entry, entry["name"], "gpt image (Codex imagegen)", "codex cli imagegen")
        elif kind == "claude_post_media":
            a = ClaudePostMediaAdapter(entry)
        else:
            raise ValueError("unknown hero adapter %s" % kind)
        a.name = entry["name"]
        out.append((entry, a))
    return out


def load_config(path=None):
    with open(path or os.path.join(HERE, "hero_providers.json")) as fh:
        cfg = json.load(fh)
    names = [p["name"] for p in cfg["providers"]]
    if len(set(names)) != len(names):
        raise ValueError("duplicate hero provider names")
    for p in cfg["providers"]:
        if not p.get("enabled", True) and not (p.get("disabled_reason") and p.get("reenable_after")):
            raise ValueError("disabled provider %s needs disabled_reason and reenable_after" % p["name"])
        bad = check_env_names(p.get("allow_env"))
        if bad:
            raise ValueError("hero provider %s: %s" % (p["name"], bad))
    return cfg


# ---------------------------------------------------------------- chain

def run_chain(cfg, brief, out_dir, deadline_s, adapters=None, on_attempt=None):
    """Try providers in config order within ONE shared budget of deadline_s seconds. Returns (result or None, attempts).

    Each adapter gets the time that is left, never a fresh full deadline. When nothing is left the remaining enabled
    providers are recorded as error (deadline) without being started, so the chain cannot run past the stage.

    attempts: one dict per provider tried (provider, status, reason, detail). The winning result carries the
    provider name of the adapter that produced the file; a mismatch with the config entry is an error."""
    attempts = []
    pairs = adapters if adapters is not None else build_adapters(cfg)
    end = time.monotonic() + deadline_s
    for entry, adapter in pairs:
        t0 = time.monotonic()
        left = end - t0
        if not entry.get("enabled", True):
            res = unavailable(entry["name"], "disabled", "%s; re-enable after %s" % (
                entry.get("disabled_reason"), entry.get("reenable_after")))
        elif left <= MIN_ATTEMPT_S:
            res = error(entry["name"], "deadline: %.1fs left of the %.0fs hero budget, provider not started" % (max(left, 0.0), deadline_s))
        else:
            try:
                res = adapter.generate(brief, out_dir, left)
            except Exception as ex:  # an adapter bug must not stop the chain
                res = error(entry["name"], "adapter raised %s" % ex)
            if res.status == OK and res.provider != entry["name"]:
                res = error(entry["name"], "adapter reported provider %s under config entry %s" % (res.provider, entry["name"]))
        rec = {"provider": entry["name"], "status": res.status, "reason": res.reason, "detail": res.detail,
               "seconds": round(time.monotonic() - t0, 3)}
        attempts.append(rec)
        if on_attempt:
            on_attempt(rec)
        if res.status == OK:
            return res, attempts
    return None, attempts


class PreparedHero(object):
    """A hero ready to be moved into place: temp files plus the sidecar dict (its `file` is the final relative path)."""

    def __init__(self, side, tmp_image, tmp_sidecar, final_image, final_sidecar):
        self.side, self.tmp_image, self.tmp_sidecar = side, tmp_image, tmp_sidecar
        self.final_image, self.final_sidecar = final_image, final_sidecar


def prepare_hero(pkg, res, brief, stage_dir, rights_basis=None, now=None):
    """Build the image copy and the sidecar as temp files in stage_dir (inside the package, same filesystem) and
    touch nothing under assets/hero.*. commit_hero moves them into place."""
    with open(res.path, "rb") as fh:
        ext = ".jpg" if fh.read(2) == b"\xff\xd8" else ".png"
    rel = "%s/hero%s" % (HERO_REL_DIR, ext)
    os.makedirs(stage_dir, exist_ok=True)
    tmp_image = os.path.join(stage_dir, "stage-hero" + ext)
    shutil.copyfile(res.path, tmp_image)
    w, h = image_size(tmp_image)
    side = {
        "file": rel,
        "provider": res.provider,
        "model": res.model,
        "route": res.route,
        "prompt": brief["image_prompt"] if res.provider not in TYPESET_PROVIDERS else
        "typeset card, no image model: %s | %s" % (brief["headline"], brief.get("sub") or ""),
        "headline": brief["headline"],
        "created_at": (now or datetime.datetime.now(datetime.timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "sha256": sha256_file(tmp_image),
        "width": w,
        "height": h,
        "caption": final_caption(brief["caption"], res.provider, brief["headline"]),
        "ai_generated": True,
        "rights_basis": rights_basis or "ai_generated_by_author_subscription_account",
        "c2pa": res.c2pa,
    }
    tmp_sidecar = os.path.join(stage_dir, "stage-hero.json")
    with open(tmp_sidecar, "w") as fh:
        json.dump(side, fh, indent=2)
        fh.write("\n")
    return PreparedHero(side, tmp_image, tmp_sidecar, os.path.join(pkg, rel), os.path.join(pkg, SIDECAR_REL))


def commit_hero(prep):
    """Atomic renames (os.replace) of the prepared image and sidecar into assets/. Image first, sidecar last."""
    os.makedirs(os.path.dirname(prep.final_image), exist_ok=True)
    os.replace(prep.tmp_image, prep.final_image)
    os.replace(prep.tmp_sidecar, prep.final_sidecar)
    return prep.side


def write_hero(pkg, res, brief, rights_basis=None, now=None):
    """prepare + commit in one step. Returns the sidecar dict."""
    stage_dir = tempfile.mkdtemp(prefix=".hero-stage-", dir=os.path.join(pkg, HERO_REL_DIR) if os.path.isdir(os.path.join(pkg, HERO_REL_DIR)) else None)
    try:
        return commit_hero(prepare_hero(pkg, res, brief, stage_dir, rights_basis, now))
    finally:
        shutil.rmtree(stage_dir, ignore_errors=True)


# ---------------------------------------------------------------- article insertion

def strip_hero(markdown):
    """The article without its hero block (image line for assets/hero.* plus the italic caption after it)."""
    lines = markdown.split("\n")
    cleaned, i = [], 0
    while i < len(lines):
        if re.match(r"^!\[[^\]]*\]\(assets/hero\.(png|jpg)\)\s*$", lines[i].strip()):
            i += 1
            while i < len(lines) and not lines[i].strip():
                i += 1
            # only our own caption goes: an italic author note under a hero image is not ours to delete
            if i < len(lines) and lines[i].strip().startswith("*") and lines[i].strip().endswith("*") \
                    and AI_DISCLOSURE in lines[i]:
                i += 1
            while i < len(lines) and not lines[i].strip() and cleaned and not cleaned[-1].strip():
                i += 1
            continue
        cleaned.append(lines[i])
        i += 1
    return "\n".join(cleaned)


def insert_hero(markdown, side, alt=None):
    """Put the image and its caption under the title (and subtitle). Replaces an earlier hero block."""
    img = "![%s](%s)" % (plain_text(alt or side["headline"]), side["file"])
    cap = "*%s*" % side["caption"]
    lines = strip_hero(markdown).split("\n")
    at = 0
    for idx, ln in enumerate(lines):
        if re.match(r"^#{1,2}\s", ln):  # V6 articles open with "## Title" then "### Subtitle"
            at = idx + 1
            j = at
            while j < len(lines) and not lines[j].strip():
                j += 1
            if j < len(lines) and re.match(r"^#{2,3}\s", lines[j]):
                at = j + 1
            break
    block = ["", img, "", cap]
    new = lines[:at] + block + ([""] if at < len(lines) and lines[at].strip() else []) + lines[at:]
    return "\n".join(new)


# ---------------------------------------------------------------- binding

HERO_FILE_RE = re.compile(r"^assets/[A-Za-z0-9._-]+\.(png|jpe?g)$", re.I)


def _plain_file(pkg, rel):
    """Bytes of pkg/rel when it is a regular file inside pkg/assets, not a symlink; None otherwise."""
    assets = os.path.join(pkg, "assets")
    path = os.path.join(pkg, rel)
    try:
        if os.path.islink(assets) or os.path.islink(path) or not os.path.isfile(path):
            return None
        real_assets = os.path.realpath(assets)
        if not os.path.realpath(path).startswith(real_assets + os.sep):
            return None
        with open(path, "rb") as fh:
            return fh.read()
    except OSError:
        return None


def hero_binding(pkg):
    """What the hero gate vouches for: sha256 of the sidecar bytes and of the image bytes it names.
    None when there is no sidecar, or the sidecar or image is unreadable, a symlink or outside assets/."""
    raw = _plain_file(pkg, SIDECAR_REL)
    if raw is None:
        return None
    try:
        side = json.loads(raw.decode("utf-8"))
        rel = side["file"]
    except (ValueError, KeyError, TypeError, UnicodeDecodeError):
        return None
    if not isinstance(rel, str) or not HERO_FILE_RE.match(rel) or ".." in rel:
        return None
    img = _plain_file(pkg, rel)
    if img is None:
        return None
    return {"image_file": rel, "image_sha256": hashlib.sha256(img).hexdigest(),
            "sidecar_sha256": hashlib.sha256(raw).hexdigest()}


def hero_present(pkg):
    """True when the package holds a hero sidecar or an assets/hero.* image (even a symlink): a hero must be gated."""
    assets = os.path.join(pkg, "assets")
    if os.path.lexists(os.path.join(pkg, SIDECAR_REL)):
        return True
    try:
        return any(re.match(r"^hero\.(png|jpe?g)$", n, re.I) for n in os.listdir(assets))
    except OSError:
        return False
