#!/usr/bin/env python3
"""stage-report: per-stage minutes and tokens for one personal Medium article run.

Joins package file mtimes (stage boundaries), the Hermes state.db (cron session,
subagent sessions) and claude -p review transcripts (jsonl) into stage-times.json
plus a markdown table. Read-only on every input. Python 3 stdlib only.

  stage-report.py PKG_DIR --state-db PATH --claude-projects DIR [--session ID]
                  [--out-dir DIR] [--markers FILE]

If PKG_DIR/evals/stage-log.jsonl exists (written by scripts/article_orchestrator) it is the first source for
stage times and tokens (token_source: stage_log) and --state-db / --claude-projects are not needed.

Exit 0 ok, 2 missing stage marker (lists each stage and the patterns tried),
3 session not found or ambiguous, 4 bad input path.
Unknown values are null and carry a reason; nothing is guessed silently.
"""
import argparse
import calendar
import glob
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_MARKERS = os.path.join(HERE, "stage-report.markers.json")
SESSION_COLS = ("id, parent_session_id, source, model, started_at, ended_at, input_tokens, "
                "output_tokens, cache_read_tokens, cache_write_tokens, reasoning_tokens, "
                "api_call_count, tool_call_count, estimated_cost_usd, cost_status")
AMBIGUITY_RATIO = 0.8


class StageReportError(Exception):
    exit_code = 1


class MissingMarker(StageReportError):
    exit_code = 2

    def __init__(self, missing):
        self.missing = missing
        lines = ["missing stage boundary markers:"]
        for stage_id, which, tried in missing:
            lines.append("  stage %s (%s): tried %s" % (stage_id, which, json.dumps(tried)))
        super().__init__("\n".join(lines))


class SessionNotFound(StageReportError):
    exit_code = 3


class BadInput(StageReportError):
    exit_code = 4


# ---------- time helpers ----------

def iso(ts):
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


_ISO_RE = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d+)?(Z|[+-]\d\d:?\d\d)?$")


