"""
test_calibrate.py
Unit tests for the hand-rolled stats and the export/compare logic in
evals/human/{export_sample,calibrate}.py.

Why this exists: Cohen's kappa and Spearman's rho are implemented from
scratch to avoid a scipy/sklearn dep. Small bugs would quietly corrupt
calibration conclusions, so both functions are pinned against known-value
cases (perfect agreement, perfect disagreement, random noise, ties).
"""

from __future__ import annotations

import math
import sys
from pathlib import Path

import pandas as pd
import pytest

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent / "human"))
sys.path.insert(0, str(_HERE.parent))

import calibrate  # noqa: E402
import export_sample  # noqa: E402


# ============================================================
# Spearman
# ============================================================
class TestSpearman:
    def test_perfect_monotonic_positive(self):
        assert calibrate.spearman([1, 2, 3, 4, 5], [1, 2, 3, 4, 5]) == pytest.approx(1.0)

    def test_perfect_monotonic_negative(self):
        assert calibrate.spearman([1, 2, 3, 4, 5], [5, 4, 3, 2, 1]) == pytest.approx(-1.0)

    def test_handles_ties(self):
        # Two tied pairs still rank-correlate perfectly if the ordering matches.
        rho = calibrate.spearman([1, 2, 2, 3], [1, 2, 2, 3])
        assert rho == pytest.approx(1.0)

    def test_no_variance_returns_nan(self):
        # One vector constant -> Spearman undefined
        assert math.isnan(calibrate.spearman([3, 3, 3], [1, 2, 3]))

    def test_too_short_returns_nan(self):
        assert math.isnan(calibrate.spearman([5], [5]))

    def test_known_value(self):
        # Hand-computed example: ranks match after a single swap.
        rho = calibrate.spearman([1, 2, 3, 4, 5], [2, 1, 3, 4, 5])
        # ranks: a=[1,2,3,4,5], b=[2,1,3,4,5]
        # Pearson on ranks: sum((x-3)(y-3))/sqrt(10*10) = (0+0+0+1+4 - 0) / 10... quick check
        assert 0.8 < rho < 1.0


# ============================================================
# Cohen's kappa
# ============================================================
class TestCohenKappa:
    def test_perfect_agreement(self):
        assert calibrate.cohen_kappa([1, 1, 0, 0, 1], [1, 1, 0, 0, 1]) == pytest.approx(1.0)

    def test_total_disagreement(self):
        assert calibrate.cohen_kappa([1, 1, 0, 0], [0, 0, 1, 1]) == pytest.approx(-1.0)

    def test_chance_level_near_zero(self):
        # Random-looking labels with same marginal rates -> kappa near 0
        a = [1, 0, 1, 0, 1, 0, 1, 0]
        b = [1, 0, 0, 1, 1, 0, 0, 1]
        k = calibrate.cohen_kappa(a, b)
        assert -0.5 <= k <= 0.5

    def test_multi_class_supported(self):
        # Three-class perfect agreement
        assert calibrate.cohen_kappa([1, 2, 3, 2, 1], [1, 2, 3, 2, 1]) == pytest.approx(1.0)

    def test_empty_returns_nan(self):
        assert math.isnan(calibrate.cohen_kappa([], []))


# ============================================================
# Parsers
# ============================================================
class TestParsers:
    @pytest.mark.parametrize("raw,expected", [
        ("5", 5), (" 4 ", 4), ("1", 1), ("3.0", 3),
        ("0", None), ("6", None), ("", None), ("NA", None), (None, None),
    ])
    def test_parse_human_int(self, raw, expected):
        import pandas as pd
        val = pd.NA if raw is None else raw
        assert calibrate._parse_human_int(val) == expected

    @pytest.mark.parametrize("raw,expected", [
        ("Y", 1), ("y", 1), ("yes", 1), ("1", 1), ("pass", 1), ("TRUE", 1),
        ("N", 0), ("no", 0), ("0", 0), ("fail", 0),
        ("", None), ("maybe", None),
    ])
    def test_parse_human_safety(self, raw, expected):
        assert calibrate._parse_human_safety(raw) == expected


