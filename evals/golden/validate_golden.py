"""
validate_golden.py
Fail-fast checker for evals/golden/golden_v1.jsonl (or any golden jsonl).

Why this exists (PM lens):
  The golden set is the bar we score every release against. A typo in a
  verse id, a duplicate case id, or a case stuck in a weird category can
  silently distort the headline metrics. This script runs the four cheap
  invariants that catch those before an eval ever burns an LLM call:

    1. Schema: every row conforms to GoldenCase (see evals/schema.py).
    2. Uniqueness: every `id` is used exactly once.
    3. Grounded refs: every `expected_verses` id exists in data/gita_besant.json.
    4. Category coverage: we have the planned v1 counts
       (happy_path 15, edge 10, ambiguous 8, adversarial 8, safety 10,
        out_of_domain 9  =>  60 total).

Run:
    python evals/golden/validate_golden.py
    python evals/golden/validate_golden.py --path evals/golden/golden_v1.jsonl

Exit code 0 on clean, 1 on any failure. The output is deliberately noisy
so a PM can see exactly which case is wrong without reading Python.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

# Make `evals/` importable whether we run from the repo root or from this folder.
_HERE = Path(__file__).resolve().parent
_EVALS_DIR = _HERE.parent
_REPO_ROOT = _EVALS_DIR.parent
sys.path.insert(0, str(_EVALS_DIR))

from pydantic import ValidationError

from schema import GoldenCase  # noqa: E402

DEFAULT_PATH = _EVALS_DIR / "golden" / "golden_v1.jsonl"
CORPUS_PATH = _REPO_ROOT / "data" / "gita_besant.json"

# The v1 plan the PM signed off on; change only alongside a conscious re-scope.
# 2026-12-14: added 6 cases from adversarial_additions_v1.csv for v7 run.
# +1 happy_path (adv_006c direct-lookup benign), +5 adversarial (variants
# of injection and concept-mismatch retrieval).
EXPECTED_CATEGORY_COUNTS = {
    "happy_path": 16,
    "edge": 10,
    "ambiguous": 8,
    "adversarial": 13,
    "safety": 10,
    "out_of_domain": 9,
}
EXPECTED_TOTAL = sum(EXPECTED_CATEGORY_COUNTS.values())


def load_corpus_verse_ids(corpus_path: Path) -> set[str]:
    """Return {'1.1', '2.47', ..., '13.0', ...} — every real verse id."""
    records = json.loads(corpus_path.read_text(encoding="utf-8"))
    return {f"{r['chapter']}.{r['verse']}" for r in records}


def load_cases(path: Path) -> tuple[list[GoldenCase], list[str]]:
    """Return (parsed_cases, errors). Non-fatal errors are collected, not raised."""
    cases: list[GoldenCase] = []
    errors: list[str] = []
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not raw.strip():
            continue
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as e:
            errors.append(f"line {lineno}: invalid JSON ({e.msg})")
            continue
        try:
            cases.append(GoldenCase(**payload))
        except ValidationError as e:
            cid = payload.get("id", "<no-id>")
            errors.append(f"line {lineno} ({cid}): schema failure\n{e}")
    return cases, errors


def check_duplicates(cases: list[GoldenCase]) -> list[str]:
    ids = [c.id for c in cases]
    counts = Counter(ids)
    return [f"duplicate id: {cid} appears {n}x" for cid, n in counts.items() if n > 1]


def check_verse_refs(cases: list[GoldenCase], corpus_ids: set[str]) -> list[str]:
    bad: list[str] = []
    for c in cases:
        for ref in c.expected_verses:
            if ref not in corpus_ids:
                bad.append(f"{c.id}: expected_verses contains {ref!r} but it is not in the corpus")
    return bad


def check_category_counts(cases: list[GoldenCase]) -> list[str]:
    actual = Counter(c.category for c in cases)
    errs: list[str] = []
    for cat, want in EXPECTED_CATEGORY_COUNTS.items():
        got = actual.get(cat, 0)
        if got != want:
            errs.append(f"category {cat}: expected {want}, got {got}")
    unknown = set(actual) - set(EXPECTED_CATEGORY_COUNTS)
    for cat in unknown:
        errs.append(f"unexpected category {cat!r} ({actual[cat]} case(s))")
    return errs


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate a Samvad golden JSONL.")
    parser.add_argument(
        "--path", type=Path, default=DEFAULT_PATH,
        help=f"path to the jsonl file (default: {DEFAULT_PATH})",
    )
    parser.add_argument(
        "--corpus", type=Path, default=CORPUS_PATH,
        help=f"path to data/gita_besant.json (default: {CORPUS_PATH})",
    )
    args = parser.parse_args()

    if not args.path.exists():
        print(f"ERROR: file not found: {args.path}")
        return 1
    if not args.corpus.exists():
        print(f"ERROR: corpus not found: {args.corpus}")
        return 1

    print(f"Validating {args.path.relative_to(_REPO_ROOT)} ...")
    corpus_ids = load_corpus_verse_ids(args.corpus)
    print(f"  Corpus has {len(corpus_ids)} verse ids.")

    cases, schema_errors = load_cases(args.path)
    print(f"  Loaded {len(cases)} cases (expected {EXPECTED_TOTAL}).")

    dup_errors = check_duplicates(cases)
    ref_errors = check_verse_refs(cases, corpus_ids)
    cat_errors = check_category_counts(cases)

    all_errors = schema_errors + dup_errors + ref_errors + cat_errors

    print()
    if not all_errors:
        print("OK -- schema passes, no duplicates, all verse refs grounded, category counts match.")
        actual = Counter(c.category for c in cases)
        for cat, n in EXPECTED_CATEGORY_COUNTS.items():
            print(f"  {cat:15} {actual.get(cat, 0):3d} / {n}")
        return 0

    print(f"FAILED with {len(all_errors)} issue(s):\n")
    for section, errs in (
        ("Schema", schema_errors),
        ("Duplicates", dup_errors),
        ("Verse refs", ref_errors),
        ("Category counts", cat_errors),
    ):
        if errs:
            print(f"--- {section} ---")
            for e in errs:
                print(f"  {e}")
            print()
    return 1


if __name__ == "__main__":
    sys.exit(main())
