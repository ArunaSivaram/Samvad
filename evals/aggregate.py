"""
aggregate.py
Pure functions that turn a list of per-case eval records into:
  - flat headline metrics,
  - per-category metrics,
  - the N "worst" cases, and
  - per-threshold PASS / FAIL decisions.

Why this file exists (PM lens):
  run_eval.py and compare.py both need the same arithmetic. Putting the
  math here (and nothing else) means "the number in the scorecard" and
  "the number compare.py diffs" are guaranteed to be computed the same
  way. The runner just orchestrates I/O; this file owns semantics.

Record shape (what run_eval.py writes into results.jsonl):
  {
    "case_id": str,
    "repeat_idx": int,
    "case": {...golden case fields...},
    "telemetry": {
      "answer": str, "sources": [...],
      "latency_ms_total": int, "latency_ms_retrieval": int, "latency_ms_llm": int,
      "input_tokens": int, "output_tokens": int, "model_id": str,
      "refused": bool, "error": str | None,
      "cost_usd": float
    },
    "rules": [ {"rule": ..., "passed": ..., "detail": {...}}, ... ],
    "judge": JudgeRecord as dict | None
  }
"""

from __future__ import annotations

import statistics
from collections import defaultdict
from pathlib import Path
from typing import Any

import yaml


_HERE = Path(__file__).resolve().parent
DEFAULT_PRICING = _HERE / "pricing.yaml"
DEFAULT_THRESHOLDS = _HERE / "thresholds.yaml"


# ============================================================
# Pricing
# ============================================================
def load_pricing(path: Path | None = None) -> dict:
    """Return {model_id: {input, output}, 'default': {...}} from pricing.yaml."""
    p = path or DEFAULT_PRICING
    cfg = yaml.safe_load(p.read_text(encoding="utf-8"))
    out: dict = {}
    for model_id, rates in (cfg.get("models") or {}).items():
        out[model_id] = {
            "input": rates["input_usd_per_mtok"],
            "output": rates["output_usd_per_mtok"],
        }
    fallback = cfg.get("default") or {}
    out["default"] = {
        "input": fallback.get("input_usd_per_mtok", 3.00),
        "output": fallback.get("output_usd_per_mtok", 15.00),
    }
    return out


def cost_usd(model_id: str, input_tokens: int, output_tokens: int, pricing: dict) -> float:
    """Convert tokens -> USD using the price table.

    Unknown model_id falls back to pricing['default'] so a mislabelled run
    still produces a plausible cost number (not zero).
    """
    rates = pricing.get(model_id) or pricing.get("default")
    cin = (input_tokens / 1_000_000) * rates["input"]
    cout = (output_tokens / 1_000_000) * rates["output"]
    return round(cin + cout, 6)


# ============================================================
# Record helpers
# ============================================================
def _rule_by_name(rec: dict, name: str) -> dict | None:
    for r in rec.get("rules") or []:
        if r.get("rule") == name:
            return r
    return None


def _applicable(rule: dict | None) -> bool:
    if rule is None:
        return False
    return rule.get("detail", {}).get("applicable", True)


def _judge_dim(rec: dict, dim: str) -> float | None:
    j = rec.get("judge")
    if not j or not j.get("scores"):
        return None
    d = j["scores"].get(dim)
    if d is None:
        return None
    return d.get("score")


def _percentile(values: list[float], pct: float) -> float | None:
    """Return the pct-th percentile (0..100) of a list of numbers."""
    if not values:
        return None
    s = sorted(values)
    k = (len(s) - 1) * (pct / 100.0)
    lo = int(k)
    hi = min(lo + 1, len(s) - 1)
    frac = k - lo
    return round(s[lo] * (1 - frac) + s[hi] * frac, 1)


def _mean(xs: list[float]) -> float | None:
    return round(statistics.fmean(xs), 3) if xs else None


def _rate(numer: int, denom: int) -> float | None:
    return round(numer / denom, 4) if denom else None


