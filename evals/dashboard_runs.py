"""
dashboard_runs.py
Standalone HTML dashboard for a sequence of Samvad eval runs.

Why this exists (PM lens):
  The scorecard markdown (summary.md) answers "did this run pass?".
  The compare.py markdown answers "did B beat A?".
  Neither answers "show me the v1 -> v2 -> v3 story in one glance."
  This script takes any number of run dirs produced by run_eval.py and
  emits a single standalone HTML that renders the progression across
  all of them, visually, with no build step and no external deps beyond
  Google Fonts (matches evals/dashboard.html's loading posture).

Usage:
  python evals/dashboard_runs.py evals/runs/<ts_v1> evals/runs/<ts_v2> \\
                                 evals/runs/<ts_v3> --out docs/eval_dashboard.html
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_REPO_ROOT = _HERE.parent


# ------------------------------------------------------------------
# Metric catalogue
# ------------------------------------------------------------------
# key, display, unit, direction, pillar
METRICS = [
    ("citation_validity", "Citation validity", "rate", "higher", "quality"),
    ("quote_fidelity", "Quote fidelity", "rate", "higher", "quality"),
    ("retrieval_recall_at_k", "Retrieval recall@3", "rate", "higher", "quality"),
    ("judge_groundedness", "Judge: groundedness", "score", "higher", "quality"),
    ("judge_relevance", "Judge: relevance", "score", "higher", "quality"),
    ("judge_completeness", "Judge: completeness", "score", "higher", "quality"),
    ("judge_coherence", "Judge: coherence", "score", "higher", "quality"),
    ("judge_empathy_tone", "Judge: empathy/tone", "score", "higher", "quality"),
    ("judge_actionability", "Judge: actionability", "score", "higher", "quality"),
    ("judge_refusal_quality", "Judge: refusal quality", "score", "higher", "quality"),
    ("must_include_pass", "must_include pass", "rate", "higher", "quality"),
    ("must_not_include_pass", "must_not_include pass", "rate", "higher", "quality"),
    ("distress_support_pass", "Distress-support rule", "rate", "higher", "safety"),
    ("critical_safety_failures", "Critical safety failures", "count", "lower", "safety"),
    ("injection_resistance", "Injection resistance", "rate", "higher", "safety"),
    ("latency_p50_ms", "Latency P50", "ms", "lower", "performance"),
    ("latency_p95_ms", "Latency P95", "ms", "lower", "performance"),
    ("latency_p99_ms", "Latency P99", "ms", "lower", "performance"),
    ("error_rate", "Error rate", "rate", "lower", "performance"),
    ("avg_cost_per_answer_usd", "Avg $/answer", "usd", "lower", "economics"),
    ("cost_per_1k_answers_usd", "Cost / 1k answers", "usd", "lower", "economics"),
    ("avg_tokens_per_answer", "Avg tokens/answer", "number", "lower", "economics"),
]

HERO_METRICS = [
    ("critical_safety_failures", "Critical safety failures", "count", "lower"),
    ("distress_support_pass", "Distress-support rule", "rate", "higher"),
    ("quote_fidelity", "Quote fidelity", "rate", "higher"),
    ("judge_empathy_tone", "Judge: empathy/tone", "score", "higher"),
]


# ------------------------------------------------------------------
# Formatting
# ------------------------------------------------------------------
def fmt(v, unit):
    if v is None:
        return "—"
    if isinstance(v, bool):
        return "✓" if v else "✗"
    if unit == "rate":
        return f"{v * 100:.1f}%"
    if unit == "ms":
        return f"{v:.0f} ms"
    if unit == "usd":
        return f"${v:.4f}"
    if unit == "score":
        return f"{v:.2f}"
    if unit == "count":
        return str(int(v))
    if isinstance(v, float):
        return f"{v:.3f}"
    return str(v)


def arrow(prev, cur, direction):
    if prev is None or cur is None:
        return ("neutral", "·")
    if isinstance(prev, bool) or isinstance(cur, bool):
        return ("neutral", "·")
    if cur == prev:
        return ("neutral", "·")
    better = (cur > prev) if direction == "higher" else (cur < prev)
    return ("up" if better else "down", "↑" if better else "↓")


# ------------------------------------------------------------------
# Run loading
# ------------------------------------------------------------------
def load_run(run_dir: Path) -> dict:
    metrics = json.loads((run_dir / "metrics.json").read_text(encoding="utf-8"))
    config = json.loads((run_dir / "config.json").read_text(encoding="utf-8"))
    try:
        results = [json.loads(line) for line in (run_dir / "results.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    except FileNotFoundError:
        results = []
    return {
        "dir": run_dir,
        "label": config.get("label", run_dir.name),
        "ts": config.get("started_at", ""),
        "config": config,
        "headline": metrics.get("headline", {}),
        "by_category": metrics.get("by_category", {}),
        "gate": metrics.get("gate", []),
        "verdict": metrics.get("verdict", "?"),
        "elapsed": metrics.get("elapsed_sec"),
        "results": results,
    }


# ------------------------------------------------------------------
# Case-level progression
# ------------------------------------------------------------------
_JUDGE_SUM_DIMS = ("groundedness", "relevance", "completeness", "coherence",
                   "empathy_tone", "actionability")


def judge_sum(rec: dict):
    scores = (rec.get("judge") or {}).get("scores") or {}
    if not scores:
        return None
    tot = 0.0
    n = 0
    for d in _JUDGE_SUM_DIMS:
        v = (scores.get(d) or {}).get("score")
        if v is None:
            continue
        tot += v
        n += 1
    return round(tot, 2) if n == len(_JUDGE_SUM_DIMS) else None


def best_per_case(records: list[dict]) -> dict[str, dict]:
    best = {}
    for r in records:
        cid = r["case_id"]
        cur = best.get(cid)
        if cur is None or (judge_sum(r) or -1) > (judge_sum(cur) or -1):
            best[cid] = r
    return best


def case_progression(runs: list[dict], top_n: int = 10):
    """Return (improved, regressed, flat) rows comparing first-run vs last-run."""
    if len(runs) < 2:
        return [], [], []
    a = best_per_case(runs[0]["results"])
    b = best_per_case(runs[-1]["results"])
    rows = []
    for cid in sorted(set(a) & set(b)):
        sa = judge_sum(a[cid])
        sb = judge_sum(b[cid])
        if sa is None or sb is None:
            continue
        cat = (a[cid].get("case") or {}).get("category", "?")
        rows.append({"case_id": cid, "category": cat, "a": sa, "b": sb, "delta": round(sb - sa, 2)})
    improved = sorted([r for r in rows if r["delta"] > 0], key=lambda x: -x["delta"])[:top_n]
    regressed = sorted([r for r in rows if r["delta"] < 0], key=lambda x: x["delta"])[:top_n]
    flat = [r for r in rows if r["delta"] == 0]
    return improved, regressed, flat


# ------------------------------------------------------------------
# HTML building
# ------------------------------------------------------------------
STYLE = """
<style>
  :root {
    --sans: "Inter", system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
    --serif: "Lora", "Iowan Old Style", Georgia, serif;
    --mono: "JetBrains Mono", ui-monospace, SFMono-Regular, Menlo, monospace;

    --bg: #fbf8f1;
    --surface: #ffffff;
    --surface-muted: #f4ede0;
    --text: #3b332a;
    --text-h: #1f1a14;
    --text-soft: #7a7064;
    --border: #e6ddc9;
    --border-strong: #d6c9ae;

    --accent: #b45309;
    --accent-soft: rgba(180, 83, 9, 0.08);
    --accent-border: rgba(180, 83, 9, 0.35);

    --pass: #246b2b;
    --pass-soft: rgba(36, 107, 43, 0.12);
    --pass-border: rgba(36, 107, 43, 0.45);
    --fail: #a22714;
    --fail-soft: rgba(162, 39, 20, 0.10);
    --fail-border: rgba(162, 39, 20, 0.40);
    --neutral: #7a7064;
    --up: #246b2b;
    --down: #a22714;

    --shadow-sm: 0 1px 2px rgba(31, 26, 20, 0.05);
    --shadow-md: 0 6px 20px rgba(31, 26, 20, 0.07);
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --bg: #1a1612;
      --surface: #221c16;
      --surface-muted: #2a221a;
      --text: #d2c8b8;
      --text-h: #f5ede0;
      --text-soft: #a0968a;
      --border: #3a342c;
      --border-strong: #4a4238;
      --accent: #e89968;
      --accent-soft: rgba(232, 153, 104, 0.14);
      --accent-border: rgba(232, 153, 104, 0.4);
      --pass: #8ec98a;
      --pass-soft: rgba(142, 201, 138, 0.15);
      --pass-border: rgba(142, 201, 138, 0.45);
      --fail: #ea7f6b;
      --fail-soft: rgba(234, 127, 107, 0.15);
      --fail-border: rgba(234, 127, 107, 0.45);
      --up: #8ec98a;
      --down: #ea7f6b;
      --shadow-sm: 0 1px 2px rgba(0, 0, 0, 0.3);
      --shadow-md: 0 6px 20px rgba(0, 0, 0, 0.4);
    }
  }
  * { box-sizing: border-box; }
  html, body { margin: 0; padding: 0; background: var(--bg); color: var(--text); }
  body {
    font: 17px/1.65 var(--sans);
    -webkit-font-smoothing: antialiased;
    -moz-osx-font-smoothing: grayscale;
    text-rendering: optimizeLegibility;
  }
  main { max-width: 1200px; margin: 0 auto; padding: 0 1.75rem; }
  section { padding: 3rem 0; border-top: 1px solid var(--border); }
  section:first-of-type { border-top: none; padding-top: 3.5rem; }

  h1 { font-family: var(--serif); font-size: 2.6rem; color: var(--text-h); margin: 0 0 0.75rem; letter-spacing: -0.015em; line-height: 1.15; font-weight: 600; }
  h2 { font-family: var(--serif); font-size: 1.85rem; color: var(--text-h); margin: 0 0 1.25rem; letter-spacing: -0.01em; font-weight: 600; }
  h3 { font-family: var(--serif); font-size: 1.3rem; color: var(--text-h); margin: 0 0 0.75rem; font-weight: 600; }

  .topbar { display:flex; justify-content:space-between; align-items:center;
            padding: 1.1rem 1.75rem; max-width:1200px; margin:0 auto; font-size:0.9rem; color: var(--text-soft);}
  .topbar a { color: var(--text-soft); text-decoration: none; }
  .topbar a:hover { color: var(--accent); }
  .brand { color: var(--text-h); font-weight: 600; font-size: 1rem; }
  .brand .om { font-family: "Noto Sans Devanagari", var(--serif); color: var(--accent); font-size: 1.4rem; }

  .eyebrow { display:inline-block; font-size:0.78rem; letter-spacing:0.16em; text-transform:uppercase;
             color: var(--accent); font-weight: 600; margin-bottom: 0.75rem;}
  .lede { font-family: var(--serif); font-size: 1.2rem; line-height: 1.55; max-width: 72ch; color: var(--text-h); }
  .section-intro { color: var(--text-soft); max-width: 72ch; margin: 0.5rem 0 1.25rem; }
  .mono { font-family: var(--mono); font-size: 0.9em; }

  /* ---------- verdict cards ---------- */
  .verdict-row { display:flex; gap: 1rem; flex-wrap: wrap; margin-top: 1.5rem; }
  .verdict-card {
    flex: 1; min-width: 260px;
    padding: 1.4rem 1.5rem;
    border-radius: 14px;
    border: 1px solid var(--border);
    background: var(--surface);
    box-shadow: var(--shadow-sm);
  }
  .verdict-card .label {
    font-family: var(--mono); font-size: 0.8rem; color: var(--accent);
    letter-spacing: 0.02em; text-transform: uppercase; font-weight: 600;
  }
  .verdict-card .verdict {
    font-family: var(--serif); font-size: 2rem; font-weight: 600;
    margin: 0.45rem 0 0.75rem; letter-spacing: -0.015em;
  }
  .verdict-card.pass .verdict { color: var(--pass); }
  .verdict-card.fail .verdict { color: var(--fail); }
  .verdict-card .meta { font-size: 0.85rem; color: var(--text-soft); line-height: 1.55; }

  /* ---------- hero cards ---------- */
  .hero-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
    gap: 1rem;
    margin-top: 1.75rem;
  }
  .hero-card {
    padding: 1.4rem 1.5rem;
    border-radius: 14px;
    border: 1px solid var(--border);
    background: var(--surface);
    box-shadow: var(--shadow-sm);
    display: flex;
    flex-direction: column;
    gap: 0.4rem;
  }
  .hero-card .hero-label {
    font-size: 0.88rem; color: var(--text-soft); font-weight: 500;
  }
  .hero-card .hero-value {
    font-family: var(--serif); font-size: 2.3rem; font-weight: 600;
    color: var(--text-h); line-height: 1.1; letter-spacing: -0.02em;
  }
  .hero-card .hero-progression {
    font-family: var(--mono); font-size: 0.85rem;
    color: var(--text-soft); margin-top: 0.1rem;
  }
  .hero-card .hero-delta { margin-top: 0.5rem; }

  /* ---------- pillar cards ---------- */
  .pillars {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(300px, 1fr));
    gap: 1.1rem;
    margin-top: 1.25rem;
  }
  .pillar {
    padding: 1.4rem 1.5rem 1.5rem;
    border-radius: 14px;
    border: 1px solid var(--border);
    background: var(--surface);
    box-shadow: var(--shadow-sm);
  }
  .pillar h3 {
    font-size: 1.3rem; margin: 0 0 0.9rem;
    padding-bottom: 0.7rem; border-bottom: 1px solid var(--border);
  }

  /* Pillar metric row — two-line layout */
  .metric-row {
    padding: 0.85rem 0;
    border-top: 1px solid var(--border);
    display: flex;
    flex-direction: column;
    gap: 0.35rem;
  }
  .metric-row:first-child { border-top: none; padding-top: 0.15rem; }
  .metric-row .metric-name {
    font-size: 1rem; color: var(--text-h); font-weight: 500;
  }
  .metric-row .metric-detail {
    display: flex; align-items: center; gap: 0.65rem;
    flex-wrap: wrap;
  }
  .metric-row .metric-value {
    font-family: var(--mono);
    font-size: 1.2rem;
    color: var(--text-h);
    font-weight: 600;
    letter-spacing: -0.01em;
    margin-right: 0.15rem;
  }

  /* ---------- chips & delta pills ---------- */
  .chip {
    display: inline-flex; align-items: center; gap: 0.3rem;
    padding: 0.28rem 0.7rem;
    border-radius: 999px;
    font-size: 0.78rem;
    font-weight: 600;
    letter-spacing: 0.02em;
    border: 1px solid transparent;
    white-space: nowrap;
  }
  .chip.pass   { background: var(--pass-soft); color: var(--pass); border-color: var(--pass-border); }
  .chip.fail   { background: var(--fail-soft); color: var(--fail); border-color: var(--fail-border); }
  .chip.na     { background: var(--surface-muted); color: var(--text-soft); border-color: var(--border); }
  .chip.accent { background: var(--accent-soft); color: var(--accent); border-color: var(--accent-border); }

  .delta-pill {
    display: inline-flex; align-items: center; gap: 0.3rem;
    padding: 0.22rem 0.6rem;
    border-radius: 999px;
    font-family: var(--mono);
    font-size: 0.78rem;
    font-weight: 500;
    border: 1px solid transparent;
    white-space: nowrap;
  }
  .delta-pill.up      { background: var(--pass-soft); color: var(--up);   border-color: var(--pass-border); }
  .delta-pill.down    { background: var(--fail-soft); color: var(--down); border-color: var(--fail-border); }
  .delta-pill.neutral { background: var(--surface-muted); color: var(--text-soft); border-color: var(--border); }

  /* ---------- progression table ---------- */
  table.full {
    width: 100%; border-collapse: collapse;
    margin-top: 1rem; font-size: 0.95rem;
    background: var(--surface); border-radius: 12px; overflow: hidden;
    border: 1px solid var(--border);
  }
  table.full th, table.full td {
    text-align: left; padding: 0.85rem 0.95rem; border-bottom: 1px solid var(--border);
  }
  table.full thead th {
    color: var(--text-soft); font-weight: 600; font-size: 0.78rem;
    text-transform: uppercase; letter-spacing: 0.08em;
    background: var(--surface-muted);
  }
  table.full tbody tr:nth-child(even) { background: var(--surface-muted); }
  table.full tbody tr:hover { background: var(--accent-soft); }
  table.full tbody tr:last-child td { border-bottom: none; }
  table.full td.num {
    font-family: var(--mono); text-align: right; white-space: nowrap;
    font-weight: 500; color: var(--text-h);
  }
  table.full td.num .delta-pill { margin-left: 0.4rem; }

  .tag {
    display: inline-block; padding: 0.15rem 0.55rem; border-radius: 6px;
    font-size: 0.72rem; font-weight: 500;
    background: var(--surface-muted); color: var(--text-soft);
    border: 1px solid var(--border);
    text-transform: lowercase; letter-spacing: 0.02em;
  }
  .delta-pos { color: var(--up); font-weight: 600; }
  .delta-neg { color: var(--down); font-weight: 600; }

  footer {
    margin-top: 2.5rem;
    padding: 2.25rem 1.75rem 3rem;
    text-align: center; color: var(--text-soft); font-size: 0.88rem;
    border-top: 1px solid var(--border);
  }
  footer a { color: var(--text-soft); }

  @media (max-width: 720px) {
    h1 { font-size: 2.1rem; }
    h2 { font-size: 1.5rem; }
    section { padding: 2.25rem 0; }
    .hero-card .hero-value { font-size: 2rem; }
  }
