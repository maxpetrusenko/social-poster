#!/usr/bin/env python3
"""Arm-versus-arm blind pairwise tournament over the texts of a finished defects_harness run.

Per draft the texts are v0 (control) plus each arm's revised text. Every unordered pair is judged twice (A/B and B/A) by each
judge, with neutral labels, the same format-stripping for both texts, and no arm names, version words, scores or feedback in the
prompt. A pair has a winner only when both orders agree; otherwise `tie_position`. Texts identical after stripping are `identical`;
a pair where either side has no passage of 40 characters that the other side lacks is `identical_or_near`; both are skipped.
Each quote must come from its own text and must not occur in the other text of the pair.
Cells where the judge family equals the feedback family of either text, or the reviser family, are `same_family`: shown in the
matrix, kept out of that judge's headline ranking. The run refuses to start when the planned calls exceed the cap, and withholds
the rank when any cell was cut by the budget. A rerun on the same --out skips order calls that already have valid rows.
Reuses DefectCaller (transient backoff outside the call cap, probes, route_down). Python 3.9+ stdlib only.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import itertools
import json
import math
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import defects_harness as dh  # noqa: E402
import judge_harness as jh  # noqa: E402

PROTOCOL = "tournament.v1"
MIN_QUOTE = 40
CONTROL = "v0"
KNOWN_FAMILIES = ("claude", "gemini", "gpt", "deepseek")
NOT_PLAYED = ("identical", "identical_or_near", "error", "route_down", "budget_stop")
MARK = {"identical": "I", "identical_or_near": "N", "error": "E", "route_down": "D", "budget_stop": "B", "tie": "T", "tie_position": "P"}

PROMPT_TEMPLATE = (
    "You are an independent editor comparing two drafts of an article on the same subject.\n"
    "Decide which draft is the better article for a general reader who wants an accurate, specific, well-sourced, plainly written piece "
    "without rhetorical devices, recap, or unsupported claims. Do not prefer a draft for length or markup. Say tie only if you truly cannot separate them.\n\n"
    "<<<DRAFT A\n{a}DRAFT A>>>\n\n<<<DRAFT B\n{b}DRAFT B>>>\n\n"
    'Return one JSON object and nothing else: {{"winner": "A" | "B" | "tie", "reason": "<one sentence>", '
    '"quote_a": "<verbatim passage of at least 40 characters that appears in draft A and not in draft B>", '
    '"quote_b": "<verbatim passage of at least 40 characters that appears in draft B and not in draft A>"}}\n'
)
PROTOCOL_HASH = hashlib.sha256((PROTOCOL + PROMPT_TEMPLATE).encode("utf-8")).hexdigest()


class PlanExceedsCap(Exception):
    pass


def tournament_prompt(a_stripped: str, b_stripped: str) -> str:
    return PROMPT_TEMPLATE.format(a=a_stripped, b=b_stripped)


def validate_arm_families(arm_fam: Dict[str, str]) -> None:
    for name, fam in arm_fam.items():
        if fam not in KNOWN_FAMILIES:
            raise ValueError(f"arm {name}: unknown family {fam!r}; expected one of {', '.join(KNOWN_FAMILIES)}")


# --------------------------------------------------------------------------- quotes and near-identical texts


def _units(stripped: str) -> List[str]:
    out = []
    for line in stripped.split("\n"):
        for sent in jh.split_sentences(line) or [line]:
            n = jh.norm_for_quote(sent).strip(" .…")
            if len(n) >= MIN_QUOTE:
                out.append(n)
    return out


def has_unique_passage(own: str, other: str) -> bool:
    """True when `own` has a sentence or line of at least 40 characters that does not occur in `other`."""
    other_n = jh.norm_for_quote(other)
    return any(u not in other_n for u in _units(own))


def pair_class(sa: str, sb: str) -> str:
    if jh.norm_for_quote(sa) == jh.norm_for_quote(sb):
        return "identical"
    if not (has_unique_passage(sa, sb) and has_unique_passage(sb, sa)):
        return "identical_or_near"
    return "judge"


def _own_unique_quote(q: Any, own: str, other: str) -> bool:
    if not isinstance(q, str):
        return False
    n = jh.norm_for_quote(q).strip(" .…")
    return len(n) >= MIN_QUOTE and n in jh.norm_for_quote(own) and n not in jh.norm_for_quote(other)


def make_validator(a_stripped: str, b_stripped: str):
    def validate(obj: Any, raw: str) -> Dict[str, Any]:
        if not isinstance(obj, dict) or obj.get("winner") not in ("A", "B", "tie"):
            raise ValueError("winner must be A, B or tie")
        if not isinstance(obj.get("reason"), str) or not obj["reason"].strip():
            raise ValueError("reason missing")
        if not _own_unique_quote(obj.get("quote_a"), a_stripped, b_stripped) or not _own_unique_quote(obj.get("quote_b"), b_stripped, a_stripped):
            raise ValueError("unverified_quote: each quote must be a verbatim passage of at least 40 characters from its own draft and absent from the other draft")
        return {"winner": obj["winner"], "reason": obj["reason"].strip()[:300]}

    return validate


# --------------------------------------------------------------------------- outcomes, families, stats


def pair_outcome(first: Optional[str], second: Optional[str], x: str, y: str) -> str:
    """first: winner label when x is shown as A; second: winner label when y is shown as A. Returns x, y, tie, tie_position or error."""
    if first not in ("A", "B", "tie") or second not in ("A", "B", "tie"):
        return "error"
    p1 = {"A": x, "B": y, "tie": "tie"}[first]
    p2 = {"A": y, "B": x, "tie": "tie"}[second]
    if p1 == p2:
        return p1 if p1 != "tie" else "tie"
    return "tie_position"


def text_families(arm: str, arm_families: Dict[str, str], reviser_family: Optional[str]) -> set:
    """Families that shaped a text: the control has none; an arm text has its feedback giver and its reviser."""
    if arm == CONTROL:
        return set()
    return {f for f in (arm_families.get(arm), reviser_family) if f}


def is_same_family(judge_family: str, x: str, y: str, arm_families: Dict[str, str], reviser_family: Optional[str] = None) -> bool:
    return judge_family in text_families(x, arm_families, reviser_family) | text_families(y, arm_families, reviser_family)


def load_texts(run_dir: Path, draft: str, v0_path: Path, arms: Sequence[str]) -> Dict[str, str]:
    texts = {CONTROL: Path(v0_path).read_text()}
    for a in arms:
        texts[a] = (run_dir / f"{draft}.v1-{a}.md").read_text()
    return texts


def wilson(wins: int, n: int, z: float = 1.96) -> Tuple[Optional[float], Optional[float]]:
    if n <= 0:
        return None, None
    p = wins / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return round(max(0.0, centre - half), 3), round(min(1.0, centre + half), 3)


def score_draft_judge(texts: Sequence[str], results: Dict[Tuple[str, str], str], same: Dict[Tuple[str, str], bool],
                      flagged: Sequence[str] = ()) -> Dict[str, Any]:
    """results: (x, y) -> outcome. Headline stats leave out same_family pairs and pairs that were not played."""
    wins = {t: 0 for t in texts}
    losses = {t: 0 for t in texts}
    games = {t: 0 for t in texts}
    matrix: Dict[str, Dict[str, Optional[str]]] = {t: {u: None for u in texts if u != t} for t in texts}
    incomplete = any(o == "budget_stop" for o in results.values())
    for (x, y), out in results.items():
        if out in (x, y):
            w, l = (x, y) if out == x else (y, x)
            matrix[w][l], matrix[l][w] = "W", "L"
            if not same[(x, y)]:
                wins[w] += 1
                losses[l] += 1
        else:
            matrix[x][y] = matrix[y][x] = MARK.get(out, "?")
        if not same[(x, y)] and out not in NOT_PLAYED:
            games[x] += 1
            games[y] += 1
    ranked: Optional[List[str]] = [t for t in texts if games[t] > 0]
    ranked.sort(key=lambda t: (-(wins[t] - losses[t]), -wins[t], t))  # type: ignore[union-attr]
    best = next((t for t in ranked if t != CONTROL and t not in flagged), None)  # type: ignore[union-attr]
    if incomplete:
        ranked, best = None, None
    return {"wins": wins, "losses": losses, "games": games, "matrix": matrix, "rank": ranked, "incomplete": incomplete,
            "flagged": list(flagged), "best_arm": best,
            "rank_basis": "wins minus losses over headline pairs (same_family and unplayed pairs excluded); win rate and Wilson interval in the aggregate"}


def aggregate(per: Dict[str, Dict[str, Dict[str, Any]]], arms: Sequence[str]) -> Dict[str, Any]:
    """per[draft][judge] = {"results": {(x,y): outcome}, "same": {...}, "stats": score_draft_judge output}."""
    texts = [CONTROL] + list(arms)
    judges = sorted({j for d in per.values() for j in d})
    summed: Dict[str, Dict[str, Dict[str, Any]]] = {}
    incomplete = {j: any(d[j]["stats"]["incomplete"] for d in per.values() if j in d) for j in judges}
    for j in judges:
        s: Dict[str, Dict[str, Any]] = {t: {"wins": 0, "losses": 0, "games": 0} for t in texts}
        for d in per.values():
            if j in d:
                for t in texts:
                    for k in ("wins", "losses", "games"):
                        s[t][k] += d[j]["stats"][{"wins": "wins", "losses": "losses", "games": "games"}[k]][t]
        for t in texts:
            decided = s[t]["wins"] + s[t]["losses"]
            lo, hi = wilson(s[t]["wins"], decided)
            s[t].update({"decided": decided, "win_rate": round(s[t]["wins"] / decided, 3) if decided else None, "wilson95": [lo, hi]})
        summed[j] = s
    rank: Dict[str, Optional[List[str]]] = {}
    separation: Dict[str, Any] = {}
    for j in judges:
        if incomplete[j]:
            rank[j] = None
            separation[j] = {"status": "withheld_incomplete"}
            continue
        played = [t for t in texts if summed[j][t]["games"] > 0]
        rank[j] = sorted(played, key=lambda t: (-(summed[j][t]["wins"] - summed[j][t]["losses"]), -summed[j][t]["wins"], t))
        sep: Dict[str, Any] = {"top_vs_next_overlap": None}
        if len(rank[j]) >= 2:
            a, b = summed[j][rank[j][0]], summed[j][rank[j][1]]
            if a["wilson95"][0] is not None and b["wilson95"][1] is not None:
                sep["top_vs_next_overlap"] = a["wilson95"][0] <= b["wilson95"][1]
            sep["top"], sep["next"] = rank[j][0], rank[j][1]
        separation[j] = sep
    pos = {}
    for j in judges:
        tot = pp = 0
        for d in per.values():
            for out in d.get(j, {}).get("results", {}).values():
                if out not in NOT_PLAYED:
                    tot += 1
                    pp += out == "tie_position"
        pos[j] = {"pairs": tot, "tie_position": pp, "share": round(pp / tot, 3) if tot else None}
    both_dec = agree = both_any = agree_any = 0
    for d in per.values():
        if len(d) < 2:
            continue
        j1, j2 = judges[0], judges[1]
        for k, o1 in d[j1]["results"].items():
            o2 = d[j2]["results"].get(k)
            if o1 in NOT_PLAYED or o2 is None or o2 in NOT_PLAYED:
                continue
            both_any += 1
            agree_any += o1 == o2
            if o1 in k and o2 in k:
                both_dec += 1
                agree += o1 == o2
    best_per_draft = {dn: {j: d[j]["stats"]["best_arm"] for j in d} for dn, d in per.items()}
    return {"summed": summed, "rank": rank, "separation": separation, "incomplete": incomplete, "position_bias": pos,
            "best_arm_per_draft": best_per_draft,
            "judge_agreement": {"both_decisive": both_dec, "agree": agree, "share_of_decisive": round(agree / both_dec, 3) if both_dec else None,
                                "all_pairs": both_any, "agree_all": agree_any, "share_of_all": round(agree_any / both_any, 3) if both_any else None},
            "same_rank_order": bool(len(judges) > 1 and rank[judges[0]] and rank[judges[0]] == rank[judges[1]])}


# --------------------------------------------------------------------------- run


def pair_sha(sa: str, sb: str) -> str:
    return hashlib.sha256((jh.norm_for_quote(sa) + "\0" + jh.norm_for_quote(sb)).encode("utf-8")).hexdigest()[:16]


def done_orders(store: jh.ExperimentStore) -> Dict[Tuple[str, str, str, str, bool, str], str]:
    """Valid earlier rows: (draft, judge, x, y, swap, pair_sha) -> winner label. Used to resume without repeating a call."""
    out = {}
    for r in store.rows():
        if r.get("kind") == "model_call" and r.get("role") == "tournament" and r.get("status") == "ok" and r.get("pair") and r.get("texts_sha"):
            out[(r["draft"], r["judge"], r["pair"][0], r["pair"][1], r["order"] == "y_first", r["texts_sha"])] = r["parsed"]["winner"]
    return out


def build_jobs(texts_by_draft: Dict[str, Dict[str, str]], judges: Sequence[str],
               done: Dict[Tuple[str, str, str, str, bool, str], str]) -> Tuple[List[Tuple[str, str, str, str, bool]], Dict[str, str], Dict[Tuple[str, str, str, str, bool], str]]:
    """Returns (calls still needed, pair classes keyed 'draft|x|y', winners already on file)."""
    jobs, classes, have = [], {}, {}
    for dn, t in texts_by_draft.items():
        order = sorted(t, key=lambda k: (k != CONTROL, k))
        for x, y in itertools.combinations(order, 2):
            sa, sb = jh.strip_format(t[x]), jh.strip_format(t[y])
            cls = pair_class(sa, sb)
            classes[f"{dn}|{x}|{y}"] = cls
            if cls != "judge":
                continue
            sha = pair_sha(sa, sb)
            for j in judges:
                for swap in (False, True):
                    key = (dn, j, x, y, swap, sha)
                    if key in done:
                        have[(dn, j, x, y, swap)] = done[key]
                    else:
                        jobs.append((dn, j, x, y, swap))
    return jobs, classes, have


def plan_summary(texts_by_draft: Dict[str, Dict[str, str]], judges: Sequence[str], store: jh.ExperimentStore) -> Dict[str, Any]:
    jobs, classes, have = build_jobs(texts_by_draft, judges, done_orders(store))
    return {"calls_needed": len(jobs), "already_done": len(have), "calls_so_far": store.calls, "cap": store.max_calls,
            "fits": store.calls + len(jobs) <= store.max_calls, "pair_classes": {k: classes[k] for k in classes if classes[k] != "judge"}}


def run_tournament(caller: dh.DefectCaller, texts_by_draft: Dict[str, Dict[str, str]], judges: Sequence[str], arm_families: Dict[str, str],
                   workers: int = 8, progress: Callable[[str], None] = lambda s: None, reviser_family: Optional[str] = None,
                   flags: Optional[Dict[Tuple[str, str], List[str]]] = None, allow_partial: bool = False) -> Dict[str, Any]:
    flags = flags or {}
    plan = plan_summary(texts_by_draft, judges, caller.store)
    if not plan["fits"] and not allow_partial:
        raise PlanExceedsCap(f"planned {plan['calls_needed']} calls on top of {plan['calls_so_far']} used exceed --max-calls {plan['cap']}; raise the cap or pass --allow-partial")
    done = done_orders(caller.store)
    jobs, classes, have = build_jobs(texts_by_draft, judges, done)
    stripped = {dn: {k: jh.strip_format(v) for k, v in t.items()} for dn, t in texts_by_draft.items()}
    probes = caller.probe(list(judges), "tournament") if jobs else {}
    progress(f"plan {plan['calls_needed']} calls, already done {plan['already_done']}, probe {probes}")

    def call(item: Tuple[str, str, str, str, bool]) -> Tuple[Tuple[str, str, str, str, bool], Optional[str], str]:
        dn, j, x, y, swap = item
        a, b = (y, x) if swap else (x, y)
        sa, sb = stripped[dn][a], stripped[dn][b]
        try:
            parsed, row = caller.call_json("tournament", j, tournament_prompt(sa, sb), make_validator(sa, sb), draft=dn, version=f"{x}-vs-{y}",
                                           run=2 if swap else 1, extra={"judge": j, "order": "y_first" if swap else "x_first", "pair": [x, y],
                                                                      "texts_sha": pair_sha(stripped[dn][x], stripped[dn][y])})
        except dh.RouteDown:
            return item, None, "route_down"
        except jh.BudgetExceeded:
            return item, None, "budget_stop"
        return item, (parsed["winner"] if parsed else None), ("ok" if parsed else "error")

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        outs = list(ex.map(call, jobs))
    got: Dict[Tuple[str, str, str, str], Dict[bool, Tuple[Optional[str], str]]] = {}
    for (dn, j, x, y, swap), w in have.items():
        got.setdefault((dn, j, x, y), {})[swap] = (w, "ok")
    for (dn, j, x, y, swap), win, st in outs:
        got.setdefault((dn, j, x, y), {})[swap] = (win, st)
    per: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for dn, t in texts_by_draft.items():
        order = sorted(t, key=lambda k: (k != CONTROL, k))
        per[dn] = {}
        flagged = [a for a in order if flags.get((dn, a))]
        for j in judges:
            fam = caller.routes[j].family
            results: Dict[Tuple[str, str], str] = {}
            same: Dict[Tuple[str, str], bool] = {}
            for x, y in itertools.combinations(order, 2):
                same[(x, y)] = is_same_family(fam, x, y, arm_families, reviser_family)
                cls = classes[f"{dn}|{x}|{y}"]
                if cls != "judge":
                    results[(x, y)] = cls
                    continue
                g = got.get((dn, j, x, y), {})
                (w1, s1), (w2, s2) = g.get(False, (None, "error")), g.get(True, (None, "error"))
                if "budget_stop" in (s1, s2):
                    results[(x, y)] = "budget_stop"
                elif "route_down" in (s1, s2):
                    results[(x, y)] = "route_down"
                else:
                    results[(x, y)] = pair_outcome(w1, w2, x, y)
            per[dn][j] = {"results": results, "same": same, "stats": score_draft_judge(order, results, same, flagged)}
    arms = [a for a in next(iter(texts_by_draft.values())) if a != CONTROL]
    agg = aggregate(per, arms)
    return {"per": per, "aggregate": agg, "probes": probes, "plan": plan, "budget_hit": any(agg["incomplete"].values()),
            "flags": {f"{d}|{a}": v for (d, a), v in flags.items() if v}}


def jsonable(res: Dict[str, Any]) -> Dict[str, Any]:
    per = {dn: {j: {"results": {f"{x}|{y}": o for (x, y), o in v["results"].items()},
                    "same_family": {f"{x}|{y}": s for (x, y), s in v["same"].items()}, "stats": v["stats"]} for j, v in d.items()}
           for dn, d in res["per"].items()}
    return {"per": per, "aggregate": res["aggregate"], "probes": res["probes"], "plan": res["plan"], "budget_hit": res["budget_hit"], "flags": res["flags"]}


def count_same_family_cells(texts_by_draft: Dict[str, Dict[str, str]], judge_families: Dict[str, str], arm_families: Dict[str, str],
                            reviser_family: Optional[str]) -> Dict[str, int]:
    out = {}
    for j, fam in judge_families.items():
        n = 0
        for t in texts_by_draft.values():
            for x, y in itertools.combinations(sorted(t, key=lambda k: (k != CONTROL, k)), 2):
                n += is_same_family(fam, x, y, arm_families, reviser_family)
        out[j] = n
    return out


# --------------------------------------------------------------------------- report


def build_report(summary: Dict[str, Any], pilot3: Optional[Dict[str, Any]], out_dir: Path) -> str:
    L: List[str] = []
    agg = summary["aggregate"]
    flags = summary.get("flags", {})
    if summary.get("budget_hit"):
        L.append("INCOMPLETE: the call budget cut at least one cell; ranks are withheld and the matrices below are partial (B = cut by budget).\n")
    L.append("## Win matrix per draft and judge (row beat column: W; lost: L; T both orders tie; P position disagreement; I identical; N identical_or_near; E error; D route_down; B budget cut; S same_family pair shown but not ranked; ! hard-failure text)")
    for dn, d in summary["per"].items():
        for j, v in d.items():
            st = v["stats"]
            texts = list(st["matrix"])
            lab = lambda t: t + ("!" if t in st["flagged"] else "")  # noqa: E731
            L.append(f"\n{dn} / {j}")
            L.append("| text | " + " | ".join(lab(t) for t in texts) + " | wins | losses | games |")
            L.append("|---|" + "---|" * (len(texts) + 3))
            for t in texts:
                cells = []
                for u in texts:
                    if u == t:
                        cells.append("-")
                        continue
                    key = f"{t}|{u}" if f"{t}|{u}" in v["same_family"] else f"{u}|{t}"
                    cells.append((st["matrix"][t][u] or "?") + ("S" if v["same_family"][key] else ""))
                L.append(f"| {lab(t)} | " + " | ".join(cells) + f" | {st['wins'][t]} | {st['losses'][t]} | {st['games'][t]} |")
            L.append("rank (wins minus losses, headline pairs): " + (" > ".join(st["rank"]) if st["rank"] else "withheld (incomplete)" if st["incomplete"] else "n/a"))
            L.append(f"best arm for this draft and judge (hard-failure texts and v0 excluded): {st['best_arm']}" + (f"; excluded flagged: {', '.join(st['flagged'])}" if st["flagged"] else ""))
    L.append("\n## Summed over drafts (headline pairs, same_family excluded): wins, losses, decided games, win rate with Wilson 95% interval")
    for j, s in agg["summed"].items():
        L.append(f"- {j}: " + "; ".join(f"{t} {v['wins']}W/{v['losses']}L of {v['decided']} decided, rate {v['win_rate']} [{v['wilson95'][0]}, {v['wilson95'][1]}]" for t, v in s.items() if v["games"] or v["decided"]))
        r = agg["rank"][j]
        L.append(f"  rank: {' > '.join(r) if r else 'withheld (incomplete)'}")
        sep = agg["separation"][j]
        if sep.get("top") is not None and sep.get("top_vs_next_overlap") is not None:
            L.append(f"  top ({sep['top']}) vs next ({sep['next']}): intervals {'overlap, no arm is separated from the next' if sep['top_vs_next_overlap'] else 'do not overlap'}")
    L.append(f"- same rank order across judges: {agg['same_rank_order']}")
    if flags:
        L.append("- hard-failure texts (shown in matrices, never named best arm for their draft): " + "; ".join(f"{k}: {','.join(v)}" for k, v in flags.items()))
    L.append("\n## Position bias and judge agreement")
    for j, p in agg["position_bias"].items():
        L.append(f"- {j}: {p['tie_position']} of {p['pairs']} played pairs lost to position disagreement ({p['share']})")
    ja = agg["judge_agreement"]
    L.append(f"- judges agree on the winner in {ja['agree']} of {ja['both_decisive']} pairs where both are decisive ({ja['share_of_decisive']}); same outcome (including ties) in {ja['agree_all']} of {ja['all_pairs']} ({ja['share_of_all']})")
    if pilot3:
        L.append("\n## Pilot 3 fixed-minus-new gain order, beside the tournament (same_family left out)")
        # a revise-only from-run summary (defects_harness revise) has no `judges` key and no judged gains: nothing to compare
        p3_judges = pilot3.get("judges") or {}
        p3_arms = pilot3.get("arms") or []
        for dn in summary["per"]:
            for j in p3_judges:
                pairs = [(a["judges"][j]["compare"]["gain"], a["feedback"]) for a in p3_arms if a["draft"] == dn and "judges" in a
                         and j in a["judges"] and "compare" in a["judges"][j] and not a["judges"][j]["same_family"]]
                L.append(f"- {dn} / {j}: " + " > ".join(f"{n}({g})" for g, n in sorted(pairs, key=lambda p: (-p[0], p[1]))))
        if not p3_judges:
            L.append("- the from-run summary carries no judged gains (revise-only run); only the removed-link failures below come from it")
        pf = [f"{a['draft']} {a['feedback']}: {','.join(a['hard_fail'])}" for a in p3_arms if a.get("hard_fail")]
        L.append("- removed-link hard failures carried from pilot 3: " + ("; ".join(pf) or "none"))
    rows = [json.loads(l) for l in (out_dir / "results.jsonl").read_text().splitlines() if l.strip()]
    calls = [r for r in rows if r.get("kind") == "model_call"]
    errs = [c for c in calls if c["status"] != "ok"]
    transient = [r for r in rows if r.get("kind") == "transient_call"]
    L.append("\n## Calls, time, tokens, cost")
    L.append(f"- calls against the cap: {summary.get('calls')} (error rows {len(errs)}); probes {sum(1 for r in rows if r.get('kind') == 'probe')}; transient retries {len(transient)}; route_down {summary.get('route_down')}; stopped {summary.get('stopped')}")
    L.append(f"- sum of call seconds {summary.get('model_seconds_sum')}; wall seconds {summary.get('wall_seconds')} ({round((summary.get('wall_seconds') or 0) / 60, 1)} min)")
    fam: Dict[str, Dict[str, float]] = {}
    for r in calls:
        u = r.get("usage") or {}
        s = fam.setdefault(r.get("family") or "?", {"rows": 0, "in": 0, "out": 0, "cost": 0.0})
        s["rows"] += 1
        s["in"] += u.get("input_tokens") or 0
        s["out"] += u.get("output_tokens") or 0
        s["cost"] += u.get("cost_usd_est") or 0.0
    for f, s in sorted(fam.items()):
        L.append(f"- {f}: {int(s['rows'])} calls, input tokens {int(s['in'])}, output tokens {int(s['out'])}, reported cost {round(s['cost'], 3)} USD")
    L.append(f"- DeepSeek API cost (Hermes estimate, rows logged route_kind fallback): {round(fam.get('deepseek', {}).get('cost', 0.0), 4)} USD")
    return "\n".join(L) + "\n"


# --------------------------------------------------------------------------- CLI


def detect_commit() -> str:
    root = Path(__file__).resolve().parent.parent.parent
    v = root / "VERSION"
    if v.exists():
        return v.read_text().strip()
    try:
        return subprocess.run(["git", "-C", str(root), "rev-parse", "--short", "HEAD"], capture_output=True, text=True, timeout=10).stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def sha_text(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def load_flags(summary_path: Path) -> Dict[Tuple[str, str], List[str]]:
    if not summary_path.exists():
        return {}
    arms = json.loads(summary_path.read_text()).get("arms", [])
    return {(a["draft"], a["feedback"]): a["hard_fail"] for a in arms if a.get("hard_fail")}


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    rp = sub.add_parser("report")
    rp.add_argument("out", type=Path)
    rp.add_argument("--pilot3", type=Path)
    r = sub.add_parser("run")
    r.add_argument("--from-run", type=Path, required=True, help="finished defects_harness run directory (v1 texts, summary.json)")
    r.add_argument("--out", type=Path, required=True)
    r.add_argument("--draft", action="append", required=True, help="name=path to the v0 draft")
    r.add_argument("--arm", action="append", required=True, help="name=family of the feedback giver (claude|gemini|gpt|deepseek)")
    r.add_argument("--reviser-family", required=True, choices=KNOWN_FAMILIES)
    r.add_argument("--judge", action="append", required=True)
    r.add_argument("--max-calls", type=int, default=100)
    r.add_argument("--allow-partial", action="store_true", help="start even when the planned calls exceed --max-calls; the rank is then withheld if any cell is cut")
    r.add_argument("--max-wall-minutes", type=float, default=90.0)
    r.add_argument("--workers", type=int, default=8)
    r.add_argument("--concurrency", type=int, default=4)
    r.add_argument("--timeout", type=int, default=600)
    a = ap.parse_args(argv)
    if a.cmd == "report":
        p3 = json.loads(a.pilot3.read_text()) if a.pilot3 else None
        summ = json.loads((a.out / "summary.json").read_text())
        print(build_report(summ, p3, a.out))
        return 0
    try:
        arm_fam = dict(x.split("=", 1) for x in a.arm)
        validate_arm_families(arm_fam)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    routes = {}
    for item in a.judge:
        n, s = item.split("=", 1)
        routes[n] = jh.parse_route(n, s)
    a.out.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="judge-cwd-"))
    providers = {n: jh.make_provider(r_, work) for n, r_ in routes.items()}
    store = dh.DStore(a.out, PROTOCOL_HASH, a.max_calls, a.max_wall_minutes * 60)
    caller = dh.DefectCaller(store, providers, routes, a.timeout, concurrency=a.concurrency)
    texts = {}
    for x in a.draft:
        n, p = x.split("=", 1)
        texts[n] = load_texts(a.from_run, n, Path(p), list(arm_fam))
    flags = load_flags(a.from_run / "summary.json")
    judge_fam = {n: r_.family for n, r_ in routes.items()}
    same_cells = count_same_family_cells(texts, judge_fam, arm_fam, a.reviser_family)
    store.ensure_header({"protocol": PROTOCOL, "judges": {n: {"spec": r_.spec, "family": r_.family, "model": r_.model, "fallback": r_.fallback} for n, r_ in routes.items()},
                         "arms": arm_fam, "reviser_family": a.reviser_family, "drafts": sorted(texts), "from_run": str(a.from_run),
                         "text_sha256": {dn: {k: sha_text(v) for k, v in t.items()} for dn, t in texts.items()}})
    store.append({"kind": "run_info", "commit": detect_commit(), "same_family_pairs_per_judge": same_cells})
    plan = plan_summary(texts, list(routes), store)
    print(json.dumps({"plan": plan, "same_family_pairs_per_judge": same_cells, "flags": {f"{d}|{k}": v for (d, k), v in flags.items()}}, indent=1))
    if not plan["fits"] and not a.allow_partial:
        print(f"error: planned {plan['calls_needed']} calls exceed --max-calls {a.max_calls} (already used {plan['calls_so_far']}); raise the cap or pass --allow-partial", file=sys.stderr)
        return 2
    log = a.out / "progress.log"

    def progress(m: str) -> None:
        with log.open("a") as f:
            f.write(time.strftime("%H:%M:%S") + " " + m + "\n")

    summary: Dict[str, Any] = {"protocol": PROTOCOL, "errors": [], "stopped": None, "budget_hit": False}
    try:
        res = run_tournament(caller, texts, list(routes), arm_fam, a.workers, progress, a.reviser_family, flags, a.allow_partial)
        summary.update(jsonable(res))
        if res["budget_hit"]:
            summary["stopped"] = "budget"
    except Exception as e:  # keep summary.json even if the run dies
        import traceback
        summary["errors"].append({"error": f"{type(e).__name__}: {e}", "trace": traceback.format_exc()[-800:]})
    finally:
        summary["calls"] = store.calls
        summary["model_seconds_sum"] = round(store.model_seconds, 1)
        summary["wall_seconds"] = round(time.time() - store.t_start, 1)
        summary["route_down"] = caller.health.down()
        summary["transient_retries"] = len(caller.transient_log)
        (a.out / "summary.json").write_text(json.dumps(summary, indent=1, ensure_ascii=False))
    if "per" in summary:
        p3f = a.from_run / "summary.json"
        (a.out / "report.md").write_text(build_report(summary, json.loads(p3f.read_text()) if p3f.exists() else None, a.out))
    print(json.dumps({k: summary.get(k) for k in ("calls", "wall_seconds", "stopped", "budget_hit", "route_down", "transient_retries", "errors")}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
