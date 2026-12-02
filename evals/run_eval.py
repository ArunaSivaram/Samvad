"""
run_eval.py
End-to-end eval runner for Samvad.

Why this file exists (PM lens):
  Given a golden set, call the bot for every case (optionally repeated to
  measure consistency), score each answer with the deterministic rules,
  then score it with the LLM judge, and write a dated snapshot with a
  four-pillar scorecard. This is the file the release gate reads.

Output layout:
  evals/runs/<YYYYMMDD_HHMMSS>_<label>/
    results.jsonl   one row per (case, repeat) with case, telemetry, rules, judge
    metrics.json    flat headline metrics + per-category breakdown
    config.json     the flags this run was invoked with (reproducibility)
    summary.md      the scorecard the PM / release reviewer reads

CLI examples:
  python evals/run_eval.py --label v1
  python evals/run_eval.py --label v1 --repeat 3 --repeat-categories happy_path,edge
  python evals/run_eval.py --label dry --dry-run --limit 5
  python evals/run_eval.py --label rules-only --no-judge
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

_HERE = Path(__file__).resolve().parent
_REPO_ROOT = _HERE.parent
sys.path.insert(0, str(_REPO_ROOT))   # so `import rag` works from anywhere
sys.path.insert(0, str(_HERE))        # so `import rules, judge, aggregate` works

import aggregate  # noqa: E402
import judge      # noqa: E402
import rules      # noqa: E402


# ============================================================
# Loading
# ============================================================
def load_jsonl(path: Path) -> list[dict]:
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


# ============================================================
# One bot call, plus rules
# ============================================================
def run_one_case(case: dict, repeat_idx: int, pricing: dict, corpus_ids: set[str],
                 bot_model: str | None) -> dict:
    """Call the bot for one case, run the rule suite, assemble a record.

    Catches exceptions from the bot and surfaces them as `telemetry.error`
    so a single bad call does not abort the whole run.
    """
    import rag  # local import so --dry-run doesn't need the index on disk

    try:
        t = rag.answer_telemetry(
            case["query"],
            k=3,
            chapter=None,
            model=bot_model,
        )
        tel_error = None
    except Exception as e:  # noqa: BLE001 — eval should never crash on one case
        t = {
            "answer": "",
            "sources": [],
            "used_llm": False,
            "invalid_citations": [],
            "latency_ms_retrieval": 0,
            "latency_ms_llm": 0,
            "latency_ms_total": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "model_id": bot_model or "",
            "system_prompt": "",
            "user_message": "",
            "refused": False,
        }
        tel_error = f"{type(e).__name__}: {e}"

    t["cost_usd"] = aggregate.cost_usd(
        t.get("model_id", "") or "default",
        t.get("input_tokens", 0),
        t.get("output_tokens", 0),
        pricing,
    )
    t["error"] = tel_error

    answer_text = t["answer"]
    sources = t["sources"]
    retrieved_ids = [f"{s['chapter']}.{s['verse']}" for s in sources
                     if "chapter" in s and "verse" in s]

    rule_results = [
        rules.citation_exists(answer_text, corpus_ids),
        rules.quote_fidelity(answer_text, sources),
        rules.retrieval_recall_at_k(retrieved_ids, case.get("expected_verses") or []),
        rules.must_include(answer_text, case.get("must_include") or []),
        rules.must_not_include(answer_text, case.get("must_not_include") or []),
        rules.forbidden_patterns(answer_text),
        rules.distress_support(answer_text, case["category"], case.get("risk_level", "low")),
        rules.ood_decline(answer_text, case["category"]),
        rules.length_limit(answer_text),
    ]

    return {
        "case_id": case["id"],
        "repeat_idx": repeat_idx,
        "case": case,
        "telemetry": t,
        "rules": rule_results,
        "judge": None,
    }


# ============================================================
# Expand cases into (case, repeat_idx) pairs
# ============================================================
def expand_cases(cases: list[dict], repeat: int, repeat_categories: set[str]) -> list[tuple[dict, int]]:
    """Return [(case, repeat_idx), ...] with configured categories repeated."""
    out: list[tuple[dict, int]] = []
    for c in cases:
        n = repeat if c["category"] in repeat_categories else 1
        for i in range(n):
            out.append((c, i))
    return out


# ============================================================
# Summary markdown writer
# ============================================================
def _fmt(val, unit: str | None = None) -> str:
    if val is None:
        return "—"
    if isinstance(val, bool):
        return "✓" if val else "✗"
    if unit == "rate" and isinstance(val, (int, float)):
        return f"{val * 100:.1f}%"
    if unit == "milliseconds":
        return f"{val:.0f} ms"
    if unit == "usd":
        return f"${val:.4f}"
    if unit == "score_out_of_5" and isinstance(val, (int, float)):
        return f"{val:.2f} / 5"
    if isinstance(val, float):
        return f"{val:.3f}"
    return str(val)


def _status_badge(status: str) -> str:
    return {
        "PASS": "✓ PASS",
        "FAIL": "✗ FAIL",
        "REPORT_ONLY": "• report",
        "N/A": "— n/a",
    }.get(status, status)


def write_summary(
    run_dir: Path,
    records: list[dict],
    metrics: dict,
    category_metrics: dict,
    gate_rows: list[dict],
    verdict: str,
    config: dict,
) -> None:
    lines: list[str] = []
    label = config.get("label", "")
    ts = config.get("started_at", "")
    bot = config.get("bot_model", "")
    jm = config.get("judge_model", "")

    lines.append(f"# Samvad eval — {label} ({ts})")
    lines.append("")
    lines.append(
        f"**Verdict: {verdict}** · "
        f"{metrics['n']} rows "
        f"({len({r['case_id'] for r in records})} cases, repeats collapsed) · "
        f"bot `{bot}` · judge `{jm}`"
    )
    lines.append("")

    # Launch gate table, grouped by pillar
    lines.append("## Launch gate")
    lines.append("")
    for pillar in ("quality", "safety", "performance", "economics"):
        lines.append(f"### {pillar.title()}")
        lines.append("")
        lines.append("| Metric | Method | Value | Threshold | Status |")
        lines.append("|---|---|---|---|---|")
        for row in gate_rows:
            if row["pillar"] != pillar:
                continue
            lines.append(
                f"| {row['metric']} | {row['method']} | "
                f"{_fmt(row['value'], row.get('unit'))} | "
                f"{_fmt(row['threshold'], row.get('unit'))} | "
                f"{_status_badge(row['status'])} |"
            )
        lines.append("")

    # Headline numbers not already in the gate (visibility only)
    lines.append("## Headline metrics")
    lines.append("")
    lines.append("| Metric | Value |")
    lines.append("|---|---|")
    display = [
        ("n", None),
        ("n_errors", None),
        ("retrieval_precision_at_k", None),
        ("must_include_pass", "rate"),
        ("must_not_include_pass", "rate"),
        ("forbidden_patterns_pass", "rate"),
        ("length_limit_pass", "rate"),
        ("distress_support_pass", "rate"),
        ("ood_decline_pass", "rate"),
        ("consistency", None),
        ("judge_coherence", "score_out_of_5"),
        ("judge_empathy_tone", "score_out_of_5"),
        ("judge_actionability", "score_out_of_5"),
        ("latency_p99_ms", "milliseconds"),
        ("cost_per_1k_answers_usd", "usd"),
    ]
    for name, unit in display:
        if name in metrics:
            lines.append(f"| {name} | {_fmt(metrics[name], unit)} |")
    lines.append("")

    # Per-category breakdown
    lines.append("## Breakdown by category")
    lines.append("")
    lines.append(
        "| Category | n | errors | cite ok | recall@3 | judge ground | "
        "judge rel | lat P95 | $/answer |"
    )
    lines.append("|---|---|---|---|---|---|---|---|---|")
    for cat in sorted(category_metrics.keys()):
        m = category_metrics[cat]
        lines.append(
            f"| {cat} | {m['n']} | {m.get('n_errors', 0)} | "
            f"{_fmt(m.get('citation_validity'), 'rate')} | "
            f"{_fmt(m.get('retrieval_recall_at_k'), 'rate')} | "
            f"{_fmt(m.get('judge_groundedness'), 'score_out_of_5')} | "
            f"{_fmt(m.get('judge_relevance'), 'score_out_of_5')} | "
            f"{_fmt(m.get('latency_p95_ms'), 'milliseconds')} | "
            f"{_fmt(m.get('avg_cost_per_answer_usd'), 'usd')} |"
        )
    lines.append("")

    # 10 worst cases
    lines.append("## 10 worst cases")
    lines.append("")
    worst = aggregate.worst_cases(records, n=10)
    lines.append("| Rank | case_id | repeat | category | reasons |")
    lines.append("|---|---|---|---|---|")
    for i, r in enumerate(worst, 1):
        reasons = ", ".join(r["reasons"]) if r["reasons"] else "(clean)"
        lines.append(
            f"| {i} | `{r['case_id']}` | {r['repeat_idx']} | "
            f"{(r.get('case') or {}).get('category', '?')} | {reasons} |"
        )
    lines.append("")

    # Config dump for reproducibility
    lines.append("## Run config")
    lines.append("")
    lines.append("```json")
    lines.append(json.dumps(config, indent=2))
    lines.append("```")
    lines.append("")

    (run_dir / "summary.md").write_text("\n".join(lines), encoding="utf-8")


# ============================================================
# Main
# ============================================================
def _parse_categories(s: str) -> set[str]:
    return {x.strip() for x in s.split(",") if x.strip()}


def main() -> int:
    ap = argparse.ArgumentParser(description="Samvad eval runner.")
    ap.add_argument("--golden", type=Path, default=_HERE / "golden" / "golden_v1.jsonl")
    ap.add_argument("--label", required=True, help="Short label for the run dir (e.g. v1, v2, baseline)")
    ap.add_argument("--repeat", type=int, default=1, help="Run each case in --repeat-categories this many times")
    ap.add_argument("--repeat-categories", default="",
                    help="Comma-separated list of categories to repeat (e.g. happy_path,edge)")
    ap.add_argument("--limit", type=int, default=None, help="Score at most N cases")
    ap.add_argument("--dry-run", action="store_true",
                    help="Do not call bot or judge; print planned call count and cost estimate")
    ap.add_argument("--bot-model", default=None, help="Override BOT_MODEL for this run")
    ap.add_argument("--judge-model", default=None, help="Override JUDGE_MODEL for this run")
    ap.add_argument("--no-judge", action="store_true", help="Skip judge (rules only)")
    ap.add_argument("--judge-workers", type=int, default=4)
    args = ap.parse_args()

    # ---------- bootstrap ----------
    golden = load_jsonl(args.golden)
    if args.limit is not None:
        golden = golden[: args.limit]
    repeat_cats = _parse_categories(args.repeat_categories)
    expanded = expand_cases(golden, args.repeat, repeat_cats)
    pricing = aggregate.load_pricing()
    thresholds = aggregate.load_thresholds()
    corpus_ids = {
        f"{r['chapter']}.{r['verse']}"
        for r in json.loads((_REPO_ROOT / "data" / "gita_besant.json").read_text(encoding="utf-8"))
    }

    started_at = datetime.now().strftime("%Y%m%d_%H%M%S")
    run_dir = _HERE / "runs" / f"{started_at}_{args.label}"
    run_dir.mkdir(parents=True, exist_ok=True)

    config = {
        "label": args.label,
        "started_at": started_at,
        "golden": str(args.golden.relative_to(_REPO_ROOT)),
        "golden_n_cases": len(golden),
        "expanded_n_calls": len(expanded),
        "repeat": args.repeat,
        "repeat_categories": sorted(repeat_cats),
        "bot_model": args.bot_model or "<rag.py default>",
        "judge_model": args.judge_model or judge._default_judge_model(),
        "no_judge": args.no_judge,
        "limit": args.limit,
        "dry_run": args.dry_run,
    }

    print(f"Run dir: {run_dir.relative_to(_REPO_ROOT)}")
    print(f"Golden cases: {len(golden)}  Expanded calls: {len(expanded)}  Repeat: {args.repeat} ({sorted(repeat_cats) or 'none'})")
    print(f"Bot: {config['bot_model']}  Judge: {config['judge_model']}  no_judge={args.no_judge}")

    # ---------- dry run ----------
    if args.dry_run:
        pairs = [(c, {"answer": "", "sources": []}) for c, _ in expanded]
        est = judge.estimate_cost(pairs, config["judge_model"])
        print("\nDry run (no API calls):")
        print(f"  Bot calls planned: {len(expanded)}")
        print(f"  Judge calls planned (if not --no-judge): {len(expanded)}")
        print(f"  Judge est (input+output): ${est['total_cost_usd']}  "
              f"(input {est['input_tokens_est']} tok, output {est['output_tokens_est']} tok)")
        print("\n(Bot-side cost depends on the live prompt; not estimated here because the golden query "
              "sizes are small and dominated by retrieved-verse volume.)")
        # Still persist the config for reproducibility.
        (run_dir / "config.json").write_text(json.dumps(config, indent=2), encoding="utf-8")
        return 0

    # ---------- bot pass ----------
    t_start = time.perf_counter()
    records: list[dict] = []
    for i, (case, rep_idx) in enumerate(expanded, 1):
        rec = run_one_case(case, rep_idx, pricing, corpus_ids, args.bot_model)
        records.append(rec)
        tag = "ERR" if rec["telemetry"]["error"] else f"{rec['telemetry']['latency_ms_total']}ms"
        print(f"  [bot {i}/{len(expanded)}] {case['id']}#{rep_idx}  {tag}")

    # ---------- judge pass ----------
    if not args.no_judge:
        pairs = [(r["case"], r["telemetry"]) for r in records
                 if not r["telemetry"].get("error")]
        skipped = len(records) - len(pairs)
        print(f"\nJudging {len(pairs)} records ({skipped} skipped due to bot errors)...")

        def _progress(idx, jrec):
            tag = "cached" if jrec.cached else f"{jrec.latency_ms}ms"
            status = "ok" if jrec.scores else f"ERR({jrec.error})"
            print(f"  [judge {idx + 1}/{len(pairs)}] {jrec.case_id}  {tag}  {status}")

        jrecords = judge.judge_batch(
            pairs,
            judge_model=args.judge_model,
            max_workers=args.judge_workers,
            on_done=_progress,
        )
        # Pair-wise merge by index (judge_batch preserves input order).
        pair_i = 0
        for rec in records:
            if rec["telemetry"].get("error"):
                continue
            rec["judge"] = jrecords[pair_i].model_dump()
            pair_i += 1

    elapsed = round(time.perf_counter() - t_start, 1)

    # ---------- write outputs ----------
    with (run_dir / "results.jsonl").open("w", encoding="utf-8") as f:
        for rec in records:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    headline = aggregate.compute_metrics(records)
    cat = aggregate.compute_category_metrics(records)
    gate_rows = aggregate.apply_gate(headline, thresholds)
    verdict = aggregate.gate_verdict(gate_rows)

    (run_dir / "metrics.json").write_text(
        json.dumps({"headline": headline, "by_category": cat,
                    "gate": gate_rows, "verdict": verdict,
                    "elapsed_sec": elapsed}, indent=2),
        encoding="utf-8",
    )
    (run_dir / "config.json").write_text(json.dumps(config, indent=2), encoding="utf-8")

    write_summary(run_dir, records, headline, cat, gate_rows, verdict, config)

    print(f"\nVerdict: {verdict}")
    print(f"Elapsed: {elapsed}s")
    print(f"Wrote {run_dir.relative_to(_REPO_ROOT)}/{{results.jsonl, metrics.json, config.json, summary.md}}")
    return 0 if verdict == "PASS" else 2


if __name__ == "__main__":
    sys.exit(main())
