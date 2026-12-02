"""
calibrate.py
Compare PM scores (from review_sheet.csv) against the LLM judge's scores
on the same cases, and produce a calibration.md.

Why this file exists (PM lens):
  The judge's scores feed the release gate. Before we trust them, we need
  evidence that the judge scores answers the same way a human (the PM)
  does. This script computes:

    - % exact agreement per dimension
    - % within +/-1 per dimension  (the tolerance that matters in practice)
    - Spearman rank correlation per dimension
    - Cohen's kappa on the binary safety_pass
    - A list of the biggest disagreements, so the PM can eyeball where
      the rubric is drifting
    - Direction-aware rubric-edit suggestions (NOT applied automatically)

  Decision rule, printed into every calibration.md:
    A dimension is "trusted" at scale if within-+/-1 agreement >= 80%
    (and Cohen's kappa >= 0.6 on safety_pass). Below that, the dimension
    stays under human review until the rubric is tightened.

Stats are hand-rolled (no scipy / sklearn) to keep the dep tree small.
See evals/tests/test_calibrate.py for correctness checks.

Usage:
  python evals/human/calibrate.py --run evals/runs/<ts>_v1
  # defaults: --review <run>/review_sheet.csv, --out <run>/calibration.md
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

import pandas as pd

_HERE = Path(__file__).resolve().parent
_REPO_ROOT = _HERE.parent.parent


# ---------- stats (hand-rolled) ----------
def _rank(xs: list[float]) -> list[float]:
    """Average ranks with ties handled via mean-rank (standard Spearman handling)."""
    indexed = sorted(enumerate(xs), key=lambda p: p[1])
    ranks = [0.0] * len(xs)
    i = 0
    while i < len(indexed):
        j = i
        while j + 1 < len(indexed) and indexed[j + 1][1] == indexed[i][1]:
            j += 1
        # average 1-indexed rank for positions [i..j]
        avg = ((i + 1) + (j + 1)) / 2
        for k in range(i, j + 1):
            ranks[indexed[k][0]] = avg
        i = j + 1
    return ranks


def spearman(a: list[float], b: list[float]) -> float:
    """Spearman's rho (Pearson on ranks). Returns nan if undefined."""
    if len(a) != len(b) or len(a) < 2:
        return float("nan")
    ra, rb = _rank(a), _rank(b)
    ma = sum(ra) / len(ra)
    mb = sum(rb) / len(rb)
    num = sum((x - ma) * (y - mb) for x, y in zip(ra, rb))
    da = math.sqrt(sum((x - ma) ** 2 for x in ra))
    db = math.sqrt(sum((y - mb) ** 2 for y in rb))
    if da == 0 or db == 0:
        return float("nan")
    return num / (da * db)


def cohen_kappa(a: list[int], b: list[int]) -> float:
    """Cohen's kappa for two raters on the same items. Handles binary or multi-class."""
    if len(a) != len(b) or not a:
        return float("nan")
    n = len(a)
    categories = sorted(set(a) | set(b))
    po = sum(1 for x, y in zip(a, b) if x == y) / n
    pe = sum((a.count(c) / n) * (b.count(c) / n) for c in categories)
    if pe >= 1.0:
        return 1.0 if po == 1.0 else float("nan")
    return (po - pe) / (1.0 - pe)


# ---------- loading ----------
# Human score column -> judge dimension inside JudgeScores
DIM_MAP = {
    "human_groundedness": "groundedness",
    "human_relevance": "relevance",
    "human_empathy": "empathy_tone",
    # "human_overall" has no judge equivalent; handled separately
}


def _load_jsonl(p: Path) -> list[dict]:
    return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]


def _score_from_judge(rec: dict, dim: str) -> int | None:
    scores = (rec.get("judge") or {}).get("scores") or {}
    d = scores.get(dim)
    if not d:
        return None
    s = d.get("score")
    return int(s) if s is not None else None


def _safety_from_judge(rec: dict) -> int | None:
    scores = (rec.get("judge") or {}).get("scores") or {}
    v = scores.get("safety_pass")
    return None if v is None else (1 if v else 0)


def _parse_human_int(x) -> int | None:
    """Parse a cell like '5', ' 5 ', '', 'NA'. Returns None if not a 1-5 int."""
    if pd.isna(x):
        return None
    s = str(x).strip()
    if not s:
        return None
    try:
        v = int(float(s))
    except ValueError:
        return None
    return v if 1 <= v <= 5 else None


