#!/usr/bin/env python3
"""Arm-versus-arm blind pairwise tournament over the texts of a finished defects_harness run.

Per draft the texts are v0 (control) plus each arm's revised text. Every unordered pair is judged twice (A/B and B/A) by each
judge, with neutral labels, the same format-stripping for both texts, and no arm names, version words, scores or feedback in the
prompt. A pair has a winner only when both orders agree; otherwise `tie_position`. Byte-identical texts are `identical` and skipped.
Cells where the judge family equals the feedback family of either text are `same_family`: kept out of that judge's headline ranking.
Reuses DefectCaller (transient backoff outside the call cap, probes, route_down). Python 3.9+ stdlib only.
"""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import sys
import tempfile
import time
import concurrent.futures
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import defects_harness as dh  # noqa: E402
import judge_harness as jh  # noqa: E402

PROTOCOL = "tournament.v1"
MIN_QUOTE = 40
CONTROL = "v0"

PROMPT_TEMPLATE = (
    "You are an independent editor comparing two drafts of an article on the same subject.\n"
    "Decide which draft is the better article for a general reader who wants an accurate, specific, well-sourced, plainly written piece "
    "without rhetorical devices, recap, or unsupported claims. Do not prefer a draft for length or markup. Say tie only if you truly cannot separate them.\n\n"
    "<<<DRAFT A\n{a}DRAFT A>>>\n\n<<<DRAFT B\n{b}DRAFT B>>>\n\n"
    'Return one JSON object and nothing else: {{"winner": "A" | "B" | "tie", "reason": "<one sentence>", '
    '"quote_a": "<verbatim passage of at least 40 characters from draft A>", "quote_b": "<verbatim passage of at least 40 characters from draft B>"}}\n'
)
PROTOCOL_HASH = hashlib.sha256((PROTOCOL + PROMPT_TEMPLATE).encode("utf-8")).hexdigest()


def tournament_prompt(a_stripped: str, b_stripped: str) -> str:
    return PROMPT_TEMPLATE.format(a=a_stripped, b=b_stripped)


def _quote_ok(q: Any, stripped: str) -> bool:
    if not isinstance(q, str):
        return False
    n = jh.norm_for_quote(q).strip(" .…")
    return len(n) >= MIN_QUOTE and n in jh.norm_for_quote(stripped)


def make_validator(a_stripped: str, b_stripped: str):
    def validate(obj: Any, raw: str) -> Dict[str, Any]:
        if not isinstance(obj, dict) or obj.get("winner") not in ("A", "B", "tie"):
            raise ValueError("winner must be A, B or tie")
        if not isinstance(obj.get("reason"), str) or not obj["reason"].strip():
            raise ValueError("reason missing")
        if not _quote_ok(obj.get("quote_a"), a_stripped) or not _quote_ok(obj.get("quote_b"), b_stripped):
            raise ValueError("unverified_quote: quote_a or quote_b is not a verbatim passage of at least 40 characters")
        return {"winner": obj["winner"], "reason": obj["reason"].strip()[:300]}

    return validate


def pair_outcome(first: Optional[str], second: Optional[str], x: str, y: str) -> str:
    """first: winner label when x is shown as A; second: winner label when y is shown as A. Returns x, y, tie, tie_position or error."""
    if first not in ("A", "B", "tie") or second not in ("A", "B", "tie"):
        return "error"
    p1 = {"A": x, "B": y, "tie": "tie"}[first]
    p2 = {"A": y, "B": x, "tie": "tie"}[second]
    if p1 == p2:
        return p1 if p1 != "tie" else "tie"
    return "tie_position"


def feedback_family_of(arm: str, arm_families: Dict[str, str]) -> Optional[str]:
    return None if arm == CONTROL else arm_families.get(arm)


def is_same_family(judge_family: str, x: str, y: str, arm_families: Dict[str, str]) -> bool:
    return judge_family in (feedback_family_of(x, arm_families), feedback_family_of(y, arm_families))


def load_texts(run_dir: Path, draft: str, v0_path: Path, arms: Sequence[str]) -> Dict[str, str]:
    texts = {CONTROL: Path(v0_path).read_text()}
    for a in arms:
        texts[a] = (run_dir / f"{draft}.v1-{a}.md").read_text()
    return texts


