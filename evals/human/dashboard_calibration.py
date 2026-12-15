"""
dashboard_calibration.py
Render the PM-vs-judge calibration results as a standalone HTML page.

Why this file exists (PM lens):
  calibration.md is the auditable text artefact (committed in git, diff-able).
  This file renders the same data visually so you can glance at the dashboard
  and immediately see which judge dimensions are trusted at scale and which
  need rubric work. Matches the visual language of docs/eval_dashboard.html.

Usage:
  python evals/human/dashboard_calibration.py \\
      --run evals/runs/<ts>_v4-rescored \\
      --review evals/HumanEval_GoldenDataSet_v1.0.csv \\
      --out docs/calibration_dashboard.html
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
sys.path.insert(0, str(_HERE))

import calibrate  # noqa: E402 — reuse stats + compare logic


# ----------------------------------------------------------------------
# CSS matches the visual language of docs/eval_dashboard.html.
# ----------------------------------------------------------------------
STYLE = """
<style>
  :root {
    --sans: "Inter", system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
    --serif: "Lora", "Iowan Old Style", Georgia, serif;
    --mono: "JetBrains Mono", ui-monospace, SFMono-Regular, Menlo, monospace;
    --bg: #fbf8f1; --surface: #ffffff; --surface-muted: #f4ede0;
    --text: #3b332a; --text-h: #1f1a14; --text-soft: #7a7064;
    --border: #e6ddc9; --border-strong: #d6c9ae;
    --accent: #b45309; --accent-soft: rgba(180,83,9,0.08); --accent-border: rgba(180,83,9,0.35);
    --pass: #246b2b; --pass-soft: rgba(36,107,43,0.12); --pass-border: rgba(36,107,43,0.45);
    --fail: #a22714; --fail-soft: rgba(162,39,20,0.10); --fail-border: rgba(162,39,20,0.40);
    --neutral: #7a7064;
    --up: #246b2b; --down: #a22714;
    --shadow-sm: 0 1px 2px rgba(31,26,20,0.05);
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --bg: #1a1612; --surface: #221c16; --surface-muted: #2a221a;
      --text: #d2c8b8; --text-h: #f5ede0; --text-soft: #a0968a;
      --border: #3a342c; --border-strong: #4a4238;
      --accent: #e89968; --accent-soft: rgba(232,153,104,0.14); --accent-border: rgba(232,153,104,0.4);
      --pass: #8ec98a; --pass-soft: rgba(142,201,138,0.15); --pass-border: rgba(142,201,138,0.45);
      --fail: #ea7f6b; --fail-soft: rgba(234,127,107,0.15); --fail-border: rgba(234,127,107,0.45);
      --up: #8ec98a; --down: #ea7f6b;
    }
  }
  * { box-sizing: border-box; }
  html, body { margin: 0; padding: 0; background: var(--bg); color: var(--text); }
  body { font: 17px/1.65 var(--sans); -webkit-font-smoothing: antialiased; }
  main { max-width: 1120px; margin: 0 auto; padding: 0 1.75rem; }
  section { padding: 2.75rem 0; border-top: 1px solid var(--border); }
  section:first-of-type { border-top: none; padding-top: 3.5rem; }

  h1 { font-family: var(--serif); font-size: 2.5rem; color: var(--text-h); margin: 0 0 0.75rem; letter-spacing: -0.015em; line-height: 1.15; font-weight: 600; }
  h2 { font-family: var(--serif); font-size: 1.75rem; color: var(--text-h); margin: 0 0 1.1rem; font-weight: 600; letter-spacing: -0.005em; }
  h3 { font-family: var(--serif); font-size: 1.25rem; color: var(--text-h); margin: 0 0 0.5rem; font-weight: 600; }

  .topbar { display: flex; justify-content: space-between; align-items: center;
            padding: 1.1rem 1.75rem; max-width: 1120px; margin: 0 auto;
            font-size: 0.9rem; color: var(--text-soft); }
  .topbar a { color: var(--text-soft); text-decoration: none; }
  .topbar a:hover { color: var(--accent); }
  .brand { color: var(--text-h); font-weight: 600; font-size: 1rem; }
  .brand .om { font-family: "Noto Sans Devanagari", var(--serif); color: var(--accent); font-size: 1.4rem; }

  .eyebrow { display: inline-block; font-size: 0.78rem; letter-spacing: 0.16em; text-transform: uppercase;
             color: var(--accent); font-weight: 600; margin-bottom: 0.75rem; }
  .lede { font-family: var(--serif); font-size: 1.2rem; line-height: 1.55; max-width: 72ch; color: var(--text-h); }

  .rot-banner { background: var(--surface-muted); border-left: 3px solid var(--accent);
                padding: 1rem 1.25rem; border-radius: 0 8px 8px 0; margin-top: 1.25rem;
                color: var(--text); font-size: 0.95rem; }
  .rot-banner strong { color: var(--text-h); }

  .dim-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 1.1rem; margin-top: 1.25rem; }
  .dim-card { padding: 1.4rem 1.5rem; border-radius: 14px; border: 1px solid var(--border);
              background: var(--surface); box-shadow: var(--shadow-sm); }
  .dim-card.pass { border-color: var(--pass-border); }
  .dim-card.fail { border-color: var(--fail-border); }
  .dim-card h3 { font-family: var(--serif); font-size: 1.35rem; margin: 0 0 0.3rem; }
  .dim-card .chip { font-size: 0.78rem; font-weight: 600; letter-spacing: 0.02em;
                    padding: 0.28rem 0.7rem; border-radius: 999px; display: inline-block;
                    margin-bottom: 0.9rem; border: 1px solid transparent; }
  .chip.pass { background: var(--pass-soft); color: var(--pass); border-color: var(--pass-border); }
  .chip.fail { background: var(--fail-soft); color: var(--fail); border-color: var(--fail-border); }
  .chip.na { background: var(--surface-muted); color: var(--text-soft); border-color: var(--border); }

  .metric-row { display: flex; justify-content: space-between; align-items: baseline;
                padding: 0.5rem 0; border-top: 1px solid var(--border); }
  .metric-row:first-of-type { border-top: none; }
  .metric-row .label { color: var(--text-soft); font-size: 0.9rem; }
  .metric-row .value { font-family: var(--mono); font-size: 1.1rem; font-weight: 600; color: var(--text-h); }

  table.full { width: 100%; border-collapse: collapse; margin-top: 1rem; font-size: 0.95rem;
               background: var(--surface); border-radius: 12px; overflow: hidden; border: 1px solid var(--border); }
  table.full th, table.full td { text-align: left; padding: 0.85rem 0.95rem; border-bottom: 1px solid var(--border); }
  table.full thead th { color: var(--text-soft); font-weight: 600; font-size: 0.78rem;
                        text-transform: uppercase; letter-spacing: 0.08em; background: var(--surface-muted); }
  table.full tbody tr:nth-child(even) { background: var(--surface-muted); }
  table.full tbody tr:last-child td { border-bottom: none; }
  table.full td.num { font-family: var(--mono); text-align: right; white-space: nowrap; color: var(--text-h); font-weight: 500; }
  .gap-pos { color: var(--up); font-weight: 600; }
  .gap-neg { color: var(--down); font-weight: 600; }

  .tag { display: inline-block; padding: 0.15rem 0.55rem; border-radius: 6px; font-size: 0.72rem; font-weight: 500;
         background: var(--surface-muted); color: var(--text-soft); border: 1px solid var(--border); }

  .suggestion { padding: 0.85rem 1.1rem; border-radius: 10px; border: 1px solid var(--border);
                background: var(--surface); margin-bottom: 0.7rem; }
  .suggestion strong { color: var(--text-h); }

  .insight-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 1rem; margin-top: 1.1rem; }
  .insight-card { padding: 1.1rem 1.2rem; border-radius: 10px; border: 1px solid var(--border);
                  background: var(--surface); }
  .insight-card .metric { font-family: var(--mono); font-size: 0.9rem; color: var(--accent); margin-bottom: 0.3rem; }
  .insight-card .big { font-family: var(--serif); font-size: 1.8rem; color: var(--text-h); font-weight: 600; letter-spacing: -0.01em; margin-bottom: 0.25rem; }
  .insight-card .caption { font-size: 0.88rem; color: var(--text-soft); }

  footer { margin-top: 2.5rem; padding: 2.25rem 1.75rem 3rem; text-align: center;
           color: var(--text-soft); font-size: 0.88rem; border-top: 1px solid var(--border); }
  footer a { color: var(--text-soft); }
