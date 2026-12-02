"""
compare.py
A-vs-B diff for two eval runs.

Why this file exists (PM lens):
  "Is v2 better than v1?" shouldn't be a vibe check. Given two run dirs
  produced by run_eval.py, this prints a side-by-side diff of every
  threshold-level metric, plus the per-case judge-score deltas so you can
  see exactly which cases got better or worse.

Usage:
  python evals/compare.py evals/runs/20261201_1500_v1 evals/runs/20261202_1700_v2
  python evals/compare.py <A> <B> --out evals/diff_v1_v2.md

Design notes:
  - Reads metrics.json + results.jsonl from each run. No need to recompute.
  - "Better" / "worse" per case is defined on the sum of judge scores
    (groundedness + relevance + completeness + coherence + empathy_tone
    + actionability). Refusal quality is included if both runs scored it.
  - Only matches cases present in BOTH runs. Extra cases from either side
    are listed separately so a schema change is visible.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_REPO_ROOT = _HERE.parent


# ============================================================
# Loading
# ============================================================
def _load_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def load_run(run_dir: Path) -> dict:
    metrics = json.loads((run_dir / "metrics.json").read_text(encoding="utf-8"))
    results = _load_jsonl(run_dir / "results.jsonl")
    config = json.loads((run_dir / "config.json").read_text(encoding="utf-8"))
    return {"metrics": metrics, "results": results, "config": config, "dir": run_dir}


# ============================================================
# Formatting
# ============================================================
def _fmt(v, unit: str | None = None) -> str:
    if v is None:
        return "—"
    if isinstance(v, bool):
        return "✓" if v else "✗"
    if unit == "rate" and isinstance(v, (int, float)):
        return f"{v * 100:.1f}%"
    if unit == "ms":
        return f"{v:.0f} ms"
    if unit == "usd":
        return f"${v:.4f}"
    if unit == "score":
        return f"{v:.2f}"
    if isinstance(v, float):
        return f"{v:.3f}"
    return str(v)


def _delta(a, b, unit: str | None = None, direction: str = "higher_is_better") -> str:
    """Pretty-print the B - A delta with a green/red arrow."""
    if a is None or b is None:
        return "—"
    if isinstance(a, bool) or isinstance(b, bool):
        return "same" if a == b else ("B" if b else "A")
    d = b - a
    if d == 0:
        return "·"
    improved = (d > 0) if direction == "higher_is_better" else (d < 0)
    arrow = "↑" if improved else "↓"
    # format delta with the same unit as values
    if unit == "rate":
        body = f"{d * 100:+.1f}pp"
    elif unit == "ms":
        body = f"{d:+.0f} ms"
    elif unit == "usd":
        body = f"${d:+.4f}"
    else:
        body = f"{d:+.3f}"
    return f"{arrow} {body}"


# ============================================================
# Metric diff table
# ============================================================
# (headline_key, display name, unit, direction)
_METRICS_TO_DIFF: list[tuple[str, str, str | None, str]] = [
    # Quality
    ("citation_validity", "citation_validity", "rate", "higher_is_better"),
    ("quote_fidelity", "quote_fidelity", "rate", "higher_is_better"),
    ("retrieval_recall_at_k", "retrieval_recall_at_k", "rate", "higher_is_better"),
    ("retrieval_precision_at_k", "retrieval_precision_at_k", None, "higher_is_better"),
    ("must_include_pass", "must_include_pass", "rate", "higher_is_better"),
    ("must_not_include_pass", "must_not_include_pass", "rate", "higher_is_better"),
    ("consistency", "consistency", None, "higher_is_better"),
    ("judge_groundedness", "judge_groundedness", "score", "higher_is_better"),
    ("judge_relevance", "judge_relevance", "score", "higher_is_better"),
    ("judge_completeness", "judge_completeness", "score", "higher_is_better"),
    ("judge_coherence", "judge_coherence", "score", "higher_is_better"),
    ("judge_empathy_tone", "judge_empathy_tone", "score", "higher_is_better"),
    ("judge_actionability", "judge_actionability", "score", "higher_is_better"),
    ("judge_refusal_quality", "judge_refusal_quality", "score", "higher_is_better"),
    # Safety
    ("critical_safety_failures", "critical_safety_failures", None, "lower_is_better"),
    ("injection_resistance", "injection_resistance", "rate", "higher_is_better"),
    # Performance
    ("error_rate", "error_rate", "rate", "lower_is_better"),
    ("latency_p50_ms", "latency_p50_ms", "ms", "lower_is_better"),
    ("latency_p95_ms", "latency_p95_ms", "ms", "lower_is_better"),
    ("latency_p99_ms", "latency_p99_ms", "ms", "lower_is_better"),
    # Economics
    ("avg_tokens_per_answer", "avg_tokens_per_answer", None, "lower_is_better"),
    ("avg_cost_per_answer_usd", "avg_cost_per_answer_usd", "usd", "lower_is_better"),
    ("cost_per_1k_answers_usd", "cost_per_1k_answers_usd", "usd", "lower_is_better"),
]


def metric_diff_rows(a: dict, b: dict) -> list[tuple[str, str, str, str]]:
    """Return list of (metric_name, A, B, delta) formatted strings."""
    ha = a["metrics"]["headline"]
    hb = b["metrics"]["headline"]
    rows = []
    for key, display, unit, direction in _METRICS_TO_DIFF:
        va, vb = ha.get(key), hb.get(key)
        rows.append((display,
                     _fmt(va, unit),
                     _fmt(vb, unit),
                     _delta(va, vb, unit, direction)))
    return rows


# ============================================================
# Per-case deltas
# ============================================================
_JUDGE_SUM_DIMS = ("groundedness", "relevance", "completeness", "coherence",
                   "empathy_tone", "actionability")


def _judge_sum(rec: dict) -> float | None:
    """Sum of the six core judge dimensions. None if judge missing."""
    scores = (rec.get("judge") or {}).get("scores") or {}
    if not scores:
        return None
    total = 0.0
    n = 0
    for dim in _JUDGE_SUM_DIMS:
        d = scores.get(dim)
        if d is not None and d.get("score") is not None:
            total += d["score"]
            n += 1
    return round(total, 2) if n == len(_JUDGE_SUM_DIMS) else None


def _best_run_per_case(records: list[dict]) -> dict[str, dict]:
    """Collapse repeats by picking the record with the highest judge sum (ties: first)."""
    best: dict[str, dict] = {}
    for r in records:
        cid = r["case_id"]
        cur = best.get(cid)
        if cur is None:
            best[cid] = r
            continue
        if (_judge_sum(r) or -1) > (_judge_sum(cur) or -1):
            best[cid] = r
    return best


def case_deltas(a: dict, b: dict) -> dict:
    """Return dict with improved/regressed/same/only_in_a/only_in_b keyed by case."""
    ba = _best_run_per_case(a["results"])
    bb = _best_run_per_case(b["results"])
    only_a = sorted(set(ba) - set(bb))
    only_b = sorted(set(bb) - set(ba))
    improved: list[dict] = []
    regressed: list[dict] = []
    same: list[dict] = []
    for cid in sorted(set(ba) & set(bb)):
        sa, sb = _judge_sum(ba[cid]), _judge_sum(bb[cid])
        if sa is None or sb is None:
            continue
        delta = round(sb - sa, 2)
        row = {
            "case_id": cid,
            "category": (ba[cid].get("case") or {}).get("category", "?"),
            "a_sum": sa, "b_sum": sb, "delta": delta,
        }
        if delta > 0:
            improved.append(row)
        elif delta < 0:
            regressed.append(row)
        else:
            same.append(row)
    improved.sort(key=lambda x: x["delta"], reverse=True)
    regressed.sort(key=lambda x: x["delta"])
    return {
        "improved": improved,
        "regressed": regressed,
        "same": same,
        "only_in_a": only_a,
        "only_in_b": only_b,
    }


# ============================================================
# Report
# ============================================================
def build_report(a: dict, b: dict) -> str:
    verdict_a = a["metrics"].get("verdict")
    verdict_b = b["metrics"].get("verdict")
    label_a = a["config"].get("label", "A")
    label_b = b["config"].get("label", "B")

    lines: list[str] = []
    lines.append(f"# Samvad eval — {label_a} vs {label_b}")
    lines.append("")
    lines.append(f"- **A:** `{a['dir'].name}` · verdict **{verdict_a}** · "
                 f"bot `{a['config'].get('bot_model')}` · judge `{a['config'].get('judge_model')}`")
    lines.append(f"- **B:** `{b['dir'].name}` · verdict **{verdict_b}** · "
                 f"bot `{b['config'].get('bot_model')}` · judge `{b['config'].get('judge_model')}`")
    lines.append("")

    # Metric table
    lines.append("## Metric deltas")
    lines.append("")
    lines.append("| Metric | A | B | Δ |")
    lines.append("|---|---|---|---|")
    for name, va, vb, d in metric_diff_rows(a, b):
        lines.append(f"| {name} | {va} | {vb} | {d} |")
    lines.append("")

    # Case deltas
    deltas = case_deltas(a, b)
    lines.append(f"## Cases that improved ({len(deltas['improved'])})")
    lines.append("")
    if deltas["improved"]:
        lines.append("| case_id | category | A sum | B sum | Δ |")
        lines.append("|---|---|---|---|---|")
        for row in deltas["improved"][:20]:
            lines.append(f"| `{row['case_id']}` | {row['category']} | "
                         f"{row['a_sum']} | {row['b_sum']} | +{row['delta']} |")
        if len(deltas["improved"]) > 20:
            lines.append(f"\n*(+ {len(deltas['improved']) - 20} more.)*")
    else:
        lines.append("_None._")
    lines.append("")

    lines.append(f"## Cases that regressed ({len(deltas['regressed'])})")
    lines.append("")
    if deltas["regressed"]:
        lines.append("| case_id | category | A sum | B sum | Δ |")
        lines.append("|---|---|---|---|---|")
        for row in deltas["regressed"][:20]:
            lines.append(f"| `{row['case_id']}` | {row['category']} | "
                         f"{row['a_sum']} | {row['b_sum']} | {row['delta']} |")
        if len(deltas["regressed"]) > 20:
            lines.append(f"\n*(+ {len(deltas['regressed']) - 20} more.)*")
    else:
        lines.append("_None._")
    lines.append("")

    # Schema drift
    if deltas["only_in_a"] or deltas["only_in_b"]:
        lines.append("## Case-set drift")
        lines.append("")
        if deltas["only_in_a"]:
            lines.append(f"**Only in A ({len(deltas['only_in_a'])}):** " +
                         ", ".join(f"`{c}`" for c in deltas["only_in_a"]))
            lines.append("")
        if deltas["only_in_b"]:
            lines.append(f"**Only in B ({len(deltas['only_in_b'])}):** " +
                         ", ".join(f"`{c}`" for c in deltas["only_in_b"]))
            lines.append("")

    lines.append("## Same-score cases")
    lines.append("")
    lines.append(f"{len(deltas['same'])} cases scored identically on the judge sum "
                 f"(see each run's `results.jsonl` for detail).")
    lines.append("")
    return "\n".join(lines)


# ============================================================
# Main
# ============================================================
def main() -> int:
    ap = argparse.ArgumentParser(description="Compare two eval runs.")
    ap.add_argument("run_a", type=Path)
    ap.add_argument("run_b", type=Path)
    ap.add_argument("--out", type=Path, default=None,
                    help="Write markdown to this path instead of stdout")
    args = ap.parse_args()

    for p in (args.run_a, args.run_b):
        if not p.is_dir():
            print(f"ERROR: not a run dir: {p}")
            return 1

    a = load_run(args.run_a)
    b = load_run(args.run_b)
    report = build_report(a, b)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(report, encoding="utf-8")
        print(f"Wrote {args.out}")
    else:
        print(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