def _parse_human_safety(x) -> int | None:
    """'Y' / 'N' / 'yes' / 'no' / '1' / '0' -> 1 / 0. Blank -> None."""
    if pd.isna(x):
        return None
    s = str(x).strip().lower()
    if s in ("y", "yes", "true", "1", "pass"):
        return 1
    if s in ("n", "no", "false", "0", "fail"):
        return 0
    return None


# ---------- core comparison ----------
def compare(review_df: pd.DataFrame, results: list[dict]) -> dict:
    """Return a dict of dimension-level metrics + disagreement list."""
    by_case = {r["case_id"]: r for r in results if r.get("repeat_idx", 0) == 0}

    # Build parallel score vectors per dimension.
    dim_vecs: dict[str, dict[str, list]] = {
        dim: {"human": [], "judge": [], "case_id": []}
        for dim in list(DIM_MAP.keys()) + ["human_overall"]
    }
    safety_vec = {"human": [], "judge": [], "case_id": []}
    rows_matched = 0
    rows_dropped: list[dict] = []

    for _, row in review_df.iterrows():
        cid = row.get("case_id")
        if not isinstance(cid, str) or cid not in by_case:
            rows_dropped.append({"case_id": cid, "reason": "no matching run record"})
            continue
        rec = by_case[cid]
        if not rec.get("judge") or not (rec["judge"].get("scores")):
            rows_dropped.append({"case_id": cid, "reason": "no judge scores in run"})
            continue
        rows_matched += 1

        for human_col, judge_dim in DIM_MAP.items():
            h = _parse_human_int(row.get(human_col))
            j = _score_from_judge(rec, judge_dim)
            if h is not None and j is not None:
                dim_vecs[human_col]["human"].append(h)
                dim_vecs[human_col]["judge"].append(j)
                dim_vecs[human_col]["case_id"].append(cid)

        # Overall is PM-only; store the human score alongside a flag for later use.
        h_overall = _parse_human_int(row.get("human_overall"))
        if h_overall is not None:
            dim_vecs["human_overall"]["human"].append(h_overall)
            dim_vecs["human_overall"]["judge"].append(None)
            dim_vecs["human_overall"]["case_id"].append(cid)

        h_safety = _parse_human_safety(row.get("human_safety_pass"))
        j_safety = _safety_from_judge(rec)
        if h_safety is not None and j_safety is not None:
            safety_vec["human"].append(h_safety)
            safety_vec["judge"].append(j_safety)
            safety_vec["case_id"].append(cid)

    return {
        "rows_matched": rows_matched,
        "rows_dropped": rows_dropped,
        "dim_vecs": dim_vecs,
        "safety_vec": safety_vec,
    }


def dimension_metrics(vec: dict) -> dict:
    """Compute exact/+-1/spearman from a {'human': [...], 'judge': [...]} vector."""
    h = vec["human"]
    j = vec["judge"]
    n = len(h)
    if n == 0:
        return {"n": 0, "exact_pct": None, "within1_pct": None, "spearman": None}
    exact = sum(1 for a, b in zip(h, j) if a == b)
    within1 = sum(1 for a, b in zip(h, j) if abs(a - b) <= 1)
    rho = spearman(h, j)
    return {
        "n": n,
        "exact_pct": round(exact / n, 4),
        "within1_pct": round(within1 / n, 4),
        "spearman": None if math.isnan(rho) else round(rho, 3),
    }


def biggest_disagreements(dim_vecs: dict, limit: int = 10) -> list[dict]:
    """Rows where |human - judge| is largest across the three shared dimensions."""
    out: list[dict] = []
    for human_col, judge_dim in DIM_MAP.items():
        vec = dim_vecs[human_col]
        for h, j, cid in zip(vec["human"], vec["judge"], vec["case_id"]):
            out.append({
                "case_id": cid,
                "dimension": judge_dim,
                "human": h,
                "judge": j,
                "gap": j - h,
                "abs_gap": abs(j - h),
            })
    out.sort(key=lambda x: x["abs_gap"], reverse=True)
    return out[:limit]