def parse_iso(text):
    """Epoch seconds from an ISO timestamp; Z, +hh:mm offsets and fractions are honored. Bad input raises StageReportError."""
    m = _ISO_RE.match(text or "")
    if not m:
        raise BadInput("unparseable timestamp %r" % (text,))
    base = calendar.timegm(time.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S")) + (float(m.group(2)) if m.group(2) else 0.0)
    off = m.group(3)
    if off and off != "Z":
        sign = 1 if off[0] == "+" else -1
        digits = off[1:].replace(":", "")
        base -= sign * (int(digits[:2]) * 3600 + int(digits[2:]) * 60)
    return base


def nsum(values):
    """Sum that stays null when any term is unknown (never treats NULL as 0)."""
    total = 0
    for v in values:
        if v is None:
            return None
        total += v
    return total


def nadd(a, b):
    return nsum([a, b])


# ---------- markers ----------

def load_ambiguity(path):
    """Ambiguity ratio for child and jsonl attribution, declared in the markers file (default 0.8)."""
    with open(path) as fh:
        return float(json.load(fh).get("ambiguity_ratio", AMBIGUITY_RATIO))


def load_stages(path):
    with open(path) as fh:
        stages = json.load(fh)["stages"]
    if not stages:
        raise StageReportError("marker table %s has no stages" % path)
    return stages


def resolve_marker(spec, pkg_dir, ctx):
    """Return (timestamp, matched_description, tried) for a marker spec; timestamp None when unresolved."""
    tried = []
    for gi, group in enumerate(spec["first_of"]):
        stamps = []
        for pattern in group:
            tried.append(pattern)
            if pattern.startswith("@"):
                value = ctx.get(pattern[1:])
                if value is not None:
                    stamps.append((value, pattern))
                continue
            for hit in glob.glob(os.path.join(pkg_dir, pattern), recursive=True):
                if os.path.isfile(hit):
                    stamps.append((os.stat(hit).st_mtime, os.path.relpath(hit, pkg_dir)))
        if stamps:
            pick = max if spec.get("agg", "max") == "max" else min
            ts, name = pick(stamps, key=lambda s: s[0])
            return ts, name + (" [fallback group %d]" % gi if gi else ""), tried
    return None, None, tried


def compute_stages(stages_def, pkg_dir, ctx):
    """Contiguous attribution: each stage runs from the running cursor to its marker.

    wall_s is the stage's own span (declared start marker, else cursor); exclusive_s is the
    time not already claimed by an earlier stage, so exclusive_s sums to the run wall time.
    A marker earlier than the cursor (agent finished things out of order) yields 0 exclusive
    seconds and an out_of_order note instead of negative time.
    """
    missing, rows, cursor = [], [], ctx["session_start"]
    for sd in stages_def:
        end_ts, end_name, end_tried = resolve_marker(sd["end"], pkg_dir, ctx)
        start_ts, start_name = None, None
        if sd.get("start"):
            start_ts, start_name, _ = resolve_marker(sd["start"], pkg_dir, ctx)
        if end_ts is None:
            if sd.get("required", True):
                missing.append((sd["id"], "end", end_tried))
            rows.append({"id": sd["id"], "label": sd.get("label", sd["id"]), "status": "not_run",
                         "start": None, "end": None, "wall_s": None, "exclusive_s": None,
                         "null_reason": "optional stage with no end marker: " + json.dumps(end_tried),
                         "_window": None})
            continue
        window_start = cursor
        own_start = start_ts if start_ts is not None else cursor
        notes = []
        if start_ts is None and sd.get("start"):
            notes.append("declared start marker not found, used previous stage end")
        if "[fallback group" in (end_name or ""):
            notes.append("fallback marker group used: " + end_name)
        if end_ts < ctx["session_start"]:
            notes.append("stale_marker: mtime precedes session start by %.0fs (rerun package?)" % (ctx["session_start"] - end_ts))
        if end_ts < own_start:
            notes.append("out_of_order: marker precedes stage start by %.0fs" % (own_start - end_ts))
        wall = max(0.0, end_ts - own_start)
        exclusive = max(0.0, end_ts - cursor)
        cursor = max(cursor, end_ts)
        rows.append({"id": sd["id"], "label": sd.get("label", sd["id"]), "status": "ok",
                     "start": iso(own_start), "end": iso(end_ts), "start_ts": own_start, "end_ts": end_ts,
                     "wall_s": round(wall, 1), "exclusive_s": round(exclusive, 1),
                     "end_marker": end_name, "start_marker": start_name, "notes": notes,
                     "_window": (window_start, max(window_start, end_ts))})
    if missing:
        raise MissingMarker(missing)
    return rows, cursor


# ---------- hermes ----------

def open_ro(db_path):
    if not os.path.isfile(db_path):
        raise BadInput("state db not found: %s" % db_path)
    uri = "file:%s?mode=ro" % db_path.replace("%", "%25").replace("?", "%3f").replace("#", "%23")
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def pkg_time_range(pkg_dir):
    stamps = []
    for root, _dirs, files in os.walk(pkg_dir):
        for name in files:
            try:
                stamps.append(os.stat(os.path.join(root, name)).st_mtime)
            except OSError:
                pass
    if not stamps:
        raise StageReportError("package dir has no files: %s" % pkg_dir)
    return min(stamps), max(stamps)


def detect_session(conn, lo, hi):
    """Parentless session with the largest overlap with [lo, hi]; fail when ambiguous."""
    rows = conn.execute("SELECT %s FROM sessions WHERE parent_session_id IS NULL "
                        "AND started_at <= ? AND COALESCE(ended_at, started_at) >= ?" % SESSION_COLS,
                        (hi, lo)).fetchall()
    scored = sorted(((max(0.0, min(hi, r["ended_at"] or r["started_at"]) - max(lo, r["started_at"])), r)
                     for r in rows), key=lambda x: -x[0])
    if not scored or scored[0][0] <= 0:
        raise SessionNotFound("no Hermes session overlaps the package time window %s..%s" % (iso(lo), iso(hi)))
    if len(scored) > 1 and scored[1][0] >= AMBIGUITY_RATIO * scored[0][0]:
        ids = [s[1]["id"] for s in scored[:3]]
        raise SessionNotFound("ambiguous Hermes session for package window, pass --session. candidates: %s" % ids)
    return scored[0][1]


def load_session(conn, session_id):
    rows = conn.execute("SELECT %s FROM sessions WHERE id = ?" % SESSION_COLS, (session_id,)).fetchall()
    if not rows:  # unique prefix match, no LIKE wildcards
        rows = conn.execute("SELECT %s FROM sessions WHERE substr(id, 1, ?) = ?" % SESSION_COLS,
                            (len(session_id), session_id)).fetchall()
    if len(rows) != 1:
        raise SessionNotFound("session id %r matched %d rows" % (session_id, len(rows)))
    return rows[0]


def session_dict(r, depth=0):
    return {"id": r["id"], "parent_session_id": r["parent_session_id"], "source": r["source"], "model": r["model"],
            "start": iso(r["started_at"]), "end": iso(r["ended_at"]),
            "wall_s": None if r["ended_at"] is None else round(r["ended_at"] - r["started_at"], 1),
            "input_tokens": r["input_tokens"], "output_tokens": r["output_tokens"],
            "cache_read_tokens": r["cache_read_tokens"], "cache_write_tokens": r["cache_write_tokens"],
            "reasoning_tokens": r["reasoning_tokens"], "api_calls": r["api_call_count"],
            "tool_calls": r["tool_call_count"], "estimated_cost_usd": r["estimated_cost_usd"],
            "cost_status": r["cost_status"], "depth": depth, "_start_ts": r["started_at"], "_end_ts": r["ended_at"]}


def load_descendants(conn, parent_id):
    """All sessions below parent_id at any depth (subagents of subagents included), ordered by start."""
    out, seen, frontier, depth = [], {parent_id}, [parent_id], 0
    while frontier:
        depth += 1
        nxt = []
        for pid in frontier:
            for r in conn.execute("SELECT %s FROM sessions WHERE parent_session_id=?" % SESSION_COLS, (pid,)):
                if r["id"] not in seen:
                    seen.add(r["id"])
                    nxt.append(r["id"])
                    out.append(session_dict(r, depth))
        frontier = nxt
    return sorted(out, key=lambda c: c["_start_ts"])


def double_count_rule(parent, children):
    """Decide whether the parent's token totals already include its descendant sessions.

    A parent whose known total is smaller than the sum of its known descendants in any dimension cannot
    contain them (inclusion would force parent >= sum), so the sessions are disjoint and totals add.
    A NULL parent total proves nothing. If no dimension disproves inclusion the answer is unproven and
    both totals are reported.
    """
    if not children:
        return {"verdict": "no_children", "children_included_in_parent": False, "proof": "session has no subagents"}
    proofs, unknown = [], []
    for field in ("input_tokens", "output_tokens"):
        if parent[field] is None:
            unknown.append("parent %s is NULL" % field)
            continue
        known = [c[field] for c in children if c[field] is not None]
        if len(known) < len(children):
            unknown.append("%d descendants have NULL %s (lower bound used)" % (len(children) - len(known), field))
        if parent[field] < sum(known):
            proofs.append("parent %s %d < sum of %d descendants %d" % (field, parent[field], len(known), sum(known)))
    note = ("; unknown: " + ", ".join(unknown)) if unknown else ""
    if proofs:
        return {"verdict": "disjoint", "children_included_in_parent": False, "proof": "; ".join(proofs) + note}
    return {"verdict": "unproven", "children_included_in_parent": None,
            "proof": "no dimension disproves inclusion; both totals are reported" + note}


def assistant_calls(conn, session_id, lo, hi, first):
    q = "SELECT COUNT(*) FROM messages WHERE session_id=? AND role='assistant' AND timestamp %s ? AND timestamp <= ?"
    return conn.execute(q % (">=" if first else ">"), (session_id, lo, hi)).fetchone()[0]


def message_token_info(conn, session_id):
    n, nn = conn.execute("SELECT COUNT(*), COUNT(token_count) FROM messages WHERE session_id=?", (session_id,)).fetchone()
    return n, nn


# ---------- claude jsonl ----------

def jsonl_dir_for(claude_projects, pkg_dir):
    return os.path.join(claude_projects, re.sub(r"[^A-Za-z0-9-]", "-", os.path.abspath(pkg_dir)))


def read_claude_reviews(directory):
    """One record per jsonl file; usage deduped by message id (streamed duplicates repeat the same usage)."""
    out = []
    for path in sorted(glob.glob(os.path.join(directory, "*.jsonl"))):
        msgs, stamps = {}, []
        with open(path) as fh:
            for line in fh:
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if d.get("timestamp"):
                    stamps.append(parse_iso(d["timestamp"]))
                m = d.get("message")
                if isinstance(m, dict) and isinstance(m.get("usage"), dict):
                    msgs[m.get("id") or "%s:%d" % (path, len(msgs))] = (m.get("model"), m["usage"])
        if not stamps or not msgs:
            continue
        tot = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}
        models = set()
        for model, u in msgs.values():
            tot["input"] += u.get("input_tokens") or 0
            tot["output"] += u.get("output_tokens") or 0
            tot["cache_read"] += u.get("cache_read_input_tokens") or 0
            tot["cache_write"] += u.get("cache_creation_input_tokens") or 0
            models.add(model)
        out.append({"source": "claude_jsonl", "ref": os.path.basename(path), "model": ",".join(sorted(m for m in models if m)) or None,
                    "input": tot["input"], "output": tot["output"], "cache_read": tot["cache_read"],
                    "cache_write": tot["cache_write"], "api_calls": len(msgs),
                    "_start": min(stamps), "_end": max(stamps)})
    return out