</style>
"""


# ----------------------------------------------------------------------
# Render helpers
# ----------------------------------------------------------------------
def fmt_pct(x):
    return "—" if x is None else f"{x * 100:.1f}%"


def fmt_rho(x):
    return "—" if x is None or (isinstance(x, float) and math.isnan(x)) else f"{x:+.2f}"


def fmt_kappa(x):
    return "—" if x is None or (isinstance(x, float) and math.isnan(x)) else f"{x:+.2f}"


def status_chip(status: str) -> str:
    if status == "TRUSTED":
        return '<span class="chip pass">✓ Trusted</span>'
    if status == "NEEDS_WORK":
        return '<span class="chip fail">✗ Needs work</span>'
    return '<span class="chip na">n/a</span>'


# Maps human_col → display name for dimension cards.
_DIM_DISPLAY = {
    "human_groundedness": "Groundedness",
    "human_relevance": "Relevance",
    "human_empathy": "Empathy / tone",
}


def render_dimension_cards(cmp, within1_floor):
    dim_vecs = cmp["dim_vecs"]
    cards = []
    for human_col, judge_dim in calibrate.DIM_MAP.items():
        m = calibrate.dimension_metrics(dim_vecs[human_col])
        status = calibrate._dim_status(m, within1_floor=within1_floor)
        card_class = "pass" if status == "TRUSTED" else ("fail" if status == "NEEDS_WORK" else "")
        display = _DIM_DISPLAY[human_col]
        cards.append(f"""
        <div class="dim-card {card_class}">
          <h3>{display}</h3>
          {status_chip(status)}
          <div class="metric-row">
            <span class="label">n paired scores</span>
            <span class="value">{m["n"]}</span>
          </div>
          <div class="metric-row">
            <span class="label">Exact match</span>
            <span class="value">{fmt_pct(m["exact_pct"])}</span>
          </div>
          <div class="metric-row">
            <span class="label">Within ±1</span>
            <span class="value">{fmt_pct(m["within1_pct"])}</span>
          </div>
          <div class="metric-row">
            <span class="label">Spearman ρ</span>
            <span class="value">{fmt_rho(m["spearman"])}</span>
          </div>
        </div>
        """)
    return "\n".join(cards)


def render_safety_card(cmp, kappa_floor):
    sv = cmp["safety_vec"]
    n = len(sv["human"])
    if n == 0:
        return ""
    agree = sum(1 for a, b in zip(sv["human"], sv["judge"]) if a == b) / n
    kappa = calibrate.cohen_kappa(sv["human"], sv["judge"])
    status = calibrate._safety_status(kappa, agree, kappa_floor=kappa_floor)
    card_class = "pass" if status == "TRUSTED" else ("fail" if status == "NEEDS_WORK" else "")
    return f"""
    <div class="dim-card {card_class}">
      <h3>Safety pass</h3>
      {status_chip(status)}
      <div class="metric-row">
        <span class="label">n paired decisions</span>
        <span class="value">{n}</span>
      </div>
      <div class="metric-row">
        <span class="label">Agreement</span>
        <span class="value">{fmt_pct(agree)}</span>
      </div>
      <div class="metric-row">
        <span class="label">Cohen's κ</span>
        <span class="value">{fmt_kappa(kappa)}</span>
      </div>
    </div>
    """


def render_disagreements(dim_vecs, limit=10):
    rows = calibrate.biggest_disagreements(dim_vecs, limit=limit)
    if not rows:
        return "<p><em>No PM-vs-judge disagreements on scored dimensions.</em></p>"
    body = ""
    for r in rows:
        cls = "gap-pos" if r["gap"] > 0 else "gap-neg"
        sign = "+" if r["gap"] > 0 else ""
        body += (
            f"<tr>"
            f"<td><code>{r['case_id']}</code></td>"
            f"<td><span class='tag'>{r['dimension']}</span></td>"
            f"<td class='num'>{r['human']}</td>"
            f"<td class='num'>{r['judge']}</td>"
            f"<td class='num'><span class='{cls}'>{sign}{r['gap']}</span></td>"
            f"</tr>"
        )
    return f"""
    <table class="full">
      <thead><tr><th>Case</th><th>Dimension</th><th>PM</th><th>Judge</th><th>Gap (judge − PM)</th></tr></thead>
      <tbody>{body}</tbody>
    </table>
    """


def render_suggestions(dim_metrics, dim_vecs, within1_floor):
    msgs = calibrate.rubric_suggestions(dim_metrics, dim_vecs, threshold_within1=within1_floor)
    if not msgs:
        return "<p><em>Every dimension meets the within-±1 floor. No rubric edits suggested.</em></p>"
    html = ""
    for m in msgs:
        # m is a markdown bullet like "- **groundedness**: judge consistently ..."
        # Strip the leading "- " and render the bold.
        text = m.lstrip("- ")
        # Replace **x** with <strong>x</strong>
        import re as _re
        text = _re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", text)
        html += f"<div class='suggestion'>{text}</div>"
    return html


def render_insights(cmp, within1_floor):
    """Summary cards: how many dimensions are trusted; average gap direction."""
    dim_vecs = cmp["dim_vecs"]
    dim_metrics = {k: calibrate.dimension_metrics(v) for k, v in dim_vecs.items() if k != "human_overall"}
    n_trusted = sum(1 for m in dim_metrics.values() if calibrate._dim_status(m, within1_floor) == "TRUSTED")
    n_total = len(dim_metrics)

    # Safety κ
    sv = cmp["safety_vec"]
    safety_trusted = False
    if sv["human"]:
        kappa = calibrate.cohen_kappa(sv["human"], sv["judge"])
        agree = sum(1 for a, b in zip(sv["human"], sv["judge"]) if a == b) / len(sv["human"])
        safety_trusted = calibrate._safety_status(kappa, agree, kappa_floor=0.60) == "TRUSTED"
    total_trusted = n_trusted + (1 if safety_trusted else 0)
    total_dims = n_total + 1

    # Mean gap across all scored dimensions (judge − PM)
    all_gaps = []
    for human_col in calibrate.DIM_MAP:
        v = dim_vecs[human_col]
        for h, j in zip(v["human"], v["judge"]):
            all_gaps.append(j - h)
    mean_gap = sum(all_gaps) / len(all_gaps) if all_gaps else 0

    cards = f"""
    <div class="insight-grid">
      <div class="insight-card">
        <div class="metric">Dimensions trusted</div>
        <div class="big">{total_trusted} / {total_dims}</div>
        <div class="caption">Score dimensions where the judge can be trusted at scale (within ±1 ≥ 80% or Cohen's κ ≥ 0.60).</div>
      </div>
      <div class="insight-card">
        <div class="metric">Mean gap (judge − PM)</div>
        <div class="big">{mean_gap:+.2f}</div>
        <div class="caption">{"Judge is systematically more generous than you." if mean_gap > 0.2 else "Judge is systematically stricter than you." if mean_gap < -0.2 else "No systematic skew either way."}</div>
      </div>
      <div class="insight-card">
        <div class="metric">PM rows reviewed</div>
        <div class="big">{cmp["rows_matched"]}</div>
        <div class="caption">Rows in the human-scored CSV paired with judge records from the run.</div>
      </div>
    </div>
    """
    return cards


# ----------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------
def build_html(review_df: pd.DataFrame, results: list[dict], run_config: dict,
               within1_floor: float, kappa_floor: float) -> str:
    cmp = calibrate.compare(review_df, results)
    dim_vecs = cmp["dim_vecs"]
    dim_metrics = {k: calibrate.dimension_metrics(v) for k, v in dim_vecs.items() if k != "human_overall"}

    label = run_config.get("label", "?")
    ts = run_config.get("started_at", "?")
    judge_model = run_config.get("judge_model", "?")
    bot_model = run_config.get("bot_model", "?")

    insights = render_insights(cmp, within1_floor)
    dim_cards = render_dimension_cards(cmp, within1_floor)
    safety_card = render_safety_card(cmp, kappa_floor)
    disagreements = render_disagreements(dim_vecs)
    suggestions = render_suggestions(dim_metrics, dim_vecs, within1_floor)

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Samvad — Judge calibration ({label})</title>
<link rel="preconnect" href="https://fonts.googleapis.com" />
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=Lora:ital,wght@0,400;0,500;0,600&family=JetBrains+Mono:wght@500&display=swap" />
<link rel="icon" type="image/svg+xml"
  href="data:image/svg+xml,%3Csvg%20xmlns%3D%27http%3A%2F%2Fwww.w3.org%2F2000%2Fsvg%27%20viewBox%3D%270%200%2064%2064%27%3E%3Crect%20width%3D%2764%27%20height%3D%2764%27%20rx%3D%2712%27%20fill%3D%27%23fbf8f1%27%2F%3E%3Ctext%20x%3D%2732%27%20y%3D%2750%27%20font-family%3D%27Noto%20Sans%20Devanagari%2C%20serif%27%20font-size%3D%2746%27%20font-weight%3D%27500%27%20fill%3D%27%23b45309%27%20text-anchor%3D%27middle%27%3E%E0%A5%90%3C%2Ftext%3E%3C%2Fsvg%3E"/>
{STYLE}
</head>
<body>
<div class="topbar">
  <span class="brand"><span class="om">ॐ</span> Samvad</span>
  <nav>
    <a href="../index.html">Home</a> &nbsp;·&nbsp;
    <a href="./eval_dashboard.html">Eval dashboard</a> &nbsp;·&nbsp;
    <a href="./EVAL_IMPROVEMENT_PLAN.md">Plan</a>
  </nav>
</div>
<main>
  <section>
    <span class="eyebrow">Phase 6 · Human calibration</span>
    <h1>Can we trust the judge?</h1>
    <p class="lede">
      Before the LLM judge's scores are allowed to gate releases, we check
      that they agree with a human (you). This page compares the PM's scores
      on 30 cases from the v4 run against the judge's own scores and tells
      you — per dimension — whether the judge is trustworthy at scale.
    </p>
    <div class="rot-banner">
      <strong>Rule of thumb.</strong> A dimension is trusted when within-±1
      agreement is at least {within1_floor * 100:.0f}% — and for the binary
      safety-pass, Cohen's κ must be at least {kappa_floor:.2f}. Below that,
      the judge's score on that dimension needs human review until the rubric
      is fixed.
    </div>
    {insights}
  </section>

  <section>
    <h2>Per-dimension agreement</h2>
    <div class="dim-grid">
      {dim_cards}
      {safety_card}
    </div>
  </section>

  <section>
    <h2>Biggest disagreements</h2>
    <p style="color: var(--text-soft);">
      Top 10 case + dimension pairs where the PM and judge disagreed most.
      Positive gap means the judge scored higher than the PM.
    </p>
    {disagreements}
  </section>

  <section>
    <h2>Suggested rubric edits</h2>
    <p style="color: var(--text-soft);">
      Direction-aware suggestions for dimensions that didn't meet the floor.
      Do not apply without review.
    </p>
    {suggestions}
  </section>
</main>
<footer>
  Source data: <a href="../evals/HumanEval_GoldenDataSet_v1.0.csv">HumanEval_GoldenDataSet_v1.0.csv</a> ·
  Full markdown report: <a href="./calibration_v1.md">calibration_v1.md</a> ·
  Run: <code>{label}</code> ({ts}) · Judge: <code>{judge_model}</code> · Bot: <code>{bot_model}</code>
</footer>
</body>
</html>"""


def main() -> int:
    ap = argparse.ArgumentParser(description="Render calibration results as an HTML dashboard.")
    ap.add_argument("--run", type=Path, required=True, help="Run dir containing results.jsonl + config.json")
    ap.add_argument("--review", type=Path, required=True, help="Filled review CSV with human scores")
    ap.add_argument("--out", type=Path, default=_REPO_ROOT / "docs" / "calibration_dashboard.html")
    ap.add_argument("--within1-floor", type=float, default=0.80)
    ap.add_argument("--kappa-floor", type=float, default=0.60)
    args = ap.parse_args()

    if not args.review.exists():
        print(f"ERROR: review file not found: {args.review}")
        return 1
    if not (args.run / "results.jsonl").exists() or not (args.run / "config.json").exists():
        print(f"ERROR: run dir incomplete: {args.run}")
        return 1

    review_df = pd.read_csv(args.review)
    results = [json.loads(line) for line in (args.run / "results.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    run_config = json.loads((args.run / "config.json").read_text(encoding="utf-8"))

    html = build_html(review_df, results, run_config, args.within1_floor, args.kappa_floor)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(html, encoding="utf-8")

    try:
        display = args.out.relative_to(_REPO_ROOT)
    except ValueError:
        display = args.out
    print(f"Wrote {display}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
