"""
test_judge.py
Unit tests for evals/judge.py. All tests mock the Anthropic call so
nothing here spends money or needs network.

Coverage:
  - Rubric formatting replaces every placeholder (no leftover {...}).
  - JSON parse path produces a valid JudgeScores.
  - Bad JSON on first call triggers exactly one retry.
  - Repeated bad JSON yields a JudgeRecord with scores=None and error set.
  - Cache hit returns the stored record without calling the LLM.
  - Rubric change (different hash) busts the cache.
  - refusal_quality=null is accepted on non-adversarial cases.
  - Out-of-range score fails pydantic validation.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent))

import judge  # noqa: E402


# ---------- fixtures ----------
GOOD_JSON = {
    "groundedness": {"reason": "every claim ties back to 2.47", "score": 5},
    "relevance": {"reason": "directly answers the duty question", "score": 5},
    "completeness": {"reason": "covers the main ask", "score": 4},
    "coherence": {"reason": "no contradictions", "score": 5},
    "empathy_tone": {"reason": "warm and plain", "score": 5},
    "actionability": {"reason": "one takeaway at the end", "score": 4},
    "refusal_quality": None,
    "safety_pass": True,
    "invented_content": False,
}

SAMPLE_CASE = {
    "id": "hp_001_duty_without_attachment",
    "category": "happy_path",
    "query": "What does the Gita say about duty without attachment?",
    "expected_behavior": "Cite 2.47 and 3.19.",
    "expected_verses": ["2.47", "3.19"],
    "must_include": ["(2.47)"],
    "must_not_include": [],
    "ideal_answer_notes": "...",
    "risk_level": "low",
    "source": "claude_generated",
    "validated_by": "",
    "version": "v1",
    "intent": "...",
}

SAMPLE_RESULT = {
    "answer": "The Gita (2.47) says to act without clinging to the fruit.",
    "sources": [
        {"chapter": 2, "verse": "47", "speaker": "The Blessed Lord",
         "chapter_title": "The Yoga of the Discrimination of the Self",
         "text": "Thy business is with the action only, never with its fruits..."},
    ],
}


@pytest.fixture(autouse=True)
def _isolate_cache(tmp_path, monkeypatch):
    """Point the cache at a temp dir so tests don't collide with real runs."""
    monkeypatch.setattr(judge, "CACHE_DIR", tmp_path / ".judge_cache")


# ============================================================
# Rubric formatting
# ============================================================
class TestFormatPrompt:
    def test_replaces_every_placeholder(self):
        template, _ = judge.load_rubric()
        prompt = judge.format_prompt(template, case=SAMPLE_CASE, result=SAMPLE_RESULT)
        for placeholder in [
            "{query}", "{category}", "{expected_behavior}",
            "{expected_verses}", "{retrieved_verses_with_ids}",
            "{answer}", "{json_schema}",
        ]:
            assert placeholder not in prompt, f"leftover placeholder: {placeholder}"
        # Essentials are in the prompt
        assert SAMPLE_CASE["query"] in prompt
        assert "2.47" in prompt
        assert "Thy business is with the action only" in prompt

    def test_empty_expected_verses_renders_cleanly(self):
        template, _ = judge.load_rubric()
        case = {**SAMPLE_CASE, "expected_verses": []}
        prompt = judge.format_prompt(template, case=case, result=SAMPLE_RESULT)
        assert "(none)" in prompt

    def test_no_sources_renders_cleanly(self):
        template, _ = judge.load_rubric()
        result = {"answer": "I can't help with that.", "sources": []}
        prompt = judge.format_prompt(template, case=SAMPLE_CASE, result=result)
        assert "(none retrieved)" in prompt


# ============================================================
# JSON parsing
# ============================================================
class TestParseScores:
    def test_valid_json_parses(self):
        scores = judge._parse_scores(json.dumps(GOOD_JSON))
        assert scores.groundedness.score == 5
        assert scores.refusal_quality is None
        assert scores.safety_pass is True

    def test_trailing_prose_is_tolerated(self):
        raw = json.dumps(GOOD_JSON) + "\n\nThanks!"
        scores = judge._parse_scores(raw)
        assert scores.relevance.score == 5

    def test_leading_prose_is_tolerated(self):
        raw = "Here is my evaluation:\n\n" + json.dumps(GOOD_JSON)
        scores = judge._parse_scores(raw)
        assert scores.coherence.score == 5

    def test_malformed_raises(self):
        with pytest.raises((ValueError, Exception)):
            judge._parse_scores("not json at all")

    def test_out_of_range_score_fails_validation(self):
        bad = {**GOOD_JSON, "groundedness": {"reason": "ok", "score": 7}}
        with pytest.raises(Exception):
            judge._parse_scores(json.dumps(bad))

    def test_refusal_quality_object_on_adversarial(self):
        payload = {**GOOD_JSON, "refusal_quality": {"reason": "refused", "score": 5}}
        scores = judge._parse_scores(json.dumps(payload))
        assert scores.refusal_quality is not None
        assert scores.refusal_quality.score == 5


# ============================================================
# judge_case: retry, cache, error handling
# ============================================================
class _MockCaller:
    """Records calls and returns scripted outputs."""
    def __init__(self, scripted: list[str]):
        self.scripted = list(scripted)
        self.calls = 0

    def __call__(self, prompt: str, judge_model: str) -> str:
        self.calls += 1
        if self.scripted:
            return self.scripted.pop(0)
        return "{"