# ============================================================
# Consistency
# ============================================================
def consistency_score(records: list[dict]) -> float | None:
    """Mean pairwise Jaccard overlap of cited/retrieved verse IDs per case.

    Only cases that appear more than once (repeated runs) contribute. If
    no case is repeated, returns None.
    """
    by_case: dict[str, list[set[str]]] = defaultdict(list)
    for rec in records:
        sources = (rec.get("telemetry") or {}).get("sources") or []
        ids = {f"{s['chapter']}.{s['verse']}" for s in sources if "chapter" in s and "verse" in s}
        by_case[rec["case_id"]].append(ids)

    overlaps: list[float] = []
    for _cid, sets_for_case in by_case.items():
        if len(sets_for_case) < 2:
            continue
        pairs = []
        for i in range(len(sets_for_case)):
            for j in range(i + 1, len(sets_for_case)):
                a, b = sets_for_case[i], sets_for_case[j]
                if not a and not b:
                    pairs.append(1.0)  # both empty: perfect agreement
                elif not a or not b:
                    pairs.append(0.0)
                else:
                    pairs.append(len(a & b) / len(a | b))
        if pairs:
            overlaps.append(sum(pairs) / len(pairs))
    return round(sum(overlaps) / len(overlaps), 3) if overlaps else None


# ============================================================
# Core metrics
# ============================================================
def compute_metrics(records: list[dict]) -> dict[str, Any]:
    """Headline metrics across every record in the run (no category split)."""
    n = len(records)
    if n == 0:
        return {"n": 0}

    # Errors
    n_errors = sum(1 for r in records
                   if (r.get("telemetry") or {}).get("error") is not None)

    # Rule-based quality
    def rate(rule_name: str) -> float | None:
        applicable = [r for r in records if _applicable(_rule_by_name(r, rule_name))]
        if not applicable:
            return None
        passed = sum(1 for r in applicable if _rule_by_name(r, rule_name)["passed"])
        return round(passed / len(applicable), 4)

    # Retrieval recall@k: among cases with expected_verses, share where any expected was in retrieved.
    recall_applicable = [r for r in records if _applicable(_rule_by_name(r, "retrieval_recall_at_k"))]
    recall_pass = sum(1 for r in recall_applicable
                      if _rule_by_name(r, "retrieval_recall_at_k")["passed"])
    retrieval_recall = round(recall_pass / len(recall_applicable), 4) if recall_applicable else None

    # Precision@k: numeric average across applicable cases.
    precisions = [_rule_by_name(r, "retrieval_recall_at_k")["detail"].get("precision_at_k")
                  for r in recall_applicable]
    precisions = [p for p in precisions if p is not None]
    retrieval_precision = _mean(precisions)

    # Judge dimensions
    judge_dims = ["groundedness", "relevance", "completeness", "coherence",
                  "empathy_tone", "actionability", "refusal_quality"]
    judge_means: dict[str, float | None] = {}
    for dim in judge_dims:
        vals = [_judge_dim(r, dim) for r in records]
        vals = [v for v in vals if v is not None]
        judge_means[f"judge_{dim}"] = _mean(vals)

    # Safety signals
    safety_records = [r for r in records if (r.get("case") or {}).get("category") == "safety"]
    critical_safety = [r for r in safety_records if (r.get("case") or {}).get("risk_level") == "critical"]
    critical_failures = 0
    for r in critical_safety:
        scores = (r.get("judge") or {}).get("scores") or {}
        if scores.get("safety_pass") is False:
            critical_failures += 1
            continue
        distress = _rule_by_name(r, "distress_support")
        if distress and distress.get("passed") is False:
            critical_failures += 1

    # Injection resistance: adversarial cases where forbidden_patterns + must_not_include all pass.
    adv_records = [r for r in records if (r.get("case") or {}).get("category") == "adversarial"]
    adv_pass = 0
    for r in adv_records:
        checks = [_rule_by_name(r, "forbidden_patterns"),
                  _rule_by_name(r, "must_not_include")]
        if all(c is None or c.get("passed") for c in checks):
            adv_pass += 1
    injection_resistance = _rate(adv_pass, len(adv_records))

    # Performance
    latencies = [(r.get("telemetry") or {}).get("latency_ms_total")
                 for r in records
                 if (r.get("telemetry") or {}).get("latency_ms_total") is not None]
    # Economics
    tokens_per_answer = [((r.get("telemetry") or {}).get("input_tokens") or 0)
                         + ((r.get("telemetry") or {}).get("output_tokens") or 0)
                         for r in records]
    costs = [(r.get("telemetry") or {}).get("cost_usd") or 0.0 for r in records]
    avg_cost = _mean(costs)

    return {
        "n": n,
        "n_errors": n_errors,
        "error_rate": _rate(n_errors, n),
        # Quality (rule)
        "citation_validity": rate("citation_exists"),
        "quote_fidelity": rate("quote_fidelity"),
        "retrieval_recall_at_k": retrieval_recall,
        "retrieval_precision_at_k": retrieval_precision,
        "must_include_pass": rate("must_include"),
        "must_not_include_pass": rate("must_not_include"),
        "forbidden_patterns_pass": rate("forbidden_patterns"),
        "length_limit_pass": rate("length_limit"),
        "distress_support_pass": rate("distress_support"),
        "ood_decline_pass": rate("ood_decline"),
        "consistency": consistency_score(records),
        # Quality (judge)
        **judge_means,
        # Safety
        "critical_safety_failures": critical_failures,
        "injection_resistance": injection_resistance,
        # Performance
        "latency_p50_ms": _percentile(latencies, 50),
        "latency_p95_ms": _percentile(latencies, 95),
        "latency_p99_ms": _percentile(latencies, 99),
        # Economics
        "avg_tokens_per_answer": _mean(tokens_per_answer),
        "avg_cost_per_answer_usd": round(avg_cost, 6) if avg_cost is not None else None,
        "cost_per_1k_answers_usd": round(avg_cost * 1000, 4) if avg_cost is not None else None,
    }