# ---------- attribution ----------

def overlap(a0, a1, b0, b1):
    return max(0.0, min(a1, b1) - max(a0, b0))


def attach_usage(rows, children, reviews, ratio=AMBIGUITY_RATIO):
    """Attach claude_jsonl files and Hermes descendant sessions to stages; return unassigned items with reasons.

    Both kinds use the same rule: the stage window with the largest overlap wins, unless the runner-up
    reaches `ratio` of it (declared in the markers file), in which case the item is unassigned.
    """
    unassigned = []
    for r in rows:
        r["usage_items"] = []
    ok = [r for r in rows if r["_window"] and r["_window"][1] > r["_window"][0]]

    def place(item, t0, t1, what):
        if t1 - t0 < 1.0:  # an instant (or sub-second span) is widened +-0.5s so a boundary hit overlaps both neighbours
            mid = (t0 + t1) / 2.0
            t0, t1 = mid - 0.5, mid + 0.5
        scores = sorted(((overlap(t0, t1, r["_window"][0], r["_window"][1]), r) for r in ok), key=lambda x: -x[0])
        if not scores or scores[0][0] <= 0:
            unassigned.append(dict(item, reason="%s overlaps no stage window" % what))
        elif len(scores) > 1 and scores[1][0] >= ratio * scores[0][0]:
            unassigned.append(dict(item, reason="%s overlaps %s (%.0fs) and %s (%.0fs) about equally"
                                   % (what, scores[0][1]["id"], scores[0][0], scores[1][1]["id"], scores[1][0])))
        else:
            scores[0][1]["usage_items"].append(item)

    for rv in reviews:
        place(rv, rv["_start"], rv["_end"], "jsonl")
    for c in children:
        item = {"source": "session_child", "ref": c["id"], "model": c["model"], "input": c["input_tokens"],
                "output": c["output_tokens"], "cache_read": c["cache_read_tokens"], "cache_write": c["cache_write_tokens"],
                "api_calls": c["api_calls"], "estimated_cost_usd": c["estimated_cost_usd"], "depth": c["depth"]}
        end = c["_end_ts"] or c["_start_ts"]
        if end - c["_start_ts"] <= 0:
            unassigned.append(dict(item, reason="child session has zero duration"))
        else:
            place(item, c["_start_ts"], end, "child")
    return unassigned


