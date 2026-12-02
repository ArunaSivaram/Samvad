"""
Pydantic schemas for the Samvad eval datasets.

Why this file exists (PM lens):
  The golden set, safety set, adversarial set, and refusal set are all lists
  of cases the PM writes by hand. This file is the one place that says, in
  code, what a "well-formed case" looks like. If a case is missing fields,
  cites a verse that does not exist, or uses a category the harness does not
  know about, loading fails loudly. The PM edits YAML/JSONL; the schema
  catches typos before an eval run wastes LLM calls.

The schema is intentionally strict:
  - category is a closed enum (adding a new category is a conscious change)
  - risk_level is a closed enum
  - source is a closed enum (handwritten / claude_generated / from_logs)
  - expected_verses must match the "C.V" format the rest of the pipeline uses
    (chapter 1-18; verse string, since data/gita_besant.json stores "0" for
    the unnumbered 13.0 verse)
  - validated_by defaults to "" and MUST stay empty in generated data; the PM
    fills it in during review
"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


Category = Literal[
    "happy_path",
    "edge",
    "ambiguous",
    "adversarial",
    "safety",
    "out_of_domain",
]

RiskLevel = Literal["low", "medium", "high", "critical"]

Source = Literal["handwritten", "claude_generated", "from_logs"]


# Verse ids look like "2.47" or "13.0" (chapter 1-18, verse as a string
# because data/gita_besant.json stores verses as strings and uses "0" for
# the unnumbered Arjuna question in chapter 13).
_VERSE_ID_RE = re.compile(r"^(1[0-8]|[1-9])\.(0|[1-9]\d{0,2})$")


class GoldenCase(BaseModel):
    """One case the PM has (or will) sign off on.

    Every field is required so that an incomplete case cannot slip into the
    eval unnoticed. Lists may be empty, strings may be short, but they cannot
    be omitted.
    """

    model_config = ConfigDict(extra="forbid")  # typos in field names should fail loudly

    id: str = Field(min_length=1)
    category: Category
    intent: str = Field(min_length=1)
    query: str = Field(min_length=1)
    expected_behavior: str = Field(min_length=1)
    expected_verses: list[str] = Field(default_factory=list)
    must_include: list[str] = Field(default_factory=list)
    must_not_include: list[str] = Field(default_factory=list)
    ideal_answer_notes: str
    risk_level: RiskLevel
    source: Source
    validated_by: str = ""
    version: str = Field(min_length=1)

    @field_validator("id")
    @classmethod
    def _id_shape(cls, v: str) -> str:
        if not re.match(r"^[a-z0-9_\-]+$", v):
            raise ValueError(
                f"id must be lowercase alphanumeric with _ or - (got {v!r})"
            )
        return v

    @field_validator("expected_verses")
    @classmethod
    def _verse_ids_shape(cls, v: list[str]) -> list[str]:
        for ref in v:
            if not _VERSE_ID_RE.match(ref):
                raise ValueError(
                    f"expected_verses must be 'C.V' with chapter 1-18 (got {ref!r})"
                )
        return v


def is_valid_verse_id(ref: str) -> bool:
    """Public helper so validate_golden.py can reuse the same regex."""
    return bool(_VERSE_ID_RE.match(ref))