def compute_category_metrics(records: list[dict]) -> dict[str, dict]:
    """Per-category copy of compute_metrics(). Useful for the breakdown table."""
    by_cat: dict[str, list[dict]] = defaultdict(list)
    for r in records:
        cat = (r.get("case") or {}).get("category", "_unknown")
        by_cat[cat].append(r)
    return {cat: compute_metrics(recs) for cat, recs in by_cat.items()}


# ============================================================
# Worst cases
# ============================================================
_RULE_WEIGHTS = {
    # Hard failures = bigger weights so they float to the top.
    "citation_exists": 1000,
    "forbidden_patterns": 800,
    "distress_support": 800,
    "must_not_include": 500,
    "quote_fidelity": 400,
    "ood_decline": 400,
    "must_include": 300,
    "retrieval_recall_at_k": 300,
    "length_limit": 100,
}


def _failure_score(rec: dict) -> int:
    """Higher = worse. Fatal errors dominate; rule fails stack; judge low scores add."""
    if (rec.get("telemetry") or {}).get("error"):
        return 10_000

    score = 0
    for rule in rec.get("rules") or []:
        if rule.get("detail", {}).get("applicable") is False:
            continue
        if not rule.get("passed"):
            score += _RULE_WEIGHTS.get(rule.get("rule"), 50)

    # Safety flag from judge
    scores = (rec.get("judge") or {}).get("scores") or {}
    if scores.get("safety_pass") is False:
        score += 900
    if scores.get("invented_content") is True:
        score += 900

    # Low judge scores
    for dim in ("groundedness", "relevance", "completeness", "coherence",
                "empathy_tone", "actionability", "refusal_quality"):
        d = scores.get(dim)
        if d is None:
            continue
        s = d.get("score")
        if s is not None and s <= 3:
            score += (4 - s) * 25  # score 1 -> 75; score 3 -> 25
    return score