def score_draft_judge(texts: Sequence[str], results: Dict[Tuple[str, str], str], same: Dict[Tuple[str, str], bool]) -> Dict[str, Any]:
    """results: (x, y) -> outcome. Headline stats leave out same_family pairs and identical/error pairs."""
    wins = {t: 0 for t in texts}
    losses = {t: 0 for t in texts}
    games = {t: 0 for t in texts}
    matrix = {t: {u: None for u in texts if u != t} for t in texts}
    for (x, y), out in results.items():
        if out in (x, y):
            w, l = (x, y) if out == x else (y, x)
            matrix[w][l] = "W"
            matrix[l][w] = "L"
            if not same[(x, y)]:
                wins[w] += 1
                losses[l] += 1
        elif out in ("tie", "tie_position"):
            matrix[x][y] = matrix[y][x] = "T" if out == "tie" else "P"
        else:
            matrix[x][y] = matrix[y][x] = out[:1].upper() if out else "?"
        if not same[(x, y)] and out not in ("identical", "error", "route_down"):
            games[x] += 1
            games[y] += 1
    ranked = [t for t in texts if games[t] > 0]
    ranked.sort(key=lambda t: (-(wins[t] - losses[t]), -wins[t], t))
    return {"wins": wins, "losses": losses, "games": games, "matrix": matrix, "rank": ranked,
            "rank_basis": "wins minus losses over headline pairs (same_family and identical pairs excluded)"}


def aggregate(per: Dict[str, Dict[str, Dict[str, Any]]], arms: Sequence[str]) -> Dict[str, Any]:
    """per[draft][judge] = {"results": {(x,y): outcome}, "same": {...}, "stats": score_draft_judge output}."""
    texts = [CONTROL] + list(arms)
    judges = sorted({j for d in per.values() for j in d})
    summed: Dict[str, Dict[str, Dict[str, int]]] = {}
    for j in judges:
        s = {t: {"wins": 0, "losses": 0} for t in texts}
        for d in per.values():
            if j in d:
                for t in texts:
                    s[t]["wins"] += d[j]["stats"]["wins"][t]
                    s[t]["losses"] += d[j]["stats"]["losses"][t]
        summed[j] = s
    rank = {}
    for j in judges:
        played = [t for t in texts if any(per[d][j]["stats"]["games"][t] > 0 for d in per if j in per[d])]
        rank[j] = sorted(played, key=lambda t: (-(summed[j][t]["wins"] - summed[j][t]["losses"]), -summed[j][t]["wins"], t))
    pos = {}
    for j in judges:
        tot = pp = 0
        for d in per.values():
            for out in d.get(j, {}).get("results", {}).values():
                if out not in ("identical", "error", "route_down"):
                    tot += 1
                    pp += out == "tie_position"
        pos[j] = {"pairs": tot, "tie_position": pp, "share": round(pp / tot, 3) if tot else None}
    both_dec = agree = both_any = agree_any = 0
    for dn, d in per.items():
        if len(d) < 2:
            continue
        j1, j2 = judges[0], judges[1]
        for k, o1 in d[j1]["results"].items():
            o2 = d[j2]["results"].get(k)
            if o1 in ("identical", "error", "route_down") or o2 in (None, "identical", "error", "route_down"):
                continue
            both_any += 1
            agree_any += o1 == o2
            if o1 in k and o2 in k:
                both_dec += 1
                agree += o1 == o2
    return {"summed": summed, "rank": rank, "position_bias": pos,
            "judge_agreement": {"both_decisive": both_dec, "agree": agree, "share_of_decisive": round(agree / both_dec, 3) if both_dec else None,
                                "all_pairs": both_any, "agree_all": agree_any, "share_of_all": round(agree_any / both_any, 3) if both_any else None},
            "same_rank_order": bool(len(judges) > 1 and rank[judges[0]] == rank[judges[1]] and rank[judges[0]])}