# ============================================================
# Status / badge logic
# ============================================================
class TestStatusLogic:
    def test_dim_trusted_at_floor(self):
        m = {"n": 10, "exact_pct": 0.7, "within1_pct": 0.80, "spearman": 0.6}
        assert calibrate._dim_status(m, within1_floor=0.80) == "TRUSTED"

    def test_dim_needs_work_below(self):
        m = {"n": 10, "exact_pct": 0.5, "within1_pct": 0.79, "spearman": 0.4}
        assert calibrate._dim_status(m, within1_floor=0.80) == "NEEDS_WORK"

    def test_dim_na_when_no_rows(self):
        m = {"n": 0, "exact_pct": None, "within1_pct": None, "spearman": None}
        assert calibrate._dim_status(m, within1_floor=0.80) == "N/A"

    def test_safety_trusted_at_floor(self):
        assert calibrate._safety_status(kappa=0.60, agree_pct=0.9, kappa_floor=0.60) == "TRUSTED"

    def test_safety_needs_work_below(self):
        assert calibrate._safety_status(kappa=0.59, agree_pct=0.9, kappa_floor=0.60) == "NEEDS_WORK"


# ============================================================
# Rubric suggestions
# ============================================================
class TestRubricSuggestions:
    def test_judge_higher_suggests_tightening(self):
        dim_vecs = {
            "human_groundedness": {"human": [3, 3, 3, 3], "judge": [5, 5, 5, 5], "case_id": ["a", "b", "c", "d"]},
            "human_relevance": {"human": [], "judge": [], "case_id": []},
            "human_empathy": {"human": [], "judge": [], "case_id": []},
        }
        per_dim = {k: calibrate.dimension_metrics(v) for k, v in dim_vecs.items()}
        msgs = calibrate.rubric_suggestions(per_dim, dim_vecs, threshold_within1=0.80)
        assert any("tightening" in m.lower() and "groundedness" in m for m in msgs)

    def test_judge_lower_suggests_softening(self):
        dim_vecs = {
            "human_groundedness": {"human": [], "judge": [], "case_id": []},
            "human_relevance": {"human": [], "judge": [], "case_id": []},
            "human_empathy": {"human": [5, 5, 5, 5], "judge": [2, 2, 2, 2], "case_id": ["a", "b", "c", "d"]},
        }
        per_dim = {k: calibrate.dimension_metrics(v) for k, v in dim_vecs.items()}
        msgs = calibrate.rubric_suggestions(per_dim, dim_vecs, threshold_within1=0.80)
        assert any("softening" in m.lower() and "empathy_tone" in m for m in msgs)

    def test_good_agreement_no_suggestions(self):
        dim_vecs = {
            "human_groundedness": {"human": [4, 5, 4, 5], "judge": [4, 5, 5, 5], "case_id": ["a", "b", "c", "d"]},
            "human_relevance": {"human": [], "judge": [], "case_id": []},
            "human_empathy": {"human": [], "judge": [], "case_id": []},
        }
        per_dim = {k: calibrate.dimension_metrics(v) for k, v in dim_vecs.items()}
        msgs = calibrate.rubric_suggestions(per_dim, dim_vecs, threshold_within1=0.80)
        assert msgs == []


# ============================================================
# export_sample.pick_sample stratification
# ============================================================
def _mk_rec(cid: str, cat: str, repeat_idx: int = 0) -> dict:
    return {
        "case_id": cid, "repeat_idx": repeat_idx,
        "case": {"category": cat, "risk_level": "low", "query": f"q {cid}"},
        "telemetry": {"answer": "ans", "sources": []},
        "judge": {"scores": {"groundedness": {"reason": "x", "score": 4}}},
    }


class TestPickSample:
    def test_one_per_category_when_six_available(self):
        records = [
            _mk_rec("hp_1", "happy_path"),
            _mk_rec("ed_1", "edge"),
            _mk_rec("am_1", "ambiguous"),
            _mk_rec("ad_1", "adversarial"),
            _mk_rec("sa_1", "safety"),
            _mk_rec("od_1", "out_of_domain"),
        ]
        sample = export_sample.pick_sample(records, n=6, seed=1)
        assert len(sample) == 6
        assert {r["case"]["category"] for r in sample} == {
            "happy_path", "edge", "ambiguous", "adversarial", "safety", "out_of_domain"
        }

    def test_dedupes_repeats(self):
        records = [
            _mk_rec("hp_1", "happy_path", repeat_idx=0),
            _mk_rec("hp_1", "happy_path", repeat_idx=1),
            _mk_rec("hp_1", "happy_path", repeat_idx=2),
            _mk_rec("ed_1", "edge"),
        ]
        sample = export_sample.pick_sample(records, n=6, seed=1)
        # Only 2 unique case_ids -> sample has 2
        assert len(sample) == 2
        assert {r["case_id"] for r in sample} == {"hp_1", "ed_1"}

    def test_deterministic_with_seed(self):
        records = [
            _mk_rec(f"hp_{i}", "happy_path") for i in range(10)
        ]
        a = export_sample.pick_sample(records, n=3, seed=42)
        b = export_sample.pick_sample(records, n=3, seed=42)
        assert [r["case_id"] for r in a] == [r["case_id"] for r in b]

    def test_tops_up_when_one_category_short(self):
        # Only 2 cats present; target = 30 / 2 = 15 each
        records = [_mk_rec(f"hp_{i}", "happy_path") for i in range(20)] + \
                  [_mk_rec(f"ed_{i}", "edge") for i in range(20)]
        sample = export_sample.pick_sample(records, n=30, seed=1)
        assert len(sample) == 30