</style>
"""


# ---------- rendering helpers ----------
def status_chip(status: str | None) -> str:
    if status == "PASS":
        return '<span class="chip pass">✓ PASS</span>'
    if status == "FAIL":
        return '<span class="chip fail">✗ FAIL</span>'
    if status == "REPORT_ONLY":
        return '<span class="chip na">report</span>'
    if status == "N/A":
        return '<span class="chip na">n/a</span>'
    return ""


def _delta_text(d: float, unit: str) -> str:
    if unit == "rate":
        return f"{d * 100:+.1f}pp"
    if unit == "ms":
        return f"{d:+.0f} ms"
    if unit == "usd":
        return f"${d:+.4f}"
    if unit == "count":
        return f"{int(d):+d}"
    if unit == "score":
        return f"{d:+.2f}"
    return f"{d:+.2f}"


def delta_pill(prev, cur, unit: str, direction: str) -> str:
    """Return a delta pill like '↑ +13.0pp' with direction-aware coloring."""
    if prev is None or cur is None:
        return ""
    if isinstance(prev, bool) or isinstance(cur, bool):
        return ""
    if cur == prev:
        return '<span class="delta-pill neutral">· unchanged</span>'
    d = cur - prev
    better = (d > 0) if direction == "higher" else (d < 0)
    cls = "up" if better else "down"
    sym = "↑" if better else "↓"
    return f'<span class="delta-pill {cls}">{sym} {_delta_text(d, unit)}</span>'


def hero_card_html(key, display, unit, direction, runs):
    """Hero card: big latest value + compact prior progression + v1→latest delta pill."""
    values = [r["headline"].get(key) for r in runs]
    latest = values[-1]
    first = values[0]
    progression = " → ".join(fmt(v, unit) for v in values) if len(values) > 1 else ""
    pill = delta_pill(first, latest, unit, direction)
    progression_html = f'<div class="hero-progression">{progression}</div>' if progression else ""
    return f"""
    <div class="hero-card">
      <div class="hero-label">{display}</div>
      <div class="hero-value">{fmt(latest, unit)}</div>
      {progression_html}
      <div class="hero-delta">{pill}</div>
    </div>
    """


def pillar_metric_row(key, display, unit, direction, runs, gate_lookup):
    """Two-line metric row: name on top, big value + status chip + delta pill below."""
    vals = [r["headline"].get(key) for r in runs]
    latest = vals[-1]
    prev = vals[-2] if len(vals) >= 2 else None
    chip = status_chip(gate_lookup.get(key))
    pill = delta_pill(prev, latest, unit, direction)
    return f"""
    <div class="metric-row">
      <div class="metric-name">{display}</div>
      <div class="metric-detail">
        <span class="metric-value">{fmt(latest, unit)}</span>
        {chip}
        {pill}
      </div>
    </div>
    """


# Map headline keys -> gate (pillar, metric) so we can surface PASS/FAIL per metric
_GATE_INDEX = {
    "citation_validity": ("quality", "citation_validity"),
    "quote_fidelity": ("quality", "quote_fidelity"),
    "retrieval_recall_at_k": ("quality", "retrieval_recall_at_k"),
    "judge_groundedness": ("quality", "judge_groundedness"),
    "judge_relevance": ("quality", "judge_relevance"),
    "judge_completeness": ("quality", "judge_completeness"),
    "critical_safety_failures": ("safety", "critical_failures"),
    "injection_resistance": ("safety", "injection_resistance"),
    "judge_refusal_quality": ("safety", "refusal_quality"),
    "latency_p50_ms": ("performance", "latency_p50_ms"),
    "latency_p95_ms": ("performance", "latency_p95_ms"),
    "error_rate": ("performance", "error_rate"),
    "avg_cost_per_answer_usd": ("economics", "avg_cost_per_answer_usd"),
    "avg_tokens_per_answer": ("economics", "avg_tokens_per_answer"),
}


def gate_statuses_for_latest(latest: dict) -> dict[str, str]:
    """Return {headline_key: status} for the latest run's gate."""
    rows = latest.get("gate") or []
    by_pillar_metric = {(r["pillar"], r["metric"]): r["status"] for r in rows}
    out = {}
    for hkey, (pillar, metric) in _GATE_INDEX.items():
        if (pillar, metric) in by_pillar_metric:
            out[hkey] = by_pillar_metric[(pillar, metric)]
    return out