def run_tournament(caller: dh.DefectCaller, texts_by_draft: Dict[str, Dict[str, str]], judges: Sequence[str], arm_families: Dict[str, str],
                   workers: int = 8, progress=lambda s: None) -> Dict[str, Any]:
    pairs = {dn: [(x, y) for x, y in itertools.combinations(sorted(t, key=lambda k: (k != CONTROL, k)), 2)] for dn, t in texts_by_draft.items()}
    stripped = {dn: {k: jh.strip_format(v) for k, v in t.items()} for dn, t in texts_by_draft.items()}
    probes = caller.probe(list(judges), "tournament")
    progress(f"probe {probes}")

    def call(item: Tuple[str, str, str, str, bool]) -> Tuple[Tuple[str, str, str, str, bool], Optional[str], str]:
        dn, j, x, y, swap = item
        a, b = (y, x) if swap else (x, y)
        sa, sb = stripped[dn][a], stripped[dn][b]
        try:
            parsed, row = caller.call_json("tournament", j, tournament_prompt(sa, sb), make_validator(sa, sb), draft=dn, version=f"{x}-vs-{y}",
                                           run=2 if swap else 1, extra={"judge": j, "order": "y_first" if swap else "x_first", "pair": [x, y]})
        except dh.RouteDown:
            return item, None, "route_down"
        except jh.BudgetExceeded:
            return item, None, "budget_stop"
        return item, (parsed["winner"] if parsed else None), ("ok" if parsed else "error")

    jobs = []
    identical = set()
    for dn, ps in pairs.items():
        for x, y in ps:
            same_bytes = texts_by_draft[dn][x] == texts_by_draft[dn][y]
            if same_bytes:
                identical.add((dn, x, y))
                continue
            for j in judges:
                for swap in (False, True):
                    jobs.append((dn, j, x, y, swap))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        outs = list(ex.map(call, jobs))
    got: Dict[Tuple[str, str, str, str], Dict[bool, Tuple[Optional[str], str]]] = {}
    for (dn, j, x, y, swap), win, st in outs:
        got.setdefault((dn, j, x, y), {})[swap] = (win, st)
    per: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for dn, ps in pairs.items():
        per[dn] = {}
        for j in judges:
            fam = caller.routes[j].family
            results: Dict[Tuple[str, str], str] = {}
            same: Dict[Tuple[str, str], bool] = {}
            for x, y in ps:
                same[(x, y)] = is_same_family(fam, x, y, arm_families)
                if (dn, x, y) in identical:
                    results[(x, y)] = "identical"
                    continue
                g = got.get((dn, j, x, y), {})
                (w1, s1), (w2, s2) = g.get(False, (None, "error")), g.get(True, (None, "error"))
                if "route_down" in (s1, s2):
                    results[(x, y)] = "route_down"
                else:
                    results[(x, y)] = pair_outcome(w1, w2, x, y)
            per[dn][j] = {"results": results, "same": same, "stats": score_draft_judge(list(texts_by_draft[dn]), results, same)}
    arms = [a for a in next(iter(texts_by_draft.values())) if a != CONTROL]
    agg = aggregate(per, arms)
    return {"per": per, "aggregate": agg, "probes": probes, "identical": sorted(identical)}


def jsonable(res: Dict[str, Any]) -> Dict[str, Any]:
    per = {dn: {j: {"results": {f"{x}|{y}": o for (x, y), o in v["results"].items()},
                    "same_family": {f"{x}|{y}": s for (x, y), s in v["same"].items()}, "stats": v["stats"]} for j, v in d.items()}
           for dn, d in res["per"].items()}
    return {"per": per, "aggregate": res["aggregate"], "probes": res["probes"], "identical": res["identical"]}


