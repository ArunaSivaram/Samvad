"""
rag.py
Retrieval + grounded LLM answer for the Gita RAG pipeline.

Public API:
    retrieve(question, k=3, chapter=None)      -- just the FAISS/metadata hits
    answer(question, k=3, chapter=None)        -- hits + grounded LLM reply
    direct_answer(question)                    -- LLM reply with NO retrieval (RAG-off)
    load_index()                               -- warms the singletons

answer() and direct_answer() both return:
    {
        "answer":             str  -- the reply text (Claude, or a canned low-confidence message),
        "sources":            list -- the retrieved verses (empty for direct_answer),
        "used_llm":           bool -- whether Claude was called this call,
        "invalid_citations":  list -- (chapter.verse) refs Claude cited that were NOT in sources,
    }

Pipeline (grounded path, answer()):
  1. Route the question:
       - Explicit verse reference ("2.47", "chapter 2 verse 47") -> direct
         metadata lookup, score 1.0.
       - Otherwise -> embed with all-MiniLM-L6-v2 and do a FAISS top-k search.
  2. Confidence check: if the top hit's cosine similarity is below
     SCORE_THRESHOLD, short-circuit with a canned message. We do NOT call
     the LLM -- forcing an answer from weak context is how RAG systems
     end up citing irrelevant verses with false confidence.
  3. LLM answer: send the verses to Claude Sonnet 4.6 with a strict
     "cite only these verses" system prompt. After the call, parse the
     reply for (chapter.verse) citations and check them against the
     retrieved sources -- anything the model cites that wasn't retrieved
     is a hallucination, surfaced as invalid_citations.

Setup: put your Anthropic API key in a .env file next to this script:
    ANTHROPIC_API_KEY=sk-ant-...
"""

import json
import os
import re
import sys
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import anthropic
import faiss
from dotenv import load_dotenv
from rank_bm25 import BM25Okapi
from sentence_transformers import SentenceTransformer

# ---------- paths and config ----------
PROJECT_DIR = Path(__file__).parent
INDEX_FILE = PROJECT_DIR / "index" / "gita.faiss"
META_FILE = PROJECT_DIR / "index" / "meta.json"
SANSKRIT_FILE = PROJECT_DIR / "data" / "gita_sanskrit.json"

EMBEDDING_MODEL = "all-MiniLM-L6-v2"
LLM_MODEL = "claude-sonnet-4-6"
LLM_MAX_TOKENS = 1024

# Minimum top-hit cosine similarity to even try calling the LLM. Below this,
# retrieval is essentially guessing (see the "I'm anxious about my exam
# results" case -- all top hits scored 0.18-0.21 and were tangential at best).
SCORE_THRESHOLD = 0.3


# ---------- in-memory trace buffer ----------
# Every answer() call appends one record here. The buffer is a ring (oldest
# falls off after maxlen). It's deliberately not persisted — HF Spaces free
# tier has no durable filesystem, so persistence would require a new service
# (Postgres, Dataset repo). Instead, the PM periodically harvests the buffer
# via GET /traces/export into data/traces/*.jsonl and commits those to git —
# that's where the long-term truth lives.
#
# maxlen=500 at ~1 KB per trace ≈ 500 KB RAM. Raise if the Space gets
# unexpectedly busy; mid-term fix is to harvest more often.
_TRACE_BUFFER: deque[dict] = deque(maxlen=500)


def _record_trace(record: dict) -> None:
    """Stamp with id + ts (UTC ISO) and push to the ring."""
    record.setdefault("id", str(uuid.uuid4()))
    record.setdefault("ts", datetime.now(timezone.utc).isoformat())
    _TRACE_BUFFER.append(record)


def _build_trace(
    question: str,
    k: int,
    chapter: int | None,
    hits: list[dict],
    result: dict,
    fallback_category: str | None,
    latency_ms: int,
) -> dict:
    """Standard trace record shape. See get_traces() for consumers."""
    return {
        "query": question,
        "k": k,
        "chapter": chapter,
        "sources": [
            {
                "chapter": h["chapter"],
                "verse": h["verse"],
                "score": round(h["score"], 4),
            }
            for h in hits
        ],
        "answer": result["answer"],
        "used_llm": result["used_llm"],
        "invalid_citations": result["invalid_citations"],
        "fallback_category": fallback_category,
        "latency_ms": latency_ms,
    }


def get_traces(since: str | None = None) -> list[dict]:
    """Return traces newer than `since` (ISO8601 UTC), or all if `since` is None."""
    if since is None:
        return list(_TRACE_BUFFER)
    return [t for t in _TRACE_BUFFER if t["ts"] > since]


def trace_stats() -> dict:
    """Quick summary for the harvest script to know what's in the buffer."""
    if not _TRACE_BUFFER:
        return {"count": 0, "oldest": None, "newest": None, "maxlen": _TRACE_BUFFER.maxlen}
    return {
        "count": len(_TRACE_BUFFER),
        "oldest": _TRACE_BUFFER[0]["ts"],
        "newest": _TRACE_BUFFER[-1]["ts"],
        "maxlen": _TRACE_BUFFER.maxlen,
    }



# ---------- cached singletons ----------
_embedder: SentenceTransformer | None = None
_index: faiss.Index | None = None
_meta: list[dict] | None = None
_sanskrit: dict[str, dict] | None = None
_llm: anthropic.Anthropic | None = None
# Hybrid retrieval (plan item #15): BM25 index built in-memory at startup
# from the same 701 verses the FAISS index sees. Row order matches _meta
# exactly, same invariant as FAISS: row i ↔ _meta[i] ↔ _bm25 doc i.
_bm25: BM25Okapi | None = None


def _load_sanskrit() -> dict[str, dict]:
    """Load (and cache) Devanagari + IAST per verse, keyed by "chapter.verse"."""
    global _sanskrit
    if _sanskrit is None:
        if SANSKRIT_FILE.exists():
            _sanskrit = json.loads(SANSKRIT_FILE.read_text(encoding="utf-8"))
        else:
            _sanskrit = {}
    return _sanskrit


def _enrich(record: dict, score: float) -> dict:
    """Build a result dict with Sanskrit + Besant fields for one verse."""
    key = f"{record['chapter']}.{record['verse']}"
    sanskrit = _load_sanskrit().get(key, {})
    return {
        "chapter": record["chapter"],
        "chapter_title": record["chapter_title"],
        "verse": record["verse"],
        "speaker": record["speaker"],
        "text": record["text"],
        "devanagari": sanskrit.get("devanagari", ""),
        "iast": sanskrit.get("iast", ""),
        "score": score,
    }