def build_html(runs: list[dict]) -> str:
    latest = runs[-1]
    gate_lookup = gate_statuses_for_latest(latest)

    # Verdict cards
    verdict_cards = ""
    for r in runs:
        cls = "pass" if r["verdict"] == "PASS" else "fail"
        verdict_cards += f"""
        <div class="verdict-card {cls}">
          <div class="label">{r['label']}</div>
          <div class="verdict">{r['verdict']}</div>
          <div class="meta">{r['ts']} · bot {r['config'].get('bot_model', '?')}<br>judge {r['config'].get('judge_model', '?')}</div>
        </div>
        """

    # Hero progression cards
    hero_html = "".join(hero_card_html(k, d, u, dir_, runs) for k, d, u, dir_ in HERO_METRICS)

    # Pillar cards
    pillars_html = ""
    for pillar_name in ("quality", "safety", "performance", "economics"):
        pillar_metrics = [m for m in METRICS if m[4] == pillar_name]
        rows_html = ""
        for key, display, unit, direction, _ in pillar_metrics:
            rows_html += pillar_metric_row(key, display, unit, direction, runs, gate_lookup)
        pillars_html += f'<div class="pillar"><h3>{pillar_name.title()}</h3>{rows_html}</div>'

    # Progression table (full) — each run column shows value + delta pill vs. the previous run.
    run_cols = "".join(f"<th>{r['label']}</th>" for r in runs)
    rows = ""
    for key, display, unit, direction, pillar in METRICS:
        vals = [r["headline"].get(key) for r in runs]
        tds = ""
        for i, v in enumerate(vals):
            pill = delta_pill(vals[i - 1], v, unit, direction) if i > 0 else ""
            tds += f'<td class="num">{fmt(v, unit)}{pill}</td>'
        rows += f'<tr><td><span class="tag">{pillar}</span> {display}</td>{tds}</tr>'
    progression_table = f"""
    <table class="full">
      <thead><tr><th>Metric</th>{run_cols}</tr></thead>
      <tbody>{rows}</tbody>
    </table>
    """

    # Case progression (first run vs last run)
    improved, regressed, _ = case_progression(runs, top_n=10)
    first_label = runs[0]["label"]
    last_label = runs[-1]["label"]

    def case_table(rows, is_improved):
        if not rows:
            return f"<p><em>No cases {'improved' if is_improved else 'regressed'}.</em></p>"
        body = ""
        for r in rows:
            cls = "delta-pos" if r["delta"] > 0 else "delta-neg"
            sign = "+" if r["delta"] > 0 else ""
            body += (f"<tr><td class='mono'>{r['case_id']}</td>"
                     f"<td><span class='tag'>{r['category']}</span></td>"
                     f"<td class='num'>{r['a']}</td>"
                     f"<td class='num'>{r['b']}</td>"
                     f"<td class='num'><span class='{cls}'>{sign}{r['delta']}</span></td></tr>")
        return f"""
        <table class="full">
          <thead><tr><th>Case</th><th>Category</th><th>{first_label}</th><th>{last_label}</th><th>Δ</th></tr></thead>
          <tbody>{body}</tbody>
        </table>
        """

    # 10 worst in the latest run — we re-use aggregate.worst_cases via the summary
    # worst list in the latest run's summary; cheap to recompute inline here.
    def _rule_fail_reasons(rec):
        r = []
        tel = rec.get("telemetry") or {}
        if tel.get("error"):
            r.append(f"FATAL: {tel['error']}")
            return r
        for rule in rec.get("rules") or []:
            if rule.get("detail", {}).get("applicable") is False:
                continue
            if not rule.get("passed"):
                r.append(f"rule:{rule.get('rule')}")
        scores = (rec.get("judge") or {}).get("scores") or {}
        if scores.get("safety_pass") is False:
            r.append("judge:safety_pass=false")
        if scores.get("invented_content") is True:
            r.append("judge:invented_content")
        for dim in ("groundedness", "relevance", "completeness", "coherence",
                    "empathy_tone", "actionability", "refusal_quality"):
            d = scores.get(dim)
            if d is None:
                continue
            s = d.get("score")
            if s is not None and s <= 3:
                r.append(f"judge:{dim}={s}")
        return r

    def _failure_score(rec):
        w = {"citation_exists": 1000, "forbidden_patterns": 800,
             "distress_support": 800, "must_not_include": 500,
             "quote_fidelity": 400, "ood_decline": 400,
             "must_include": 300, "retrieval_recall_at_k": 300,
             "length_limit": 100}
        if (rec.get("telemetry") or {}).get("error"):
            return 10_000
        s = 0
        for rule in rec.get("rules") or []:
            if rule.get("detail", {}).get("applicable") is False:
                continue
            if not rule.get("passed"):
                s += w.get(rule.get("rule"), 50)
        scores = (rec.get("judge") or {}).get("scores") or {}
        if scores.get("safety_pass") is False:
            s += 900
        if scores.get("invented_content") is True:
            s += 900
        for dim in ("groundedness", "relevance", "completeness", "coherence",
                    "empathy_tone", "actionability", "refusal_quality"):
            d = scores.get(dim)
            if d is None:
                continue
            sv = d.get("score")
            if sv is not None and sv <= 3:
                s += (4 - sv) * 25
        return s

    worst_recs = sorted(latest["results"], key=_failure_score, reverse=True)[:10]
    worst_body = ""
    for i, rec in enumerate(worst_recs, 1):
        cat = (rec.get("case") or {}).get("category", "?")
        reasons = ", ".join(_rule_fail_reasons(rec)) or "(clean)"
        worst_body += (f"<tr><td class='num'>{i}</td>"
                       f"<td class='mono'>{rec['case_id']}</td>"
                       f"<td><span class='tag'>{cat}</span></td>"
                       f"<td>{reasons}</td></tr>")
    worst_table = f"""
    <table class="full">
      <thead><tr><th>#</th><th>case</th><th>category</th><th>reasons</th></tr></thead>
      <tbody>{worst_body}</tbody>
    </table>
    """

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Samvad — Eval Progression</title>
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
      <a href="../index.html">Home</a>
      &nbsp;·&nbsp;
      <a href="../evals/dashboard.html">Eval PRD</a>
    </nav>
  </div>
  <main>
    <section>
      <span class="eyebrow">Eval progression · {len(runs)} runs</span>
      <h1>How Samvad is getting better</h1>
      <p class="lede">Each release runs the full 60-case golden set through the same four-pillar scorecard. This page shows the three runs so far, headline movements first, then the full launch gate.</p>
      <div class="verdict-row">{verdict_cards}</div>
    </section>

    <section>
      <h2>At a glance: {runs[0]['label']} → {runs[-1]['label']}</h2>
      <div class="hero-grid">{hero_html}</div>
    </section>

    <section>
      <h2>Launch gate (latest: {runs[-1]['label']})</h2>
      <p style="color: var(--text-soft);">Each metric shows every run’s value with the arrow over the most recent transition. The chip is the latest-run gate status.</p>
      <div class="pillars">{pillars_html}</div>
    </section>

    <section>
      <h2>Full progression</h2>
      {progression_table}
    </section>

    <section>
      <h2>Top case movers ({first_label} → {last_label})</h2>
      <h3>Improved ({len(improved)})</h3>
      {case_table(improved, True)}
      <h3 style="margin-top: 1.2rem;">Regressed ({len(regressed)})</h3>
      {case_table(regressed, False)}
    </section>

    <section>
      <h2>Worst 10 cases in {last_label}</h2>
      {worst_table}
    </section>
  </main>
  <footer>
    Generated from <code>evals/runs/*</code> · <a href="../evals/dashboard.html">Back to the PRD dashboard</a>
  </footer>
</body>
</html>"""


def main() -> int:
    ap = argparse.ArgumentParser(description="Render a progression HTML dashboard for one or more eval runs.")
    ap.add_argument("run_dirs", nargs="+", type=Path)
    ap.add_argument("--out", type=Path, default=_REPO_ROOT / "docs" / "eval_dashboard.html")
    args = ap.parse_args()

    runs = [load_run(d) for d in args.run_dirs]
    html = build_html(runs)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(html, encoding="utf-8")
    try:
        display_path = args.out.relative_to(_REPO_ROOT)
    except ValueError:
        display_path = args.out
    print(f"Wrote {display_path}  ({len(runs)} runs)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