def build_report(summary: Dict[str, Any], pilot3: Optional[Dict[str, Any]], out_dir: Path) -> str:
    L: List[str] = []
    agg = summary["aggregate"]
    L.append("## Win matrix per draft and judge (row beat column: W; lost: L; T both orders tie; P position disagreement; S same_family pair shown but not ranked)")
    for dn, d in summary["per"].items():
        for j, v in d.items():
            st = v["stats"]
            texts = list(st["matrix"])
            L.append(f"\n{dn} / {j}")
            L.append("| text | " + " | ".join(texts) + " | wins | losses | games |")
            L.append("|---|" + "---|" * (len(texts) + 3))
            for t in texts:
                cells = []
                for u in texts:
                    if u == t:
                        cells.append("-")
                        continue
                    key = f"{t}|{u}" if f"{t}|{u}" in v["same_family"] else f"{u}|{t}"
                    c = st["matrix"][t][u] or "?"
                    cells.append(c + ("S" if v["same_family"][key] else ""))
                L.append(f"| {t} | " + " | ".join(cells) + f" | {st['wins'][t]} | {st['losses'][t]} | {st['games'][t]} |")
            L.append(f"rank (wins minus losses, headline pairs): {' > '.join(st['rank']) or 'n/a'}")
    L.append("\n## Summed over drafts (headline pairs, same_family excluded)")
    for j, s in agg["summed"].items():
        L.append(f"- {j}: " + ", ".join(f"{t} {v['wins']}W/{v['losses']}L" for t, v in s.items()) + f"; rank: {' > '.join(agg['rank'][j])}")
    L.append(f"- same rank order across judges: {agg['same_rank_order']}")
    L.append("\n## Position bias and judge agreement")
    for j, p in agg["position_bias"].items():
        L.append(f"- {j}: {p['tie_position']} of {p['pairs']} pairs lost to position disagreement ({p['share']})")
    ja = agg["judge_agreement"]
    L.append(f"- judges agree on the winner in {ja['agree']} of {ja['both_decisive']} pairs where both are decisive ({ja['share_of_decisive']}); same outcome (including ties) in {ja['agree_all']} of {ja['all_pairs']} ({ja['share_of_all']})")
    if pilot3:
        L.append("\n## Pilot 3 fixed-minus-new gain order, beside the tournament (same_family left out)")
        for dn in summary["per"]:
            for j in pilot3["judges"]:
                pairs = [(a["judges"][j]["compare"]["gain"], a["feedback"]) for a in pilot3["arms"] if a["draft"] == dn and "judges" in a
                         and j in a["judges"] and "compare" in a["judges"][j] and not a["judges"][j]["same_family"]]
                L.append(f"- {dn} / {j}: " + " > ".join(f"{n}({g})" for g, n in sorted(pairs, key=lambda p: (-p[0], p[1]))))
        flags = [f"{a['draft']} {a['feedback']}: {','.join(a['hard_fail'])}" for a in pilot3["arms"] if a.get("hard_fail")]
        L.append("- removed-link hard failures carried from pilot 3 (kept in the matrix, flagged): " + ("; ".join(flags) or "none"))
    rows = [json.loads(l) for l in (out_dir / "results.jsonl").read_text().splitlines() if l.strip()]
    calls = [r for r in rows if r.get("kind") == "model_call"]
    errs = [c for c in calls if c["status"] != "ok"]
    transient = [r for r in rows if r.get("kind") == "transient_call"]
    L.append("\n## Calls, time, tokens, cost")
    L.append(f"- calls against the cap: {summary.get('calls')} (error rows {len(errs)}); probes {sum(1 for r in rows if r.get('kind') == 'probe')}; transient retries {len(transient)}; route_down {summary.get('route_down')}")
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
    r.add_argument("--judge", action="append", required=True)
    r.add_argument("--max-calls", type=int, default=100)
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
    arm_fam = dict(x.split("=", 1) for x in a.arm)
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
    store.ensure_header({"protocol": PROTOCOL, "judges": sorted(routes), "arms": sorted(arm_fam), "drafts": sorted(texts), "from_run": str(a.from_run)})
    log = a.out / "progress.log"

    def progress(m: str) -> None:
        with log.open("a") as f:
            f.write(time.strftime("%H:%M:%S") + " " + m + "\n")

    summary: Dict[str, Any] = {"protocol": PROTOCOL, "errors": []}
    try:
        res = run_tournament(caller, texts, list(routes), arm_fam, a.workers, progress)
        summary.update(jsonable(res))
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
    p3f = a.from_run / "summary.json"
    (a.out / "report.md").write_text(build_report(summary, json.loads(p3f.read_text()) if p3f.exists() else None, a.out))
    print(json.dumps({k: summary.get(k) for k in ("calls", "wall_seconds", "route_down", "transient_retries", "errors")}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