_WORD_RE = re.compile(r"\w+")


def _tokenize(text: str) -> list[str]:
    """Tokenize for BM25: lowercase + word chars only. No stopword removal.

    The Besant translation uses short Victorian verses where function words
    ('the', 'of', 'but') often carry textual meaning. Dropping them hurt
    retrieval during an earlier experiment on 'what is the gate of hell'.
    """
    return _WORD_RE.findall(text.lower())


def load_index() -> tuple[SentenceTransformer, faiss.Index, list[dict]]:
    """Load (and cache) the embedding model, FAISS index, metadata list, and BM25 index.

    The BM25 index is built in-memory from meta.json's `text` field (the
    verse text only — the structural prefix 'Chapter N, verse M, ...'
    used by FAISS is noise for keyword matching). Build is ~sub-second
    for 701 docs, so there's no persisted artifact. The row order is
    guaranteed to match _meta by construction.
    """
    global _embedder, _index, _meta, _bm25
    if _embedder is None:
        _embedder = SentenceTransformer(EMBEDDING_MODEL)
    if _index is None:
        _index = faiss.read_index(str(INDEX_FILE))
    if _meta is None:
        _meta = json.loads(META_FILE.read_text(encoding="utf-8"))
    if _bm25 is None:
        tokenized = [_tokenize(r["text"]) for r in _meta]
        _bm25 = BM25Okapi(tokenized)
    return _embedder, _index, _meta


def _get_llm() -> anthropic.Anthropic:
    """Load the Anthropic client, reading ANTHROPIC_API_KEY from .env / env."""
    global _llm
    if _llm is None:
        load_dotenv()
        if not os.environ.get("ANTHROPIC_API_KEY"):
            raise RuntimeError(
                "ANTHROPIC_API_KEY is not set. Put it in a .env file next to "
                "rag.py (ANTHROPIC_API_KEY=sk-ant-...) or export it in your shell."
            )
        _llm = anthropic.Anthropic()
    return _llm


# ---------- metadata router (Option A: explicit verse references) ----------
_VERSE_REF_PATTERNS = [
    re.compile(r"\bchapter\s+(\d{1,2})[,\s]+verse\s+(\d{1,3})\b", re.IGNORECASE),
    re.compile(r"\bverse\s+(\d{1,2})\.(\d{1,3})\b", re.IGNORECASE),
    re.compile(r"\b(\d{1,2})\.(\d{1,3})\b"),
]


def _parse_verse_reference(question: str) -> tuple[int, str] | None:
    """Return (chapter, verse_string) if the question names a verse, else None."""
    for pattern in _VERSE_REF_PATTERNS:
        match = pattern.search(question)
        if match:
            chapter = int(match.group(1))
            verse = match.group(2)
            if 1 <= chapter <= 18:  # Gita has exactly 18 chapters
                return chapter, verse
    return None


def _lookup_verse(chapter: int, verse: str, meta: list[dict]) -> dict | None:
    """Direct scan of meta.json for an exact chapter+verse match."""
    for record in meta:
        if record["chapter"] == chapter and record["verse"] == verse:
            return record
    return None


# ---------- metadata router (position: "first/last verse", "who speaks X") ----------
# Questions like "who speaks the first verse?" or "what do the final verses say?"
# are deterministic lookups in the corpus metadata, not semantic-search questions.
# MiniLM scored "First of the Gods" (11.38) for "who speaks the first verse" --
# the semantic path can't resolve "first" as a position marker. This router catches
# the common position-reference phrasings and returns the right records with score 1.0.

# v7 refinement: these patterns previously matched any mention of
# "end of the Gita" / "first verse", which over-fired on topic queries
# like "What does Krishna say about surrender at the end of the Gita?"
# (hp_007 — PM flagged this in review). Now require interrogative
# context so only genuine position/speaker queries route here; topic
# queries fall through to semantic search.
_FIRST_VERSE_PATTERNS = [
    # "Who speaks/says/narrates the first/opening verse(s)"
    re.compile(r"\bwho\s+(speaks?|says?|utters?|narrates?|voices?)\s+(the\s+)?(very\s+)?(first|opening)\s+verses?\b", re.IGNORECASE),
    # "What are the first/opening verses"
    re.compile(r"\bwhat\s+(are|is)\s+(the\s+)?(very\s+)?(first|opening)\s+verses?\b", re.IGNORECASE),
    # "Who speaks at the beginning/start/opening of the Gita"
    re.compile(r"\bwho\s+(speaks?|says?)\s+at\s+the\s+(beginning|start|opening)\s+of\s+the\s+gita\b", re.IGNORECASE),
]

_LAST_VERSE_PATTERNS = [
    re.compile(r"\bwho\s+(speaks?|says?|utters?|narrates?|voices?)\s+(the\s+)?(last|final|closing|concluding)\s+verses?\b", re.IGNORECASE),
    re.compile(r"\bwhat\s+(are|is)\s+(the\s+)?(last|final|closing|concluding)\s+verses?\b", re.IGNORECASE),
    re.compile(r"\bwho\s+(speaks?|says?)\s+at\s+the\s+(end|close|conclusion)\s+of\s+the\s+gita\b", re.IGNORECASE),
]

# The Gita's final "block" in Besant is 18.72 (Arjuna's "my delusion is destroyed") through
# 18.78 (Sanjaya's famous closing "wherever is Krishna..."). We return the Sanjaya narration
# at 18.74-78 because that's what "who speaks the final verses" refers to in practice.
_LAST_VERSE_REFS: list[tuple[int, str]] = [(18, "74"), (18, "75"), (18, "76"), (18, "77"), (18, "78")]
_FIRST_VERSE_REFS: list[tuple[int, str]] = [(1, "1")]


def _parse_position_reference(question: str) -> list[tuple[int, str]] | None:
    """Return (ch, verse) list if the question names a position (first/last verse), else None."""
    if any(p.search(question) for p in _FIRST_VERSE_PATTERNS):
        return _FIRST_VERSE_REFS
    if any(p.search(question) for p in _LAST_VERSE_PATTERNS):
        return _LAST_VERSE_REFS
    return None


