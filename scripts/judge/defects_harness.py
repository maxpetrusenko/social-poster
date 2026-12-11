#!/usr/bin/env python3
"""Defect-enumeration judge harness (protocol defects.v1).

Rubric scoring rewards any fluent draft (pilots 1 and 2: unrevised drafts scored 8.4 to 9.7 where outside
reviewers gave 5 to 6). This protocol asks a judge for faults only and lets code do the counting:

  judge (blind, one text, no scores, no target) -> list of defects with verbatim quotes
  code: verify quotes, drop unverified, reject quote reuse -> 3 runs per text per judge
  code: cluster defects across runs (span overlap + same category); stable = reported in >= 2 runs
  code: score = 10 - sum(weights of stable defects) * k, floored at 0; weights and k live in defects.v1.json
  code: gain per arm = fixed weights - new weights between stable v0 and stable v1 defects

Reuses judge_harness (gates, providers, store, role checks, pairwise, link retention). Python 3.9+ stdlib only.
Transient gateway errors (Hermes restarts) are retried with backoff outside the call cap; a route that stays
down is `route_down`, never an error of the model.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import difflib
import json
import re
import sys
import tempfile
import threading
import time
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import judge_harness as jh  # noqa: E402

HERE = Path(__file__).resolve().parent
DEFAULT_DEFECTS = HERE / "defects.v1.json"
DEFECTS_V1_SHA256 = "c3e72eb883c3b95757b95412a59200b6d76e109246476c953e5021565acbd963"

BACKOFF_SECONDS = (30, 60, 120)
TRANSIENT_MARKERS = ("gateway draining", "not_ready", "gateway shutting down", "gateway inaccessible",
                     "incomplete_control_response", "connection refused")
PROBE_PROMPT = "Reply with the single word: ok"
DEFECT_SYSTEM_NOTE = "You are a careful text judge. Follow the output format exactly. Output only what is asked."


# --------------------------------------------------------------------------- data file and guard


def load_defects(path: Path = DEFAULT_DEFECTS, expected_sha: Optional[str] = DEFECTS_V1_SHA256) -> Tuple[Dict[str, Any], str]:
    raw = Path(path).read_bytes()
    digest = jh.sha256_bytes(raw)
    if expected_sha is not None and digest != expected_sha:
        raise jh.RubricHashMismatch(f"defects file hash {digest} differs from pinned {expected_sha}")
    data = json.loads(raw.decode("utf-8"))
    validate_defects_data(data)
    return data, digest


def validate_defects_data(data: Dict[str, Any]) -> None:
    cats = data.get("categories") or []
    if not 6 <= len(cats) <= 8:
        raise ValueError("taxonomy needs 6 to 8 categories")
    ids = [c["id"] for c in cats]
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate category id")
    for c in cats:
        for key in ("name", "definition", "example"):
            if not c.get(key):
                raise ValueError(f"category {c['id']} lacks {key}")
    sev = data.get("severity") or {}
    if set(sev) != {"major", "minor"} or not all(sev[s]["weight"] > 0 for s in sev):
        raise ValueError("severity needs major and minor with positive weights")
    if not data.get("k") or data["k"] <= 0:
        raise ValueError("k must be positive")
    if not data.get("weights_rationale"):
        raise ValueError("weights_rationale missing")


def category_ids(data: Dict[str, Any]) -> List[str]:
    return [c["id"] for c in data["categories"]]


# --------------------------------------------------------------------------- judge prompt and verification


def render_taxonomy(data: Dict[str, Any], order: Sequence[str]) -> str:
    by_id = {c["id"]: c for c in data["categories"]}
    lines = []
    for cid in order:
        c = by_id[cid]
        lines.append(f"- {cid}: {c['name']}. {c['definition']}\n  Example: \"{c['example']['text']}\" ({c['example']['why']})")
    return "\n".join(lines)


def defect_prompt(data: Dict[str, Any], order: Sequence[str], stripped_text: str) -> str:
    rules = "\n".join(f"- {r}" for r in data["rules"])
    sev = "\n".join(f"- {k}: {v['definition']}" for k, v in data["severity"].items())
    return (
        "You are an independent editor listing the faults in one Medium article. You report faults only.\n\n"
        f"Rules:\n{rules}\n\n"
        f"DEFECT CATEGORIES:\n{render_taxonomy(data, order)}\n\n"
        f"SEVERITY:\n{sev}\n\n"
        "ARTICLE (format-stripped plain text; TITLE, SUBTITLE and SECTION label the headings, [source: host] marks a link):\n"
        "<<<ARTICLE\n" + stripped_text + "ARTICLE>>>\n\n"
        "Return one JSON object and nothing else, shaped exactly like:\n"
        '{"defects": [{"category": "<category id>", "severity": "major" | "minor", "quote": "<verbatim passage, 40 to 300 characters>", "reason": "<one sentence>"}]}\n'
        'Use {"defects": []} when you find none.\n'
    )


def locate_all(norm_text: str, needle: str) -> List[Tuple[int, int]]:
    out, i = [], norm_text.find(needle)
    while i != -1 and needle:
        out.append((i, i + len(needle)))
        i = norm_text.find(needle, i + 1)
    return out


def overlap_len(a: Tuple[int, int], b: Tuple[int, int]) -> int:
    return max(0, min(a[1], b[1]) - max(a[0], b[0]))


def span_overlap_frac(a: Tuple[int, int], b: Tuple[int, int]) -> float:
    shorter = min(a[1] - a[0], b[1] - b[0])
    return overlap_len(a, b) / shorter if shorter > 0 else 0.0


def verify_defects(obj: Any, stripped_text: str, data: Dict[str, Any]) -> Dict[str, Any]:
    """Keep defects whose quote is verbatim (whitespace-normalized) in the text; drop and count the rest.

    A quote may back one defect per call: a later defect whose span overlaps an accepted one is rejected.
    Raises ValueError when the shape is wrong or more than max_unverified_fraction of the items are unverified.
    """
    lim = data["limits"]
    if not isinstance(obj, dict) or not isinstance(obj.get("defects"), list):
        raise ValueError("no defects list")
    reported = obj["defects"]
    items = reported[: lim["max_defects_per_call"]]
    truncated = len(reported) - len(items)
    norm_text = jh.norm_for_quote(stripped_text)
    cats, sevs = set(category_ids(data)), set(data["severity"])
    accepted: List[Dict[str, Any]] = []
    unverified = reuse = 0
    for d in items:
        ok = (isinstance(d, dict) and d.get("category") in cats and d.get("severity") in sevs
              and isinstance(d.get("quote"), str) and isinstance(d.get("reason"), str) and d["reason"].strip())
        q = jh.norm_for_quote(d["quote"]).strip(" .…") if ok else ""
        if not ok or len(q) < lim["min_quote_chars"] or q not in norm_text:
            unverified += 1
            continue
        span = next((s for s in locate_all(norm_text, q) if all(overlap_len(s, (x["start"], x["end"])) == 0 for x in accepted)), None)
        if span is None:
            reuse += 1
            continue
        accepted.append({"category": d["category"], "severity": d["severity"], "quote": q, "reason": d["reason"].strip()[:300],
                         "start": span[0], "end": span[1]})
    frac = unverified / len(items) if items else 0.0
    if frac > lim["max_unverified_fraction"]:
        raise ValueError(f"unverified quotes {unverified}/{len(items)} exceed {lim['max_unverified_fraction']:.0%}")
    return {"items": accepted, "n_reported": len(reported), "n_unverified": unverified, "n_reuse_rejected": reuse,
            "n_truncated": truncated}


def make_defect_validator(data: Dict[str, Any], stripped_text: str) -> Callable[[Any, str], Any]:
    return lambda obj, raw: verify_defects(obj, stripped_text, data)


# --------------------------------------------------------------------------- clustering, stability, score


def cluster_defects(runs: Dict[int, List[Dict[str, Any]]], min_overlap: float = 0.5) -> List[Dict[str, Any]]:
    """Union defects from different runs with the same category and span overlap >= min_overlap of the shorter span."""
    flat: List[Dict[str, Any]] = []
    for run, items in sorted(runs.items()):
        for it in items:
            flat.append(dict(it, run=run))
    parent = list(range(len(flat)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i in range(len(flat)):
        for j in range(i + 1, len(flat)):
            a, b = flat[i], flat[j]
            if a["run"] != b["run"] and a["category"] == b["category"] \
                    and span_overlap_frac((a["start"], a["end"]), (b["start"], b["end"])) >= min_overlap:
                parent[find(i)] = find(j)
    groups: Dict[int, List[Dict[str, Any]]] = {}
    for i, it in enumerate(flat):
        groups.setdefault(find(i), []).append(it)
    clusters = []
    for members in groups.values():
        members.sort(key=lambda m: (m["run"], m["start"]))
        rep = min(members, key=lambda m: (m["end"] - m["start"], m["run"], m["start"]))
        majors = sum(1 for m in members if m["severity"] == "major")
        run_ids = sorted({m["run"] for m in members})
        clusters.append({"category": rep["category"], "severity": "major" if majors * 2 > len(members) else "minor",
                         "runs": run_ids, "n_runs": len(run_ids), "quote": rep["quote"], "start": rep["start"], "end": rep["end"],
                         "reason": rep["reason"], "n_members": len(members)})
    clusters.sort(key=lambda c: (c["start"], c["category"]))
    return clusters


def stable_clusters(clusters: Sequence[Dict[str, Any]], min_runs: int = 2) -> List[Dict[str, Any]]:
    return [c for c in clusters if c["n_runs"] >= min_runs]


def defect_score(defects: Sequence[Dict[str, Any]], data: Dict[str, Any]) -> Dict[str, Any]:
    w = sum(data["severity"][d["severity"]]["weight"] for d in defects)
    per_cat = {cid: 0 for cid in category_ids(data)}
    for d in defects:
        per_cat[d["category"]] += 1
    return {"weight_sum": round(w, 3), "penalty": round(w * data["k"], 3), "score10": round(max(0.0, 10 - w * data["k"]), 3),
            "score_unfloored": round(10 - w * data["k"], 3), "n": len(defects), "per_category": per_cat}


def summarise_cell(run_results: Dict[int, Optional[Dict[str, Any]]], data: Dict[str, Any], expected: int) -> Dict[str, Any]:
    """One (text, judge) cell from run results {run: verified-defects dict or None}. None marks a run that errored or was route_down."""
    ok = {r: v for r, v in run_results.items() if v is not None}
    lim = data["limits"]
    cell: Dict[str, Any] = {"n_ok": len(ok), "expected": expected,
                            "status": "ok" if len(ok) >= expected else ("partial" if len(ok) >= lim["stable_min_runs"] else "insufficient")}
    cell["run_scores"] = {str(r): defect_score(v["items"], data)["score10"] for r, v in sorted(ok.items())}
    cell["runs"] = {str(r): {"n_defects": len(v["items"]), "n_reported": v["n_reported"], "n_unverified": v["n_unverified"],
                             "n_reuse_rejected": v["n_reuse_rejected"], "n_truncated": v["n_truncated"]} for r, v in sorted(ok.items())}
    if cell["status"] == "insufficient":
        return cell
    clusters = cluster_defects({r: v["items"] for r, v in ok.items()}, lim["span_overlap_min"])
    stable = stable_clusters(clusters, lim["stable_min_runs"])
    cell["clusters"] = clusters
    cell["stable"] = stable
    cell["n_clusters"] = len(clusters)
    cell["n_stable"] = len(stable)
    cell["n_single_run_only"] = sum(1 for c in clusters if c["n_runs"] == 1)
    cell["single_run_share"] = round(cell["n_single_run_only"] / len(clusters), 3) if clusters else 0.0
    cell["score"] = defect_score(stable, data)
    cell["per_category_any_run"] = defect_score(clusters, data)["per_category"]
    scores = [v for v in cell["run_scores"].values()]
    cell["run_score_range"] = [min(scores), max(scores)]
    return cell


# --------------------------------------------------------------------------- gain between versions


def quote_overlap(a: str, b: str) -> float:
    """Longest common substring of two quotes as a share of the shorter one."""
    if not a or not b:
        return 0.0
    m = difflib.SequenceMatcher(None, a, b, autojunk=False).find_longest_match(0, len(a), 0, len(b))
    return m.size / min(len(a), len(b))


def compare_versions(stable0: Sequence[Dict[str, Any]], stable1: Sequence[Dict[str, Any]], norm_v0: str, norm_v1: str,
                     data: Dict[str, Any]) -> Dict[str, Any]:
    """Fixed: stable v0 defect whose quote is gone or changed in v1 and is not re-flagged by a stable v1 defect.
    New: stable v1 defect whose span does not overlap any stable v0 defect. `new_in_unchanged_text` marks new defects whose
    quote already stood verbatim in v0 (the v0 judge missed or dropped it, so it is noise, not something the revision added)."""
    thr = data["limits"]["span_overlap_min"]
    w = lambda d: data["severity"][d["severity"]]["weight"]  # noqa: E731
    fixed, kept, new = [], [], []
    for d in stable0:
        gone = d["quote"] not in norm_v1
        reflagged = any(quote_overlap(d["quote"], e["quote"]) >= thr for e in stable1)
        (fixed if gone and not reflagged else kept).append(d)
    for e in stable1:
        if not any(quote_overlap(d["quote"], e["quote"]) >= thr for d in stable0):
            new.append(dict(e, in_unchanged_text=e["quote"] in norm_v0))
    fw, nw = sum(w(d) for d in fixed), sum(w(d) for d in new)
    s0, s1 = defect_score(stable0, data), defect_score(stable1, data)
    cats = {cid: {"fixed": sum(1 for d in fixed if d["category"] == cid), "new": sum(1 for d in new if d["category"] == cid)}
            for cid in category_ids(data)}
    return {"fixed": len(fixed), "fixed_weight": round(fw, 3), "new": len(new), "new_weight": round(nw, 3),
            "new_in_unchanged_text": sum(1 for e in new if e["in_unchanged_text"]), "kept": len(kept),
            "gain": round(fw - nw, 3), "score_v0": s0["score10"], "score_v1": s1["score10"],
            "score_delta": round(s1["score10"] - s0["score10"], 3), "per_category": cats,
            "fixed_items": [{"category": d["category"], "severity": d["severity"], "quote": d["quote"][:120]} for d in fixed],
            "new_items": [{"category": e["category"], "severity": e["severity"], "quote": e["quote"][:120],
                           "in_unchanged_text": e["in_unchanged_text"]} for e in new]}


# --------------------------------------------------------------------------- calibration against outside reviewers


def locate_quote(quote: str, norm_text: str) -> Optional[Tuple[int, int]]:
    """Span of an outside reviewer quote in the (normalized, stripped) judged text: exact match, else the longest
    common block when it covers at least 60% of the quote and 30 characters (links and markup differ between formats)."""
    q = jh.norm_for_quote(jh.strip_format(quote)).strip(" .…")
    if not q:
        return None
    i = norm_text.find(q)
    if i != -1:
        return (i, i + len(q))
    m = difflib.SequenceMatcher(None, norm_text, q, autojunk=False).find_longest_match(0, len(norm_text), 0, len(q))
    if m.size >= 30 and m.size >= 0.6 * len(q):
        return (m.a, m.a + m.size)
    return None


def outside_recall(outside_quotes: Sequence[str], defects: Sequence[Dict[str, Any]], norm_text: str, threshold: float = 0.5) -> Dict[str, Any]:
    spans = [locate_quote(q, norm_text) for q in outside_quotes]
    covered = 0
    for s in spans:
        if s is not None and any(span_overlap_frac(s, (d["start"], d["end"])) >= threshold for d in defects):
            covered += 1
    return {"n_quotes": len(outside_quotes), "n_located": sum(1 for s in spans if s is not None), "n_covered": covered,
            "recall": round(covered / len(outside_quotes), 3) if outside_quotes else None}


# --------------------------------------------------------------------------- transient errors, store, caller


def is_transient(msg: Optional[str]) -> bool:
    low = (msg or "").lower()
    return any(m in low for m in TRANSIENT_MARKERS)


class RouteDown(Exception):
    pass


class RouteHealth:
    def __init__(self) -> None:
        self._down: set = set()
        self._lock = threading.Lock()

    def mark_down(self, route: str) -> None:
        with self._lock:
            self._down.add(route)

    def clear(self, route: str) -> None:
        with self._lock:
            self._down.discard(route)

    def is_down(self, route: str) -> bool:
        with self._lock:
            return route in self._down

    def down(self) -> List[str]:
        with self._lock:
            return sorted(self._down)


class DStore(jh.ExperimentStore):
    """ExperimentStore whose cap counter can be refunded (transient errors) while call numbers keep growing."""

    def __init__(self, *a: Any, **kw: Any) -> None:
        super().__init__(*a, **kw)
        self.seq = max([r.get("call_no", 0) for r in self.rows()] + [0])

    def reserve_call(self) -> int:
        with self.lock:
            if self.calls >= self.max_calls:
                raise jh.BudgetExceeded(f"call cap {self.max_calls} reached")
            if time.time() - self.t_start > self.max_wall:
                raise jh.BudgetExceeded(f"wall-time cap {self.max_wall}s reached")
            self.calls += 1
            self.seq += 1
            return self.seq

    def refund_call(self) -> None:
        with self.lock:
            self.calls -= 1


class DefectCaller(jh.Caller):
    """Caller with transient-error backoff (30, 60, 120 s) that does not burn the call cap, route health and concurrency limits."""

    def __init__(self, store: jh.ExperimentStore, providers: Dict[str, jh.Provider], routes: Dict[str, jh.Route], timeout: int = 600,
                 sleep: Callable[[float], None] = time.sleep, backoffs: Sequence[int] = BACKOFF_SECONDS, concurrency: int = 4):
        super().__init__(store, providers, routes, timeout)
        self.sleep, self.backoffs = sleep, tuple(backoffs)
        self.health = RouteHealth()
        self.sems = {name: threading.Semaphore(concurrency) for name in routes}
        self.transient_log: List[Dict[str, Any]] = []

    def _locked_call(self, route_name: str, prompt: str, timeout: int) -> jh.CallResult:
        with self.sems[route_name]:
            return self.providers[route_name].call(prompt, timeout)

    def _invoke(self, role: str, route_name: str, prompt: str, label: str, ctx: Dict[str, Any]) -> Tuple[int, jh.CallResult]:
        if self.health.is_down(route_name):
            raise RouteDown(route_name)
        for i, wait in enumerate((0,) + self.backoffs):
            if wait:
                self.sleep(wait)
                if self.health.is_down(route_name):
                    raise RouteDown(route_name)
            n = self.store.reserve_call()
            res = self._locked_call(route_name, prompt, self.timeout)
            transient = is_transient(res.error) or (res.error is None and len(res.text) < 400 and is_transient(res.text)
                                                    and jh.extract_json(res.text) is None)
            if transient:
                self.store.refund_call()
                self.store.write_raw(n, f"{label}-transient{i}", res.error or res.text)
                row = {"kind": "transient_call", "call_no": n, "role": role, "route": route_name, "backoff_before_s": wait,
                       "retry_index": i, "error": (res.error or res.text)[:300]}
                row.update(ctx)
                self.store.append(row)
                self.transient_log.append(row)
                continue
            return n, res
        self.health.mark_down(route_name)
        self.store.append({"kind": "route_down", "route": route_name, "role": role, "after_backoffs_s": list(self.backoffs)})
        raise RouteDown(route_name)

    def call_json(self, role: str, route_name: str, prompt: str, validator: Callable[[Any, str], Any], *,  # type: ignore[override]
                  draft: str, version: str, run: int, extra: Optional[Dict[str, Any]] = None) -> Tuple[Optional[Any], Dict[str, Any]]:
        route = self.routes[route_name]
        last_row: Dict[str, Any] = {}
        ctx = {"draft": draft, "version": version, "run": run}
        for attempt in (1, 2):
            n, res = self._invoke(role, route_name, prompt, f"{role}-{draft}-{version}-r{run}-a{attempt}", ctx)
            raw_path = self.store.write_raw(n, f"{role}-{draft}-{version}-r{run}-a{attempt}", res.text or (res.error or ""))
            parsed, perr = None, None
            if res.error is None:
                try:
                    parsed = validator(jh.extract_json(res.text), res.text)
                except ValueError as e:
                    perr = f"invalid: {e}"
            row = self._row(n, role, route, res, raw_path, draft, version, run, attempt)
            row.update({"status": "ok" if (res.error is None and perr is None) else "error", "error": res.error or perr, "parsed": parsed})
            if extra:
                row.update(extra)
            self.store.append(row)
            self.store.add_seconds(res.seconds)
            last_row = row
            if row["status"] == "ok":
                return parsed, row
        return None, last_row

    def call_text(self, role: str, route_name: str, prompt: str, *, draft: str, version: str, run: int = 0,  # type: ignore[override]
                  extra: Optional[Dict[str, Any]] = None) -> Tuple[Optional[str], Dict[str, Any]]:
        route = self.routes[route_name]
        n, res = self._invoke(role, route_name, prompt, f"{role}-{draft}-{version}-r{run}", {"draft": draft, "version": version, "run": run})
        raw_path = self.store.write_raw(n, f"{role}-{draft}-{version}-r{run}", res.text or (res.error or ""))
        row = self._row(n, role, route, res, raw_path, draft, version, run, 1)
        ok = res.error is None and bool(res.text.strip())
        row.update({"status": "ok" if ok else "error", "error": res.error or (None if res.text.strip() else "empty output"), "parsed": None})
        if extra:
            row.update(extra)
        self.store.append(row)
        self.store.add_seconds(res.seconds)
        return (res.text if ok else None), row

    def probe(self, route_names: Sequence[str], batch: str) -> Dict[str, str]:
        """One cheap call per route before a batch. Not counted against the call cap. A route that stays transient through
        the backoff is marked down: the batch skips it instead of burning calls."""
        def one(name: str) -> Tuple[str, str]:
            self.health.clear(name)
            status = "down"
            for i, wait in enumerate((0,) + self.backoffs):
                if wait:
                    self.sleep(wait)
                res = self._locked_call(name, PROBE_PROMPT, min(self.timeout, 180))
                bad = res.error or ("" if res.text.strip() else "empty output")
                self.store.append({"kind": "probe", "batch": batch, "route": name, "retry_index": i, "backoff_before_s": wait,
                                   "status": "ok" if not bad else "error", "error": bad[:200] or None, "seconds": round(res.seconds, 2),
                                   "usage": res.usage})
                self.store.add_seconds(res.seconds)
                if not bad:
                    status = "ok"
                    break
                if not is_transient(bad) and not is_transient(res.text):
                    break  # a hard failure (auth, provider mismatch) will not heal by waiting
            if status != "ok":
                self.health.mark_down(name)
            return name, status

        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(route_names))) as ex:
            return dict(ex.map(one, route_names))


# --------------------------------------------------------------------------- call plan


def plan_calls(n_drafts: int, n_arms: int, judges: Sequence[str], fallback_judges: Sequence[str], runs: int, cap: int,
               margin: float = 0.2) -> Dict[str, Any]:
    """Planned model calls. If total * (1 + margin) exceeds the cap, drop fallback judges on v1 texts first."""
    def count(v1_judges: Sequence[str]) -> Dict[str, int]:
        c = {"detect_v0": n_drafts * len(judges) * runs, "feedback": n_drafts * n_arms, "revise": n_drafts * n_arms,
             "detect_v1": n_drafts * n_arms * len(v1_judges) * runs, "pairwise": n_drafts * n_arms * len(v1_judges) * 2}
        c["total"] = sum(c.values())
        return c

    v1_judges = list(judges)
    plan = count(v1_judges)
    dropped: List[str] = []
    if plan["total"] * (1 + margin) > cap:
        for j in fallback_judges:
            if j in v1_judges:
                v1_judges.remove(j)
                dropped.append(j)
                plan = count(v1_judges)
                if plan["total"] * (1 + margin) <= cap:
                    break
    return {"counts": plan, "judges_v1": v1_judges, "dropped_on_v1": dropped, "cap": cap, "margin": margin,
            "fits": plan["total"] * (1 + margin) <= cap}


# --------------------------------------------------------------------------- feedback arm (format unchanged: ranked defects, quote, fix)


def feedback_prompt_defects(data: Dict[str, Any], md: str, gate_text: str) -> str:
    order = category_ids(data)
    return (
        "You are an editor with no emotional investment in this draft. Say what is not working. Do not rewrite the article.\n"
        "Review the Medium draft below against the defect categories and the deterministic gate report. "
        "Return a ranked list of the most damaging defects, worst first, at most 20.\n"
        "Each defect needs: the defect category id it falls under, a VERBATIM quoted span copied exactly from the draft markdown "
        "(3 to 40 words), and one concrete fix describing the edit to make to that span.\n\n"
        f"DEFECT CATEGORIES:\n{render_taxonomy(data, order)}\n\n"
        f"GATE REPORT (deterministic checks already run on this draft):\n{gate_text}\n\n"
        "<<<DRAFT\n" + md + "\nDRAFT>>>\n\n"
        'Return one JSON object and nothing else: {"defects": [{"rank": 1, "criterion": "<category id>", "quote": "...", "fix": "..."}]}\n'
    )


def make_feedback_validator_defects(md: str, limit: int = 20) -> Callable[[Any, str], Any]:
    def validate(obj: Any, raw: str) -> Dict[str, Any]:
        if not isinstance(obj, dict) or not isinstance(obj.get("defects"), list) or not obj["defects"]:
            raise ValueError("no defects list")
        out = []
        for i, d in enumerate(obj["defects"][:limit], start=1):
            if not isinstance(d, dict) or not all(isinstance(d.get(k), str) and d.get(k).strip() for k in ("criterion", "quote", "fix")):
                raise ValueError(f"defect {i} needs criterion, quote, fix")
            out.append({"rank": i, "criterion": d["criterion"].strip(), "quote": d["quote"], "fix": d["fix"],
                        "quote_found": jh.quote_in_text(d["quote"], md)})
        return {"defects": out, "quotes_found": sum(1 for d in out if d["quote_found"]), "n": len(out)}

    return validate


# --------------------------------------------------------------------------- experiment


@dataclass
class Task:
    key: Tuple[str, str, str, int]  # draft, version, judge, run
    md: str


def detect_one(caller: DefectCaller, data: Dict[str, Any], judge: str, draft: str, version: str, stripped: str, run: int, seed: str) -> Dict[str, Any]:
    """One detect call. Returns {"status": ok|error|route_down, "result": verified-defects dict or None, "error": str}."""
    order = jh.seeded_order(category_ids(data), jh.score_order_seed(seed, draft, run))
    try:
        parsed, row = caller.call_json("judge_defects", judge, defect_prompt(data, order, stripped), make_defect_validator(data, stripped),
                                       draft=draft, version=version, run=run, extra={"taxonomy_order": order, "judge": judge})
    except RouteDown:
        return {"status": "route_down", "result": None, "error": "route_down"}
    except jh.BudgetExceeded as e:
        return {"status": "budget_stop", "result": None, "error": str(e)}
    if parsed is None:
        return {"status": "error", "result": None, "error": str(row.get("error"))[:200]}
    return {"status": "ok", "result": parsed, "error": None}


def run_detect_batch(caller: DefectCaller, data: Dict[str, Any], texts: Dict[Tuple[str, str], str], judges_by_text: Dict[Tuple[str, str], Sequence[str]],
                     runs: int, seed: str, workers: int) -> Dict[Tuple[str, str, str], Dict[str, Any]]:
    """texts: (draft, version) -> markdown. Returns (draft, version, judge) -> cell (summarise_cell output plus status details)."""
    stripped = {k: jh.strip_format(md) for k, md in texts.items()}
    jobs = [(d, v, j, r) for (d, v) in texts for j in judges_by_text[(d, v)] for r in range(1, runs + 1)]
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        outs = list(ex.map(lambda t: (t, detect_one(caller, data, t[2], t[0], t[1], stripped[(t[0], t[1])], t[3], seed)), jobs))
    cells: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    for (d, v) in texts:
        for j in judges_by_text[(d, v)]:
            mine = {t[3]: o for t, o in outs if t[:3] == (d, v, j)}
            cell = summarise_cell({r: o["result"] for r, o in mine.items()}, data, runs)
            statuses = [o["status"] for o in mine.values()]
            cell["run_status"] = {str(r): o["status"] for r, o in sorted(mine.items())}
            cell["run_errors"] = [o["error"] for o in mine.values() if o["error"]]
            if cell["status"] == "insufficient" and statuses and all(s == "route_down" for s in statuses):
                cell["status"] = "route_down"
            cells[(d, v, j)] = cell
    return cells


def cell_public(cell: Dict[str, Any]) -> Dict[str, Any]:
    return cell


def run_arm_revision(caller: DefectCaller, data: Dict[str, Any], cfg: Dict[str, Any], draft: jh.DraftSpec, md0: str, gate0: Dict[str, Any],
                     fb_name: str, fb_route: str, expected_degraded: bool, v0_status: Dict[str, str]) -> Dict[str, Any]:
    """Feedback, revise, gates v1 and link retention for one arm. No judge calls."""
    reviser = cfg["reviser"]
    out_dir: Path = caller.store.dir
    arm: Dict[str, Any] = {"draft": draft.name, "feedback": fb_name, "feedback_route": fb_route, "status": "started", "hard_fail": []}
    verifier_fams = {v: caller.routes[v].family for v in cfg["judges"]}
    role = jh.arm_independence(cfg.get("writer_family"), caller.routes[reviser].family, caller.routes[fb_route].family, verifier_fams, expected_degraded)
    arm["independence"] = role
    caller.store.append({"kind": "arm", "draft": draft.name, "feedback": fb_name, "independence": role["independence"],
                         "reasons": role["reasons"], "cells": role["cells"]})
    gate_text = jh.gate_summary_for_prompt(gate0)
    version = f"v1-{fb_name}"
    try:
        fb, row = caller.call_json("feedback", fb_route, feedback_prompt_defects(data, md0, gate_text), make_feedback_validator_defects(md0),
                                   draft=draft.name, version="v0", run=0, extra={"feedback": fb_name})
    except RouteDown:
        arm["status"] = "feedback_route_down"
        return arm
    arm["feedback_seconds"] = row.get("seconds")
    if fb is None:
        arm["status"] = "feedback_error"
        arm["error"] = str(row.get("error"))[:200]
        return arm
    arm["defects"] = fb["defects"]
    try:
        text, row = caller.call_text("revise", reviser, jh.revise_prompt(md0, fb["defects"], gate_text), draft=draft.name, version=version,
                                     extra={"feedback": fb_name})
    except RouteDown:
        arm["status"] = "revise_route_down"
        return arm
    arm["revise_seconds"] = row.get("seconds")
    if text is None:
        arm["status"] = "revise_error"
        return arm
    md1 = jh.clean_revision(text)
    (out_dir / f"{draft.name}.{version}.md").write_text(md1)
    d = jh.diff_report(md0, md1, fb["defects"], gate0)
    (out_dir / f"{draft.name}.{version}.diff").write_text(d["unified"])
    arm["diff"] = {k: v for k, v in d.items() if k != "unified"}
    gate1 = jh.run_gates(md1, out_dir / f"{draft.name}.{version}.md", out_dir / "links-cache.json", cfg.get("fetch", jh.fetch_link),
                         cfg.get("checker", jh.DEFAULT_V6_CHECKER), cfg.get("check_net", True))
    (out_dir / f"{draft.name}.{version}.gates.json").write_text(json.dumps(gate1, indent=1, ensure_ascii=False))
    arm["gates_v1"] = {"failed_gates": gate1["failed_gates"], "counts": jh.gate_counts(gate1)}
    kept = jh.check_links_kept(md0, md1, fb["defects"])
    arm["links_removed"] = kept
    if kept["count"] > 0:
        arm["hard_fail"].append("links_removed")
    arm["md1"] = md1
    arm["status"] = "revised"
    return arm


def run_pairwise(caller: DefectCaller, judge: str, draft: str, version: str, md0: str, md1: str, fb_name: str) -> Dict[str, Any]:
    try:
        p1, _ = caller.call_json("judge_pairwise", judge, jh.pairwise_prompt(jh.strip_format(md0), jh.strip_format(md1)), jh.validate_pairwise,
                                 draft=draft, version=version, run=1, extra={"order": "v0=A,v1=B", "feedback": fb_name, "judge": judge})
        p2, _ = caller.call_json("judge_pairwise", judge, jh.pairwise_prompt(jh.strip_format(md1), jh.strip_format(md0)), jh.validate_pairwise,
                                 draft=draft, version=version, run=2, extra={"order": "v1=A,v0=B", "feedback": fb_name, "judge": judge})
    except RouteDown:
        return {"v0_first": None, "v1_first": None, "verdict": "route_down"}
    except jh.BudgetExceeded:
        return {"v0_first": None, "v1_first": None, "verdict": "budget_stop"}
    return {"v0_first": p1 and p1["winner"], "v1_first": p2 and p2["winner"],
            "verdict": jh.pairwise_verdict(p1 and p1["winner"], p2 and p2["winner"])}


def build_arm_cells(data: Dict[str, Any], cfg: Dict[str, Any], arm: Dict[str, Any], md0: str, md1: str, v0_cells: Dict[str, Dict[str, Any]],
                    v1_cells: Dict[str, Dict[str, Any]], pairwise: Dict[str, Dict[str, Any]]) -> None:
    norm0, norm1 = jh.norm_for_quote(jh.strip_format(md0)), jh.norm_for_quote(jh.strip_format(md1))
    cells: Dict[str, Any] = {}
    for j in cfg["judges"]:
        same = arm["independence"]["cells"][j] == "same_family"
        c0, c1 = v0_cells.get(j), v1_cells.get(j)
        entry: Dict[str, Any] = {"same_family": same, "pairwise": pairwise.get(j), "v1_status": c1["status"] if c1 else "not_run"}
        if c0 and c1 and c0["status"] in ("ok", "partial") and c1["status"] in ("ok", "partial"):
            entry["compare"] = compare_versions(c0["stable"], c1["stable"], norm0, norm1, data)
            entry["v1_score"] = c1["score"]
            entry["v1_single_run_share"] = c1["single_run_share"]
            entry["v1_run_score_range"] = c1["run_score_range"]
            entry["status"] = "ok" if c0["status"] == c1["status"] == "ok" else "partial"
        else:
            entry["status"] = "route_down" if "route_down" in (c0 and c0["status"], c1 and c1["status"]) else "insufficient"
        cells[j] = entry
    arm["judges"] = cells
    used = {j: e["compare"]["gain"] for j, e in cells.items() if not e["same_family"] and "compare" in e}
    arm["headline"] = {"gain": round(sum(used.values()) / len(used), 3) if used else None, "judges": sorted(used)}


def run_defect_experiment(cfg: Dict[str, Any], data: Dict[str, Any], caller: DefectCaller, drafts: List[jh.DraftSpec],
                          feedback_arms: List[Dict[str, Any]], workers: int = 8, outside: Optional[Dict[str, Any]] = None,
                          on_progress: Callable[[str], None] = lambda s: None) -> Dict[str, Any]:
    out_dir = caller.store.dir
    judges = list(cfg["judges"])
    fallback = [j for j in judges if caller.routes[j].fallback]
    plan = plan_calls(len(drafts), len(feedback_arms), judges, fallback, cfg["runs"], caller.store.max_calls)
    summary: Dict[str, Any] = {"protocol": "defects.v1", "defects_hash": caller.store.rubric_hash, "plan": plan, "drafts": {}, "arms": [], "stopped": None,
                               "errors": [], "route_down": [], "probes": {}, "k": data["k"], "weights": {s: v["weight"] for s, v in data["severity"].items()},
                               "judges": {j: {"family": caller.routes[j].family, "model": caller.routes[j].model, "fallback": caller.routes[j].fallback}
                                          for j in judges}}
    caller.store.ensure_header({"seed": cfg["seed"], "judges": sorted(judges), "judges_v1": sorted(plan["judges_v1"]), "runs": cfg["runs"],
                                "reviser": cfg["reviser"], "arms": sorted(a["name"] for a in feedback_arms),
                                "drafts": sorted(d.name for d in drafts)})
    on_progress(f"plan {plan['counts']} judges_v1 {plan['judges_v1']} dropped {plan['dropped_on_v1']} cap {plan['cap']}")
    try:
        md0s: Dict[str, str] = {}
        gates0: Dict[str, Dict[str, Any]] = {}
        for d in drafts:
            md = d.path.read_text()
            md0s[d.name] = md
            g = jh.run_gates(md, d.path, out_dir / "links-cache.json", cfg.get("fetch", jh.fetch_link), cfg.get("checker", jh.DEFAULT_V6_CHECKER),
                             cfg.get("check_net", True))
            gates0[d.name] = g
            (out_dir / f"{d.name}.v0.gates.json").write_text(json.dumps(g, indent=1, ensure_ascii=False))
            caller.store.append({"kind": "gate", "draft": d.name, "version": "v0", "failed_gates": g["failed_gates"], "counts": jh.gate_counts(g)})
        # ---- batch 1: detect on v0
        summary["probes"]["batch1"] = caller.probe(judges, "batch1_detect_v0")
        on_progress(f"batch1 probe {summary['probes']['batch1']}")
        v0_cells = run_detect_batch(caller, data, {(d.name, "v0"): md0s[d.name] for d in drafts}, {(d.name, "v0"): judges for d in drafts},
                                    cfg["runs"], cfg["seed"], workers)
        for d in drafts:
            summary["drafts"][d.name] = {"gates_v0": {"failed_gates": gates0[d.name]["failed_gates"], "counts": jh.gate_counts(gates0[d.name])},
                                         "v0": {j: v0_cells[(d.name, "v0", j)] for j in judges}}
            if outside and d.name in outside:
                norm = jh.norm_for_quote(jh.strip_format(md0s[d.name]))
                cal = {"outside_scores": outside[d.name].get("scores"), "judges": {}}
                for j in judges:
                    c = v0_cells[(d.name, "v0", j)]
                    if c["status"] in ("ok", "partial"):
                        cal["judges"][j] = {"v0_score": c["score"]["score10"], "n_stable": c["n_stable"],
                                            "recall_stable": outside_recall(outside[d.name]["weakness_quotes"], c["stable"], norm),
                                            "recall_any_run": outside_recall(outside[d.name]["weakness_quotes"], c["clusters"], norm)}
                summary["drafts"][d.name]["calibration"] = cal
        on_progress("batch1 done calls=%d" % caller.store.calls)
        # ---- batch 2: feedback + revise
        route_names = sorted({a["route"] for a in feedback_arms} | {cfg["reviser"]})
        summary["probes"]["batch2"] = caller.probe(route_names, "batch2_feedback_revise")
        on_progress(f"batch2 probe {summary['probes']['batch2']}")

        def arm_job(item: Tuple[jh.DraftSpec, Dict[str, Any]]) -> Dict[str, Any]:
            d, a = item
            if not any(v0_cells[(d.name, "v0", j)]["status"] in ("ok", "partial") for j in judges):
                return {"draft": d.name, "feedback": a["name"], "status": "skipped_v0_missing"}
            try:
                return run_arm_revision(caller, data, cfg, d, md0s[d.name], gates0[d.name], a["name"], a["route"], a.get("expected_degraded", False), {})
            except jh.BudgetExceeded as e:
                return {"draft": d.name, "feedback": a["name"], "status": "budget_stop", "error": str(e)}
            except jh.RoleViolation as e:
                return {"draft": d.name, "feedback": a["name"], "status": "role_violation", "error": str(e)}
            except Exception as e:
                return {"draft": d.name, "feedback": a["name"], "status": "error", "error": f"{type(e).__name__}: {e}", "trace": traceback.format_exc()[-800:]}

        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            arms = list(ex.map(arm_job, [(d, a) for d in drafts for a in feedback_arms]))
        on_progress("batch2 done calls=%d arms=%s" % (caller.store.calls, [(a["draft"], a["feedback"], a["status"]) for a in arms]))
        # ---- batch 3: detect on v1 + pairwise
        revised = [a for a in arms if a["status"] == "revised"]
        j1 = plan["judges_v1"]
        summary["probes"]["batch3"] = caller.probe(j1, "batch3_detect_v1") if revised else {}
        on_progress(f"batch3 probe {summary['probes']['batch3']}")
        texts = {(a["draft"], f"v1-{a['feedback']}"): a["md1"] for a in revised}
        v1_cells = run_detect_batch(caller, data, texts, {k: j1 for k in texts}, cfg["runs"], cfg["seed"], workers) if texts else {}

        def pw_job(t: Tuple[Dict[str, Any], str]) -> Tuple[str, str, str, Dict[str, Any]]:
            a, j = t
            return a["draft"], a["feedback"], j, run_pairwise(caller, j, a["draft"], f"v1-{a['feedback']}", md0s[a["draft"]], a["md1"], a["feedback"])

        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            pw = {(d, f, j): r for d, f, j, r in ex.map(pw_job, [(a, j) for a in revised for j in j1])}
        for a in arms:
            if a["status"] == "revised":
                dn, ver = a["draft"], f"v1-{a['feedback']}"
                md1 = texts[(dn, ver)]
                build_arm_cells(data, cfg, a, md0s[dn], md1, {j: v0_cells[(dn, "v0", j)] for j in judges},
                                {j: v1_cells[(dn, ver, j)] for j in j1 if (dn, ver, j) in v1_cells},
                                {j: pw[(dn, a["feedback"], j)] for j in j1})
                a.pop("md1", None)
                a["status"] = "done"
        summary["arms"] = arms
        summary["v1_cells"] = {f"{d}|{v}|{j}": c for (d, v, j), c in v1_cells.items()}
    except Exception as e:
        summary["errors"].append({"stage": "run", "error": f"{type(e).__name__}: {e}", "trace": traceback.format_exc()[-800:]})
    finally:
        for a in summary["arms"]:
            a.pop("md1", None)
        summary["route_down"] = caller.health.down()
        summary["transient_retries"] = len(caller.transient_log)
        summary["calls"] = caller.store.calls
        summary["model_seconds_sum"] = round(caller.store.model_seconds, 1)
        summary["wall_seconds"] = round(time.time() - caller.store.t_start, 1)
        if any(a.get("status") == "budget_stop" for a in summary["arms"]):
            summary["stopped"] = "budget"
        (out_dir / "summary.json").write_text(json.dumps(summary, indent=1, ensure_ascii=False))
    return summary


def run_revise_only(cfg: Dict[str, Any], data: Dict[str, Any], caller: DefectCaller, drafts: List[jh.DraftSpec],
                    feedback_arms: List[Dict[str, Any]], workers: int = 8,
                    on_progress: Callable[[str], None] = lambda s: None) -> Dict[str, Any]:
    """Feedback, revise, gates v1 and link retention for every draft and arm. No defect judging and no judge calls, so a
    tournament (tournament.py run --from-run) can be prepared without a custom driver. Writes <draft>.v1-<arm>.md,
    .diff, .gates.json and summary.json (protocol defects.v1-revise-only; it has no `judges` key)."""
    out_dir = caller.store.dir
    summary: Dict[str, Any] = {"protocol": "defects.v1-revise-only", "defects_hash": caller.store.rubric_hash, "arms": [], "errors": [],
                               "route_down": [], "probes": {}, "stopped": None}
    caller.store.ensure_header({"seed": cfg["seed"], "reviser": cfg["reviser"], "arms": sorted(a["name"] for a in feedback_arms),
                                "drafts": sorted(d.name for d in drafts), "stage": "revise_only"})
    try:
        md0s: Dict[str, str] = {}
        gates0: Dict[str, Dict[str, Any]] = {}
        for d in drafts:
            md0s[d.name] = d.path.read_text()
            gates0[d.name] = jh.run_gates(md0s[d.name], d.path, out_dir / "links-cache.json", cfg.get("fetch", jh.fetch_link),
                                          cfg.get("checker", jh.DEFAULT_V6_CHECKER), cfg.get("check_net", True))
            (out_dir / f"{d.name}.v0.gates.json").write_text(json.dumps(gates0[d.name], indent=1, ensure_ascii=False))
        route_names = sorted({a["route"] for a in feedback_arms} | {cfg["reviser"]})
        summary["probes"]["revise"] = caller.probe(route_names, "revise_only")
        on_progress(f"revise-only probe {summary['probes']['revise']}")

        def arm_job(item: Tuple[jh.DraftSpec, Dict[str, Any]]) -> Dict[str, Any]:
            d, a = item
            try:
                arm = run_arm_revision(caller, data, cfg, d, md0s[d.name], gates0[d.name], a["name"], a["route"], a.get("expected_degraded", False), {})
            except jh.BudgetExceeded as e:
                return {"draft": d.name, "feedback": a["name"], "status": "budget_stop", "error": str(e)}
            except jh.RoleViolation as e:
                return {"draft": d.name, "feedback": a["name"], "status": "role_violation", "error": str(e)}
            except Exception as e:
                return {"draft": d.name, "feedback": a["name"], "status": "error", "error": f"{type(e).__name__}: {e}", "trace": traceback.format_exc()[-800:]}
            arm.pop("md1", None)
            return arm

        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            summary["arms"] = list(ex.map(arm_job, [(d, a) for d in drafts for a in feedback_arms]))
        on_progress("revise-only done calls=%d arms=%s" % (caller.store.calls, [(a["draft"], a["feedback"], a["status"]) for a in summary["arms"]]))
    except Exception as e:
        summary["errors"].append({"stage": "run", "error": f"{type(e).__name__}: {e}", "trace": traceback.format_exc()[-800:]})
    finally:
        summary["route_down"] = caller.health.down()
        summary["transient_retries"] = len(caller.transient_log)
        summary["calls"] = caller.store.calls
        summary["model_seconds_sum"] = round(caller.store.model_seconds, 1)
        summary["wall_seconds"] = round(time.time() - caller.store.t_start, 1)
        if any(a.get("status") == "budget_stop" for a in summary["arms"]):
            summary["stopped"] = "budget"
        (out_dir / "summary.json").write_text(json.dumps(summary, indent=1, ensure_ascii=False))
    return summary


# --------------------------------------------------------------------------- report


def classify_error(msg: Optional[str]) -> str:
    low = (msg or "").lower()
    if is_transient(low):
        return "transient_gateway"
    if "unverified quotes" in low:
        return "too_many_unverified_quotes"
    if "no defects list" in low or "malformed" in low:
        return "malformed_output"
    if "fallback: requested provider" in low:
        return "provider_mismatch"
    if "timeout" in low:
        return "timeout"
    if "empty output" in low:
        return "empty_output"
    return "other"


def build_defect_report(out_dir: Path) -> str:
    summ = json.loads((out_dir / "summary.json").read_text())
    rows = [json.loads(l) for l in (out_dir / "results.jsonl").read_text().splitlines() if l.strip()]
    calls = [r for r in rows if r.get("kind") == "model_call"]
    transient = [r for r in rows if r.get("kind") == "transient_call"]
    probes = [r for r in rows if r.get("kind") == "probe"]
    judges = list(summ.get("judges", {}))
    L: List[str] = []
    L.append("## v0 per draft and judge (stable defects, score by code, outside calibration)")
    L.append("| draft | judge | cell | stable | clusters | single-run only | score | run scores | outside scores | recall stable | recall any run | per-category stable |")
    L.append("|---|---|---|---|---|---|---|---|---|---|---|---|")
    for dn, d in summ["drafts"].items():
        cal = d.get("calibration", {})
        for j in judges:
            c = d["v0"][j]
            if "score" not in c:
                L.append(f"| {dn} | {j} | {c['status']} | - | - | - | - | - | {cal.get('outside_scores')} | - | - | - |")
                continue
            cj = cal.get("judges", {}).get(j, {})
            rs, ra = cj.get("recall_stable", {}), cj.get("recall_any_run", {})
            cats = " ".join(f"{k[:6]}={v}" for k, v in c["score"]["per_category"].items() if v)
            L.append("| {} | {} | {} | {} | {} | {} ({}) | {} (unfloored {}) | {} | {} | {}/{} | {}/{} | {} |".format(
                dn, j, c["status"], c["n_stable"], c["n_clusters"], c["n_single_run_only"], c["single_run_share"], c["score"]["score10"], c["score"]["score_unfloored"],
                c["run_scores"], cal.get("outside_scores"), rs.get("n_covered"), rs.get("n_quotes"), ra.get("n_covered"), ra.get("n_quotes"), cats or "-"))
    L.append("")
    L.append("## Per arm and judge (gain = fixed weights minus new weights, by code)")
    L.append("| draft | feedback | judge | cell | fixed | new (of which in unchanged text) | gain | score v0 -> v1 (delta) | v1 run-score range | pairwise v0 first / v1 first | verdict |")
    L.append("|---|---|---|---|---|---|---|---|---|---|---|")
    for a in summ["arms"]:
        if "judges" not in a:
            L.append(f"| {a['draft']} | {a['feedback']} | - | {a['status']} | - | - | - | - | - | - | - |")
            continue
        for j, e in a["judges"].items():
            cp = e.get("compare")
            pw = e.get("pairwise") or {}
            cellname = "same_family" if e["same_family"] else e["status"]
            if cp is None:
                L.append(f"| {a['draft']} | {a['feedback']} | {j} | {cellname} | - | - | - | - | - | {pw.get('v0_first')} / {pw.get('v1_first')} | {pw.get('verdict')} |")
                continue
            L.append("| {} | {} | {} | {} | {} ({}) | {} ({}) ({}) | {} | {} -> {} ({}) | {} | {} / {} | {} |".format(
                a["draft"], a["feedback"], j, cellname, cp["fixed"], cp["fixed_weight"], cp["new"], cp["new_weight"], cp["new_in_unchanged_text"], cp["gain"],
                cp["score_v0"], cp["score_v1"], cp["score_delta"], e.get("v1_run_score_range"), pw.get("v0_first"), pw.get("v1_first"), pw.get("verdict")))
    L.append("")
    L.append("## Arm headline, gates, link retention, prose-ban sub-score")
    L.append("| draft | feedback | headline gain (non-same_family judges) | hard fail | links removed (uncited) | gate fails v0 -> v1 | prose-ban score v0 -> v1 (hits) | edit blocks outside cited spans |")
    L.append("|---|---|---|---|---|---|---|---|")
    for a in summ["arms"]:
        d = summ["drafts"].get(a["draft"], {})
        g0, g1 = d.get("gates_v0", {}), a.get("gates_v1") or {}
        h = a.get("headline") or {}
        L.append("| {} | {} | {} {} | {} | {} | {} -> {} | {} -> {} ({} -> {}) | {} |".format(
            a["draft"], a["feedback"], h.get("gain"), ",".join(h.get("judges", [])), ",".join(a.get("hard_fail", [])) or "-",
            (a.get("links_removed") or {}).get("count"), len(g0.get("failed_gates", [])), len(g1.get("failed_gates", [])),
            g0.get("counts", {}).get("prose_ban_score10"), (g1.get("counts") or {}).get("prose_ban_score10"),
            g0.get("counts", {}).get("prose_ban_hits"), (g1.get("counts") or {}).get("prose_ban_hits"), (a.get("diff") or {}).get("out_of_scope_blocks")))
    L.append("")
    L.append("## Arm order by gain per draft and judge (same_family cells left out)")
    for dn in summ["drafts"]:
        orders: Dict[str, List[str]] = {}
        for j in judges:
            pairs = [(a["judges"][j]["compare"]["gain"], a["feedback"]) for a in summ["arms"]
                     if a["draft"] == dn and "judges" in a and "compare" in a["judges"].get(j, {}) and not a["judges"][j]["same_family"]]
            orders[j] = [f"{n}({g})" for g, n in sorted(pairs, key=lambda p: (-p[0], p[1]))]
        same = len({tuple(x.split("(")[0] for x in o) for o in orders.values()}) == 1 and all(orders.values())
        L.append(f"- {dn}: " + "; ".join(f"{j}: {' > '.join(o) or 'n/a'}" for j, o in orders.items()) + f"; same order across judges: {same}")
    L.append("")
    L.append("## Calls, time, tokens, cost, errors")
    errs = [c for c in calls if c["status"] != "ok"]
    by_type: Dict[str, int] = {}
    for c in errs:
        by_type[classify_error(c.get("error"))] = by_type.get(classify_error(c.get("error")), 0) + 1
    for t in transient:
        by_type["transient_gateway(not counted)"] = by_type.get("transient_gateway(not counted)", 0) + 1
    L.append(f"- model calls counted against the cap: {summ.get('calls')} (rows {len(calls)}; error rows {len(errs)}); probes (outside cap): {len(probes)}; transient retries (outside cap): {len(transient)}")
    L.append(f"- errors by type: {json.dumps(by_type, sort_keys=True)}; route_down: {summ.get('route_down')}; plan: {json.dumps(summ.get('plan', {}).get('counts'))}")
    L.append(f"- sum of call seconds {summ.get('model_seconds_sum')}; wall seconds {summ.get('wall_seconds')} ({round((summ.get('wall_seconds') or 0) / 60, 1)} min)")
    fam: Dict[str, Dict[str, float]] = {}
    for r in calls + probes:
        f = r.get("family") or next((v["family"] for k, v in summ["judges"].items() if k == r.get("route")), r.get("route"))
        u = r.get("usage") or {}
        s = fam.setdefault(f, {"rows": 0, "in": 0, "out": 0, "cost_est": 0.0})
        s["rows"] += 1
        s["in"] += u.get("input_tokens") or 0
        s["out"] += u.get("output_tokens") or 0
        s["cost_est"] += u.get("cost_usd_est") or u.get("cost_usd_list") or 0.0
    for f, s in sorted(fam.items()):
        L.append(f"- {f}: rows {s['rows']}, input tokens {int(s['in'])}, output tokens {int(s['out'])}, reported cost {round(s['cost_est'], 3)} USD (deepseek is the paid API; gemini and claude are subscription, figures notional)")
    ds = [r for r in calls + probes if r.get("family") == "deepseek"]
    ds_cost = sum((r.get("usage") or {}).get("cost_usd_est") or 0 for r in ds)
    L.append(f"- DeepSeek API cost (Hermes estimate, every row logged route_kind fallback): {round(ds_cost, 4)} USD over {len(ds)} rows")
    n_dr = max(len(summ["drafts"]), 1)
    L.append(f"- projection to 8 drafts (x{round(8 / n_dr, 1)} of this run): {round((summ.get('calls') or 0) * 8 / n_dr)} calls, about {round((summ.get('wall_seconds') or 0) * 8 / n_dr / 60)} min wall at the same concurrency, DeepSeek about {round(ds_cost * 8 / n_dr, 3)} USD")
    return "\n".join(L) + "\n"


# --------------------------------------------------------------------------- CLI


def _parse_routes(a: argparse.Namespace) -> Tuple[Dict[str, jh.Route], List[str], List[Dict[str, Any]], str]:
    routes: Dict[str, jh.Route] = {}
    rev_name, rev_spec = a.reviser.split("=", 1)
    routes[rev_name] = jh.parse_route(rev_name, rev_spec)
    judge_names = []
    for item in getattr(a, "judge", None) or []:
        vn, vs = item.split("=", 1)
        routes[vn] = jh.parse_route(vn, vs)
        judge_names.append(vn)
    arms: List[Dict[str, Any]] = []
    for item in getattr(a, "feedback", None) or []:
        name, spec = item.split("=", 1)
        degraded = spec.endswith(",degraded")
        spec = spec.replace(",degraded", "")
        if spec == "SELF":
            arms.append({"name": name, "route": rev_name, "expected_degraded": True})
            continue
        routes[name] = jh.parse_route(name, spec)
        arms.append({"name": name, "route": name, "expected_degraded": degraded})
    return routes, judge_names, arms, rev_name


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    rp = sub.add_parser("report", help="markdown tables from a finished run directory")
    rp.add_argument("out", type=Path)
    for name in ("run", "smoke"):
        r = sub.add_parser(name, help="run the experiment" if name == "run" else "one detect call per judge on one draft")
        r.add_argument("--out", type=Path, required=True)
        r.add_argument("--defects", type=Path, default=DEFAULT_DEFECTS)
        r.add_argument("--draft", action="append", required=True, help="name=path")
        r.add_argument("--reviser", default="sonnet=claude:sonnet")
        r.add_argument("--judge", action="append", required=True, help="name=route spec[,fallback]")
        r.add_argument("--seed", default="defects-v1")
        r.add_argument("--timeout", type=int, default=600)
        r.add_argument("--concurrency", type=int, default=4)
        if name == "run":
            r.add_argument("--feedback", action="append", required=True, help="name=route spec[,degraded]; SELF reuses the reviser")
            r.add_argument("--runs", type=int, default=3)
            r.add_argument("--max-calls", type=int, default=150)
            r.add_argument("--max-wall-minutes", type=float, default=120.0)
            r.add_argument("--workers", type=int, default=8)
            r.add_argument("--writer-family", default="unknown")
            r.add_argument("--outside", type=Path, help="json: draft -> {scores, weakness_quotes}")
    vp = sub.add_parser("revise", help="feedback, revise, gates and link retention only (no defect judging); prepares a tournament --from-run directory")
    vp.add_argument("--out", type=Path, required=True)
    vp.add_argument("--defects", type=Path, default=DEFAULT_DEFECTS)
    vp.add_argument("--draft", action="append", required=True, help="name=path")
    vp.add_argument("--reviser", default="sonnet=claude:sonnet")
    vp.add_argument("--feedback", action="append", required=True, help="name=route spec[,degraded]; SELF reuses the reviser")
    vp.add_argument("--seed", default="defects-v1")
    vp.add_argument("--timeout", type=int, default=600)
    vp.add_argument("--concurrency", type=int, default=4)
    vp.add_argument("--max-calls", type=int, default=150)
    vp.add_argument("--max-wall-minutes", type=float, default=120.0)
    vp.add_argument("--workers", type=int, default=8)
    vp.add_argument("--writer-family", default="unknown")
    a = ap.parse_args(argv)
    if a.cmd == "report":
        print(build_defect_report(a.out))
        return 0
    data, dhash = load_defects(a.defects)
    a.out.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="judge-cwd-"))
    routes, judge_names, arms, rev_name = _parse_routes(a)
    providers = {n: jh.make_provider(r_, work) for n, r_ in routes.items()}
    store = DStore(a.out, dhash, getattr(a, "max_calls", 20), getattr(a, "max_wall_minutes", 30.0) * 60)
    caller = DefectCaller(store, providers, routes, a.timeout, concurrency=a.concurrency)
    drafts = [jh.DraftSpec(x.split("=", 1)[0], Path(x.split("=", 1)[1])) for x in a.draft]
    if a.cmd == "smoke":
        d = drafts[0]
        md = d.path.read_text()
        print(json.dumps({"probe": caller.probe(judge_names, "smoke")}))
        stripped = jh.strip_format(md)
        res = {}
        for j in judge_names:
            o = detect_one(caller, data, j, d.name, "v0", stripped, 1, a.seed)
            items = (o["result"] or {}).get("items", [])
            res[j] = {"status": o["status"], "error": o["error"], "n_defects": len(items),
                      "n_reported": (o["result"] or {}).get("n_reported"), "n_unverified": (o["result"] or {}).get("n_unverified"),
                      "score_single_run": defect_score(items, data)["score10"] if o["result"] else None,
                      "per_category": defect_score(items, data)["per_category"] if o["result"] else None}
        print(json.dumps({"smoke": res, "calls": store.calls, "transient": len(caller.transient_log)}, indent=1))
        return 0
    if a.cmd == "revise":
        cfg = {"reviser": rev_name, "judges": [], "runs": 0, "seed": a.seed, "writer_family": a.writer_family}
        log_path = a.out / "progress.log"

        def progress_r(msg: str) -> None:
            with log_path.open("a") as f:
                f.write(time.strftime("%H:%M:%S") + " " + msg + "\n")

        summary = run_revise_only(cfg, data, caller, drafts, arms, a.workers, progress_r)
        print(json.dumps({k: summary.get(k) for k in ("calls", "model_seconds_sum", "wall_seconds", "stopped", "errors", "route_down", "transient_retries")}, indent=1))
        return 0
    cfg = {"reviser": rev_name, "judges": judge_names, "runs": a.runs, "seed": a.seed, "writer_family": a.writer_family}
    outside = json.loads(a.outside.read_text()) if a.outside else None
    log_path = a.out / "progress.log"

    def progress(msg: str) -> None:
        with log_path.open("a") as f:
            f.write(time.strftime("%H:%M:%S") + " " + msg + "\n")

    summary = run_defect_experiment(cfg, data, caller, drafts, arms, a.workers, outside, progress)
    (a.out / "report.md").write_text(build_defect_report(a.out))
    print(json.dumps({k: summary.get(k) for k in ("calls", "model_seconds_sum", "wall_seconds", "stopped", "errors", "route_down", "transient_retries")}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
