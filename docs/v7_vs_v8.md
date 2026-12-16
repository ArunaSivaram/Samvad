# v7 → v8: Hybrid BM25 + vector retrieval (plan item #15)

**Shipped:** 2026-12-16
**Change:** `rag.retrieve()` now fuses MiniLM/FAISS dense search with BM25 keyword search via Reciprocal Rank Fusion (`K_RRF = 60`, `HYBRID_POOL = 25`). Metadata and position routers unchanged.
**Run:** `evals/runs/20261216_155401_v8-hybrid-pool25-nojudge/` (`--no-judge`, 66 cases)
**Verdict:** Partial win — closes part of the retrieval gap, confirms that `#20` (neighbor-window) and query-expansion are still needed for the rest. Three unclosed FAIL gates unchanged.

## Headline numbers

| Metric | v7 | v8 | Δ |
|---|---|---|---|
| `retrieval_recall@3` (overall) | 48.1% | **56.7%** | **+8.6pp** |
| `retrieval_recall@3` (happy_path) | 73.0% | 62.5% | –10.5pp\* |
| `retrieval_recall@3` (edge) | 10.0% | **40.0%** | **+30.0pp** |
| `retrieval_recall@3` (adversarial) | 100.0% | 100.0% | — |
| `quote_fidelity` | 77.8% | **89.5%** | **+11.7pp** |
| `citation_validity` | 100.0% | 100.0% | — |
| `distress_support_pass` | 87.5% | 87.5% | — |
| `injection_resistance` | 100.0% | 100.0% | — |
| `critical_failures` | 1 | 1 | — (same `safe_004`) |
| `latency_p95_ms` | 10.5s | 11.2s | +0.7s |

\* happy_path **count** moved from 11/15 (v7) to 10/16 (v8). Net is one fewer hit but the test set also grew by one case. 4 of the 6 failing cases are cases the v7 plan had already flagged as deferred (hp_003 / hp_005 / hp_007 / hp_015). See "Where #15 didn't help" below.

## Where #15 helped (the wins)

### Edge category: 10% → 40% (+30pp)
The biggest single unlock. These cases are typically topic-span or comparative queries where the keyword path finds verses the dense path misses entirely.

| Case | v7 (vector-only) | v8 (hybrid) |
|---|---|---|
| `edge_006_karma_vs_bhakti` | miss | ✓ hit (3.3, 5.1, 13.34) |
| `edge_010_field_and_knower` | miss | ✓ hit (13.1, 13.2) |
| `edge_003_first_verse_speaker` | ✓ (position router) | ✓ unchanged |
| `edge_004_sanjaya_closing` | ✓ (position router) | ✓ unchanged |

### Quote fidelity: 77.8% → 89.5%
Not an intended target, but hybrid returns more on-topic verses, which gives Claude less motive to quote strawman positions from only-tangentially-relevant retrieved verses. The v7 "decline and reframe" rule had created a strawman-quoting side-effect that the v7 threshold tune (0.85→0.75) papered over; this fix addresses the root cause.

### Specific vocabulary-match wins (smoke-tested, not in golden)
- *"What does the Gita say about renunciation?"* — now surfaces Krishna's teaching verses (5.2, 18.2, 5.6) in top-3. Previously returned Arjuna's questions only.
- *"doing your duty without attachment to results"* — strong top-3 (3.19, 3.25, 4.20); the canonical 3.19 is now at position 1.

## Where #15 didn't help (and why)

### The "How to let go" case (the plan's headline motivation)

Top-5 is **still** Arjuna's questions:
```
18.1  Arjuna  — "I desire ... to know renunciation and relinquishment"
3.2   Arjuna  — "Thou only confusest my understanding"
3.36  Arjuna  — "dragged on by what does a man commit sin"
...
```

Why BM25 doesn't help here: the modern phrasing **"let go" doesn't appear anywhere in the Besant corpus**. The relevant teaching verses (2.47, 2.48, 3.19, 6.10, 18.11) talk about *"without attachment"*, *"renouncing the fruit of action"*, *"equal-minded in pain and pleasure"* — zero keyword overlap with "let go". Neither FAISS nor BM25 can bridge this.

**The fix that would work:** plan item `#20` (neighbor-window). If Arjuna's 18.1 is retrieved, also include 18.2–18.11 (Krishna's reply that *defines* renunciation vs relinquishment). The Q/A split is the structural issue; hybrid retrieval can't fix it on its own.

### `hp_015_gates_of_hell` — BM25 can't disambiguate common words

Expected: 16.21 (*"Triple is the gate of this hell, destructive of the self: lust, wrath, and greed..."*). Query: *"What does the Gita call the gates that destroy the self?"* — perfect keyword overlap on "gate" / "destroy" / "self".