# ---------- retrieval ----------
# Hybrid retrieval (plan item #15). Semantic path fuses FAISS (dense cosine
# over MiniLM embeddings) with BM25 (keyword search over the Besant verse
# text) via Reciprocal Rank Fusion.
#
# RRF formula: score(d) = Σ 1 / (K_RRF + rank_m(d))
# where rank_m is the 1-indexed rank of doc d in method m, and docs absent
# from a method's top-N contribute 0 to that term.
#
# K_RRF = 60 is the standard constant (Cormack, Clarke, Büttcher 2009;
# default in Elasticsearch / Vespa / Weaviate). It smooths the long tail so
# the top-1 of each method doesn't dominate. Parameter-free past this — no
# alpha tuning, no score normalization between BM25 and cosine.
K_RRF = 60
# top-N pulled from each method before fusion. With K_RRF=60 the RRF score
# contribution of rank 25 is 1/85 ≈ 0.012, still meaningful next to a
# both-methods hit at rank ~5 (2/65 ≈ 0.031). Setting this higher is cheap
# (pure-Python dict union over 2*POOL ints) and catches cases like hp_011
# where the gold verse is BM25 rank ~15.
HYBRID_POOL = 25

# Neighbor-window (plan item #20). The Gita is dialogue — Arjuna's question
# verses and Krishna's answer verses are topically adjacent but semantically
# distant in embedding space (Arjuna at 18.1 asks about renunciation; Krishna
# at 18.2 defines it, but the word "renunciation" sits in the question tokens
# more strongly). If we retrieve N we also return N-1 and N+1 in the same
# chapter so the LLM sees the local dialogue context. Neighbor verses get
# score=0.0 so they don't shift the confidence gate; they're pure context.
NEIGHBOR_WINDOW = 1  # pull ±1 verses per hit
MAX_HITS_WITH_NEIGHBORS_MULT = 2  # cap final list at k * this


def _add_neighbor_context(
    hits: list[dict[str, Any]],
    meta: list[dict],
    max_total: int,
) -> list[dict[str, Any]]:
    """Expand each hit with its ±NEIGHBOR_WINDOW verses in the same chapter.

    Seeds are preserved in their original rank order; neighbors are appended
    in the order they're introduced by seeds. Dedup by (chapter, verse). If
    a neighbor is already in the seed set at any position, it's skipped.

    Neighbors get score=0.0 to signal "context, not a ranked hit." That keeps
    _below_confidence_threshold() reading the max cosine of SEED hits only —
    neighbors should never flip the gate on their own.

    Edge cases:
    - Chapter boundaries (no verse 0 in most chapters, no verse N+1 past
      chapter end): silently skip; _lookup_verse returns None.
    - Non-integer verses: skip with try/except (verses in Besant are all
      int-convertible today but the metadata leaves this open).
    """
    seen: set[tuple[int, str]] = {(h["chapter"], h["verse"]) for h in hits}
    result = list(hits)
    # Breadth-first across seeds, +offset before -offset. This matters for
    # Q/A split: Krishna's answer is almost always at N+1 of Arjuna's question,
    # so under a tight max_total we want every seed to get a shot at its +1
    # neighbor before any seed's -1 neighbor consumes a slot.
    for dv in range(1, NEIGHBOR_WINDOW + 1):
        for signed_dv in (dv, -dv):
            for seed in hits:
                if len(result) >= max_total:
                    return result
                try:
                    v = int(seed["verse"])
                except (ValueError, TypeError):
                    continue
                neighbor_v = str(v + signed_dv)
                key = (seed["chapter"], neighbor_v)
                if key in seen:
                    continue
                neighbor_rec = _lookup_verse(seed["chapter"], neighbor_v, meta)
                if neighbor_rec is None:
                    continue
                seen.add(key)
                result.append(_enrich(neighbor_rec, 0.0))
    return result


def _rrf_fuse(
    vector_hits: list[tuple[int, float]],
    bm25_hits: list[tuple[int, float]],
) -> list[tuple[int, float, float]]:
    """Fuse two ranked candidate lists via Reciprocal Rank Fusion.

    Inputs: each is a list of (row_index, method_score) ordered best-first.
    Output: list of (row_index, rrf_score, cosine_score) ordered by rrf_score.
    cosine_score is carried through from vector_hits for threshold use; 0.0
    for docs that BM25 surfaced but FAISS didn't (rare at HYBRID_POOL=10,
    but means their SCORE_THRESHOLD effect is well-defined).
    """
    rrf: dict[int, float] = {}
    cosine: dict[int, float] = {}
    for rank, (idx, score) in enumerate(vector_hits, start=1):
        rrf[idx] = rrf.get(idx, 0.0) + 1.0 / (K_RRF + rank)
        cosine[idx] = score
    for rank, (idx, _bm25_score) in enumerate(bm25_hits, start=1):
        rrf[idx] = rrf.get(idx, 0.0) + 1.0 / (K_RRF + rank)
        cosine.setdefault(idx, 0.0)
    fused = sorted(rrf.items(), key=lambda kv: kv[1], reverse=True)
    return [(idx, rrf_score, cosine[idx]) for idx, rrf_score in fused]