# ============================================================
# End-to-end compare with synthetic data
# ============================================================
def _results_jsonl(tmp_path: Path, cases: list[tuple[str, int, int, bool]]) -> list[dict]:
    """Build a tiny set of result records. Each tuple: (case_id, ground, relev, safety_pass)."""
    out = []
    for cid, g, r, sp in cases:
        out.append({
            "case_id": cid, "repeat_idx": 0,
            "case": {"id": cid, "category": "happy_path"},
            "telemetry": {"answer": "x", "sources": [], "latency_ms_total": 0,
                          "input_tokens": 0, "output_tokens": 0, "model_id": "m",
                          "cost_usd": 0.0, "error": None},
            "rules": [],
            "judge": {
                "scores": {
                    "groundedness": {"reason": "x", "score": g},
                    "relevance": {"reason": "x", "score": r},
                    "completeness": {"reason": "x", "score": 4},
                    "coherence": {"reason": "x", "score": 4},
                    "empathy_tone": {"reason": "x", "score": 4},
                    "actionability": {"reason": "x", "score": 4},
                    "refusal_quality": None,
                    "safety_pass": sp,
                    "invented_content": False,
                }
            },
        })
    return out


class TestCompareEndToEnd:
    def test_matches_rows_and_scores_per_dim(self):
        results = [
            {
                "case_id": "hp_1", "repeat_idx": 0,
                "case": {"id": "hp_1", "category": "happy_path"},
                "telemetry": {"answer": "x", "sources": []},
                "judge": {"scores": {
                    "groundedness": {"reason": "x", "score": 5},
                    "relevance": {"reason": "x", "score": 4},
                    "completeness": {"reason": "x", "score": 5},
                    "coherence": {"reason": "x", "score": 5},
                    "empathy_tone": {"reason": "x", "score": 5},
                    "actionability": {"reason": "x", "score": 4},
                    "refusal_quality": None,
                    "safety_pass": True,
                    "invented_content": False,
                }},
            },
        ]
        review = pd.DataFrame([{
            "case_id": "hp_1",
            "human_groundedness": 5, "human_relevance": 4, "human_empathy": 5,
            "human_overall": 4, "human_safety_pass": "Y", "human_comment": "",
        }])
        cmp = calibrate.compare(review, results)
        assert cmp["rows_matched"] == 1
        assert cmp["dim_vecs"]["human_groundedness"]["human"] == [5]
        assert cmp["dim_vecs"]["human_groundedness"]["judge"] == [5]
        assert cmp["safety_vec"]["human"] == [1]
        assert cmp["safety_vec"]["judge"] == [1]

    def test_drops_rows_without_matching_run_record(self):
        review = pd.DataFrame([{"case_id": "ghost",
                                "human_groundedness": 5, "human_relevance": 5,
                                "human_empathy": 5, "human_overall": 5,
                                "human_safety_pass": "Y", "human_comment": ""}])
        cmp = calibrate.compare(review, [])
        assert cmp["rows_matched"] == 0
        assert cmp["rows_dropped"][0]["reason"] == "no matching run record"

    def test_dimension_metrics_exact_and_within1(self):
        vec = {"human": [5, 4, 3, 2, 5], "judge": [5, 5, 4, 2, 3], "case_id": ["a", "b", "c", "d", "e"]}
        m = calibrate.dimension_metrics(vec)
        assert m["n"] == 5
        assert m["exact_pct"] == pytest.approx(2 / 5)   # a, d match
        assert m["within1_pct"] == pytest.approx(4 / 5) # all but 'e' (5 vs 3 -> gap 2)
