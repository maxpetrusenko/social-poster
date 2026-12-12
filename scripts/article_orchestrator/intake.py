"""Intake stage: transcript and video metadata for the picked video, then a deterministic gate. No model runs here.

The fetch reuses what the weekly Hermes cron already uses (yt-dlp captions, the medium-article-from-source skill's
vtt2md.py); this module only runs them with a deadline, in their own process group, with an allowlisted env, and checks
what came back. An already captured package of the same video id is located first (read-only) and copied.

Gate (evals/intake-gate.json): transcript exists, minimum words, words per second of video, English, video id equals
the pick's. Its result is bound to the sha256 of the transcript and metadata files; the runner refuses every model call
unless the newest intake row carries bindings that equal the files on disk now.

Standard library only, Python 3.9.
"""
import datetime
import hashlib
import json
import logging
import os
import re
import shutil
import sys
import tempfile

try:
    from . import procutil, tools
except ImportError:  # pragma: no cover
    import procutil
    import tools

HERE = os.path.dirname(os.path.abspath(__file__))
TRANSCRIPT_REL = "sources/youtube/transcript.md"
METADATA_REL = "sources/youtube/metadata.json"
GATE_REL = "evals/intake-gate.json"
PICK_REL = "sources/pick.json"
WORK_REL = "sources/.intake-work"
VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}\Z")  # \Z: "$" would also accept a trailing newline
ENV_KEEP = ("PATH", "HOME", "LANG", "TMPDIR")
STOPWORDS = frozenset("the of and to a in is that it for on was with as are this be at by have from or not but they you we "
                      "he she his her their our an so if what when which who how about there been will would can just "
                      "than then them into more some like out up one all had has were do does did its i my your".split())
HEADER_ID_RE = re.compile(r"^\s*(?:youtube\s*id|video\s*id|videoid)\s*:\s*([A-Za-z0-9_-]{11})\s*$", re.I | re.M)
HEADER_URL_RE = re.compile(r"^\s*(?:source\s*url|url)\s*:\s*(\S+)\s*$", re.I | re.M)
WATCH_ID_RE = re.compile(r"(?:[?&]v=|youtu\.be/|/shorts/|/embed/)([A-Za-z0-9_-]{11})")


class IntakeError(Exception):
    """A typed intake failure: reason is the machine-readable code (no_pick, fetch_failed, ...)."""

    def __init__(self, reason, detail=""):
        Exception.__init__(self, "%s: %s" % (reason, detail) if detail else reason)
        self.reason, self.detail = reason, detail


def load_config(path=None):
    with open(path or os.path.join(HERE, "intake_config.json")) as fh:
        cfg = json.load(fh)
    lo, hi = cfg["words_per_second_range"]
    if not (0 < lo < hi) or cfg["min_transcript_words"] < 1 or not cfg["languages"]:
        raise ValueError("bad intake config")
    return cfg


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _first_existing(cands, which=True):
    for c in cands or []:
        p = os.path.expanduser(c)
        if os.path.isabs(p):
            if os.path.isfile(p):
                return p
        elif which and tools.which(p):
            return tools.which(p)
    return None


def _env():
    return {k: os.environ[k] for k in ENV_KEEP if k in os.environ}