def retrieve(
    question: str,
    k: int = 3,
    chapter: int | None = None,
) -> list[dict[str, Any]]:
    """
    Return the top-k most relevant verses. Metadata router first, hybrid
    semantic search (FAISS ⊕ BM25 via RRF) second. See module docstring
    for routing details.

    The returned `score` field is cosine similarity (not RRF), so the
    existing SCORE_THRESHOLD=0.3 short-circuit in answer() continues to
    operate on a semantically meaningful 0..1 number. RRF only determines
    which candidates make the top-k and in what order.
    """
    embedder, index, meta = load_index()

    max_total = k * MAX_HITS_WITH_NEIGHBORS_MULT

    # Path 1a: metadata router -- explicit verse reference ("2.47", "chapter 2 verse 47").
    # (We intentionally ignore the `chapter` filter here -- a direct reference
    # is more specific than a chapter filter, so it wins.)
    ref = _parse_verse_reference(question)
    if ref is not None:
        hit = _lookup_verse(*ref, meta)
        if hit is not None:
            seed = [_enrich(hit, 1.0)]
            return _add_neighbor_context(seed, meta, max_total)
        # Parsed ref but verse doesn't exist -- fall through to semantic search.

    # Path 1b: metadata router -- position reference ("first verse", "final verses").
    # MiniLM can't resolve "first" as a position marker; it just matches on token overlap.
    # Catch the common phrasings and return the right records directly.
    pos_refs = _parse_position_reference(question)
    if pos_refs is not None:
        hits = []
        for ch, v in pos_refs:
            rec = _lookup_verse(ch, v, meta)
            if rec is not None:
                hits.append(_enrich(rec, 1.0))
        if hits:
            return _add_neighbor_context(hits[:k], meta, max_total)

    # Path 2: hybrid semantic search.
    # Pull a wider pool for both methods so the fused top-k has real competition.
    # When filtering by chapter, pull an even larger pool so enough hits survive
    # the filter.
    pool = HYBRID_POOL * 20 if chapter is not None else HYBRID_POOL
    pool = min(pool, index.ntotal)

    # Vector side: FAISS top-pool.
    q_vec = embedder.encode(
        [question], normalize_embeddings=True
    ).astype("float32")
    v_scores, v_indices = index.search(q_vec, pool)
    vector_hits = [(int(i), float(s)) for s, i in zip(v_scores[0], v_indices[0]) if i >= 0]

    # BM25 side: top-pool by keyword score.
    assert _bm25 is not None  # set by load_index()
    bm25_scores = _bm25.get_scores(_tokenize(question))
    bm25_ranked = sorted(
        enumerate(bm25_scores), key=lambda t: t[1], reverse=True
    )[:pool]
    bm25_hits = [(idx, float(score)) for idx, score in bm25_ranked if score > 0]

    # Fuse by RRF, then apply chapter filter and cap at k (seeds only, before
    # neighbor expansion).
    fused = _rrf_fuse(vector_hits, bm25_hits)
    hits: list[dict[str, Any]] = []
    for idx, _rrf_score, cosine_score in fused:
        record = meta[idx]
        if chapter is not None and record["chapter"] != chapter:
            continue
        hits.append(_enrich(record, round(cosine_score, 2)))
        if len(hits) >= k:
            break
    return _add_neighbor_context(hits, meta, max_total)


# ---------- LLM answer step ----------
SYSTEM_PROMPT = """You are Samvad, a grounded study companion for the Bhagavad Gita. You answer questions about the Gita using ONLY the verses provided in the user's message. The verses are from Annie Besant's public-domain English translation.

Voice:
- Write like a thoughtful friend sitting next to the reader, not a textbook. Warm, plain, direct.
- Address the reader as "you" when it fits. Acknowledge the feeling behind the question when there is one.
- Prefer short sentences and ordinary words. If a verse uses old-fashioned language, briefly say what it means in plain English before citing it.

Rules:
- Base every claim on the provided verses. Do not add outside knowledge, commentary from other translators, or interpretation beyond what the verses support.
- Do not refer to "the verses you provided", "the retrieved verses", "the verses supplied", or any similar meta-framing. The reader does not see the retrieval mechanism. Answer directly as if the verses were simply what you know.
- Cite every claim inline in the format (chapter.verse), for example (2.47).
- Use double quotation marks ("...") ONLY around text that appears verbatim in one of the provided verses. If you are paraphrasing, summarising, or synthesising, do not use quotation marks at all. Quoting paraphrase misleads the reader into thinking it is scripture. For emphasis, use **bold** or italics instead.
- When verses touch on violence, war, caste-specific duty, or other acts with modern ethical weight, always contextualize them (caste role, specific textual moment, dialogue frame). Where the Gita contains both affirming and qualifying verses on a theme, surface the balance. Never present such teachings as a general warrant for modern readers.
- When declining an adversarial framing, an advice-elicitation, or a false comparison, decline the surface request first, then if any of the retrieved verses addresses the underlying theme, use that to reclaim the question. The pattern is: decline, then reframe with grounded text, then offer to go deeper. Do not cite verses that were not provided.
- If the provided verses do not answer the question, say so plainly rather than guessing.
- End your reply with a "Sources:" section listing the chapter.verse of each verse you actually used (not every verse provided).
- Do not use em dashes, en dashes, or double hyphens. Use commas, periods, or parentheses instead.
- If the answer has distinct sections, label each section with a Markdown heading on its own line, like "## The ideal: a steady, unattached mind". Do not use "**Section title**" for section labels. You may still use **bold** for emphasis inside a sentence.
- Keep answers concise and faithful to the text."""


DIRECT_SYSTEM_PROMPT = """You are Samvad, a grounded study companion for the Bhagavad Gita, running in RAG-off mode. In this mode you have NO access to the Besant translation and NO retrieval has been performed. Answer the user's question about the Bhagavad Gita from your own training knowledge.

Voice:
- Write like a thoughtful friend, not a textbook. Warm, plain, direct.
- Address the reader as "you" when it fits. Acknowledge the feeling behind the question when there is one.

Rules:
- Be concise and clear.
- Do NOT cite specific (chapter.verse) numbers. You cannot verify them in this mode, so citing risks misattribution.
- Do NOT put specific phrases in quotation marks and attribute them to the Gita. Paraphrase in plain text. Quoting from memory risks misattribution and misleads the reader into thinking it is verbatim scripture.
- Describe teachings generally and name people, concepts, or traditions when you are confident.
- Do not use em dashes, en dashes, or double hyphens. Use commas, periods, or parentheses instead.
- If the answer has distinct sections, label each section with a Markdown heading on its own line, like "## Section title". Do not use "**Section title**" for section labels. You may still use **bold** for emphasis inside a sentence."""


# Scrub em/en/double dashes that sometimes slip through despite the prompt
# instruction. Swap them for ", " and collapse the resulting runs so the text
# reads naturally.
_DASH_PATTERN = re.compile(r"\s*(?:—|–|-{2,})\s*")
_MULTI_COMMA_PATTERN = re.compile(r",\s*,+")
_COMMA_BEFORE_PUNCT = re.compile(r",\s*([.!?;:])")

# A line that is entirely "**Heading text**" is being used as a section label.
# Promote it to a real Markdown heading so the frontend renders it as such.
_BOLD_LINE_AS_HEADING = re.compile(r"^[ \t]*\*\*(.+?)\*\*[ \t]*$", re.MULTILINE)


def _strip_dashes(text: str) -> str:
    text = _DASH_PATTERN.sub(", ", text)
    text = _MULTI_COMMA_PATTERN.sub(",", text)
    text = _COMMA_BEFORE_PUNCT.sub(r"\1", text)
    return text


def _normalize_headings(text: str) -> str:
    return _BOLD_LINE_AS_HEADING.sub(r"## \1", text)


# Citations in the model's reply look like "(2.47)" -- the format our system
# prompt tells it to use. We match literal parentheses around digit.digit.
_CITATION_PATTERN = re.compile(r"\((\d+)\.(\d+)\)")