def finalize_rows(rows, conn, parent):
    n_msgs, n_tok = message_token_info(conn, parent["id"])
    first = True
    for r in rows:
        items = r.pop("usage_items", [])
        win = r.pop("_window")
        if win:
            r["api_calls_parent"] = assistant_calls(conn, parent["id"], win[0], win[1], first)
            r["api_calls_parent_source"] = "messages_slice"
            first = False
        else:
            r["api_calls_parent"] = None
        if items:
            for k in ("input", "output", "cache_read", "cache_write", "api_calls"):
                r[k + "_tokens" if k != "api_calls" else k] = nsum(i[k] for i in items)
            r["partial"] = True
            r["partial_reason"] = ("covers only %s; the Hermes parent session's own tokens in this window are not "
                                   "measured (Hermes keeps tokens per session)" % " and ".join(sorted({i["source"] for i in items})))
            r["model"] = ",".join(sorted({i["model"] for i in items if i.get("model")})) or None
            r["token_source"] = "+".join(sorted({i["source"] for i in items}))
            r["usage_refs"] = [i["ref"] for i in items]
            r["null_reason"] = None
            if any(r[k] is None for k in ("input_tokens", "output_tokens")):
                r["null_reason"] = "a contributing source has NULL tokens"
        else:
            for k in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "api_calls", "model"):
                r[k] = None
            r["token_source"] = "none"
            r["usage_refs"] = []
            r["partial"] = None
            r["partial_reason"] = None
            if r["status"] == "not_run":
                pass
            elif n_msgs and n_tok == 0:
                r["null_reason"] = ("Hermes tokens exist only per session (messages.token_count is NULL in all %d rows) "
                                    "and no claude jsonl or subagent session maps to this stage" % n_msgs)
            else:
                r["null_reason"] = "no usage source maps to this stage"
        for k in [k for k in r if k.startswith("_")]:
            del r[k]


# ---------- totals ----------

def build_totals(parent, children, dc, reviews):
    by_model = {}
    cost_notes = []

    def add(model, src, i, o, cr, cw, calls, cost, cost_reason=None):
        e = by_model.setdefault(model or "unknown", {"model": model, "input": 0, "output": 0, "cache_read": 0,
                                                     "cache_write": 0, "api_calls": 0, "sources": set(),
                                                     "est_cost_usd": None, "est_cost_note": None})
        for key, val in (("input", i), ("output", o), ("cache_read", cr), ("cache_write", cw), ("api_calls", calls)):
            e[key] = nadd(e[key], val)
        e["sources"].add(src)
        if cost is not None:
            e["est_cost_usd"] = (e["est_cost_usd"] or 0.0) + cost
        elif cost_reason and not e["est_cost_note"]:
            e["est_cost_note"] = cost_reason

    add(parent["model"], "session", parent["input_tokens"], parent["output_tokens"], parent["cache_read_tokens"],
        parent["cache_write_tokens"], parent["api_calls"], parent["estimated_cost_usd"], "Hermes estimated_cost_usd is NULL")
    for c in children:
        status_included = c["cost_status"] == "included"
        cost = None if status_included else c["estimated_cost_usd"]
        if status_included:
            cost_notes.append("%s cost_status=included (cost not priced separately, estimated_cost_usd=%s not summed)"
                              % (c["id"], c["estimated_cost_usd"]))
        elif c["estimated_cost_usd"] is None:
            cost_notes.append("%s estimated_cost_usd is NULL" % c["id"])
        if dc["children_included_in_parent"] is False:
            add(c["model"], "session_child", c["input_tokens"], c["output_tokens"], c["cache_read_tokens"],
                c["cache_write_tokens"], c["api_calls"], cost, "no separately priced cost")
    for rv in reviews:
        add(rv["model"], "claude_jsonl", rv["input"], rv["output"], rv["cache_read"], rv["cache_write"], rv["api_calls"],
            None, "claude -p jsonl carries no cost field (unmeasured)")
    for e in by_model.values():
        e["sources"] = sorted(e["sources"])
        if e["est_cost_usd"] is not None:
            e["est_cost_usd"] = round(e["est_cost_usd"], 6)
            e["est_cost_note"] = None
    parent_only = {"input": parent["input_tokens"], "output": parent["output_tokens"]}
    with_children = {"input": nsum([parent["input_tokens"]] + [c["input_tokens"] for c in children]),
                     "output": nsum([parent["output_tokens"]] + [c["output_tokens"] for c in children])}
    verdict = dc["children_included_in_parent"]
    used = None if verdict is None else (parent_only if verdict else with_children)
    costs = [parent["estimated_cost_usd"]] + [c["estimated_cost_usd"] for c in children if c["cost_status"] != "included"]
    known_costs = [x for x in costs if x is not None]
    return {"by_model": sorted(by_model.values(), key=lambda e: -((e["input"] or 0) + (e["output"] or 0))),
            "hermes_parent_only": parent_only, "hermes_parent_plus_children": with_children,
            "hermes_totals_used": used,
            "hermes_totals_note": "parent plus descendants, disjoint from parent" if verdict is False
            else ("parent only (descendants included)" if verdict else "unproven: report both totals, no total used"),
            "hermes_estimated_cost_usd": round(sum(known_costs), 6) if known_costs else None,
            "estimated_cost_note": "Hermes estimated_cost_usd; null if no source gave a number. claude -p reviews: null (no cost in jsonl)."
            + ("" if not cost_notes else " " + "; ".join(cost_notes))}