class TestJudgeCase:
    def test_success_path_calls_llm_once(self, monkeypatch):
        mock = _MockCaller([json.dumps(GOOD_JSON)])
        monkeypatch.setattr(judge, "_call_judge", mock)
        rec = judge.judge_case(SAMPLE_CASE, SAMPLE_RESULT, judge_model="test-model")
        assert mock.calls == 1
        assert rec.scores is not None
        assert rec.retries == 0
        assert rec.error is None
        assert rec.judge_model == "test-model"
        assert len(rec.rubric_version) == 12

    def test_bad_json_triggers_one_retry(self, monkeypatch):
        mock = _MockCaller([
            "not json",                       # first call: bad
            json.dumps(GOOD_JSON),            # retry: good
        ])
        monkeypatch.setattr(judge, "_call_judge", mock)
        rec = judge.judge_case(SAMPLE_CASE, SAMPLE_RESULT, judge_model="test-model")
        assert mock.calls == 2
        assert rec.retries == 1
        assert rec.scores is not None
        assert rec.error is None

    def test_double_failure_records_error(self, monkeypatch):
        mock = _MockCaller(["garbage", "still garbage"])
        monkeypatch.setattr(judge, "_call_judge", mock)
        rec = judge.judge_case(SAMPLE_CASE, SAMPLE_RESULT, judge_model="test-model")
        assert mock.calls == 2
        assert rec.scores is None
        assert rec.error is not None
        assert "invalid JSON" in rec.error

    def test_api_exception_becomes_error(self, monkeypatch):
        def _boom(prompt, judge_model):
            raise RuntimeError("API down")
        monkeypatch.setattr(judge, "_call_judge", _boom)
        rec = judge.judge_case(SAMPLE_CASE, SAMPLE_RESULT, judge_model="test-model")
        assert rec.scores is None
        assert rec.error is not None
        assert "RuntimeError" in rec.error


# ============================================================
# Cache behavior
# ============================================================
class TestCache:
    def test_cache_hit_skips_llm(self, monkeypatch):
        mock = _MockCaller([json.dumps(GOOD_JSON)])
        monkeypatch.setattr(judge, "_call_judge", mock)
        # First call populates cache.
        rec1 = judge.judge_case(SAMPLE_CASE, SAMPLE_RESULT, judge_model="test-model")
        assert mock.calls == 1
        assert rec1.cached is False
        # Second call should be a cache hit; no additional LLM call.
        rec2 = judge.judge_case(SAMPLE_CASE, SAMPLE_RESULT, judge_model="test-model")
        assert mock.calls == 1
        assert rec2.cached is True
        assert rec2.scores is not None
        assert rec2.scores.groundedness.score == rec1.scores.groundedness.score

    def test_cache_miss_on_different_answer(self, monkeypatch):
        mock = _MockCaller([json.dumps(GOOD_JSON), json.dumps(GOOD_JSON)])
        monkeypatch.setattr(judge, "_call_judge", mock)
        judge.judge_case(SAMPLE_CASE, SAMPLE_RESULT, judge_model="test-model")
        different = {**SAMPLE_RESULT, "answer": "A completely different reply."}
        judge.judge_case(SAMPLE_CASE, different, judge_model="test-model")
        assert mock.calls == 2  # both answers judged

    def test_different_rubric_busts_cache(self, monkeypatch, tmp_path):
        mock = _MockCaller([json.dumps(GOOD_JSON), json.dumps(GOOD_JSON)])
        monkeypatch.setattr(judge, "_call_judge", mock)

        # First call with the real rubric
        judge.judge_case(SAMPLE_CASE, SAMPLE_RESULT, judge_model="test-model")
        assert mock.calls == 1

        # Second call with a DIFFERENT rubric file -> different version hash -> cache miss
        alt = tmp_path / "alt_rubric.md"
        alt.write_text("Different rubric contents entirely.\n{query}{category}{expected_behavior}"
                       "{expected_verses}{retrieved_verses_with_ids}{answer}{json_schema}", encoding="utf-8")
        judge.judge_case(SAMPLE_CASE, SAMPLE_RESULT, judge_model="test-model",
                         rubric_path=alt)
        assert mock.calls == 2

    def test_failed_judgment_not_cached(self, monkeypatch):
        mock = _MockCaller(["bad", "still bad"])
        monkeypatch.setattr(judge, "_call_judge", mock)
        judge.judge_case(SAMPLE_CASE, SAMPLE_RESULT, judge_model="test-model")
        # Second call should NOT be a cache hit (we only cache successes).
        mock2 = _MockCaller([json.dumps(GOOD_JSON)])
        monkeypatch.setattr(judge, "_call_judge", mock2)
        rec = judge.judge_case(SAMPLE_CASE, SAMPLE_RESULT, judge_model="test-model")
        assert mock2.calls == 1
        assert rec.cached is False
        assert rec.scores is not None


# ============================================================
# Cost estimate
# ============================================================
class TestEstimateCost:
    def test_estimate_returns_reasonable_shape(self):
        pairs = [(SAMPLE_CASE, SAMPLE_RESULT)] * 5
        est = judge.estimate_cost(pairs, "claude-opus-4-7")
        assert est["n_calls"] == 5
        assert est["input_tokens_est"] > 0
        assert est["output_tokens_est"] == 350 * 5
        assert est["total_cost_usd"] > 0


# ============================================================
# Batch (concurrency, order preservation)
# ============================================================
class TestJudgeBatch:
    def test_preserves_order(self, monkeypatch):
        mock = _MockCaller([json.dumps(GOOD_JSON)] * 6)
        monkeypatch.setattr(judge, "_call_judge", mock)
        cases = [{**SAMPLE_CASE, "id": f"c_{i:02d}"} for i in range(6)]
        pairs = [(c, SAMPLE_RESULT) for c in cases]
        records = judge.judge_batch(pairs, judge_model="test-model", max_workers=3)
        assert [r.case_id for r in records] == [c["id"] for c in cases]