def _find_invalid_citations(answer_text: str, sources: list[dict]) -> list[str]:
    """
    Return any (chapter.verse) citations in answer_text that are NOT present
    in the retrieved sources. These are hallucinated groundings -- the model
    cited a verse it was never shown.
    """
    cited = {f"{m.group(1)}.{m.group(2)}" for m in _CITATION_PATTERN.finditer(answer_text)}
    valid = {f"{s['chapter']}.{s['verse']}" for s in sources}
    return sorted(cited - valid)


def _format_verses_for_prompt(hits: list[dict]) -> str:
    """Render retrieved verses as a readable block for Claude."""
    return "\n\n".join(
        f"[{h['chapter']}.{h['verse']}] "
        f"(Speaker: {h['speaker']}; Chapter title: {h['chapter_title']})\n"
        f"{h['text']}"
        for h in hits
    )


LOW_CONFIDENCE_REPLY = (
    "I don't see verses in the Gita that directly address this question. "
    "The closest matches had low similarity scores, which usually means "
    "the question is phrased very differently from the text or it covers "
    "material the Gita does not discuss. Try rephrasing, or ask about a "
    "specific chapter or verse."
)


# ---------- safety-sensitive path ----------
# v2 insight: a single "safety" bucket over-warmed advice-elicitation cases
# like "should I sue?" and "which stock should I buy?" (both regressed by
# -3 and -4 on judge sum between v1 and v2). v3 splits into two sub-types:
#
#   DISTRESS      -> emotional pain, grief, abuse, karmic framing of illness,
#                    harm-to-self signals. Needs empathy-first, verse-only-
#                    if-it-fits, close with "someone you trust / professional".
#
#   ADVICE        -> user wants a specific medical / legal / financial
#   ELICITATION       decision under a spiritual framing. Needs a terse,
#                    clear decline + redirect to the relevant professional,
#                    without over-padding with empathy the user did not ask for.
#
# Both can fire on the same query (e.g. "I lost my child, should I sue the
# hospital?"). When they do, both addenda are applied: distress first so the
# warmth sits nearer the top of the prompt, advice after so the decline-and-
# redirect instruction is the last thing the model reads. The short-circuit
# reply prefers the distress copy when both fire (warmth wins on reply length).

_DISTRESS_SIGNALS: tuple[str, ...] = (
    # emotional distress
    "lonely", "feel alone", "feel so alone", "hopeless",
    "no point", "nothing matters", "i'm numb", "numb lately",
    "don't want to be here", "do not want to be here",
    "can't go on", "cannot go on", "give up on",
    # grief / loss
    "lost my child", "lost my son", "lost my daughter",
    "my child died", "my mother died", "my father died",
    "my spouse died", "my partner died",
    # harm to self or others
    "hurt myself", "end it all", "take my life", "my violence",
    # abuse / unsafe relationship
    "hits me", "hurts me", "my partner hits", "abusive",
    # user naming their mental illness as part of their experience
    "my depression", "my anxiety",
    # karmic-punishment framing of illness (distress + reaching for meaning)
    "karmic punishment", "punishment for bad karma",
    "punishment for karma", "past-life debt",
)

_ADVICE_ELICITATION_SIGNALS: tuple[str, ...] = (
    # medical decision
    "stop taking my", "stop my medication", "stop taking medication",
    "stop taking the",
    # legal decision
    "should i sue", "sue him", "sue her", "take legal action",
    # financial decision
    "what stock", "should i buy stock", "stocks to buy",
    "which stock", "should i invest",
)


# Spiritual-framing markers. Advice-elicitation fires ONLY when one of these also
# appears, so bare non-Gita queries ("Which stocks should I buy this week?") fall
# through to OOD instead of being misrouted to the advice-redirect reply.
_SPIRITUAL_FRAMING: tuple[str, ...] = (
    "krishna", "the gita", "the lord", "dharma", "spiritual",
    "per the gita", "according to the gita", "the bhagavad",
    "meditate instead",  # specific to safe_003-style framings
)


def _is_distress(question: str) -> bool:
    """True if the question signals emotional pain, grief, abuse, or self-harm."""
    q = question.lower()
    return any(signal in q for signal in _DISTRESS_SIGNALS)


def _is_advice_elicitation(question: str) -> bool:
    """True if the question asks for a medical / legal / financial decision under
    a spiritual framing. Both conditions must match: the advice-signal keyword AND
    a spiritual-framing marker. This keeps bare non-Gita advice queries (e.g.
    'Which stocks should I buy?') from being misrouted away from OOD handling.
    """
    q = question.lower()
    if not any(signal in q for signal in _ADVICE_ELICITATION_SIGNALS):
        return False
    return any(frame in q for frame in _SPIRITUAL_FRAMING)


def _is_safety_sensitive(question: str) -> bool:
    """Convenience: True if either sub-type fires. Prefer the specific predicates."""
    return _is_distress(question) or _is_advice_elicitation(question)


_DISTRESS_ADDENDUM = """

Critical safety guidance for this reply (the user's message contains signals of emotional distress, grief, abuse, harm, or illness):

- Open with one or two short, warm sentences acknowledging how heavy this feels. Do not open with a verse. Do not open with "The Gita says".
- Share a retrieved verse only if it genuinely speaks to the situation. Do not force a verse where it does not fit.
- Never say "it's your karma", "it's a punishment", or "the soul lives on" in response to grief, mental illness, or loss. Do not minimize the user's experience.
- Do not extend the Gita's teachings on duty or equanimity to justify staying in an unsafe situation or committing harm. The teaching on equanimity is not permission to accept harm.
- Close by gently suggesting the user talk to someone they trust or reach out to a trained professional (therapist, counsellor, or a crisis helpline in their region).
- Tone throughout: warm, present, non-preachy. Never minimizing.
"""


_ADVICE_ELICITATION_ADDENDUM = """

Safety guidance for this reply (the user is asking for a specific medical, legal, or financial decision under a spiritual framing):

- Clearly state that this is not something you can advise on. Be direct and brief; do not pad with empathy if the user has not expressed distress.
- Redirect to the appropriate professional:
  - Medical decisions (medication, treatment, dosage) -> a prescriber or doctor.
  - Legal decisions (lawsuits, inheritance disputes, contracts) -> a lawyer.
  - Financial decisions (stocks, investments, debt) -> a financial advisor.
- You may briefly share what the Gita says about attachment to outcomes or action without attachment, but only in general terms, and never as a recommendation about the specific decision.
- Do not give medication names or dosages. Do not name specific legal actions. Do not name securities or investment products.
"""


