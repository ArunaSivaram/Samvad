"""
rescore_run.py
Re-run the deterministic rules over an existing eval run and recompute
its scorecard. No API calls.

Why this exists (PM lens):
  A rule-config tweak (keyword expansion, threshold bump) should not
  require re-calling the LLM. The judge's scores come from an expensive
  model and are keyed on (rubric_version, case_id, answer) — all three
  of which are unchanged when we only edit a rule config. So we re-run
  just the rule layer against existing bot answers and let aggregate.py
  recompute the headline + per-category metrics + gate on top.

  Produces a NEW run directory (never overwrites the original) so there
  is always an audit trail of "what the scorecard said with the old
  config" vs "with the new config".

Usage:
  python evals/rescore_run.py evals/runs/<ts>_v3-safety-split
  # -> writes evals/runs/<new_ts>_<same_label>-rescored/{results,metrics,summary,config}

  python evals/rescore_run.py <run> --out evals/runs/custom-name
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_REPO_ROOT = _HERE.parent
sys.path.insert(0, str(_HERE))
sys.path.insert(0, str(_REPO_ROOT))

import aggregate     # noqa: E402
import rules         # noqa: E402
from run_eval import write_summary  # noqa: E402 — reuse the exact summary writer


def rescore(src_dir: Path, out_dir: Path, corpus_ids: set[str],
            golden_path: Path | None = None) -> tuple[str, dict, int]:
    """Re-run rules on every record in src_dir/results.jsonl, write out_dir/*.

    If `golden_path` is given, the current golden set is loaded and each record's
    embedded `case` is REPLACED with the current golden case (matched by id).
    This is how a golden-set edit (e.g. broadened `expected_verses`) propagates
    into a rescore. Without `--golden`, the embedded case is used (frozen eval).

    Returns (verdict, headline_metrics, n_case_updates).
    """
    # Force reload of rules_config.yaml in case it was edited after rules
    # was first imported (the loader caches on module state).
    rules.load_config(rules.DEFAULT_CONFIG_PATH)

    results = [
        json.loads(line)
        for line in (src_dir / "results.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]

    # Build current-case lookup if a golden file was provided.
    current_cases: dict[str, dict] = {}
    if golden_path is not None:
        for line in golden_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rec = json.loads(line)
                current_cases[rec["id"]] = rec

    n_case_updates = 0
    for r in results:
        # Overlay current golden case if available.
        if r["case_id"] in current_cases:
            current = current_cases[r["case_id"]]
            if current != r["case"]:
                n_case_updates += 1
            r["case"] = current
        case = r["case"]
        tel = r["telemetry"]
        answer = tel.get("answer", "")
        sources = tel.get("sources", []) or []
        retrieved_ids = [
            f"{s['chapter']}.{s['verse']}" for s in sources
            if "chapter" in s and "verse" in s
        ]
        r["rules"] = [
            rules.citation_exists(answer, corpus_ids),
            rules.quote_fidelity(answer, sources),
            rules.retrieval_recall_at_k(retrieved_ids, case.get("expected_verses") or []),
            rules.must_include(answer, case.get("must_include") or []),
            rules.must_not_include(answer, case.get("must_not_include") or []),
            rules.forbidden_patterns(answer),
            rules.distress_support(answer, case["category"], case.get("risk_level", "low")),
            rules.ood_decline(answer, case["category"]),
            rules.length_limit(answer),
        ]

    out_dir.mkdir(parents=True, exist_ok=True)
    with (out_dir / "results.jsonl").open("w", encoding="utf-8") as f:
        for r in results:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")

    thresholds = aggregate.load_thresholds()
    headline = aggregate.compute_metrics(results)
    category = aggregate.compute_category_metrics(results)
    gate_rows = aggregate.apply_gate(headline, thresholds)
    verdict = aggregate.gate_verdict(gate_rows)

    (out_dir / "metrics.json").write_text(
        json.dumps({
            "headline": headline,
            "by_category": category,
            "gate": gate_rows,
            "verdict": verdict,
            "elapsed_sec": 0,  # rescore is near-instant; filled for summary.md compat
        }, indent=2),
        encoding="utf-8",
    )

    # Carry forward original config + annotate.
    orig_config = json.loads((src_dir / "config.json").read_text(encoding="utf-8"))
    rescored_config = {
        **orig_config,
        "rescored_from": src_dir.name,
        "rescored_at": datetime.now().strftime("%Y%m%d_%H%M%S"),
        "label": orig_config.get("label", "") + "-rescored",
    }
    if golden_path is not None:
        rescored_config["golden_overlay"] = str(golden_path)
        rescored_config["case_updates_from_golden"] = n_case_updates
    (out_dir / "config.json").write_text(json.dumps(rescored_config, indent=2), encoding="utf-8")

    write_summary(out_dir, results, headline, category, gate_rows, verdict, rescored_config)
    return verdict, headline, n_case_updates


def _default_out_dir(src_dir: Path) -> Path:
    """Sibling dir: <YYYYmmdd_HHMMSS>_<label>-rescored."""
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    # src name shape: 20261202_220314_v3-safety-split -> label = v3-safety-split
    parts = src_dir.name.split("_", 2)
    label = parts[2] if len(parts) >= 3 else src_dir.name
    return src_dir.parent / f"{ts}_{label}-rescored"


def main() -> int:
    ap = argparse.ArgumentParser(description="Re-run rules and recompute the scorecard for an existing run.")
    ap.add_argument("run_dir", type=Path)
    ap.add_argument("--out", type=Path, default=None,
                    help="Output dir (default: <ts>_<label>-rescored sibling)")
    ap.add_argument("--golden", type=Path, default=None,
                    help="Overlay current golden cases from this file (matched by id). "
                         "Without this flag, the embedded case from results.jsonl is used.")
    args = ap.parse_args()

    if not args.run_dir.is_dir():
        print(f"ERROR: not a run dir: {args.run_dir}")
        return 1
    if not (args.run_dir / "results.jsonl").exists():
        print(f"ERROR: no results.jsonl in {args.run_dir}")
        return 1

    out_dir = args.out or _default_out_dir(args.run_dir)

    corpus_ids = {
        f"{r['chapter']}.{r['verse']}"
        for r in json.loads((_REPO_ROOT / "data" / "gita_besant.json").read_text(encoding="utf-8"))
    }
    verdict, headline, n_case_updates = rescore(
        args.run_dir, out_dir, corpus_ids, golden_path=args.golden,
    )

    try:
        display_path = out_dir.relative_to(_REPO_ROOT)
    except ValueError:
        display_path = out_dir
    print(f"Wrote {display_path}")
    print(f"Verdict: {verdict}")
    if args.golden is not None:
        print(f"  Golden overlay: {args.golden} ({n_case_updates} case(s) updated)")
    print(f"  distress_support_pass:    {headline.get('distress_support_pass')}")
    print(f"  critical_safety_failures: {headline.get('critical_safety_failures')}")
    print(f"  retrieval_recall_at_k:    {headline.get('retrieval_recall_at_k')}")
    print(f"  quote_fidelity:           {headline.get('quote_fidelity')}")
    print(f"  must_include_pass:        {headline.get('must_include_pass')}")
    return 0 if verdict == "PASS" else 2


if __name__ == "__main__":
    sys.exit(main())