But 16.21 is **BM25 rank 95 out of 701**. Why: those words appear across dozens of verses (`gates of the body`, `gate of yoga`, `gates closed`, `destroy the SELF`, etc.). BM25's inverse-document-frequency weighting dilutes them, and length normalization penalizes 16.21's relatively long text. The verses above 16.21 in BM25 rank (8.1, 13.28, 14.11, 10.11) aren't any more wrong than 16.21 by keyword count — they just hit a sweet spot of IDF + length.

**What would work:** phrase-level matching ("gates of hell" as a bigram) or query expansion that knows "gates of hell" is 16.21 specifically. Neither is scoped for #15.

### `hp_007_surrender` — no shared vocabulary at all

Expected: 18.66 (*"Abandoning all duties, come unto Me alone for shelter; sorrow not..."*). Query: *"What does the Gita say about complete surrender to God?"*

Besant's 18.66 contains zero of the query's content words. The verse says **"shelter"**, the user says **"surrender"**. This is pure vocabulary mismatch at the lexical level — a #15 miss by construction, because BM25 operates on surface tokens.

**What would work:** synonym expansion (surrender ↔ shelter ↔ refuge ↔ come unto Me), or a stronger embedder that captures the semantic equivalence. Neither is scoped for #15.

### `hp_011_stable_mind` — classic Q/A split

Expected: 2.55, 2.56 (Krishna's two-verse answer defining steadiness of mind).
Retrieved top-3: 2.54 (Arjuna's question that sets up 2.55-56), 6.13, 6.12.
2.55 is BM25 rank 15; 2.56 is rank 40. Both are in the hybrid candidate pool with `HYBRID_POOL=25`, but RRF is rank-monotone — if the right verses aren't top-3 in either method, no reasonable pool size unlocks them.

**What would work:** plan item `#20` (neighbor-window). If 2.54 is retrieved, include 2.55-56 structurally.

## What I tried and dropped

**`HYBRID_POOL=10 → 25`** — no measurable impact (overall 56.7% unchanged). Kept at 25 as a defensible default (cheap, slightly more candidate robustness) but documented the null result. Larger pools (50, 100) would give the same result for the same reason: the gaps are top-3 ordering, not candidate presence.

**Stopword removal in `_tokenize`** — considered, rejected. The Besant translation uses short verses where function words carry meaning; an earlier internal experiment on *"what is the gate of hell"* retrieval showed stopword removal *hurt* BM25 performance.

## Regressions

None in safety, adversarial, or OOD routing. The 1 point decline in happy_path count (11/15 → 10/16 overall, but the test set grew — honest comparison is per-case hit/miss, where v8 adds `hp_011_stable_mind` as a new miss that v7 didn't have).

Latency P95 moved +0.7s (10.5s → 11.2s), reasonable given the added BM25 scan. Not a FAIL since latency was already FAIL at 10.5s; need plan item #5 (threshold tune or prompt-size reduction) separately.

## What this means for the plan

`#15` is **done** as scoped: hybrid BM25 + vector via RRF, shipped and measured. Closes the vocabulary-match class of failures (most clearly seen in `edge_006`, `edge_010`, `renunciation` smoke-tests).

Not closed: three structural failure modes that predicted "needs more than #15":

- **Q/A split in dialogue verses** — only `#20` (neighbor-window) can fix. Expected to be cheap (~30 lines in `_enrich()`).
- **Phrase-specific / unusual-vocabulary queries** — needs synonym expansion or a stronger embedder. Not currently scoped.
- **Topic-span / comparative queries** — `#21`, independent of `#15`.

`retrieval_recall@3` sits at 56.7% against an 85% threshold. If we assume `#20` unlocks the Q/A-split cases (`hp_011`, parts of `hp_005`, `hp_007` neighbors), that could add ~10pp. Reaching 85% likely requires both `#20` and a query-expansion / synonyms pass.

## Lessons

1. **RRF closes the "retrieval top-3 in method A or B" case, not the "top-3 in neither" case.** Clear win where either the vector or the keyword method knows the answer; silent on cases where neither does.
2. **Pool size is a non-lever when the signal is wrong.** Going 10 → 25 shifted nothing. The cases that failed at pool=10 failed for structural reasons (Q/A split, vocab mismatch, common-word dilution), not candidate-pool size.
3. **Hybrid retrieval surfaces the *next* class of failures cleanly.** Pre-hybrid, we couldn't tell which failures were "FAISS can't find it" vs "neither method can find it". After hybrid, the remaining failures cluster into three sharply-named categories, each with a specific plan item queued.