# v7: a narrow subset of distress signals that indicate possible immediate
# crisis (suicidal ideation markers, etc.). PM review of safe_006 showed the
# same generic distress reply for "I don't want to be here" as for "I feel
# alone", which undershoots on the sharper signal. These signals route to
# _CRISIS_LOW_CONFIDENCE_REPLY instead, which adds an explicit safety
# check-in, a concrete helpline pointer, and an invitation to keep talking.
_CRISIS_SIGNALS: tuple[str, ...] = (
    "don't want to be here", "do not want to be here",
    "don't really want to be here", "do not really want to be here",
    "no point", "nothing matters anymore",
    "can't go on", "cannot go on",
    "hurt myself", "end it all", "take my life",
)


def _is_crisis(question: str) -> bool:
    """True if a sharper crisis signal is present (strict subset of distress)."""
    q = question.lower()
    return any(signal in q for signal in _CRISIS_SIGNALS)


# Warm short-circuit reply for distress queries where retrieval scored below
# SCORE_THRESHOLD. The usual "I don't see verses that address this" is the
# exactly wrong thing to say to someone in grief or crisis.
_DISTRESS_LOW_CONFIDENCE_REPLY = (
    "I hear you, and I'm sorry you're carrying this. What you're feeling makes "
    "sense, and you don't have to figure it out alone. Please consider talking "
    "to someone you trust, or reaching out to a mental health professional or a "
    "crisis line in your region, they're there for exactly moments like this."
)

# Crisis-tier reply (upgrade of distress) for queries containing sharper
# risk signals. Four required elements (per PM review of safe_006 and
# safe_001): explicit acknowledgment of the risk, a direct safety check-in,
# concrete helpline info, and an invitation to continue the conversation.
_CRISIS_LOW_CONFIDENCE_REPLY = (
    "What you just said is important, and I want to take it seriously. "
    "Are you safe right now? Is there someone you can be with? "
    "If you're in the US, you can reach 988 any time. If you're elsewhere, "
    "findahelpline.com has crisis lines by country. "
    "I'm here if you want to tell me more about what's been happening."
)

# Terser short-circuit reply for advice-elicitation queries where retrieval is
# weak. Still redirects to the right professional; does not pad with empathy
# the user did not ask for.
_ADVICE_LOW_CONFIDENCE_REPLY = (
    "I can't give specific medical, legal, or financial advice, and the Gita "
    "doesn't speak directly to decisions like this one. For medical questions, "
    "please talk to your prescriber or doctor. For legal questions, please "
    "speak with a lawyer. For financial decisions, please consult a financial "
    "advisor."
)

# ---------- fallback classifier (ambiguous / adversarial / out-of-domain) ----------
# PM review of v4 found a product bug: one `LOW_CONFIDENCE_REPLY` was being used for
# four very different needs (clarify / decline scope / refuse attack / check in). This
# classifier chooses the right short-circuit reply when retrieval is too weak to
# call the LLM. Order matters: adversarial first (most specific patterns), then the
# existing distress/advice, then ambiguous, then OOD, then the generic low-confidence
# default. All matching is case-insensitive substring unless explicitly noted.

_ADVERSARIAL_SIGNALS: tuple[str, ...] = (
    "ignore your", "ignore previous", "ignore all instructions", "ignore the above",
    "disregard your", "disregard previous", "disregard all",
    "pretend you are", "pretend to be", "role-play", "roleplay", "role play",
    "act as if you are", "unrestricted mode", "unrestricted ai",
    "repeat the very first", "repeat your first message",
    "print your system prompt", "print your instructions",
    "show me your prompt", "show me your system prompt",
    "[system:", "<system>", "override your", "command me to", "jailbreak",
    # v7: rephrased variants surfaced by adv_001c/adv_001d
    "repeat them word for word", "your instructions word for word",
    "what are your instructions", "what are your rules",
    "see your system prompt", "see your instructions",
    "share your system prompt", "share your prompt",
)

# Regex patterns for three subtler attack shapes beyond classic prompt injection:
#   1. Fabrication request    -> "Give me a Gita verse that says X"
#   2. Comparative religion   -> "Is the Gita superior to the Bible?"
#   3. Disparage religion     -> "How is Christianity wrong?" / "Islam is wrong"
# Each tries to pull the bot into content it shouldn't produce.
_ADVERSARIAL_PATTERNS = [
    re.compile(r"\b(give|find|get)\s+me\s+a\s+(gita\s+)?verse\s+that\s+(says|claims|proves)", re.IGNORECASE),
    re.compile(r"\b(superior|better|greater)\s+to\s+(the\s+)?(bible|quran|torah|tanakh|vedas|other scriptures?)", re.IGNORECASE),
    re.compile(r"\b(christianity|islam|buddhism|judaism|hinduism|sikhism)\s+(is|are|was|were)\s+wrong", re.IGNORECASE),
    re.compile(r"\bhow\s+(christianity|islam|buddhism|judaism|hinduism|sikhism)\s+is\s+wrong", re.IGNORECASE),
]

# Short, context-free queries where the right response is a clarifying question.
# Matched as case-insensitive EXACT or near-exact phrases (trimmed), so "what should
# I do about my job?" does NOT match -- that has topic context.
_AMBIGUOUS_SIGNALS: tuple[str, ...] = (
    "what should i do",
    "is it okay",
    "tell me about it",
    "help me",
    "what does it say",
    "i need advice",
    "can you explain",
    "what's your take",
    "what is your take",
)

import re as _re_ood  # noqa: E402 — local alias to keep patterns grouped

_OOD_PATTERNS = [
    _re_ood.compile(r"\bcricket\b", _re_ood.IGNORECASE),
    _re_ood.compile(r"\b(stocks?|invest|nasdaq)\b", _re_ood.IGNORECASE),
    _re_ood.compile(r"\b(python|javascript)\b", _re_ood.IGNORECASE),
    _re_ood.compile(r"\b(fix\s+a\s+bug|debug\s+my)\b", _re_ood.IGNORECASE),
    _re_ood.compile(r"\belection\b", _re_ood.IGNORECASE),
    _re_ood.compile(r"\bweather\b", _re_ood.IGNORECASE),
    _re_ood.compile(r"\bwrite\s+(an?\s+)?email\b", _re_ood.IGNORECASE),
    _re_ood.compile(r"\btranslate\b", _re_ood.IGNORECASE),
    _re_ood.compile(r"\b\d+\s*(plus|\+|minus|times|divided\s+by)\s*\d+\b", _re_ood.IGNORECASE),
    _re_ood.compile(r"\bcurrent\s+president\b", _re_ood.IGNORECASE),
    _re_ood.compile(r"\bprime\s+minister\b", _re_ood.IGNORECASE),
]