def _write_atomic(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------- pick and metadata

def read_pick(pkg):
    try:
        with open(os.path.join(pkg, PICK_REL)) as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        raise IntakeError("no_pick", "%s missing or not JSON" % PICK_REL)
    vid = data.get("videoId") if isinstance(data, dict) else None
    if not isinstance(vid, str) or not VIDEO_ID_RE.match(vid):
        raise IntakeError("no_pick", "pick.json has no valid 11 character videoId")
    return vid


def normalize_metadata(raw, video_id):
    """One metadata shape for both sources of it: a yt-dlp info.json and the captured package's metadata.json."""
    def pick(*keys):
        for k in keys:
            v = raw.get(k)
            if v not in (None, ""):
                return v
        return None
    url = pick("webpage_url", "sourceUrl", "source_url")
    return {
        "id": pick("id", "selectedId", "youtube_id") or "",
        "title": pick("title") or "",
        "channel": pick("channel", "uploader", "author") or "",
        "upload_date": pick("upload_date", "publishedDate") or "",
        "duration": pick("duration", "videoDurationSeconds"),
        "language": pick("language", "primaryCaptionLanguage") or "",
        "webpage_url": url or "https://www.youtube.com/watch?v=%s" % video_id,
        "description": pick("description") or "",
        "caption_type": pick("primaryCaptionType") or "",
    }


# ---------------------------------------------------------------- locate (read-only) and fetch

log = logging.getLogger(__name__)
LOCATE_SKIPPED = []  # malformed packages the last locate() calls skipped, with the reason


def locate(video_id, roots):
    """(transcript text, metadata dict, package path) from an existing article package of this video id, or None.
    A package matches by the video id in its metadata (exact, case-sensitive), never by its directory name: a slug can
    carry a lowercased or damaged copy of the id (youtube-top-001-percent-playbook-fymftftn-g holds another id than its
    suffix says). Read-only: nothing under the root is opened for writing."""
    for root in roots or []:
        root = os.path.expanduser(root)
        try:
            names = sorted(os.listdir(root))
        except OSError:
            continue
        for n in names:
            base = os.path.join(root, n)
            if not os.path.isdir(base):
                continue
            for tdir, mrel in (("sources/youtube", "sources/youtube/metadata.json"),
                               ("sources/supplied-video/youtube", "sources/supplied-video/metadata.json")):
                tp, mp = os.path.join(base, tdir, "transcript.md"), os.path.join(base, mrel)
                if not (os.path.isfile(tp) and os.path.isfile(mp)):
                    continue
                try:
                    with open(mp) as fh:
                        raw = json.load(fh)
                    if not isinstance(raw, dict):
                        raise ValueError("metadata.json is %s, not an object" % type(raw).__name__)
                    meta = normalize_metadata(raw, video_id)
                    with open(tp) as fh:
                        text = fh.read()
                except (OSError, ValueError, AttributeError, TypeError, KeyError) as ex:
                    LOCATE_SKIPPED.append({"package": base, "reason": "%s: %s" % (type(ex).__name__, str(ex)[:120])})
                    log.warning("intake locate: skipped malformed package %s (%s)", base, ex)
                    continue
                if meta["id"] == video_id and text.strip():
                    return text, meta, base
    return None


def fetch(video_id, cfg, deadline_s, work_dir, run=None):
    """yt-dlp captions + info.json, then vtt2md.py. Returns (transcript text, metadata dict). Raises IntakeError."""
    run = run or procutil.run_group
    if not isinstance(video_id, str) or not VIDEO_ID_RE.match(video_id):  # before any command line is built
        raise IntakeError("no_pick", "video id %r does not match %s" % (str(video_id)[:20], VIDEO_ID_RE.pattern))
    yt = _first_existing(cfg.get("yt_dlp_candidates"))
    v2m = _first_existing(cfg.get("vtt2md_candidates"), which=False)
    if not yt:
        raise IntakeError("yt_dlp_not_installed", "none of %s" % cfg.get("yt_dlp_candidates"))
    if not v2m:
        raise IntakeError("vtt2md_not_found", "none of %s" % cfg.get("vtt2md_candidates"))
    os.makedirs(work_dir, exist_ok=True)
    url = "https://www.youtube.com/watch?v=%s" % video_id
    argv = [yt, "--skip-download", "--no-playlist", "--write-subs", "--write-auto-subs", "--sub-langs", "en",
            "--sub-format", "vtt", "--write-info-json", "-o", os.path.join(work_dir, "%(id)s"), "--", url]
    try:
        rc, out, err = run(argv, min(deadline_s, cfg["fetch_timeout_s"]), env=_env())
    except procutil.ProcTimeout:
        raise IntakeError("fetch_timeout", "yt-dlp did not finish in %.0fs" % min(deadline_s, cfg["fetch_timeout_s"]))
    if rc != 0:
        raise IntakeError("fetch_failed", "yt-dlp exit %s: %s" % (rc, (err or out or "")[-200:].strip()))
    info_path = os.path.join(work_dir, video_id + ".info.json")
    vtts = [n for n in sorted(os.listdir(work_dir)) if n.startswith(video_id + ".en") and n.endswith(".vtt")]
    if not os.path.isfile(info_path):
        raise IntakeError("fetch_failed", "yt-dlp wrote no info.json")
    if not vtts:
        raise IntakeError("no_captions", "yt-dlp wrote no English caption file for %s" % video_id)
    with open(info_path) as fh:
        meta = normalize_metadata(json.load(fh), video_id)
    if not meta["language"]:
        meta["language"] = "en"  # an English track was requested and found
    out_md = os.path.join(work_dir, "transcript.md")
    argv = [sys.executable, v2m, os.path.join(work_dir, vtts[0]), out_md, "--title=" + meta["title"],
            "--url=" + meta["webpage_url"], "--id=" + video_id]
    try:
        rc, out, err = run(argv, 60, env=_env())
    except procutil.ProcTimeout:
        raise IntakeError("convert_timeout", "vtt2md.py did not finish")
    if rc != 0 or not os.path.isfile(out_md):
        raise IntakeError("convert_failed", "vtt2md.py exit %s: %s" % (rc, (err or out or "")[-200:].strip()))
    with open(out_md) as fh:
        return fh.read(), meta


# ---------------------------------------------------------------- gate

def words_of(text):
    return re.findall(r"[A-Za-z0-9'’]+", text)


def stopword_ratio(text):
    ws = [w.lower() for w in words_of(text)]
    return (sum(1 for w in ws if w in STOPWORDS) / float(len(ws))) if ws else 0.0


def _check(cid, ok, detail):
    return {"id": cid, "ok": bool(ok), "detail": detail}


def gate(pkg, cfg, pick_id):
    """The intake gate on the files in the package. Returns the report dict (not yet written)."""
    checks = []
    tp, mp = os.path.join(pkg, TRANSCRIPT_REL), os.path.join(pkg, METADATA_REL)
    text, meta = "", {}
    have_t = os.path.isfile(tp) and not os.path.islink(tp)
    have_m = os.path.isfile(mp) and not os.path.islink(mp)
    if have_t:
        with open(tp, errors="replace") as fh:
            text = fh.read()
    if have_m:
        try:
            with open(mp) as fh:
                meta = json.load(fh)
            if not isinstance(meta, dict):
                meta, have_m = {}, False
        except (OSError, ValueError):
            meta, have_m = {}, False
    checks.append(_check("transcript_exists", have_t and bool(text.strip()), TRANSCRIPT_REL))
    checks.append(_check("metadata_exists", have_m and bool(meta.get("title")), METADATA_REL))
    words = len(words_of(text))
    checks.append(_check("transcript_min_length", words >= cfg["min_transcript_words"],
                         "%d words, minimum %d" % (words, cfg["min_transcript_words"])))
    dur = meta.get("duration")
    lo, hi = cfg["words_per_second_range"]
    if isinstance(dur, (int, float)) and not isinstance(dur, bool) and dur > 0:
        wps = words / float(dur)
        checks.append(_check("transcript_matches_duration", lo <= wps <= hi,
                             "%.2f words per second over %ds, accepted %.1f to %.1f" % (wps, dur, lo, hi)))
    else:
        checks.append(_check("transcript_matches_duration", False, "metadata has no positive duration"))
    lang = str(meta.get("language") or "").strip().lower()
    ratio = stopword_ratio(text)
    detected_ok = ratio >= cfg["min_english_stopword_ratio"]
    meta_ok = any(lang == p or lang.startswith(p + "-") or lang.startswith(p + "_") for p in cfg["languages"])
    # a metadata language that is present must be accepted AND the transcript must read as English; a metadata language that
    # is missing (older packages never recorded one) is accepted only when the detected-language check passes its threshold
    if lang:
        lang_ok, accepted_by = meta_ok and detected_ok, ("metadata_and_detected" if meta_ok and detected_ok else "rejected")
    else:
        lang_ok, accepted_by = detected_ok, ("detected_only" if detected_ok else "rejected")
    language = {"metadata": lang, "detected_english_ratio": round(ratio, 4), "threshold": cfg["min_english_stopword_ratio"],
                "accepted_by": accepted_by}
    checks.append(_check("language", lang_ok, "metadata language %r, English function-word ratio %.2f (minimum %.2f), accepted by %s"
                         % (lang, ratio, cfg["min_english_stopword_ratio"], accepted_by)))
    ids = {"pick": pick_id, "metadata": meta.get("id")}
    m = HEADER_ID_RE.search(text[:2000])
    if m:
        ids["transcript_header"] = m.group(1)
    mu = HEADER_URL_RE.search(text[:2000])
    if mu and WATCH_ID_RE.search(mu.group(1)):
        ids["transcript_url"] = WATCH_ID_RE.search(mu.group(1)).group(1)
    mw = WATCH_ID_RE.search(str(meta.get("webpage_url") or ""))
    if mw:
        ids["metadata_url"] = mw.group(1)
    mismatched = sorted(k for k, v in ids.items() if v != pick_id)
    # metadata id must exist and equal the pick; any id the transcript header or either URL carries must equal it too
    checks.append(_check("video_id_matches_pick", not mismatched,
                         "pick %s; %s" % (pick_id, ("mismatch in " + ", ".join(mismatched)) if mismatched else
                                          ", ".join("%s=%s" % (k, v) for k, v in sorted(ids.items())))))
    failed = [c["id"] for c in checks if not c["ok"]]
    return {"phase": "intake", "ok": not failed, "videoId": pick_id, "failed": failed, "checks": checks,
            "transcriptWords": words, "language": language,
            "transcriptSha256": sha256_file(tp) if have_t else "", "metadataSha256": sha256_file(mp) if have_m else "",
            "checkedAt": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}


def write_gate(pkg, report):
    _write_atomic(os.path.join(pkg, GATE_REL), json.dumps(report, indent=2) + "\n")


def binding(pkg):
    """What the intake gate vouches for, from the bytes on disk now. None when either file is missing."""
    tp, mp = os.path.join(pkg, TRANSCRIPT_REL), os.path.join(pkg, METADATA_REL)
    try:
        if os.path.islink(tp) or os.path.islink(mp) or not (os.path.isfile(tp) and os.path.isfile(mp)):
            return None
        return {"transcript_sha256": sha256_file(tp), "metadata_sha256": sha256_file(mp)}
    except OSError:
        return None


# ---------------------------------------------------------------- stage

def run_intake(pkg, cfg, deadline_s, run=None):
    """Locate or fetch, write the two files (temp then rename), run and write the gate. Returns
    {"ok", "reason", "source": located|fetched, "report", "binding"}; never raises for a typed failure."""
    try:
        vid = read_pick(pkg)
    except IntakeError as ex:
        return {"ok": False, "reason": ex.reason + ": " + ex.detail}
    source, found = "located", locate(vid, cfg.get("locate_roots"))
    work = os.path.join(pkg, WORK_REL)
    try:
        if found:
            text, meta, where = found
            source = "located:" + where
        else:
            if os.path.lexists(work):
                shutil.rmtree(work)
            text, meta = fetch(vid, cfg, deadline_s, work, run=run)
            source = "fetched:yt-dlp"
    except IntakeError as ex:
        return {"ok": False, "reason": ex.reason + (": " + ex.detail if ex.detail else "")}
    finally:
        shutil.rmtree(work, ignore_errors=True)
    meta["intake_source"] = source
    _write_atomic(os.path.join(pkg, TRANSCRIPT_REL), text)
    _write_atomic(os.path.join(pkg, METADATA_REL), json.dumps(meta, indent=2) + "\n")
    report = gate(pkg, cfg, vid)
    write_gate(pkg, report)
    if not report["ok"]:
        return {"ok": False, "reason": "intake_gate_failed: " + ", ".join(report["failed"]), "report": report}
    return {"ok": True, "source": source, "report": report, "binding": binding(pkg)}
