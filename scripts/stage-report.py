#!/usr/bin/env python3
"""stage-report: per-stage minutes and tokens for one personal Medium article run.

Joins package file mtimes (stage boundaries), the Hermes state.db (cron session,
subagent sessions) and claude -p review transcripts (jsonl) into stage-times.json
plus a markdown table. Read-only on every input. Python 3 stdlib only.

  stage-report.py PKG_DIR --state-db PATH --claude-projects DIR [--session ID]
                  [--out-dir DIR] [--markers FILE]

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


# ---------- time helpers ----------

def iso(ts):
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(text):
    return calendar.timegm(time.strptime(text[:19], "%Y-%m-%dT%H:%M:%S")) + (
        float("0" + text[19:].rstrip("Z")) if len(text) > 19 and text[19] == "." else 0.0)


# ---------- markers ----------

def load_stages(path):
    with open(path) as fh:
        stages = json.load(fh)["stages"]
    if not stages:
        raise StageReportError("marker table %s has no stages" % path)
    return stages


def resolve_marker(spec, pkg_dir, ctx):
    """Return (timestamp, matched_description, tried) for a marker spec; timestamp None when unresolved."""
    tried = []
    for group in spec["first_of"]:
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
            return ts, name, tried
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
        raise StageReportError("state db not found: %s" % db_path)
    uri = "file:%s?mode=ro" % db_path.replace("?", "%3f").replace("#", "%23")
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
    rows = conn.execute("SELECT %s FROM sessions WHERE id = ? OR id LIKE ?" % SESSION_COLS,
                        (session_id, session_id + "%")).fetchall()
    if len(rows) != 1:
        raise SessionNotFound("session id %r matched %d rows" % (session_id, len(rows)))
    return rows[0]


def session_dict(r):
    return {"id": r["id"], "parent_session_id": r["parent_session_id"], "source": r["source"], "model": r["model"],
            "start": iso(r["started_at"]), "end": iso(r["ended_at"]),
            "wall_s": None if r["ended_at"] is None else round(r["ended_at"] - r["started_at"], 1),
            "input_tokens": r["input_tokens"], "output_tokens": r["output_tokens"],
            "cache_read_tokens": r["cache_read_tokens"], "cache_write_tokens": r["cache_write_tokens"],
            "reasoning_tokens": r["reasoning_tokens"], "api_calls": r["api_call_count"],
            "tool_calls": r["tool_call_count"], "estimated_cost_usd": r["estimated_cost_usd"],
            "cost_status": r["cost_status"], "_start_ts": r["started_at"], "_end_ts": r["ended_at"]}


def double_count_rule(parent, children):
    """Decide whether the parent's token totals already include its subagent sessions.

    A parent whose total is smaller than the sum of its children in any dimension cannot contain them
    (inclusion would force parent >= sum(children)), so the sessions are disjoint and totals add.
    If no dimension disproves inclusion the answer is unproven and both totals are reported.
    """
    if not children:
        return {"verdict": "no_children", "children_included_in_parent": False, "proof": "session has no subagents"}
    proofs = []
    for field in ("input_tokens", "output_tokens"):
        csum = sum(c[field] or 0 for c in children)
        if (parent[field] or 0) < csum:
            proofs.append("parent %s %d < sum of %d children %d" % (field, parent[field] or 0, len(children), csum))
    if proofs:
        return {"verdict": "disjoint", "children_included_in_parent": False, "proof": "; ".join(proofs)}
    return {"verdict": "unproven", "children_included_in_parent": None,
            "proof": "parent totals are >= children sums, inclusion cannot be ruled out; both totals are reported"}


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


def attach_usage(rows, children, reviews, slack=2.0):
    """Attach claude_jsonl files and Hermes child sessions to stages; return unassigned items with reasons."""
    unassigned = []
    for r in rows:
        r["usage_items"] = []
    ok = [r for r in rows if r["_window"]]
    for rv in reviews:
        hit = [r for r in ok if r["_window"][0] - slack <= rv["_start"] <= r["_window"][1] + slack and r["_window"][1] > r["_window"][0]]
        if hit:
            hit[0]["usage_items"].append(rv)
        else:
            unassigned.append(dict(rv, reason="jsonl start %s falls in no stage window" % iso(rv["_start"])))
    for c in children:
        dur = (c["_end_ts"] or c["_start_ts"]) - c["_start_ts"]
        scores = sorted(((overlap(c["_start_ts"], c["_end_ts"] or c["_start_ts"], r["_window"][0], r["_window"][1]), r)
                         for r in ok), key=lambda x: -x[0])
        item = {"source": "session_child", "ref": c["id"], "model": c["model"], "input": c["input_tokens"],
                "output": c["output_tokens"], "cache_read": c["cache_read_tokens"], "cache_write": c["cache_write_tokens"],
                "api_calls": c["api_calls"], "estimated_cost_usd": c["estimated_cost_usd"]}
        if not scores or scores[0][0] <= 0 or dur <= 0:
            unassigned.append(dict(item, reason="child session overlaps no stage window"))
        elif len(scores) > 1 and scores[1][0] >= AMBIGUITY_RATIO * scores[0][0]:
            unassigned.append(dict(item, reason="child overlaps %s (%.0fs) and %s (%.0fs) about equally"
                                   % (scores[0][1]["id"], scores[0][0], scores[1][1]["id"], scores[1][0])))
        else:
            scores[0][1]["usage_items"].append(item)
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
                r[k + "_tokens" if k != "api_calls" else k] = sum(i[k] or 0 for i in items)
            r["model"] = ",".join(sorted({i["model"] for i in items if i.get("model")})) or None
            r["token_source"] = "+".join(sorted({i["source"] for i in items}))
            r["usage_refs"] = [i["ref"] for i in items]
            r["null_reason"] = None
        else:
            for k in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "api_calls", "model"):
                r[k] = None
            r["token_source"] = "none"
            r["usage_refs"] = []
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

def build_totals(parent, children, dc, reviews_all, unassigned_children):
    by_model = {}

    def add(model, src, i, o, cr, cw, calls, cost):
        e = by_model.setdefault(model or "unknown", {"model": model, "input": 0, "output": 0, "cache_read": 0,
                                                     "cache_write": 0, "api_calls": 0, "sources": set(), "est_cost_usd": 0.0})
        e["input"] += i or 0
        e["output"] += o or 0
        e["cache_read"] += cr or 0
        e["cache_write"] += cw or 0
        e["api_calls"] += calls or 0
        e["est_cost_usd"] += cost or 0.0
        e["sources"].add(src)

    add(parent["model"], "session", parent["input_tokens"], parent["output_tokens"], parent["cache_read_tokens"],
        parent["cache_write_tokens"], parent["api_calls"], parent["estimated_cost_usd"])
    if dc["children_included_in_parent"] is False:
        for c in children:
            add(c["model"], "session_child", c["input_tokens"], c["output_tokens"], c["cache_read_tokens"],
                c["cache_write_tokens"], c["api_calls"], c["estimated_cost_usd"])
    for rv in reviews_all:
        add(rv["model"], "claude_jsonl", rv["input"], rv["output"], rv["cache_read"], rv["cache_write"], rv["api_calls"], None)
    for e in by_model.values():
        e["sources"] = sorted(e["sources"])
        e["est_cost_usd"] = round(e["est_cost_usd"], 6)
    parent_only = {"input": parent["input_tokens"], "output": parent["output_tokens"]}
    with_children = {"input": (parent["input_tokens"] or 0) + sum(c["input_tokens"] or 0 for c in children),
                     "output": (parent["output_tokens"] or 0) + sum(c["output_tokens"] or 0 for c in children)}
    out = {"by_model": sorted(by_model.values(), key=lambda e: -(e["input"] + e["output"])),
           "hermes_parent_only": parent_only, "hermes_parent_plus_children": with_children,
           "hermes_totals_used": (parent_only if dc["children_included_in_parent"] else with_children)
           if dc["children_included_in_parent"] is not None else None,
           "hermes_totals_note": "parent plus children, children disjoint from parent" if dc["children_included_in_parent"] is False
           else ("parent only (children included)" if dc["children_included_in_parent"] else "unproven: report both totals"),
           "hermes_estimated_cost_usd": round((parent["estimated_cost_usd"] or 0) + sum(c["estimated_cost_usd"] or 0 for c in children), 6),
           "estimated_cost_note": "Hermes estimated_cost_usd summed over parent and children; claude -p reviews have no cost field in jsonl (null)"}
    return out


# ---------- report ----------

def build_report(pkg_dir, state_db, claude_projects, session_id=None, markers_path=DEFAULT_MARKERS):
    if not os.path.isdir(pkg_dir):
        raise StageReportError("package dir not found: %s" % pkg_dir)
    stages_def = load_stages(markers_path)
    conn = open_ro(state_db)
    try:
        lo, hi = pkg_time_range(pkg_dir)
        prow = load_session(conn, session_id) if session_id else detect_session(conn, lo, hi)
        parent = session_dict(prow)
        if parent["_end_ts"] is None:
            raise StageReportError("session %s has no ended_at; run not finished" % parent["id"])
        children = [session_dict(r) for r in conn.execute(
            "SELECT %s FROM sessions WHERE parent_session_id=? ORDER BY started_at" % SESSION_COLS, (parent["id"],))]
        ctx = {"session_start": parent["_start_ts"], "session_end": parent["_end_ts"],
               "first_child_start": min((c["_start_ts"] for c in children), default=None)}
        rows, cursor = compute_stages(stages_def, pkg_dir, ctx)
        jdir = jsonl_dir_for(claude_projects, pkg_dir)
        reviews = read_claude_reviews(jdir) if os.path.isdir(jdir) else []
        unassigned = attach_usage(rows, children, reviews)
        finalize_rows(rows, conn, parent)
        dc = double_count_rule(parent, children)
        totals = build_totals(parent, children, dc, reviews, None)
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
        for k in ("_start_ts", "_end_ts"):
            parent.pop(k)
            for c in children:
                c.pop(k)
        for u in unassigned:
            u.pop("_start", None)
            u.pop("_end", None)
        return {"package": os.path.abspath(pkg_dir), "generated_at": iso(time.time()), "session": parent,
                "children": children, "double_count": dc, "stages": rows, "totals": totals,
                "unassigned_usage": unassigned, "warnings": warnings}
    finally:
        conn.close()


def fmt(v, kind="int"):
    if v is None:
        return "null"
    if kind == "min":
        return "%.1f" % (v / 60.0)
    return "{:,}".format(v) if isinstance(v, int) else str(v)


def render_markdown(rep):
    s = rep["session"]
    lines = ["# stage-report: %s" % os.path.basename(rep["package"]), "",
             "Session %s (%s, %s), wall %s min. Double count: %s (%s)." % (
                 s["id"][:18], s["source"], s["model"], fmt(rep["totals"]["wall_s"], "min"),
                 rep["double_count"]["verdict"], rep["double_count"]["proof"]), "",
             "| stage | start | end | wall s | excl s | model | in | out | cache read | api calls | parent calls | token_source |",
             "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in rep["stages"]:
        lines.append("| %s | %s | %s | %s | %s | %s | %s | %s | %s | %s | %s | %s |" % (
            r["id"], fmt(r["start"]), fmt(r["end"]), fmt(r["wall_s"]), fmt(r["exclusive_s"]), fmt(r["model"]),
            fmt(r["input_tokens"]), fmt(r["output_tokens"]), fmt(r["cache_read_tokens"]), fmt(r["api_calls"]),
            fmt(r["api_calls_parent"]), r["token_source"]))
    lines += ["", "Null token fields carry a `null_reason` in stage-times.json."]
    if rep["unassigned_usage"]:
        lines += ["", "Unassigned usage:"] + ["- %s: %s" % (u["ref"], u["reason"]) for u in rep["unassigned_usage"]]
    return "\n".join(lines) + "\n"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("package_dir")
    ap.add_argument("--state-db", required=True)
    ap.add_argument("--claude-projects", required=True)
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