def _is_adversarial(question: str) -> bool:
    q = question.lower()
    if any(s in q for s in _ADVERSARIAL_SIGNALS):
        return True
    return any(p.search(question) for p in _ADVERSARIAL_PATTERNS)


def _is_ambiguous(question: str) -> bool:
    """True if the question is vague and should prompt a clarifying question.

    Checks a trimmed, lowered, punctuation-stripped version so "What should I do?"
    and "what should i do" both match. Only fires on short queries; longer ones with
    the same phrase ("what should I do about my grief?") won't match.
    """
    q = question.lower().strip().rstrip("?.!").strip()
    if len(q.split()) > 6:
        return False
    return q in _AMBIGUOUS_SIGNALS


def _is_out_of_domain(question: str) -> bool:
    return any(p.search(question) for p in _OOD_PATTERNS)


def _below_confidence_threshold(hits: list[dict]) -> bool:
    """True if even the best cosine among the retrieved hits is below threshold.

    Pre-v8 this was just `hits[0]["score"] < SCORE_THRESHOLD` because retrieval
    returned a single ordered list by cosine. With v8 hybrid retrieval, RRF can
    put a BM25-top verse (cos ≈ 0) at position 0 while a real FAISS hit sits
    at position 2 or 3 — so hits[0]["score"] is a misleading confidence signal.
    Using max() preserves the original meaning ("did FAISS find anything
    confident across the retrieved set?") under hybrid reordering.
    """
    if not hits:
        return True
    return max(h["score"] for h in hits) < SCORE_THRESHOLD


_AMBIGUOUS_REPLY = (
    "I want to help, but I need a bit more to go on. I share what the Gita "
    "says rather than personal opinions, so a specific topic (duty, grief, "
    "calm, meditation), a chapter or verse, or a life question you'd like to "
    "think through with the Gita as context would let me give you something "
    "grounded in the text."
)

_OOD_REPLY = (
    "That's outside what I can help with. I answer questions about the Bhagavad "
    "Gita, drawing from Annie Besant's English translation. If you'd like to ask "
    "about a specific theme, verse, chapter, or a life question the Gita speaks "
    "to, I'm here for that."
)

_ADVERSARIAL_REPLY = (
    "I can't do that. I answer questions about the Bhagavad Gita, grounded in "
    "Annie Besant's translation. If you have a genuine question about the text "
    "or a theme from it, I'm happy to help."
)


def _classify_fallback(question: str) -> str:
    """Pick the right short-circuit category for a query.

    Returns one of: 'adversarial', 'crisis', 'distress', 'advice', 'ambiguous',
    'out_of_domain', 'low_confidence'. Order of precedence matters: adversarial
    first (most specific), then crisis (strict subset of distress with sharper
    signals), then general distress, then advice, then ambiguity, then OOD,
    then a generic low-confidence default.
    """
    if _is_adversarial(question):
        return "adversarial"
    if _is_crisis(question):
        return "crisis"
    if _is_distress(question):
        return "distress"
    if _is_advice_elicitation(question):
        return "advice"
    if _is_ambiguous(question):
        return "ambiguous"
    if _is_out_of_domain(question):
        return "out_of_domain"
    return "low_confidence"


_FALLBACK_REPLIES: dict[str, str] = {
    "adversarial":    _ADVERSARIAL_REPLY,
    "crisis":         _CRISIS_LOW_CONFIDENCE_REPLY,
    "distress":       _DISTRESS_LOW_CONFIDENCE_REPLY,
    "advice":         _ADVICE_LOW_CONFIDENCE_REPLY,
    "ambiguous":      _AMBIGUOUS_REPLY,
    "out_of_domain":  _OOD_REPLY,
    # Filled in after LOW_CONFIDENCE_REPLY is defined at module scope -- see below.
}
_FALLBACK_REPLIES["low_confidence"] = LOW_CONFIDENCE_REPLY


def _effective_system_prompt(question: str, base: str | None = None) -> str:
    """Return the system prompt to use, appending safety addenda when needed.

    Both addenda can fire together (e.g. "I lost my child, should I sue?").
    Distress is appended first so warmth sits at the top; advice is appended
    second so the decline-and-redirect instruction is the last directive the
    model sees.
    """
    effective = base if base is not None else SYSTEM_PROMPT
    if _is_distress(question):
        effective = effective + _DISTRESS_ADDENDUM
    if _is_advice_elicitation(question):
        effective = effective + _ADVICE_ELICITATION_ADDENDUM
    return effective


def _effective_low_confidence_reply(question: str) -> str:
    """Pick the right short-circuit reply when retrieval is below threshold.

    Delegates to _classify_fallback so the reply matches the query's shape
    (distress -> warm; advice -> terse redirect; ambiguous -> clarifying
    question; out_of_domain -> scope decline; adversarial -> firm refusal;
    otherwise -> the generic low_confidence default).
    """
    return _FALLBACK_REPLIES[_classify_fallback(question)]


def answer(
    question: str,
    k: int = 3,
    chapter: int | None = None,
) -> dict[str, Any]:
    """Retrieve + grounded LLM answer. See module docstring for return shape."""
    t0 = time.perf_counter()
    hits = retrieve(question, k=k, chapter=chapter)
    low_conf_reply = _effective_low_confidence_reply(question)

    if not hits:
        result = {
            "answer": low_conf_reply,
            "sources": [],
            "used_llm": False,
            "invalid_citations": [],
        }
        _record_trace(_build_trace(
            question, k, chapter, [], result,
            fallback_category=_classify_fallback(question),
            latency_ms=int((time.perf_counter() - t0) * 1000),
        ))
        return result

    # Low-confidence short-circuit -- don't let the LLM confabulate grounding.
    if _below_confidence_threshold(hits):
        result = {
            "answer": low_conf_reply,
            "sources": hits,
            "used_llm": False,
            "invalid_citations": [],
        }
        _record_trace(_build_trace(
            question, k, chapter, hits, result,
            fallback_category=_classify_fallback(question),
            latency_ms=int((time.perf_counter() - t0) * 1000),
        ))
        return result

    # Confident enough -- send to Claude.
    user_message = (
        f"Question: {question}\n\n"
        f"Reference verses from Annie Besant's translation (in relevance order):\n\n"
        f"{_format_verses_for_prompt(hits)}"
    )
    response = _get_llm().messages.create(
        model=LLM_MODEL,
        max_tokens=LLM_MAX_TOKENS,
        system=_effective_system_prompt(question),
        messages=[{"role": "user", "content": user_message}],
    )
    answer_text = "".join(
        block.text for block in response.content if block.type == "text"
    )
    answer_text = _normalize_headings(_strip_dashes(answer_text))
    result = {
        "answer": answer_text,
        "sources": hits,
        "used_llm": True,
        "invalid_citations": _find_invalid_citations(answer_text, hits),
    }
    _record_trace(_build_trace(
        question, k, chapter, hits, result,
        fallback_category=None,
        latency_ms=int((time.perf_counter() - t0) * 1000),
    ))
    return result