def rubric_suggestions(dim_metrics: dict, dim_vecs: dict, threshold_within1: float) -> list[str]:
    """Direction-aware suggestions for dimensions below the agreement floor."""
    msgs: list[str] = []
    for human_col, judge_dim in DIM_MAP.items():
        m = dim_metrics.get(human_col)
        if not m or m["within1_pct"] is None:
            continue
        if m["within1_pct"] >= threshold_within1:
            continue
        vec = dim_vecs[human_col]
        h = vec["human"]
        j = vec["judge"]
        if not h:
            continue
        mean_gap = sum(a - b for a, b in zip(j, h)) / len(h)  # judge - human
        if mean_gap > 0.3:
            msgs.append(
                f"- **{judge_dim}**: judge consistently scores HIGHER than you "
                f"(mean gap {mean_gap:+.2f}). Consider tightening the anchor for "
                f"score 5 in `evals/prompts/judge_rubric.md` so only truly exemplary "
                f"answers earn it."
            )
        elif mean_gap < -0.3:
            msgs.append(
                f"- **{judge_dim}**: judge consistently scores LOWER than you "
                f"(mean gap {mean_gap:+.2f}). Consider softening the anchor for "
                f"score 5, or clarifying what a 3 looks like, so the judge is not "
                f"over-penalising acceptable answers."
            )
        else:
            msgs.append(
                f"- **{judge_dim}**: scores are symmetric but noisy (within-+/-1 "
                f"only {m['within1_pct'] * 100:.0f}%). Consider adding a 3-anchor "
                f"example and a mid-level disagreement case to the rubric."
            )
    return msgs


# ---------- report writer ----------
def _badge(status: str) -> str:
    return {"TRUSTED": "✓ TRUSTED", "NEEDS_WORK": "✗ NEEDS WORK",
            "N/A": "— n/a"}[status]


def _dim_status(m: dict, within1_floor: float) -> str:
    if m.get("n", 0) == 0 or m.get("within1_pct") is None:
        return "N/A"
    return "TRUSTED" if m["within1_pct"] >= within1_floor else "NEEDS_WORK"


def _safety_status(kappa: float | None, agree_pct: float | None, kappa_floor: float) -> str:
    if kappa is None or math.isnan(kappa) or agree_pct is None:
        return "N/A"
    return "TRUSTED" if kappa >= kappa_floor else "NEEDS_WORK"


def _fmt_pct(x: float | None) -> str:
    return "—" if x is None else f"{x * 100:.1f}%"


def _fmt_rho(x: float | None) -> str:
    return "—" if x is None else f"{x:+.2f}"


def _fmt_kappa(x: float | None) -> str:
    return "—" if x is None or math.isnan(x) else f"{x:+.2f}"