def split_reviews(reviews, lo, hi, slack=2.0):
    """claude jsonl files overlapping the session window count; the rest are listed apart and kept out of totals."""
    inside, outside = [], []
    for rv in reviews:
        if overlap(rv["_start"], max(rv["_end"], rv["_start"] + 1e-6), lo - slack, hi + slack) > 0:
            inside.append(rv)
        else:
            outside.append(dict(rv, reason="jsonl %s..%s is outside the session window %s..%s; excluded from totals"
                                % (iso(rv["_start"]), iso(rv["_end"]), iso(lo), iso(hi))))
    return inside, outside



# ---------- orchestrator stage log (first source when present) ----------

# stage-log ids that differ from the marker ids above, so old and new runs line up in one comparison
STAGE_LOG_COMPARE = {"hero_image": "video_hero", "judge": "review_v1", "revise": "revise_v2", "verify_score": "review_v2"}
USAGE_KEYS = (("input", "input_tokens"), ("output", "output_tokens"), ("cache_read", "cache_read_tokens"),
              ("cache_creation", "cache_write_tokens"))


def load_stage_log(pkg_dir):
    path = os.path.join(pkg_dir, "evals", "stage-log.jsonl")
    if not os.path.isfile(path):
        return None
    rows = []
    with open(path) as fh:
        for line in fh:
            line = line.strip()
            if line:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    pass
    return rows or None


def _log_ts(value):
    if not value:
        return None
    for f in ("%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            return calendar.timegm(datetime.strptime(value, f).timetuple()) + (
                datetime.strptime(value, f).microsecond / 1e6)
        except ValueError:
            continue
    return None


def rounds_from_log(log_rows):
    """One entry per feedback round: the extra of the newest ok judge_round row (minutes, tokens, providers, before and
    after rubric score, pairwise verdict, feedback independence). Empty for a log without rounds."""
    newest = {}
    for r in log_rows:
        ex = r.get("extra")
        if str(r.get("stage", "")).startswith("judge_round") and isinstance(ex, dict) and ex.get("round") and r.get("status") in ("ok", "failed"):
            newest[ex["round"]] = ex
    out = []
    for n in sorted(newest):
        ex = newest[n]
        rub, fb, pw = ex.get("rubric") or {}, ex.get("feedback") or {}, ex.get("pairwise") or {}
        tok = ex.get("tokens") or {}
        out.append({"round": n, "minutes": ex.get("minutes"), "input_tokens": tok.get("input"), "output_tokens": tok.get("output"),
                    "cost_usd_est": ex.get("cost_usd_est"), "cost_usd_est_subscription_routes": ex.get("cost_usd_est_subscription_routes"),
                    "providers": ex.get("providers"),
                    "feedback_provider": fb.get("provider"), "feedback_family": fb.get("family"),
                    "writer_family": fb.get("writer_family"), "independent": fb.get("independent"),
                    "judge": (ex.get("judge") or {}).get("provider"), "judge_route_kind": (ex.get("judge") or {}).get("route_kind"),
                    "rubric_before": rub.get("before"), "rubric_after": rub.get("after"), "rubric_delta": rub.get("delta_total10"),
                    "pairwise_verdict": pw.get("verdict"), "blocked": ex.get("blocked")})
    return out


def _merge(intervals):
    """Sorted, merged (start, end) pairs: overlapping or touching intervals count once."""
    out = []
    for lo, hi in sorted(intervals):
        if out and lo <= out[-1][1]:
            out[-1][1] = max(out[-1][1], hi)
        else:
            out.append([lo, hi])
    return out


def _active(intervals):
    return sum(hi - lo for lo, hi in _merge(intervals))