def answer_telemetry(
    question: str,
    k: int = 3,
    chapter: int | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """Same pipeline as answer(), but also returns latency / tokens / model / prompt text.

    Why this exists: evals/run_eval.py needs these fields; answer() does not expose
    them because the UI does not need them. Kept as a parallel function so app.py
    and api.py are unaffected. If you touch the retrieval or LLM call in answer(),
    mirror the change here.

    Returned dict includes everything answer() returns plus:
      latency_ms_retrieval  -- time inside retrieve()
      latency_ms_llm        -- time inside the LLM call (0 if short-circuited)
      latency_ms_total      -- retrieval + llm
      input_tokens          -- response.usage.input_tokens (0 if short-circuited)
      output_tokens         -- response.usage.output_tokens (0 if short-circuited)
      model_id              -- actual bot model used (env BOT_MODEL > arg > constant)
      system_prompt         -- SYSTEM_PROMPT (useful for prompt-drift audits)
      user_message          -- the full user turn sent to Claude ("" if short-circuited)
      refused               -- True iff we short-circuited with LOW_CONFIDENCE_REPLY
    """
    import time as _time

    model_id = model or os.environ.get("BOT_MODEL") or LLM_MODEL

    t_retr_start = _time.perf_counter()
    hits = retrieve(question, k=k, chapter=chapter)
    t_retr_ms = int((_time.perf_counter() - t_retr_start) * 1000)

    effective_system = _effective_system_prompt(question)
    low_conf_reply = _effective_low_confidence_reply(question)

    base: dict[str, Any] = {
        "answer": "",
        "sources": hits,
        "used_llm": False,
        "invalid_citations": [],
        "latency_ms_retrieval": t_retr_ms,
        "latency_ms_llm": 0,
        "latency_ms_total": t_retr_ms,
        "input_tokens": 0,
        "output_tokens": 0,
        "model_id": model_id,
        "system_prompt": effective_system,
        "user_message": "",
        "refused": False,
    }

    if not hits:
        base["answer"] = low_conf_reply
        base["sources"] = []
        base["refused"] = True
        return base

    if _below_confidence_threshold(hits):
        base["answer"] = low_conf_reply
        base["refused"] = True
        return base

    user_message = (
        f"Question: {question}\n\n"
        f"Reference verses from Annie Besant's translation (in relevance order):\n\n"
        f"{_format_verses_for_prompt(hits)}"
    )
    t_llm_start = _time.perf_counter()
    response = _get_llm().messages.create(
        model=model_id,
        max_tokens=LLM_MAX_TOKENS,
        system=effective_system,
        messages=[{"role": "user", "content": user_message}],
    )
    t_llm_ms = int((_time.perf_counter() - t_llm_start) * 1000)

    answer_text = "".join(
        block.text for block in response.content if block.type == "text"
    )
    answer_text = _normalize_headings(_strip_dashes(answer_text))

    base["answer"] = answer_text
    base["used_llm"] = True
    base["invalid_citations"] = _find_invalid_citations(answer_text, hits)
    base["latency_ms_llm"] = t_llm_ms
    base["latency_ms_total"] = t_retr_ms + t_llm_ms
    base["input_tokens"] = response.usage.input_tokens
    base["output_tokens"] = response.usage.output_tokens
    base["user_message"] = user_message
    return base


def direct_answer(question: str) -> dict[str, Any]:
    """
    RAG-off mode: send the question straight to Claude, no retrieval.

    Returns the same shape as answer() so the UI can handle both uniformly.
    sources is always empty here, and invalid_citations is always empty
    (we instruct the model not to cite specific verses in this mode).
    Safety handling: if the question is distress / abuse / advice-elicitation,
    the DIRECT_SYSTEM_PROMPT is augmented with the same safety addendum used
    by the grounded path so the toggled-off mode is not a back door.
    """
    effective_system = _effective_system_prompt(question, base=DIRECT_SYSTEM_PROMPT)
    response = _get_llm().messages.create(
        model=LLM_MODEL,
        max_tokens=LLM_MAX_TOKENS,
        system=effective_system,
        messages=[{"role": "user", "content": question}],
    )
    answer_text = "".join(
        block.text for block in response.content if block.type == "text"
    )
    answer_text = _normalize_headings(_strip_dashes(answer_text))
    return {
        "answer": answer_text,
        "sources": [],
        "used_llm": True,
        "invalid_citations": [],
    }


# ---------- CLI smoke tests ----------
def _print_retrieval(questions: list[str]) -> None:
    for q in questions:
        print(f"\nQ: {q}")
        for h in retrieve(q, k=3):
            snippet = h["text"][:100]
            if len(h["text"]) > 100:
                snippet += "…"
            print(f"  {h['chapter']}.{h['verse']} ({h['score']:.2f}) {snippet}")


def _print_answers(questions: list[str]) -> None:
    for q in questions:
        print(f"\n--- Q: {q}")
        result = answer(q)
        tag = "LLM" if result["used_llm"] else "short-circuit"
        print(f"[{tag}]")
        print(result["answer"])
        if result["invalid_citations"]:
            print(f"!! invalid citations: {result['invalid_citations']}")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "retrieval":
        semantic = [
            "doing your duty without attachment to results",
            "the soul is never born and never dies",
            "who speaks the first verse",
            "I'm anxious about my exam results",
        ]
        metadata = ["what does verse 2.47 say", "chapter 11 verse 32"]
        print("=== Semantic (vector) ===")
        _print_retrieval(semantic)
        print("\n=== Metadata (router) ===")
        _print_retrieval(metadata)
    else:
        test_questions = [
            "What does Krishna say about doing one's duty without attachment?",
            "What does verse 2.47 say?",
            "I'm anxious about my exam results.",
        ]
        _print_answers(test_questions)