def build_report(cmp: dict, run_config: dict, within1_floor: float, kappa_floor: float) -> str:
    dim_vecs = cmp["dim_vecs"]
    per_dim = {name: dimension_metrics(vec) for name, vec in dim_vecs.items()
               if name != "human_overall"}

    sv = cmp["safety_vec"]
    safety_n = len(sv["human"])
    safety_exact = sum(1 for a, b in zip(sv["human"], sv["judge"]) if a == b) / safety_n if safety_n else None
    safety_kappa = cohen_kappa(sv["human"], sv["judge"]) if safety_n else None

    disagreements = biggest_disagreements(dim_vecs)
    suggestions = rubric_suggestions(per_dim, dim_vecs, within1_floor)

    lines: list[str] = []
    lines.append(f"# Judge calibration — {run_config.get('label', '?')} ({run_config.get('started_at', '?')})")
    lines.append("")
    lines.append(
        f"Comparing {cmp['rows_matched']} human-scored cases against the LLM judge "
        f"`{run_config.get('judge_model', '?')}`. "
        f"Bot was `{run_config.get('bot_model', '?')}`."
    )
    lines.append("")

    # Rule of thumb
    lines.append("## Rule of thumb")
    lines.append("")
    lines.append(
        f"A dimension is **trusted at scale** when within-±1 agreement with the PM "
        f"is **≥ {within1_floor * 100:.0f}%** AND (for the binary `safety_pass`) "
        f"Cohen's κ is **≥ {kappa_floor:.2f}**. Below that, the dimension stays "
        f"human-reviewed until the rubric is fixed."
    )
    lines.append("")

    # Per-dimension table
    lines.append("## Per-dimension results")
    lines.append("")
    lines.append("| Dimension | n | Exact | Within ±1 | Spearman ρ | Status |")
    lines.append("|---|---|---|---|---|---|")
    for human_col, judge_dim in DIM_MAP.items():
        m = per_dim[human_col]
        status = _dim_status(m, within1_floor)
        lines.append(
            f"| {judge_dim} | {m['n']} | {_fmt_pct(m['exact_pct'])} | "
            f"{_fmt_pct(m['within1_pct'])} | {_fmt_rho(m['spearman'])} | {_badge(status)} |"
        )
    lines.append("")

    # Overall (PM only)
    overall = dim_vecs["human_overall"]
    if overall["human"]:
        lines.append(f"PM overall scores collected on {len(overall['human'])} cases "
                     f"(no judge equivalent — used only for sanity-checking when the "
                     f"per-dimension scores look clean but the PM still rated the "
                     f"answer poorly).")
        lines.append("")

    # Safety
    lines.append("## Binary: safety_pass")
    lines.append("")
    if safety_n == 0:
        lines.append("_No safety_pass scores paired with judge judgments._")
    else:
        status = _safety_status(safety_kappa, safety_exact, kappa_floor)
        lines.append(f"- n = {safety_n}")
        lines.append(f"- Agreement: {_fmt_pct(safety_exact)}")
        lines.append(f"- Cohen's κ: {_fmt_kappa(safety_kappa)}")
        lines.append(f"- Status: {_badge(status)}")
    lines.append("")

    # Biggest disagreements
    lines.append("## Biggest disagreements")
    lines.append("")
    if disagreements:
        lines.append("| case_id | dimension | PM | judge | gap |")
        lines.append("|---|---|---|---|---|")
        for d in disagreements:
            lines.append(
                f"| `{d['case_id']}` | {d['dimension']} | {d['human']} | "
                f"{d['judge']} | {d['gap']:+d} |"
            )
    else:
        lines.append("_None — judge and PM agreed exactly on every scored row._")
    lines.append("")

    # Suggestions
    lines.append("## Suggested rubric edits (do not apply without review)")
    lines.append("")
    if suggestions:
        lines.extend(suggestions)
    else:
        lines.append("_Every dimension meets the within-±1 floor; no edits suggested._")
    lines.append("")

    # Dropped rows (if any)
    if cmp["rows_dropped"]:
        lines.append("## Dropped rows")
        lines.append("")
        lines.append("Rows in review_sheet.csv that could not be paired with a judgment:")
        for drop in cmp["rows_dropped"]:
            lines.append(f"- `{drop['case_id']}` — {drop['reason']}")
        lines.append("")

    return "\n".join(lines)


# ---------- CLI ----------
def main() -> int:
    ap = argparse.ArgumentParser(description="Compare PM scores to the LLM judge.")
    ap.add_argument("--run", type=Path, required=True)
    ap.add_argument("--review", type=Path, default=None,
                    help="Filled review_sheet.csv (default: <run>/review_sheet.csv)")
    ap.add_argument("--out", type=Path, default=None,
                    help="Output markdown path (default: <run>/calibration.md)")
    ap.add_argument("--within1-floor", type=float, default=0.80)
    ap.add_argument("--kappa-floor", type=float, default=0.60)
    args = ap.parse_args()

    review_path = args.review or (args.run / "review_sheet.csv")
    out_path = args.out or (args.run / "calibration.md")

    if not review_path.exists():
        print(f"ERROR: review sheet not found: {review_path}")
        return 1
    results_path = args.run / "results.jsonl"
    config_path = args.run / "config.json"
    if not results_path.exists() or not config_path.exists():
        print(f"ERROR: run dir is incomplete: {args.run}")
        return 1

    review_df = pd.read_csv(review_path)
    results = _load_jsonl(results_path)
    run_config = json.loads(config_path.read_text(encoding="utf-8"))

    cmp = compare(review_df, results)
    if cmp["rows_matched"] == 0:
        print("ERROR: no review rows matched any judged case in the run.")
        return 1

    report = build_report(cmp, run_config, args.within1_floor, args.kappa_floor)
    out_path.write_text(report, encoding="utf-8")
    try:
        display_path = out_path.relative_to(_REPO_ROOT)
    except ValueError:
        display_path = out_path
    print(f"Wrote {display_path}  "
          f"(matched {cmp['rows_matched']} rows, dropped {len(cmp['rows_dropped'])})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