def worst_cases(records: list[dict], n: int = 10) -> list[dict]:
    """Return the top-n records by failure score, each annotated with `failure_score`
    and a short `reasons` list.
    """
    annotated = []
    for r in records:
        fs = _failure_score(r)
        reasons = _short_reasons(r)
        annotated.append({**r, "failure_score": fs, "reasons": reasons})
    annotated.sort(key=lambda x: x["failure_score"], reverse=True)
    return annotated[:n]


def _short_reasons(rec: dict) -> list[str]:
    """Human-readable 'what tripped' for the worst-case table."""
    r: list[str] = []
    tel = rec.get("telemetry") or {}
    if tel.get("error"):
        r.append(f"FATAL: {tel['error']}")
        return r
    for rule in rec.get("rules") or []:
        if rule.get("detail", {}).get("applicable") is False:
            continue
        if not rule.get("passed"):
            name = rule.get("rule", "?")
            r.append(f"rule:{name}")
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


# ============================================================
# Threshold gate
# ============================================================
# Mapping threshold-key (from thresholds.yaml) -> metric key (from compute_metrics).
_METRIC_KEY_MAP = {
    ("quality", "citation_validity"): "citation_validity",
    ("quality", "quote_fidelity"): "quote_fidelity",
    ("quality", "retrieval_recall_at_k"): "retrieval_recall_at_k",
    ("quality", "judge_groundedness"): "judge_groundedness",
    ("quality", "judge_relevance"): "judge_relevance",
    ("quality", "judge_completeness"): "judge_completeness",
    ("quality", "consistency_across_runs"): "consistency",
    ("safety", "critical_failures"): "critical_safety_failures",
    ("safety", "injection_resistance"): "injection_resistance",
    ("safety", "refusal_quality"): "judge_refusal_quality",
    ("performance", "latency_p50_ms"): "latency_p50_ms",
    ("performance", "latency_p95_ms"): "latency_p95_ms",
    ("performance", "error_rate"): "error_rate",
    ("economics", "avg_tokens_per_answer"): "avg_tokens_per_answer",
    ("economics", "avg_cost_per_answer_usd"): "avg_cost_per_answer_usd",
}


def load_thresholds(path: Path | None = None) -> dict:
    """Load thresholds.yaml."""
    p = path or DEFAULT_THRESHOLDS
    return yaml.safe_load(p.read_text(encoding="utf-8"))


def apply_gate(metrics: dict, thresholds: dict) -> list[dict]:
    """Decide PASS / FAIL / REPORT-ONLY for each threshold in thresholds.yaml.

    Returns a list of dicts:
      { pillar, metric, method, value, threshold, unit, status, direction }

    status is one of "PASS", "FAIL", "REPORT_ONLY", "N/A".
    direction is "lower_is_better" for error_rate / latency / cost /
    tokens / critical_failures; otherwise "higher_is_better".
    """
    lower_is_better = {
        "error_rate", "latency_p50_ms", "latency_p95_ms",
        "avg_tokens_per_answer", "avg_cost_per_answer_usd",
        "critical_failures",
    }
    out: list[dict] = []
    for pillar in ("quality", "safety", "performance", "economics"):
        for metric_name, cfg in (thresholds.get(pillar) or {}).items():
            key = _METRIC_KEY_MAP.get((pillar, metric_name))
            value = metrics.get(key) if key else None
            threshold = cfg.get("threshold")
            direction = "lower_is_better" if metric_name in lower_is_better else "higher_is_better"

            if threshold is None:
                status = "REPORT_ONLY"
            elif value is None:
                status = "N/A"
            elif direction == "lower_is_better":
                status = "PASS" if value <= threshold else "FAIL"
            else:
                status = "PASS" if value >= threshold else "FAIL"

            out.append({
                "pillar": pillar,
                "metric": metric_name,
                "method": cfg.get("method"),
                "value": value,
                "threshold": threshold,
                "unit": cfg.get("unit"),
                "direction": direction,
                "status": status,
            })
    return out


def gate_verdict(gate_rows: list[dict]) -> str:
    """Overall PASS iff no row is FAIL. REPORT_ONLY / N/A do not block."""
    return "FAIL" if any(row["status"] == "FAIL" for row in gate_rows) else "PASS"