def _row_interval(r):
    """(start, end) of a real row. Some rows are written when the work is done (research provider rows, hero provider
    failures: start == end == the logging time) and carry the work's length in `seconds`, so the interval reaches back by it."""
    lo, hi = _log_ts(r.get("start")), _log_ts(r.get("end"))
    if lo is None or hi is None or hi < lo:
        return None
    sec = r.get("seconds")
    if isinstance(sec, (int, float)) and not isinstance(sec, bool) and sec > hi - lo:
        lo = hi - float(sec)
    ex = r.get("extra")
    gr = ex.get("gateway_retry") if isinstance(ex, dict) else None
    wait = gr.get("wait_s") if isinstance(gr, dict) else None
    if isinstance(wait, (int, float)) and not isinstance(wait, bool) and wait > 0:
        hi += float(wait)  # the orchestrator slept this long before its next attempt; the row's own start/end/seconds stay true
    return lo, hi


def row_usage(r):
    """(usage dict or None, where it came from). A model row carries `usage`. A research row has none of its own: the summary
    row's extra.usage lists what the provider calls of the stage used (the per-provider rows repeat it nested one level
    deeper, which is not read, so nothing counts twice)."""
    if isinstance(r.get("usage"), dict):
        return r["usage"], "row"
    ex = r.get("extra")
    u = ex.get("usage") if isinstance(ex, dict) else None
    if isinstance(u, dict):
        u = [u]
    if isinstance(u, list):
        parts = [x for x in u if isinstance(x, dict)]
        if parts:
            tot = {}
            for key, _ in USAGE_KEYS:
                vals = [x.get(key) for x in parts if x.get(key) is not None]
                tot[key] = sum(vals) if vals else None
            return tot, "extra"
    return None, None


def report_from_stage_log(pkg_dir, log_rows):
    """Per stage and in total. skipped_resume rows are not attempts and add no time: a resume only re-reads outputs. Time is
    reported twice: active (the union of the real rows' intervals, so a stage that ran in three resumed runs counts its own
    seconds, and parallel stages count once) and elapsed (first start to last end, including every pause between runs)."""
    groups, order = {}, []
    for r in log_rows:
        sid = r.get("stage")
        if not sid or sid.startswith("_"):
            continue
        if sid not in groups:
            groups[sid] = []
            order.append(sid)
        groups[sid].append(r)
    rows, all_real = [], []
    for sid in order:
        g_all = groups[sid]
        g = [r for r in g_all if r.get("status") != "skipped_resume"]
        ivs = [iv for iv in (_row_interval(r) for r in g) if iv]
        all_real += ivs
        start = min((lo for lo, _ in ivs), default=None)
        end = max((hi for _, hi in ivs), default=None)
        models = []
        for r in g:
            if r.get("model") and r["model"] not in models:
                models.append(r["model"])
        usages = [(r, row_usage(r)) for r in g]
        with_usage = [(r, u) for r, (u, _) in usages if u is not None]
        sources = {src for _, (u, src) in usages if u is not None}
        row = {"id": sid, "compare_id": STAGE_LOG_COMPARE.get(sid, sid), "start": iso(start), "end": iso(end),
               "wall_s": round(_active(ivs), 1) if ivs else None,
               "span_s": None if start is None or end is None else round(end - start, 1), "exclusive_s": None,
               "model": ",".join(models) or None, "attempts": len(g),
               "resumed": len(g_all) - len(g),
               "status": (g[-1] if g else g_all[-1]).get("status"),
               "api_calls": len([1 for r, _ in with_usage if r.get("provider")]) or None, "api_calls_parent": None,
               "token_source": "stage_log" if sources <= {"row"} else "stage_log_extra",
               "partial": bool(with_usage) and len([1 for r, _ in with_usage if r.get("provider")]) < len([r for r in g if r.get("provider") and r.get("reason") != "gateway_transport"]),
               "notes": []}
        for key, out in USAGE_KEYS:
            vals = [u.get(key) for _, u in with_usage if u.get(key) is not None]
            row[out] = sum(vals) if vals else None
        if not with_usage:
            reasons = [r.get("usage_reason") for r in g_all if r.get("usage_reason")]
            row["null_reason"] = reasons[0] if reasons else "stage log rows carry no usage"
        else:
            row["null_reason"] = None
        rows.append(row)
    stamps = [t for x in log_rows for t in (_log_ts(x.get("start")), _log_ts(x.get("end"))) if t is not None]
    elapsed = round(max(stamps) - min(stamps), 1) if stamps else None
    active = round(_active(all_real), 1) if all_real else None
    stage_sum = round(sum(r["wall_s"] or 0 for r in rows), 1)

    def tot(k):
        vals = [r[k] for r in rows if r[k] is not None]
        return sum(vals) if vals else None
    return {"source": "stage_log", "package": os.path.abspath(pkg_dir), "generated_at": iso(time.time()),
            "session": None, "children": [], "stages": rows, "rounds": rounds_from_log(log_rows),
            "totals": {"wall_s": active, "active_s": active, "elapsed_s": elapsed, "stage_wall_sum_s": stage_sum,
                       "parallel_saved_s": None if active is None else round(max(0.0, stage_sum - active), 1),
                       "input_tokens": tot("input_tokens"), "output_tokens": tot("output_tokens"),
                       "cache_read_tokens": tot("cache_read_tokens"), "cache_write_tokens": tot("cache_write_tokens")},
            "unassigned_usage": [], "out_of_window_usage": [], "warnings": [
                "wall_s is active time (union of the real rows' intervals); elapsed_s adds the pauses between resumed runs",
                "tokens are the sum of usage in stage-log rows (research: the summary row's extra.usage); null where a provider "
                "reported none (see null_reason)"]}


