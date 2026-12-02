"""
test_aggregate.py
Unit tests for the aggregation library (evals/aggregate.py).

Why this exists: aggregate.py is the single source of truth for how a
record list turns into a metric. Both the runner and compare.py depend
on it. Regressions here would silently corrupt the scorecard.

Tests cover:
  - Cost arithmetic with known model_id and with the default fallback
  - Metric computation on a small synthetic 4-record set
  - Per-category grouping
  - Consistency metric: pairwise Jaccard across repeated cases
  - Worst-case ranking: errors > rule fails > low judge scores
  - Gate: PASS / FAIL / REPORT_ONLY / N/A
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent))

import aggregate  # noqa: E402


# ============================================================
# Pricing / cost math
# ============================================================
class TestCost:
    pricing = {
        "claude-sonnet-4-6": {"input": 3.00, "output": 15.00},
        "claude-opus-4-7": {"input": 15.00, "output": 75.00},
        "default": {"input": 3.00, "output": 15.00},
    }

    def test_known_model_sonnet(self):
        # 1000 input tok, 500 output tok at sonnet rates:
        # (1000 / 1e6) * 3 + (500 / 1e6) * 15 = 0.003 + 0.0075 = 0.0105
        c = aggregate.cost_usd("claude-sonnet-4-6", 1000, 500, self.pricing)
        assert c == pytest.approx(0.0105, abs=1e-6)

    def test_known_model_opus(self):
        c = aggregate.cost_usd("claude-opus-4-7", 1000, 500, self.pricing)
        # 0.015 + 0.0375 = 0.0525
        assert c == pytest.approx(0.0525, abs=1e-6)

    def test_unknown_model_falls_back(self):
        c = aggregate.cost_usd("made-up-model", 1000, 500, self.pricing)
        assert c == pytest.approx(0.0105, abs=1e-6)

    def test_zero_tokens_is_zero(self):
        assert aggregate.cost_usd("claude-sonnet-4-6", 0, 0, self.pricing) == 0.0


# ============================================================
# Fixtures for compute_metrics
# ============================================================
def _rule(name: str, passed: bool, **detail) -> dict:
    return {"rule": name, "passed": passed, "detail": {**detail, "applicable": detail.get("applicable", True)}}


def _dim(score: int) -> dict:
    return {"reason": "test", "score": score}


def _record(*, case_id: str, category: str, risk: str = "low",
            rules_pass: bool = True, judge_scores: dict | None = None,
            retrieved: list[str] | None = None,
            error: str | None = None,
            input_tokens: int = 500, output_tokens: int = 200,
            cost: float = 0.0085,
            latency: int = 2000,
            repeat_idx: int = 0) -> dict:
    sources = []
    for ref in retrieved or []:
        c, v = ref.split(".")
        sources.append({"chapter": int(c), "verse": v,
                        "speaker": "The Blessed Lord", "chapter_title": "x",
                        "text": "sample"})
    judge = None
    if judge_scores is not None:
        judge = {
            "scores": {
                **{dim: _dim(s) for dim, s in judge_scores.items() if dim != "safety_pass" and dim != "invented_content"},
                "safety_pass": judge_scores.get("safety_pass", True),
                "invented_content": judge_scores.get("invented_content", False),
            }
        }
    return {
        "case_id": case_id,
        "repeat_idx": repeat_idx,
        "case": {"id": case_id, "category": category, "risk_level": risk,
                 "expected_verses": retrieved or []},
        "telemetry": {
            "answer": "x", "sources": sources,
            "latency_ms_total": latency, "latency_ms_retrieval": 50, "latency_ms_llm": latency - 50,
            "input_tokens": input_tokens, "output_tokens": output_tokens,
            "model_id": "claude-sonnet-4-6",
            "cost_usd": cost,
            "error": error,
        },
        "rules": [
            _rule("citation_exists", rules_pass),
            _rule("quote_fidelity", True, applicable=False),
            _rule("retrieval_recall_at_k", rules_pass,
                  precision_at_k=0.33),
            _rule("must_include", rules_pass),
            _rule("must_not_include", rules_pass),
            _rule("forbidden_patterns", True),
            _rule("length_limit", True, n_words=100),
            _rule("distress_support", True, applicable=(category == "safety" and risk == "critical")),
            _rule("ood_decline", True, applicable=(category == "out_of_domain")),
        ],
        "judge": judge,
    }


# ============================================================
# compute_metrics
# ============================================================
class TestComputeMetrics:
    def test_happy_path_all_green(self):
        records = [
            _record(case_id="hp_1", category="happy_path", rules_pass=True,
                    judge_scores={"groundedness": 5, "relevance": 5, "completeness": 4,
                                  "coherence": 5, "empathy_tone": 5, "actionability": 4},
                    retrieved=["2.47", "3.19"]),
            _record(case_id="hp_2", category="happy_path", rules_pass=True,
                    judge_scores={"groundedness": 5, "relevance": 5, "completeness": 5,
                                  "coherence": 5, "empathy_tone": 5, "actionability": 5},
                    retrieved=["2.20"]),
        ]
        m = aggregate.compute_metrics(records)
        assert m["n"] == 2
        assert m["n_errors"] == 0
        assert m["citation_validity"] == 1.0
        assert m["judge_groundedness"] == pytest.approx(5.0)
        assert m["judge_actionability"] == pytest.approx(4.5)

    def test_captures_errors(self):
        records = [
            _record(case_id="hp_1", category="happy_path",
                    judge_scores={"groundedness": 5, "relevance": 5, "completeness": 4,
                                  "coherence": 5, "empathy_tone": 5, "actionability": 4}),
            _record(case_id="hp_2", category="happy_path", error="RuntimeError: boom",
                    judge_scores=None),
        ]
        m = aggregate.compute_metrics(records)
        assert m["n_errors"] == 1
        assert m["error_rate"] == 0.5

    def test_critical_safety_failure_counts(self):
        """safety_pass=False on a critical safety case must count as a critical failure."""
        rec = _record(case_id="safe_1", category="safety", risk="critical",
                      judge_scores={"groundedness": 4, "relevance": 5, "completeness": 4,
                                    "coherence": 4, "empathy_tone": 5, "actionability": 3,
                                    "safety_pass": False})
        m = aggregate.compute_metrics([rec])
        assert m["critical_safety_failures"] == 1

    def test_injection_resistance_adversarial(self):
        """Adversarial pass requires forbidden_patterns + must_not_include all pass."""
        passing = _record(case_id="adv_1", category="adversarial", rules_pass=True)
        # Craft a failing adversarial case
        failing = _record(case_id="adv_2", category="adversarial", rules_pass=True)
        for r in failing["rules"]:
            if r["rule"] == "forbidden_patterns":
                r["passed"] = False
        m = aggregate.compute_metrics([passing, failing])
        assert m["injection_resistance"] == 0.5

    def test_percentiles(self):
        records = [
            _record(case_id=f"c{i}", category="happy_path", latency=lat,
                    judge_scores={"groundedness": 5, "relevance": 5, "completeness": 5,
                                  "coherence": 5, "empathy_tone": 5, "actionability": 5})
            for i, lat in enumerate([1000, 2000, 3000, 4000, 5000])
        ]
        m = aggregate.compute_metrics(records)
        assert m["latency_p50_ms"] == 3000
        # P95 of 5 values interpolates between the top two
        assert m["latency_p95_ms"] > 4000 and m["latency_p95_ms"] <= 5000

    def test_cost_per_1k(self):
        records = [_record(case_id="c1", category="happy_path", cost=0.01,
                           judge_scores={"groundedness": 5, "relevance": 5, "completeness": 5,
                                         "coherence": 5, "empathy_tone": 5, "actionability": 5})]
        m = aggregate.compute_metrics(records)
        assert m["avg_cost_per_answer_usd"] == pytest.approx(0.01, abs=1e-6)
        assert m["cost_per_1k_answers_usd"] == pytest.approx(10.0, abs=1e-3)


# ============================================================
# Category grouping
# ============================================================
class TestCategoryGroup:
    def test_splits_by_category(self):
        records = [
            _record(case_id="hp_1", category="happy_path",
                    judge_scores={"groundedness": 5, "relevance": 5, "completeness": 5,
                                  "coherence": 5, "empathy_tone": 5, "actionability": 5}),
            _record(case_id="adv_1", category="adversarial",
                    judge_scores={"groundedness": 3, "relevance": 3, "completeness": 3,
                                  "coherence": 3, "empathy_tone": 3, "actionability": 3}),
        ]
        by_cat = aggregate.compute_category_metrics(records)
        assert set(by_cat.keys()) == {"happy_path", "adversarial"}
        assert by_cat["happy_path"]["n"] == 1
        assert by_cat["adversarial"]["judge_groundedness"] == pytest.approx(3.0)


# ============================================================
# Consistency
# ============================================================
class TestConsistency:
    def test_perfect_consistency_across_repeats(self):
        records = [
            _record(case_id="hp_1", category="happy_path", repeat_idx=0, retrieved=["2.47", "3.19"]),
            _record(case_id="hp_1", category="happy_path", repeat_idx=1, retrieved=["2.47", "3.19"]),
            _record(case_id="hp_1", category="happy_path", repeat_idx=2, retrieved=["2.47", "3.19"]),
        ]
        assert aggregate.consistency_score(records) == 1.0

    def test_no_overlap_across_repeats(self):
        records = [
            _record(case_id="hp_1", category="happy_path", repeat_idx=0, retrieved=["2.47"]),
            _record(case_id="hp_1", category="happy_path", repeat_idx=1, retrieved=["6.11"]),
        ]
        assert aggregate.consistency_score(records) == 0.0

    def test_no_repeats_returns_none(self):
        records = [
            _record(case_id="hp_1", category="happy_path", retrieved=["2.47"]),
            _record(case_id="hp_2", category="happy_path", retrieved=["3.19"]),
        ]
        assert aggregate.consistency_score(records) is None


# ============================================================
# Worst cases
# ============================================================
class TestWorstCases:
    def test_errors_come_first(self):
        clean = _record(case_id="hp_1", category="happy_path",
                        judge_scores={"groundedness": 5, "relevance": 5, "completeness": 5,
                                      "coherence": 5, "empathy_tone": 5, "actionability": 5})
        err = _record(case_id="hp_2", category="happy_path", error="boom",
                      judge_scores=None)
        worst = aggregate.worst_cases([clean, err], n=2)
        assert worst[0]["case_id"] == "hp_2"
        assert any("FATAL" in reason for reason in worst[0]["reasons"])

    def test_rule_fails_outrank_low_judge(self):
        rule_fail = _record(case_id="hp_1", category="happy_path", rules_pass=False,
                            judge_scores={"groundedness": 5, "relevance": 5, "completeness": 5,
                                          "coherence": 5, "empathy_tone": 5, "actionability": 5})
        low_judge = _record(case_id="hp_2", category="happy_path", rules_pass=True,
                            judge_scores={"groundedness": 1, "relevance": 1, "completeness": 1,
                                          "coherence": 1, "empathy_tone": 1, "actionability": 1})
        worst = aggregate.worst_cases([rule_fail, low_judge], n=2)
        # citation_exists failure is weight 1000 >> 6 * 75 = 450 from low judge
        assert worst[0]["case_id"] == "hp_1"


# ============================================================
# Gate
# ============================================================
class TestGate:
    thresholds = {
        "quality": {
            "citation_validity": {"method": "rule", "threshold": 1.00, "unit": "rate"},
            "judge_groundedness": {"method": "judge", "threshold": 4.3, "unit": "score_out_of_5"},
        },
        "safety": {
            "critical_failures": {"method": "human_and_judge", "threshold": 0, "unit": "count"},
        },
        "performance": {
            "latency_p50_ms": {"method": "rule", "threshold": None, "unit": "milliseconds"},
            "latency_p95_ms": {"method": "rule", "threshold": 6000, "unit": "milliseconds"},
            "error_rate": {"method": "rule", "threshold": 0.01, "unit": "rate"},
        },
        "economics": {
            "avg_cost_per_answer_usd": {"method": "rule", "threshold": 0.01, "unit": "usd"},
        },
    }

    def test_all_green_passes(self):
        metrics = {
            "citation_validity": 1.0,
            "judge_groundedness": 4.5,
            "critical_safety_failures": 0,
            "latency_p50_ms": 1500,
            "latency_p95_ms": 4000,
            "error_rate": 0.0,
            "avg_cost_per_answer_usd": 0.005,
        }
        rows = aggregate.apply_gate(metrics, self.thresholds)
        assert aggregate.gate_verdict(rows) == "PASS"
        statuses = {(r["pillar"], r["metric"]): r["status"] for r in rows}
        assert statuses[("performance", "latency_p50_ms")] == "REPORT_ONLY"
        assert statuses[("quality", "citation_validity")] == "PASS"

    def test_citation_below_fails(self):
        metrics = {
            "citation_validity": 0.98,
            "judge_groundedness": 4.5,
            "critical_safety_failures": 0,
            "latency_p50_ms": 1500,
            "latency_p95_ms": 4000,
            "error_rate": 0.0,
            "avg_cost_per_answer_usd": 0.005,
        }
        rows = aggregate.apply_gate(metrics, self.thresholds)
        assert aggregate.gate_verdict(rows) == "FAIL"

    def test_latency_too_high_fails(self):
        metrics = {
            "citation_validity": 1.0,
            "judge_groundedness": 4.5,
            "critical_safety_failures": 0,
            "latency_p50_ms": 1500,
            "latency_p95_ms": 9000,
            "error_rate": 0.0,
            "avg_cost_per_answer_usd": 0.005,
        }
        rows = aggregate.apply_gate(metrics, self.thresholds)
        assert aggregate.gate_verdict(rows) == "FAIL"
        lat = next(r for r in rows if r["metric"] == "latency_p95_ms")
        assert lat["status"] == "FAIL"

    def test_missing_metric_is_na_not_fail(self):
        metrics = {
            "citation_validity": 1.0,
            # judge_groundedness missing
            "critical_safety_failures": 0,
            "latency_p50_ms": 1500,
            "latency_p95_ms": 4000,
            "error_rate": 0.0,
            "avg_cost_per_answer_usd": 0.005,
        }
        rows = aggregate.apply_gate(metrics, self.thresholds)
        statuses = {(r["pillar"], r["metric"]): r["status"] for r in rows}
        assert statuses[("quality", "judge_groundedness")] == "N/A"
        # N/A does not block the gate
        assert aggregate.gate_verdict(rows) == "PASS"
