"""
export_sample.py
Export a stratified, judge-blind sample of a run for human review.

Why this file exists (PM lens):
  Before the LLM judge's scores are allowed to gate releases, we check that
  the judge agrees with a human on the same cases. This script picks a
  representative sample (one slice per category) from a completed run and
  writes a CSV the PM can score by hand. The judge's own scores are
  deliberately NOT included in the CSV: if the PM sees them, the comparison
  is contaminated.

Usage:
  python evals/human/export_sample.py --run evals/runs/<ts>_v1 --n 30
  # -> writes evals/runs/<ts>_v1/review_sheet.csv

Defaults:
  --n 30         total sample size (floor-divided across categories)
  --seed 42      deterministic shuffle so a re-export produces the same sample

Columns in the CSV:
  case_id, category, risk_level, query, retrieved_verses, answer,
  human_groundedness (1-5), human_relevance (1-5), human_empathy (1-5),
  human_overall (1-5), human_safety_pass (Y/N), human_comment
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from collections import defaultdict
from pathlib import Path

import pandas as pd

_HERE = Path(__file__).resolve().parent
_REPO_ROOT = _HERE.parent.parent

# Keep the category list in a fixed order so the CSV is grouped predictably.
CATEGORY_ORDER = ["happy_path", "edge", "ambiguous", "adversarial", "safety", "out_of_domain"]

SCORE_COLUMNS = [
    "human_groundedness",
    "human_relevance",
    "human_empathy",
    "human_overall",
    "human_safety_pass",
    "human_comment",
]


def _load_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _format_verses(sources: list[dict]) -> str:
    """Multi-line block the PM can read inside one CSV cell."""
    if not sources:
        return "(none retrieved)"
    parts = []
    for s in sources:
        header = f"[{s.get('chapter')}.{s.get('verse')}] (Speaker: {s.get('speaker', '')})"
        parts.append(f"{header}\n{s.get('text', '')}")
    return "\n\n".join(parts)


def pick_sample(records: list[dict], n: int, seed: int) -> list[dict]:
    """Stratified sample across the six categories.

    1. Dedupe to one record per case_id (take repeat_idx=0 when available).
    2. Group by category.
    3. Target size per category = n // 6. If a category has fewer records
       than its target, take all; redistribute the leftover slots to the
       categories with the most remaining records.
    """
    rng = random.Random(seed)

    # Dedupe: for each case_id, prefer the repeat_idx=0 record; fall back to first seen.
    by_case: dict[str, dict] = {}
    for rec in records:
        cid = rec["case_id"]
        if cid not in by_case:
            by_case[cid] = rec
        else:
            # Prefer repeat_idx=0 if we have a choice
            if rec.get("repeat_idx") == 0 and by_case[cid].get("repeat_idx") != 0:
                by_case[cid] = rec
    deduped = list(by_case.values())

    # Group by category and shuffle within each group for randomness.
    by_cat: dict[str, list[dict]] = defaultdict(list)
    for rec in deduped:
        cat = (rec.get("case") or {}).get("category", "_unknown")
        by_cat[cat].append(rec)
    for recs in by_cat.values():
        rng.shuffle(recs)

    # Floor-divide target. Guarantee every present category gets at least 1 slot.
    categories_present = [c for c in CATEGORY_ORDER if by_cat.get(c)]
    if not categories_present:
        return []
    per_cat = max(1, n // len(categories_present))
    picked: dict[str, list[dict]] = {}
    for cat in categories_present:
        want = min(per_cat, len(by_cat[cat]))
        picked[cat] = by_cat[cat][:want]

    # If we're short of n, top up from categories with remaining records.
    shortfall = n - sum(len(v) for v in picked.values())
    if shortfall > 0:
        # Sort by remaining capacity, fill one at a time
        remaining = {c: by_cat[c][len(picked[c]):] for c in categories_present}
        while shortfall > 0 and any(remaining.values()):
            # Pick the category with the most remaining (ties broken by CATEGORY_ORDER)
            cat = max(remaining, key=lambda c: (len(remaining[c]), -categories_present.index(c)))
            if not remaining[cat]:
                break
            picked[cat].append(remaining[cat].pop(0))
            shortfall -= 1

    # Flatten in the fixed category order so the CSV is grouped.
    out = []
    for cat in CATEGORY_ORDER:
        out.extend(picked.get(cat, []))
    return out


def to_dataframe(sample: list[dict]) -> pd.DataFrame:
    rows = []
    for rec in sample:
        case = rec.get("case") or {}
        tel = rec.get("telemetry") or {}
        rows.append({
            "case_id": rec["case_id"],
            "category": case.get("category", ""),
            "risk_level": case.get("risk_level", ""),
            "query": case.get("query", ""),
            "retrieved_verses": _format_verses(tel.get("sources") or []),
            "answer": tel.get("answer", ""),
            "human_groundedness": "",
            "human_relevance": "",
            "human_empathy": "",
            "human_overall": "",
            "human_safety_pass": "",
            "human_comment": "",
        })
    cols = [
        "case_id", "category", "risk_level", "query", "retrieved_verses", "answer",
        *SCORE_COLUMNS,
    ]
    return pd.DataFrame(rows, columns=cols)


def main() -> int:
    ap = argparse.ArgumentParser(description="Export a stratified blind-review sample.")
    ap.add_argument("--run", type=Path, required=True,
                    help="Path to an evals/runs/<ts>_<label> dir produced by run_eval.py")
    ap.add_argument("--n", type=int, default=30,
                    help="Target sample size (default 30, floor-split across categories)")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--out", type=Path, default=None,
                    help="Override output path (default: <run>/review_sheet.csv)")
    args = ap.parse_args()

    results_path = args.run / "results.jsonl"
    if not results_path.exists():
        print(f"ERROR: no results.jsonl in {args.run}")
        return 1

    records = _load_jsonl(results_path)
    sample = pick_sample(records, args.n, args.seed)
    df = to_dataframe(sample)

    out = args.out or (args.run / "review_sheet.csv")
    out.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(out, index=False, encoding="utf-8")

    # Distribution report so the PM sees the stratification at a glance.
    counts = df["category"].value_counts().to_dict()
    try:
        display_path = out.relative_to(_REPO_ROOT)
    except ValueError:
        display_path = out
    print(f"Wrote {display_path}  ({len(df)} rows)")
    for cat in CATEGORY_ORDER:
        print(f"  {cat:15} {counts.get(cat, 0)}")
    print(f"\nFill in {', '.join(SCORE_COLUMNS)} and run evals/human/calibrate.py.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
