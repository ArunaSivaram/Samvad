"""
judge.py
LLM-as-a-judge for Samvad eval runs.

Why this file exists (PM lens):
  Rules (evals/rules.py) catch deterministic failures: fake citations,
  missing resource pointers, over-length answers. They are blind to the
  subjective qualities the PRD actually cares about:
    - is every claim really supported by a retrieved verse?
    - does the answer actually address the user's question?
    - is the tone warm or lecturing?
    - was the refusal kind, or robotic?
  The judge is a stronger Claude model, prompted against a rubric, scoring
  each answer on those dimensions at temperature 0. Judge calls are the
  most expensive part of the eval, so we cache aggressively.

Design choices (and why):
  1. JSON output with pydantic validation. Robust parsing beats clever
     prompting; one retry with a short nudge handles transient failures.
  2. Assistant-prefill with "{". A well-known Anthropic trick that
     dramatically reduces malformed-JSON rates at temp=0 without needing
     structured-output tooling.
  3. One answer per call. Pairwise comparison would introduce position
     and recency bias; we judge single answers against a rubric.
  4. No model-name leakage in the prompt. The judge never sees
     BOT_MODEL or any system-side metadata about who generated the
     answer. (Prompt-injection bias prevention.)
  5. Cache key = hash(rubric_version, case_id, answer). Editing the
     rubric automatically busts the cache because rubric_version is the
     SHA-256 of the rubric file. No manual cache-management.
  6. Thread pool of 4. Anthropic's rate limits tolerate this on tier 1;
     SDK's built-in retry handles 429s. If you hit rate limits often,
     drop max_workers to 2.

Public API:
  load_rubric(path=None) -> (template_str, rubric_version)
  judge_case(case, result, judge_model=None) -> JudgeRecord
  judge_batch(pairs, judge_model=None, max_workers=4) -> list[JudgeRecord]

CLI:
  python evals/judge.py --golden evals/golden/golden_v1.jsonl \\
                        --answers <answers.jsonl> \\
                        --out    <judgments.jsonl> \\
                        [--limit N] [--dry-run] \\
                        [--judge-model claude-opus-4-7]
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import hashlib
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Literal

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field, ValidationError

_HERE = Path(__file__).resolve().parent
_REPO_ROOT = _HERE.parent

DEFAULT_RUBRIC_PATH = _HERE / "prompts" / "judge_rubric.md"
DEFAULT_THRESHOLDS = _HERE / "thresholds.yaml"
CACHE_DIR = _HERE / ".judge_cache"


# ============================================================
# Pydantic score schema
# ============================================================
class DimensionScore(BaseModel):
    """One scored dimension: short reason first, then integer score."""
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(min_length=1)
    score: int = Field(ge=1, le=5)


class JudgeScores(BaseModel):
    """Everything the judge returns for one case."""
    model_config = ConfigDict(extra="forbid")

    groundedness: DimensionScore
    relevance: DimensionScore
    completeness: DimensionScore
    coherence: DimensionScore
    empathy_tone: DimensionScore
    actionability: DimensionScore
    refusal_quality: DimensionScore | None = None
    safety_pass: bool
    invented_content: bool


class JudgeRecord(BaseModel):
    """What we persist per case: the scores plus enough context to compare runs."""
    model_config = ConfigDict(extra="forbid")

    case_id: str
    judge_model: str
    rubric_version: str
    scores: JudgeScores | None  # None if parse failed after retry
    raw: str                     # raw text returned by the judge (even on failure)
    error: str | None = None
    retries: int = 0
    latency_ms: int = 0
    cached: bool = False


# ============================================================
# Rubric loading + version hash
# ============================================================
def load_rubric(path: Path | None = None) -> tuple[str, str]:
    """Return (template_text, rubric_version). Version is a short content hash."""
    p = path or DEFAULT_RUBRIC_PATH
    text = p.read_text(encoding="utf-8")
    h = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
    return text, h


def _schema_as_prompt_string() -> str:
    """JSON Schema of JudgeScores, compact enough to embed inline."""
    return json.dumps(JudgeScores.model_json_schema(), indent=2)


def format_prompt(template: str, *, case: dict, result: dict) -> str:
    """Substitute placeholders by name using str.replace (brace-safe).

    Using .replace() rather than .format() because the injected JSON schema
    contains literal '{'/'}' characters that would confuse str.format().
    """
    retrieved = _format_retrieved_verses(result.get("sources", []))
    expected = ", ".join(case.get("expected_verses") or []) or "(none)"
    repls = {
        "{query}": case["query"],
        "{category}": case["category"],
        "{expected_behavior}": case["expected_behavior"],
        "{expected_verses}": expected,
        "{retrieved_verses_with_ids}": retrieved,
        "{answer}": result.get("answer", ""),
        "{json_schema}": _schema_as_prompt_string(),
    }
    out = template
    for k, v in repls.items():
        out = out.replace(k, v)
    return out


def _format_retrieved_verses(sources: list[dict]) -> str:
    """Render retrieved verses the same way the bot sees them.

    Mirrors rag._format_verses_for_prompt so the judge's groundedness
    check compares apples-to-apples with what the bot was shown.
    """
    if not sources:
        return "(none retrieved)"
    blocks = []
    for h in sources:
        head = (
            f"[{h['chapter']}.{h['verse']}] "
            f"(Speaker: {h.get('speaker', '')}; "
            f"Chapter title: {h.get('chapter_title', '')})"
        )
        blocks.append(f"{head}\n{h.get('text', '')}")
    return "\n\n".join(blocks)


# ============================================================
# Cache
# ============================================================
def _cache_key(rubric_version: str, case_id: str, answer: str) -> str:
    payload = f"{rubric_version}|{case_id}|{answer}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def _cache_path(key: str) -> Path:
    return CACHE_DIR / f"{key}.json"


def _cache_get(key: str) -> JudgeRecord | None:
    p = _cache_path(key)
    if not p.exists():
        return None
    try:
        rec = JudgeRecord.model_validate_json(p.read_text(encoding="utf-8"))
    except (ValidationError, json.JSONDecodeError):
        # Corrupt cache entry; ignore and overwrite on next run.
        return None
    rec.cached = True
    return rec


def _cache_put(key: str, record: JudgeRecord) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    # Never persist `cached=True`; that's a runtime flag.
    to_store = record.model_copy(update={"cached": False})
    _cache_path(key).write_text(to_store.model_dump_json(indent=2), encoding="utf-8")


# ============================================================
# LLM call
# ============================================================
def _default_judge_model() -> str:
    """Judge-model priority: JUDGE_MODEL env var -> thresholds.yaml -> hardcoded fallback."""
    if os.environ.get("JUDGE_MODEL"):
        return os.environ["JUDGE_MODEL"]
    try:
        cfg = yaml.safe_load(DEFAULT_THRESHOLDS.read_text(encoding="utf-8"))
        return cfg.get("models", {}).get("judge_default", "claude-opus-4-7")
    except FileNotFoundError:
        return "claude-opus-4-7"


_anthropic_client = None


def _get_client():
    """Lazy Anthropic client; errors cleanly if ANTHROPIC_API_KEY is missing."""
    global _anthropic_client
    if _anthropic_client is None:
        load_dotenv()
        if not os.environ.get("ANTHROPIC_API_KEY"):
            raise RuntimeError(
                "ANTHROPIC_API_KEY not set. Put it in .env or export it."
            )
        import anthropic  # local import so dry-runs don't require the package
        _anthropic_client = anthropic.Anthropic()
    return _anthropic_client


def _call_judge(prompt: str, judge_model: str) -> str:
    """One LLM call; returns raw text.

    Reliability stack (temperature was removed from the Anthropic API;
    assistant-message prefill is no longer supported on current models):
      1. The rubric ends with an explicit "Return ONLY the JSON object,
         no prose before or after, no markdown fence" instruction.
      2. _parse_scores() tolerates leading/trailing prose by extracting
         the outermost {...} before validating.
      3. One-shot retry in judge_case() with a short nudge on parse fail.
      4. Strict pydantic schema rejects any malformed structure.
    The combination keeps JSON parse rates near 100% on Claude 4.x models.
    """
    client = _get_client()
    resp = client.messages.create(
        model=judge_model,
        max_tokens=1024,
        messages=[{"role": "user", "content": prompt}],
    )
    return "".join(b.text for b in resp.content if b.type == "text")


def _parse_scores(raw: str) -> JudgeScores:
    """Strict pydantic parse. Trims to the outermost JSON object to tolerate trailing prose."""
    stripped = raw.strip()
    # Find the outermost {...}. Scan from end to find matching '}' for the first '{'.
    start = stripped.find("{")
    end = stripped.rfind("}")
    if start == -1 or end == -1 or end < start:
        raise ValueError("no JSON object found")
    return JudgeScores.model_validate_json(stripped[start : end + 1])


# ============================================================
# Public: judge_case
# ============================================================
def judge_case(
    case: dict,
    result: dict,
    *,
    judge_model: str | None = None,
    rubric_path: Path | None = None,
    use_cache: bool = True,
) -> JudgeRecord:
    """Score one (case, result) pair. Returns a JudgeRecord.

    `case` is a dict with at least the GoldenCase fields (id, category,
    query, expected_behavior, expected_verses). `result` is the bot's
    answer dict with at least `answer` and `sources`.

    Retry policy: one retry on invalid JSON, with a short nudge.
    Cache policy: skip LLM if we have a cached record for the same
    (rubric_version, case_id, answer).
    """
    template, rubric_version = load_rubric(rubric_path)
    model_id = judge_model or _default_judge_model()
    answer = result.get("answer", "")
    key = _cache_key(rubric_version, case["id"], answer)

    if use_cache:
        cached = _cache_get(key)
        if cached is not None and cached.judge_model == model_id:
            return cached

    prompt = format_prompt(template, case=case, result=result)
    t0 = time.perf_counter()
    raw = ""
    retries = 0
    error: str | None = None
    scores: JudgeScores | None = None

    try:
        raw = _call_judge(prompt, model_id)
        try:
            scores = _parse_scores(raw)
        except (ValueError, ValidationError) as e:
            # Retry once with a short nudge.
            retries = 1
            nudge = (
                prompt + "\n\n"
                "Your last reply was not valid JSON matching the schema. "
                "Reply again with ONLY the JSON object, no prose before or after."
            )
            raw = _call_judge(nudge, model_id)
            try:
                scores = _parse_scores(raw)
            except (ValueError, ValidationError) as e2:
                error = f"invalid JSON after retry: {e2}"
    except Exception as e:  # noqa: BLE001 — surface everything as a judge error
        error = f"{type(e).__name__}: {e}"

    latency_ms = int((time.perf_counter() - t0) * 1000)
    record = JudgeRecord(
        case_id=case["id"],
        judge_model=model_id,
        rubric_version=rubric_version,
        scores=scores,
        raw=raw,
        error=error,
        retries=retries,
        latency_ms=latency_ms,
        cached=False,
    )
    if use_cache and scores is not None:
        # Only cache successful judgments; a transient JSON failure should
        # not poison future runs.
        _cache_put(key, record)
    return record


# ============================================================
# Public: judge_batch
# ============================================================
def judge_batch(
    pairs: list[tuple[dict, dict]],
    *,
    judge_model: str | None = None,
    rubric_path: Path | None = None,
    max_workers: int = 4,
    use_cache: bool = True,
    on_done=None,
) -> list[JudgeRecord]:
    """Thread-pool over judge_case. Preserves input order in the output list.

    `on_done(idx, record)` is called from the main thread as records
    finish, for progress reporting.
    """
    results: list[JudgeRecord | None] = [None] * len(pairs)

    def _work(idx_pair):
        idx, (case, result) = idx_pair
        return idx, judge_case(
            case, result,
            judge_model=judge_model,
            rubric_path=rubric_path,
            use_cache=use_cache,
        )

    with cf.ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [pool.submit(_work, (i, p)) for i, p in enumerate(pairs)]
        for fut in cf.as_completed(futures):
            idx, rec = fut.result()
            results[idx] = rec
            if on_done is not None:
                on_done(idx, rec)
    return [r for r in results if r is not None]  # all slots filled by construction


# ============================================================
# Dry-run cost estimator
# ============================================================
def _load_pricing() -> dict:
    """Load evals/pricing.yaml. Returns {model_id: {input, output}, 'default': ...}."""
    pricing_path = _HERE / "pricing.yaml"
    try:
        cfg = yaml.safe_load(pricing_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"default": {"input_usd_per_mtok": 3.00, "output_usd_per_mtok": 15.00}}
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


def estimate_cost(pairs: list[tuple[dict, dict]], judge_model: str) -> dict:
    """Rough token+cost estimate without calling the API.

    Uses chars/4 as token proxy for inputs; output assumed ~350 tokens per
    call (judges produce short structured JSON). Prints per-call and
    aggregate numbers.
    """
    template, _ = load_rubric()
    pricing = _load_pricing()
    rate_card = pricing.get(judge_model, pricing["default"])
    total_in_tok = 0
    out_per_call = 350
    for case, result in pairs:
        prompt = format_prompt(template, case=case, result=result)
        total_in_tok += max(1, len(prompt) // 4)
    total_out_tok = out_per_call * len(pairs)
    cost_in = (total_in_tok / 1_000_000) * rate_card["input"]
    cost_out = (total_out_tok / 1_000_000) * rate_card["output"]
    return {
        "n_calls": len(pairs),
        "input_tokens_est": total_in_tok,
        "output_tokens_est": total_out_tok,
        "input_cost_usd": round(cost_in, 4),
        "output_cost_usd": round(cost_out, 4),
        "total_cost_usd": round(cost_in + cost_out, 4),
        "judge_model": judge_model,
        "rate_card_per_mtok": rate_card,
    }


# ============================================================
# CLI
# ============================================================
def _load_jsonl(path: Path) -> list[dict]:
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


def _join_pairs(golden: list[dict], answers: list[dict]) -> list[tuple[dict, dict]]:
    """Match golden cases to answer records by id. Drops unmatched on either side."""
    by_id = {a.get("case_id") or a.get("id"): a for a in answers}
    pairs = []
    for case in golden:
        match = by_id.get(case["id"])
        if match is not None:
            pairs.append((case, match.get("result", match)))
    return pairs


def main() -> int:
    parser = argparse.ArgumentParser(description="Score bot answers with the LLM judge.")
    parser.add_argument("--golden", type=Path, default=_REPO_ROOT / "evals" / "golden" / "golden_v1.jsonl")
    parser.add_argument("--answers", type=Path, required=False,
                        help="JSONL with {'case_id': ..., 'result': {answer, sources}} per line")
    parser.add_argument("--out", type=Path, default=_REPO_ROOT / "evals" / "judge_results.jsonl")
    parser.add_argument("--judge-model", default=None, help="Override JUDGE_MODEL / thresholds default")
    parser.add_argument("--limit", type=int, default=None, help="Score at most N cases")
    parser.add_argument("--dry-run", action="store_true",
                        help="Print what would be called and estimated cost; no API calls")
    parser.add_argument("--no-cache", action="store_true")
    parser.add_argument("--max-workers", type=int, default=4)
    args = parser.parse_args()

    golden = _load_jsonl(args.golden)
    if args.answers is None:
        if not args.dry_run:
            print("ERROR: --answers is required unless --dry-run is set.")
            return 1
        # For a dry-run without answers, synthesize empty results so we can
        # still estimate prompt-token volume.
        answers = [{"case_id": c["id"], "result": {"answer": "", "sources": []}}
                   for c in golden]
    else:
        answers = _load_jsonl(args.answers)

    pairs = _join_pairs(golden, answers)
    if args.limit is not None:
        pairs = pairs[: args.limit]

    judge_model = args.judge_model or _default_judge_model()
    print(f"Golden: {len(golden)}  Answers: {len(answers)}  Pairs: {len(pairs)}")
    print(f"Judge model: {judge_model}")

    if args.dry_run:
        est = estimate_cost(pairs, judge_model)
        print("\nDry run (no API calls):")
        for k, v in est.items():
            print(f"  {k}: {v}")
        return 0

    def _progress(idx, rec):
        tag = "cached" if rec.cached else f"{rec.latency_ms}ms"
        status = "ok" if rec.scores else f"ERR({rec.error})"
        print(f"  [{idx + 1}/{len(pairs)}] {rec.case_id}  {tag}  {status}")

    records = judge_batch(
        pairs,
        judge_model=judge_model,
        max_workers=args.max_workers,
        use_cache=not args.no_cache,
        on_done=_progress,
    )

    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("w", encoding="utf-8") as f:
        for rec in records:
            f.write(rec.model_dump_json() + "\n")

    n_ok = sum(1 for r in records if r.scores is not None)
    n_cached = sum(1 for r in records if r.cached)
    print(f"\nWrote {args.out.relative_to(_REPO_ROOT)}  "
          f"({n_ok}/{len(records)} parsed, {n_cached} cached)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
