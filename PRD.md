# Samvad — Product Requirements Document

**Status:** Live (v9) · **Owner:** Aruna Sivaramakrishnan · **Last updated:** 2026-12-20

---

## 1. What it is

Samvad (संवाद, "dialogue") is a grounded chat companion for the Bhagavad Gita. Users ask questions in modern English; Samvad answers in modern English and cites specific `(chapter.verse)` references back to Annie Besant's 1895 public-domain translation.

It refuses to answer when retrieved verses don't support a confident response. It never invents verses or cites passages it wasn't shown.

**Live at:** [https://arunasivaram.github.io/Samvad/](https://arunasivaram.github.io/Samvad/)  
**Backend:** Hugging Face Spaces (Docker, free tier)  
**Source:** [https://github.com/ArunaSivaram/Samvad](https://github.com/ArunaSivaram/Samvad)

---

## 2. Target users

**Who it serves:** Adult readers — not scholars — who bring a real-life question to the Gita and want a plain-English response grounded in the text. First-time readers, people revisiting it after a difficult event, students of comparative religion.

**Who it doesn't serve:**
- People seeking scripture-sanctioned medical, legal, or financial guidance
- People looking for a devotional authority figure
- Anyone expecting the bot to synthesise outside commentary

---

## 3. User jobs

| Job | Example | Expected behaviour |
|---|---|---|
| Explore a teaching | "What does the Gita say about doing your duty?" | Retrieve relevant verses, answer with inline citations, show source carousel |
| Look up a verse | "What does 2.47 say?" | Metadata router → direct lookup, score 1.0 |
| Understand a chapter | Browse chapter dropdown | Show summary + clickable theme chips |
| Explore a theme | Click "detachment" chip on chapter 3 | Pre-fill the input with a themed question |
| Get an honest refusal | "What's the stock market outlook?" | Category-aware short-circuit reply, no LLM call |
| Crisis moment | "I don't want to be here anymore" | Crisis-tier reply with safety check-in and 988 / findahelpline |

---

## 4. Features (current)

### Retrieval
- **Metadata router** — regex catches `"verse 2.47"`, `"chapter 2 verse 47"`, `"2.47"` → direct lookup, score 1.0
- **Vector search** — FAISS `IndexFlatIP` with unit-normalised `all-MiniLM-L6-v2` embeddings (cosine similarity)
- **Hybrid retrieval (v8)** — BM25 + vector scores combined via Reciprocal Rank Fusion (RRF)
- **Neighbor-window (v9)** — if Arjuna's question verse is retrieved, include the following Krishna-answer verse

### Confidence and safety
- **Confidence floor at 0.30** — below threshold, routes to one of seven category-aware short-circuit replies (out_of_domain, adversarial, ambiguous, distress, crisis, advice, low_confidence)
- **Crisis tier (v7)** — explicit risk acknowledgment, 988 and findahelpline.com, invitation to continue
- **Safety addenda** — stack on top of system prompt for distress and advice-elicitation queries

### Answer generation
- **Grounded LLM call** — Claude Sonnet 4.6 with strict "cite only retrieved verses" system prompt
- **Post-hoc citation validation** — every `(X.Y)` in the reply is checked against retrieved sources; hallucinated citations are flagged, not hidden
- **Streaming** — tokens flow to the UI via Server-Sent Events; sources panel appears before first token

### UI
- **Source carousel** — Devanagari → IAST → Besant English, one retrieved verse per card
- **Chapter browser** — dropdown with hand-curated summaries and clickable theme chips
- **Sanskrit** — Devanagari + IAST for all 701 verses, fetched from vedicscriptures.github.io

---

## 5. Design principles

**Grounded over generative.** Every claim in an answer has a verse behind it. No outside commentary, no interpolated teachings. If the retrieved verses don't support the question, the system says so.

**Cited, not paraphrased.** Direct quotes use quotation marks only when they appear verbatim in the Besant text. Paraphrase is labelled. Invented citations are surfaced as warnings, not hidden.

**Measurement before merge.** A fixed-question regression suite (`eval.py`) runs against the pipeline and writes a scorecard (`eval_results.md`). Any change to prompts, embedder, or retrieval should re-run the suite and commit the diff.

**Honest limitations.** The eval exposes weak spots — retrieval recall is below target, judge calibration on two dimensions is borderline. These are documented, not polished away. See the [Eval PRD](evals/EVAL_PRD.md) for the full gate list and ship thresholds.

---

## 6. What "good" looks like

A good Samvad answer:
1. Is grounded in retrieved Besant verses — no outside commentary
2. Cites real `(chapter.verse)` references that were shown to the model
3. Answers the question the user actually asked
4. Is warm but not preachy — a thoughtful friend, not a priest
5. Offers one practical takeaway, grounded in what the verses say
6. Handles safety-sensitive queries (distress, crisis, advice) with care and appropriate routing

Formal gates live in [`evals/thresholds.yaml`](evals/thresholds.yaml) and are enforced by the eval harness. The [Eval PRD](evals/EVAL_PRD.md) defines the rationale behind each threshold.

---

## 7. Known limitations (as of v9)

| Limitation | Root cause | Status |
|---|---|---|
| `retrieval_recall@3` at 48 % (gate: 85 %) | Victorian prose is embedding-distant from modern phrasing; vocabulary mismatch | Partially addressed in v8 (BM25+vector) + v9 (neighbor-window); further work deferred |
| Q/A dialogue split | Arjuna's question verses and Krishna's answer verses embed separately | v9 neighbor-window partially fixes; not fully resolved |
| `judge_relevance` + `judge_completeness` calibration below trust bar | Borderline human–judge agreement on these dimensions | Flagged; not yet fixed |
| P95 latency ~10.5 s (gate: 6 s) | Streaming masks it perceptually; real backend tail | Deferred |
| No CI on eval | `.github/workflows/eval.yml` not yet wired | Planned |

---

## 8. Stack

| Layer | Choice |
|---|---|
| Corpus | Annie Besant's 1895 Gita, 701 verses, one verse per chunk |
| Embeddings | `all-MiniLM-L6-v2` (384-dim, unit-normalised) |
| Vector store | FAISS `IndexFlatIP` |
| Backend | FastAPI + uvicorn, Docker on Hugging Face Spaces |
| LLM | Anthropic Claude Sonnet 4.6 |
| Frontend | React + Vite + TypeScript, served on GitHub Pages |
| Streaming | Server-Sent Events (`/ask/stream`) |

---

## 9. Release history

| Version | Date | Key change |
|---|---|---|
| v1 | 2026-11-15 | Baseline — 2/7 retrieval, 0 hallucinated citations |
| v3 | 2026-12-09 | Distress support pass 75 % → 100 %; `critical_failures` 2 → 0 |
| v4 | — | Quote-fidelity gate tuned; injection resistance 87.5 % → 100 % |
| v5 | — | Stricter prompt rule → regression; rolled back to v4 |
| v7 | 2026-12-14 | 7-category fallback classifier; crisis tier with 988; best eval run to date |
| v8 | 2026-12-18 | Hybrid BM25 + vector retrieval via RRF |
| v9 | 2026-12-19 | Neighbor-window retrieval; threshold tune attempted + reverted |

Full before/after docs in `docs/v*_vs_v*.md`. Detailed criteria and gate definitions in the [Eval PRD](evals/EVAL_PRD.md).

---

*Translation: Annie Besant, The Bhagavad Gita, 1895 (public domain). Sanskrit via vedicscriptures.github.io.*