def render_stage_log_markdown(rep):
    t = rep["totals"]
    lines = ["# stage-report (stage log): %s" % os.path.basename(rep["package"]), "",
             "Active %s s (%s min), elapsed %s s (%s min), sum of stage active times %s s, saved by parallel groups %s s. "
             "Tokens in/out/cache_read/cache_write: %s / %s / %s / %s."
             % (fmt(t["active_s"]), fmt(None if t["active_s"] is None else round(t["active_s"] / 60.0, 1)), fmt(t["elapsed_s"]),
                fmt(None if t["elapsed_s"] is None else round(t["elapsed_s"] / 60.0, 1)), fmt(t["stage_wall_sum_s"]), fmt(t["parallel_saved_s"]), fmt(t["input_tokens"]),
                fmt(t["output_tokens"]), fmt(t["cache_read_tokens"]), fmt(t["cache_write_tokens"])), "",
             "| stage | compare id | start | end | active s | attempts | status | model | in | out | cache read | cache write | token_source | null reason |",
             "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in rep["stages"]:
        lines.append("| %s | %s | %s | %s | %s | %s | %s | %s | %s | %s | %s | %s | %s | %s |" % (
            r["id"], r["compare_id"], fmt(r["start"]), fmt(r["end"]), fmt(r["wall_s"]), r["attempts"], r["status"],
            fmt(r["model"]), fmt(r["input_tokens"]), fmt(r["output_tokens"]), fmt(r["cache_read_tokens"]),
            fmt(r["cache_write_tokens"]), r["token_source"], r.get("null_reason") or ""))
    rounds = rep.get("rounds") or []
    if rounds:
        lines += ["", "## Feedback rounds", "",
                  "| round | minutes | in tokens | out tokens | metered cost usd | feedback (family) | independent | judge (route) | rubric before | rubric after | delta | pairwise | blocked |",
                  "|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
        for r in rounds:
            yn = lambda v: "null" if v is None else ("yes" if v else "no")  # noqa: E731
            lines.append("| %s | %s | %s | %s | %s | %s (%s) | %s | %s (%s) | %s | %s | %s | %s | %s |" % (
                r["round"], fmt(r["minutes"]), fmt(r["input_tokens"]), fmt(r["output_tokens"]), fmt(r["cost_usd_est"]),
                fmt(r["feedback_provider"]), fmt(r["feedback_family"]), yn(r["independent"]), fmt(r["judge"]), fmt(r["judge_route_kind"]),
                fmt(r["rubric_before"]), fmt(r["rubric_after"]), fmt(r["rubric_delta"]), fmt(r["pairwise_verdict"]), yn(r["blocked"])))
    return "\n".join(lines) + "\n"

# ---------- report ----------

def build_report(pkg_dir, state_db=None, claude_projects=None, session_id=None, markers_path=DEFAULT_MARKERS):
    if not os.path.isdir(pkg_dir):
        raise BadInput("package dir not found: %s" % pkg_dir)
    log_rows = load_stage_log(pkg_dir)
    if log_rows:
        return report_from_stage_log(pkg_dir, log_rows)
    if not state_db or not claude_projects:
        raise BadInput("--state-db and --claude-projects are required when the package has no evals/stage-log.jsonl")
    stages_def = load_stages(markers_path)
    conn = open_ro(state_db)
    try:
        lo, hi = pkg_time_range(pkg_dir)
        prow = load_session(conn, session_id) if session_id else detect_session(conn, lo, hi)
        parent = session_dict(prow)
        if parent["_end_ts"] is None:
            raise StageReportError("session %s has no ended_at; run not finished" % parent["id"])
        children = load_descendants(conn, parent["id"])
        ctx = {"session_start": parent["_start_ts"], "session_end": parent["_end_ts"],
               "first_child_start": min((c["_start_ts"] for c in children), default=None)}
        rows, cursor = compute_stages(stages_def, pkg_dir, ctx)
        jdir = jsonl_dir_for(claude_projects, pkg_dir)
        reviews_all = read_claude_reviews(jdir) if os.path.isdir(jdir) else []
        reviews, out_of_window = split_reviews(reviews_all, parent["_start_ts"], parent["_end_ts"])
        unassigned = attach_usage(rows, children, reviews, load_ambiguity(markers_path))
        finalize_rows(rows, conn, parent)
        dc = double_count_rule(parent, children)
        totals = build_totals(parent, children, dc, reviews)
        wall = parent["_end_ts"] - parent["_start_ts"]
        for r in rows:
            r["share_of_wall"] = None if r["exclusive_s"] is None or wall <= 0 else round(r["exclusive_s"] / wall, 4)
        totals["wall_s"] = round(wall, 1)
        totals["stage_exclusive_sum_s"] = round(sum(r["exclusive_s"] or 0 for r in rows), 1)
        totals["stage_overrun_s"] = round(max(0.0, cursor - parent["_end_ts"]), 1)
        warnings = []
        if not os.path.isdir(jdir):
            warnings.append("no claude jsonl dir %s: claude_jsonl token source is none" % jdir)
        if not any(r["token_source"] != "none" for r in rows):
            warnings.append("no stage has token data")
        for u in unassigned:
            warnings.append("unassigned usage %s: %s" % (u["ref"], u["reason"]))
        for u in out_of_window:
            warnings.append("out_of_window %s: %s" % (u["ref"], u["reason"]))
        if any(c["depth"] > 1 for c in children):
            warnings.append("descendants deeper than 1 level included: max depth %d" % max(c["depth"] for c in children))
        for k in ("_start_ts", "_end_ts"):
            parent.pop(k)
            for c in children:
                c.pop(k)
        for u in unassigned + out_of_window:
            u.pop("_start", None)
            u.pop("_end", None)
        return {"package": os.path.abspath(pkg_dir), "generated_at": iso(time.time()), "session": parent,
                "children": children, "double_count": dc, "stages": rows, "totals": totals,
                "unassigned_usage": unassigned, "out_of_window_usage": out_of_window, "warnings": warnings}
    finally:
        conn.close()


def fmt(v, kind="int"):
    if v is None:
        return "null"
    if kind == "min":
        return "%.1f" % (v / 60.0)
    return "{:,}".format(v) if isinstance(v, int) else str(v)


def render_markdown(rep):
    if rep.get("source") == "stage_log":
        return render_stage_log_markdown(rep)
    s, t = rep["session"], rep["totals"]
    cost = t["hermes_estimated_cost_usd"]
    lines = ["# stage-report: %s" % os.path.basename(rep["package"]), "",
             "Session %s (%s, %s), wall %s min. Double count: %s (%s)." % (
                 s["id"][:18], s["source"], s["model"], fmt(t["wall_s"], "min"),
                 rep["double_count"]["verdict"], rep["double_count"]["proof"]),
             "Hermes totals used: %s (%s). Hermes estimated cost USD: %s. claude -p cost: null (no cost field in jsonl)." % (
                 fmt(t["hermes_totals_used"]), t["hermes_totals_note"], fmt(cost)), "",
             "**`wall s` is each stage's own span and overlaps (video_hero runs inside research), so it does not sum to the run. "
             "Only `excl s` sums to the session wall time.** `partial` = yes: the token cells cover only claude jsonl and/or "
             "subagent sessions; the Hermes parent session's own tokens in that window are unmeasured.", "",
             "| stage | start | end | wall s | excl s | model | in | out | cache read | api calls | parent calls | token_source | partial | notes |",
             "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in rep["stages"]:
        lines.append("| %s | %s | %s | %s | %s | %s | %s | %s | %s | %s | %s | %s | %s | %s |" % (
            r["id"], fmt(r["start"]), fmt(r["end"]), fmt(r["wall_s"]), fmt(r["exclusive_s"]), fmt(r["model"]),
            fmt(r["input_tokens"]), fmt(r["output_tokens"]), fmt(r["cache_read_tokens"]), fmt(r["api_calls"]),
            fmt(r["api_calls_parent"]), r["token_source"], "yes" if r.get("partial") else "n/a",
            "; ".join(r.get("notes") or []) or ""))
    lines += ["", "Null token fields carry a `null_reason` in stage-times.json."]
    if rep["unassigned_usage"]:
        lines += ["", "Unassigned usage:"] + ["- %s: %s" % (u["ref"], u["reason"]) for u in rep["unassigned_usage"]]
    if rep["out_of_window_usage"]:
        lines += ["", "Out of window (excluded from totals):"] + ["- %s: %s" % (u["ref"], u["reason"]) for u in rep["out_of_window_usage"]]
    return "\n".join(lines) + "\n"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("package_dir")
    ap.add_argument("--state-db")
    ap.add_argument("--claude-projects")
    ap.add_argument("--session")
    ap.add_argument("--out-dir", default=".")
    ap.add_argument("--markers", default=DEFAULT_MARKERS)
    a = ap.parse_args(argv)
    try:
        rep = build_report(a.package_dir, a.state_db, a.claude_projects, a.session, a.markers)
    except StageReportError as e:
        print("stage-report: %s" % e, file=sys.stderr)
        return e.exit_code
    os.makedirs(a.out_dir, exist_ok=True)
    with open(os.path.join(a.out_dir, "stage-times.json"), "w") as fh:
        json.dump(rep, fh, indent=2)
    md = render_markdown(rep)
    with open(os.path.join(a.out_dir, "stage-times.md"), "w") as fh:
        fh.write(md)
    sys.stdout.write(md)
    return 0


if __name__ == "__main__":
    sys.exit(main())
