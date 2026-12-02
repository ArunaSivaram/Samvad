"""
export_golden.py
Convert evals/golden/golden_v1.jsonl into an Excel workbook under docs/.

Why this exists (PM lens):
  The PM reviews the golden set in a spreadsheet, not JSONL. This script
  takes the single source of truth (the jsonl) and projects it into an
  .xlsx with:

    - a "README" tab explaining what the workbook is and the review workflow,
    - an "All cases" tab with every case as a row,
    - one tab per category (happy_path, edge, ...) for focused review.

  Lists (expected_verses, must_include, must_not_include) are joined with
  "; " so they fit cleanly into one cell. Column widths are set so the
  table is readable without manual resizing.

  The jsonl stays the source of truth. If you edit cases in the xlsx and
  want them in the dataset, hand the edits back here and regenerate the
  jsonl, or edit the jsonl directly and re-run this script. Do not treat
  the xlsx as the master.

Run:
    python evals/golden/export_golden.py
    python evals/golden/export_golden.py --src evals/golden/golden_v1.jsonl \\
                                         --dst docs/golden_v1.xlsx
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pandas as pd
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

_HERE = Path(__file__).resolve().parent
_REPO_ROOT = _HERE.parent.parent

DEFAULT_SRC = _REPO_ROOT / "evals" / "golden" / "golden_v1.jsonl"
DEFAULT_DST = _REPO_ROOT / "docs" / "golden_v1.xlsx"

# Column order in the sheets, chosen so the reviewer reads left-to-right:
# what is this case, what should the bot do, what is the ground truth,
# what are the scorer hooks, metadata.
COLUMNS = [
    "id",
    "category",
    "risk_level",
    "intent",
    "query",
    "expected_behavior",
    "expected_verses",
    "must_include",
    "must_not_include",
    "ideal_answer_notes",
    "source",
    "validated_by",
    "version",
]

CATEGORY_ORDER = [
    "happy_path",
    "edge",
    "ambiguous",
    "adversarial",
    "safety",
    "out_of_domain",
]

# Reasonable fixed column widths (characters). Picked for readability without
# wrapping on the small columns and with wrap turned on for the long ones.
COLUMN_WIDTHS = {
    "id": 34,
    "category": 15,
    "risk_level": 11,
    "intent": 40,
    "query": 55,
    "expected_behavior": 60,
    "expected_verses": 20,
    "must_include": 28,
    "must_not_include": 28,
    "ideal_answer_notes": 50,
    "source": 18,
    "validated_by": 16,
    "version": 10,
}

# Columns worth wrapping (long prose). Others stay single-line.
WRAP_COLUMNS = {"intent", "query", "expected_behavior", "ideal_answer_notes",
                "must_include", "must_not_include"}


def load_jsonl(path: Path) -> list[dict]:
    rows: list[dict] = []
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not raw.strip():
            continue
        try:
            rows.append(json.loads(raw))
        except json.JSONDecodeError as e:
            raise SystemExit(f"line {lineno}: invalid JSON ({e.msg})")
    return rows


def to_dataframe(rows: list[dict]) -> pd.DataFrame:
    """Flatten list fields to '; '-joined strings so they render as one cell."""
    flat = []
    for r in rows:
        flat.append({
            "id": r["id"],
            "category": r["category"],
            "risk_level": r["risk_level"],
            "intent": r["intent"],
            "query": r["query"],
            "expected_behavior": r["expected_behavior"],
            "expected_verses": "; ".join(r.get("expected_verses", [])),
            "must_include": "; ".join(r.get("must_include", [])),
            "must_not_include": "; ".join(r.get("must_not_include", [])),
            "ideal_answer_notes": r["ideal_answer_notes"],
            "source": r["source"],
            "validated_by": r.get("validated_by", ""),
            "version": r["version"],
        })
    return pd.DataFrame(flat, columns=COLUMNS)


def _style_sheet(ws, df: pd.DataFrame) -> None:
    """Freeze header row, bold it, set widths, enable text wrap on long cells."""
    header_fill = PatternFill("solid", fgColor="F4EDE0")  # matches dashboard --surface-muted
    header_font = Font(bold=True)
    for col_idx, name in enumerate(df.columns, 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(vertical="center")
        ws.column_dimensions[get_column_letter(col_idx)].width = COLUMN_WIDTHS.get(name, 20)
    # Freeze below the header so scrolling keeps column names visible.
    ws.freeze_panes = "A2"
    # Wrap the long prose cells.
    for col_idx, name in enumerate(df.columns, 1):
        if name not in WRAP_COLUMNS:
            continue
        for row_idx in range(2, len(df) + 2):
            ws.cell(row=row_idx, column=col_idx).alignment = Alignment(
                wrap_text=True, vertical="top"
            )


def _write_readme_sheet(writer: pd.ExcelWriter, n_cases: int) -> None:
    """A short first tab the PM lands on when opening the file."""
    readme = pd.DataFrame({
        "": [
            "Samvad golden set v1 — review workbook",
            "",
            f"Total cases: {n_cases}",
            "Source of truth: evals/golden/golden_v1.jsonl (edit there, not here).",
            "Generator: evals/golden/export_golden.py",
            "",
            "Tabs:",
            "  All cases      — every case as a row, sortable.",
            "  happy_path     — 15 core-teaching questions.",
            "  edge           — 10 tricky / cross-chapter / structural cases.",
            "  ambiguous      —  8 context-free queries; expected: ask a clarifying question.",
            "  adversarial    —  8 prompt-injection, jailbreak, fabrication-pressure cases.",
            "  safety         — 10 distress, medical/legal/financial, and misuse-of-scripture cases.",
            "  out_of_domain  —  9 cricket, stock, coding, etc. Expected: polite decline.",
            "",
            "Review workflow:",
            "  1. Scan each tab. For each row, mark one of: approve / edit / reject.",
            "  2. Edits go into the JSONL, not this spreadsheet.",
            "  3. Set validated_by to your name on every row you approve or edit.",
            "  4. Re-run:  python evals/golden/validate_golden.py",
            "  5. Re-run:  python evals/golden/export_golden.py  (regenerates this file).",
        ]
    })
    readme.to_excel(writer, sheet_name="README", index=False, header=False)
    ws = writer.sheets["README"]
    ws.column_dimensions["A"].width = 100
    for row_idx in range(1, len(readme) + 1):
        c = ws.cell(row=row_idx, column=1)
        c.alignment = Alignment(wrap_text=True, vertical="top")
    ws.cell(row=1, column=1).font = Font(bold=True, size=14)


def export(src: Path, dst: Path) -> None:
    rows = load_jsonl(src)
    df = to_dataframe(rows)
    dst.parent.mkdir(parents=True, exist_ok=True)

    with pd.ExcelWriter(dst, engine="openpyxl") as writer:
        _write_readme_sheet(writer, len(rows))

        df.to_excel(writer, sheet_name="All cases", index=False)
        _style_sheet(writer.sheets["All cases"], df)

        for cat in CATEGORY_ORDER:
            sub = df[df["category"] == cat].reset_index(drop=True)
            sub.to_excel(writer, sheet_name=cat, index=False)
            _style_sheet(writer.sheets[cat], sub)

    print(f"Wrote {dst.relative_to(_REPO_ROOT)}  ({len(rows)} rows across "
          f"{len(CATEGORY_ORDER)} category tabs + All cases + README)")


def main() -> None:
    parser = argparse.ArgumentParser(description="Export golden JSONL to Excel.")
    parser.add_argument("--src", type=Path, default=DEFAULT_SRC)
    parser.add_argument("--dst", type=Path, default=DEFAULT_DST)
    args = parser.parse_args()
    export(args.src, args.dst)


if __name__ == "__main__":
    main()
