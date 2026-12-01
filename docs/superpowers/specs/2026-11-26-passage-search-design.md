# Passage search with context: design

- **Status:** approved by the owner, 2026-11-26 (Q1 b, Q2 a, Q3 on request)
- **Owner direction:** brainstorm of 2026-11-26 (this document records it)
- **Builds on:** `docs/13-graphrag-design.md` sections 6.1 (full-text search) and 6.2 (question to standard terms, migration 0018)
- **Trials behind it:** pg_textsearch BM25 (`D:/episteme/_runlogs/stage34-bm25/`), pg_turbovec (`D:/episteme/_runlogs/stage33-turbovec/`), vector bake-off (`D:/episteme/_bench/vecbench/REPORT.md`)

## 1. Intent

The owner wants a robust, hierarchical search that gives the consumer contextual results. A result is **the passage or passages that answer the question, together with the article that holds them**, so the consumer can read the full context.

Example (layout only, values invented):

```
Q: Does atorvastatin cause muscle damage in older patients?
Terms used: D000069059 Atorvastatin; D009135 Muscular Diseases; query: ...
1. PMID 12345678 | PMC1234567 | J Am Geriatr Soc, 2019 | CC BY | full text
   "Statin myopathy in the elderly ..."
   [Results > Adverse events] "... creatine kinase elevation occurred in 4.1% of patients over 75 ..."  score 0.93
   [Abstract] "... risk was dose-related ..."                                                         score 0.81
   -> whole article: article_passages('pmcid:PMC1234567')
2. PMID 23456789 | abstract only | Drugs Aging, 2021
   [Abstract] "..."
```

## 2. Why, and the rule it must keep

- **Owner rule (2026-11-24, kept):** every search states the standard terms that it used and the exact query text, so it can be repeated exactly. A missed record can be traced to the terms that were searched.
- So **the confirmed MeSH terms decide what is searched**. Models only rank inside that set. No vector search over the whole collection decides what comes back (that was rejected in this brainstorm: results that cannot be explained or repeated are the opposite of the GraphRAG layer).
- This is not a second retrieval engine. It is the step after `translate_question` / `search_confirmed`: from "which articles" to "which passages of them, with context".

## 3. Goals, non-goals, anti-goals

**Goals**

1. A passage store: article → section path → paragraph, for full-text articles, built from the raw JATS XML.
2. BM25 ranking (pg_textsearch) of the passages that match the confirmed `tsquery`.
3. A MedCPT cross-encoder re-rank of the BM25 top candidates against the question.
4. Results grouped by article, full-text articles first, abstract-only articles after them. Each article carries its identifiers, title, journal, year, licence, and a way to read the whole article.
5. Repeatable: the same terms, data release, model revision and settings give the same passages in the same order. Every result states its terms, query text, model and revision.
6. MCPg support for pg_textsearch: feature request devopam/MCPg#382 (filed 2026-11-26). Until it lands, our own SQL functions are the interface.

**Non-goals (this version)**

- Stored passage vectors (approach B). Planned as a later phase **in front of** the BM25 stage, to catch passages that say the same thing in other words (section 10).
- Sources other than PMC full text and PubMed abstracts (section 10).
- Answer generation or summarising. The consumer gets passages, not a written answer.
- Any change to how `translate_question` chooses or confirms terms.

**Anti-goals (a failure even if it works)**

- A passage that appears without a confirmed term in it, or a result whose query cannot be stated.
- Results that change between two identical calls on the same data release.
- Storing the same full text twice (owner rule from the text-duplication decision; see section 6.1).
- A search that blocks the reader for minutes: every step stays inside the time budget, or the call says it did not run.

## 4. Approaches considered

| | Chosen? | Summary | Why |
|---|---|---|---|
| **A. Text match → BM25 → cross-encoder** | **Yes** | Confirmed `tsquery` selects passages; pg_textsearch BM25 keeps the top ~200; MedCPT cross-encoder re-scores them against the question | Keeps the rule; highest accuracy per passage; no new heavy storage; no rented hardware |
| B. Stored passage vectors | Later phase | Encode every paragraph once (~45-60 M vectors, quantized index per the owner's policy of 2026-11-26), score the paragraphs of the articles found | Fast and catches paraphrases, but weeks of CPU or a rented GPU, ~25-90 GB, re-encoding on each new article or model change. The owner wants it later, as the front of A |
| C. Text match only (no model) | No (A's first stage) | Rank passages by term hits | Weakest on meaning |

BM25 implementations considered for A's first stage:

| | Chosen? | Note |
|---|---|---|
| **pg_textsearch 1.6.0** (Tiger Data, PostgreSQL licence) | **Yes** | Filters with standard `tsquery` (`@@`), so the stated query is the query that ran. Supports PG 19 and Windows. Trial on 728,563 abstracts and 30 MeSH queries: 40 ms mean / 124 ms p95 against 247 / 854 ms for GIN + `ts_rank_cd`; identical match sets (11 of 11 queries with ≤ 200 hits); index 331 MB vs 304 MB for GIN |
| BM25 in plain SQL | Fallback | No extension, but we write and maintain the scoring and the statistics table |
| pg_search (ParadeDB) | No | AGPL-3.0; own query language; no PG 19 / Windows build; MCPg supports it today |

## 5. Constraints

- PostgreSQL 19.0 on Windows (EDB binaries), data on `E:\pgdata19`. pgvector 0.8.7. **pg_textsearch 1.6.0 is installed** (built from source with local fixes, see 9.1) and in `shared_preload_libraries` since 2026-11-26. Extension created in `episteme_test` only.
- Laptop: 4 CPU threads, 16 GB RAM, no GPU. One heavy job at a time. Sample-test each step before a full run, with a sample that covers the largest real unit.
- Disk: E: has ~236 GB free until the owner deletes the old cluster `E:\pgdata` (about 800 GB), planned Saturday 2026-11-28. No full passage build before then.
- Project rules: `config.py` is the only `os.environ` reader; endpoint URLs only in `scripts/data/_lib/sources.env`; restartability with `input_key(path, raw_dir)` checkpoint markers and a collision test; audit rows for writes; parameters in config, not code; no piecemeal PRs; SDD execution.
- Licences: the stored licence of each article travels with each passage. MedCPT cross-encoder: NCBI, public domain (US government work), like the two encoders already in docs/02 section 2.8; add its row.

## 6. Design

### 6.1 Passage store

- **Table** `episteme.article_passage`: `article_id` (FK to the article), `source`, `ord` (order in the article), `section_path` (text, for example `Results > Adverse events`; `Abstract` for abstract parts; `Body` when the XML has no section), `kind` (`title`, `abstract`, `paragraph`, `caption`, `table`), `text`, `n_words`, plus the release / input identity columns that the loaders already use (`source_file` = `input_key`).
- **Built from** the raw JATS XML (`D:/episteme/01_raw/pmc/oa_comm/xml`, 935,604 files): keep `<sec>` / `<title>` nesting for the path; one passage per `<p>`; figure and table captions as their own `kind`; tables as plain text, one passage each (capped); `<abstract>` parts by their labelled `<sec>` (Background, Methods, Results, Conclusions) or one passage. Very long paragraphs are split at sentence ends at `passage_max_words` (config); very short ones are merged with the next paragraph of the same section below `passage_min_words`.
- **Why a new extraction:** the stored `pmc` `body_text` lost its structure. `jats.parse_jats_fields` concatenates `itertext()` of `<body>` with no separators, so headings run into text ("IntroductionHuman malaria ...") and paragraph breaks are gone, and it cuts at 500,000 characters.
- **No text stored twice (owner decision needed, section 11 Q1):** the passage table holds the same words as `article_body_pmc.body_text`. A virtual generated column reads only its own row, so the 0014 `text` column cannot assemble text from `article_passage`. And `article_body_pmc_fts_idx` (the `fts_doc` GIN index that `search_terms` and `search_text` use) reads `body_text`. So a single store means more than a null-out: `fts_doc` and the PMC full-text index move to the passages (or `search_terms` / `search_text` read the passage index), the PMC `text` becomes a view or function over the passages, and the corpus materializer and graph readers of `text` are checked and changed. **Decision (owner, 2026-11-26, Q1 b):** keep both copies for now (~30 GB extra). The move to a single store is a separate follow-up design, measured once the passages exist. This PR does not change `body_text`, `fts_doc`, the PMC full-text index or the `text` column.
- **Restart and identity:** keyed by `input_key(path, raw_dir)` per XML file, checkpoint markers as the PMC extractor does, part files in staging then a bulk load, a re-extract of one file replaces its passages only.
- **Estimated size** (to measure on the sample): ~45 M passages, ~30-35 GB text, BM25 index ~10 GB.

### 6.2 Abstract-only articles

- PubMed abstracts are not copied. A BM25 expression index on `article_body_pubmed` over `coalesce(title,'') || ' ' || abstract` serves them (pg_textsearch supports expression indexes). One abstract is one passage, `section_path` `Abstract`.
- A PubMed article that also has PMC passages is shown once, as a full-text article (dedup by PMID ↔ PMCID through the stored ids).
- Estimated index: ~18 GB, build ~3 h (from the trial rate; measure on the sample). Built as an operator step, quiet database.

### 6.3 Query

> **Superseded in part (2026-12-01):** steps 1 to 3 below are replaced by the articles-first step of `docs/superpowers/specs/2026-12-01-passage-search-mesh-first-design.md` (migration 0021).

New SQL function `episteme_api.search_passages(descriptor_uis text[], question text, ...)`, SECURITY DEFINER in the 0015 pattern, under `time_budget_ms`:

1. **Terms → query.** For each confirmed descriptor, the same `tsquery` that `search_terms` builds (OR of `websearch_to_tsquery` of every term). **Decision (owner, 2026-11-26, Q2 a):** the **article** must match every descriptor, in any of its passages or its abstract; its passages are candidates when they match **any** descriptor. The full query text goes into the note `terms used: ...; query: ...`, exactly as today.
   - **Scope (Claude's call):** `search_passages` runs its own query over the whole passage and abstract indexes with the confirmed terms. It does not take the article rows of `search_confirmed` (those are capped by `article_id` order, which would make the passage choice depend on an arbitrary cap). Every result still matches the stated query, so it can be explained and repeated. Caps of this call get their own `capped:` notes.
2. **BM25 stage.** `WHERE text @@ q ORDER BY text <@> to_bm25query(<distinct terms>, <index>) LIMIT bm25_candidates` (config, default 200), on the passage index and the abstract index. The ranking text lists each term once (the trial showed repeated words count extra).
3. **Cross-encoder stage (caller side).** The SQL function returns candidates with their BM25 score. The Python side (`question_mcp`) scores `(question, passage)` pairs with the MedCPT cross-encoder (pinned revision in `config.py`, downloaded once by an operator step, CPU), up to `rerank_max` pairs. **Budgets (Claude's call):** the SQL step keeps `time_budget_ms`; the re-rank has its own `rerank_budget_ms` (config). The re-rank checks the clock before each batch: if the next batch would start after the budget, the call returns the BM25 order for all candidates with the note `not reranked: budget`, never a mix of scored and unscored passages.
4. **Order.** Group by article. Full-text articles first, then abstract-only (strict tiers; owner said "full text articles get higher ranking"). **Full text (Claude's call)** means the article has passages in `article_passage`; a `pmc` article without passages falls to the abstract tier. A PubMed record whose PMID belongs to a full-text article is not shown again. BM25 scores of the two indexes are never compared: they order candidates only inside their own tier. Inside a tier, articles by their best passage score; inside an article, passages by score, at most `passages_per_article` (config, default 3). Ties broken by `article_id`, `ord`.
5. **Provenance.** Each result states: descriptors and query text, data release, BM25 index name, cross-encoder model and revision, the settings used, and the notes (capped, not reranked, missing index).

### 6.4 Hierarchy and full context

- Each passage carries its `section_path`. The consumer sees where in the article the passage sits.
- New lookup `episteme_api.article_passages(article_id)` returns the whole article in order (all passages with paths), so the consumer can read the full context inside the system. Identifiers (PMID, PMCID, DOI) let a client build an outside link; no URLs are stored in code.
- **Narrower descriptors only on request (owner, 2026-11-26, Q3):** a parameter `include_narrower` (default false) adds, for each confirmed descriptor, the descriptors below it in `mesh_tree` (the expansion `literature_by_mesh` already does for a topic) into that descriptor's OR group. The notes list the added descriptors. A cap `narrower_max` (config) bounds the added descriptors; a full cap gives a `capped:` note.

### 6.5 Interface

- `question_mcp` gets a tool `search_passages(confirmation_id, max_articles, ...)`: it uses the terms the person confirmed for that `confirmation_id` (no new confirmation), runs 6.3, and logs one line with status, terms, query, model revision, counts and timings, like `search_confirmed`.
- **Confirmation state (Claude's call):** today the proposals live in memory (`QuestionService._proposals`) and the accepted terms are not kept. `search_confirmed` will store the accepted descriptor set and the MeSH release on the proposal, in memory, in the same process. `search_passages` refuses with status `not_confirmed` when no accepted set exists for the id (never confirmed, or the server restarted), and with `stale_confirmation` when the MeSH release changed (the existing check). No new table: the confirm log line already records the accepted terms for audit.
- The reader MCPg instance can call the SQL function directly (no re-rank there; BM25 order, stated in the result).

### 6.6 Settings (config / `api_settings`)

`passage_min_words`, `passage_max_words`, `bm25_candidates` (200), `rerank_max` (200), `rerank_budget_ms`, `passages_per_article` (3), `max_articles` (20), `narrower_max`, `time_budget_ms` (existing), the cross-encoder model id and revision. pg_textsearch `k1` / `b` stay at their defaults unless the acceptance shows a need.

## 7. Acceptance

- The 41 questions of `tests/reference/data/question_terms_acceptance.json` with their confirmed terms, on a sample (for example 50,000 PMC articles plus the PubMed abstracts of the trial sample), then on the full build.
- Measured and recorded: passages per article, store and index sizes, build times, BM25 and re-rank latency (target: whole call ≤ 10 s warm on this laptop with 200 re-ranked pairs; measure first), share of questions with at least one relevant passage in the top 3 articles (owner spot-check of a printed sheet), and the repeat check (two runs, identical output).
- Plans use the BM25 indexes (EXPLAIN in the runbook).

## 8. Operator steps (local)

pg_textsearch: install files, `shared_preload_libraries` in list form (`ALTER SYSTEM SET shared_preload_libraries = 'pg_stat_statements', 'pg_textsearch'`; a single quoted string breaks the server start), restart, `CREATE EXTENSION` per database. Then: migration on `episteme_test`, passage sample, acceptance on the sample, owner go, full passage build after the old-cluster delete, BM25 indexes, the `body_text` null-out and REPACK (if Q1 = yes), cross-encoder download.

## 9. Ride-along items (same PR; no piecemeal PR)

1. `docs/13` section 6.2: the owner's vector-index policy of 2026-11-26 (quantized index for heavy vector sets, pgvector for small ones), the pg_turbovec trial numbers, and the correction that a TurboQuant-type extension now runs on PG 19 (pg_turbovec 2.16.4 with local patches).
2. Runbook: pg_textsearch build and install on Windows, with the local fixes (9.1).
3. Parked minors from the 2026-11-24 and 2026-11-25 final reviews, as listed in the drift log, chosen by the builder up to a small cap: for example the `test_0016` restore that leaves `search_rank_chars` at 10000, the missing `search_rank_chars` = 2000 assertion in the 0017 apply test, the redundant `DISTINCT` over `v_pmids`, the double space in the `terms used` note, and the 1000-character input cut that can split a word.

### 9.1 Local build fixes (record, report upstream later)

- pg_textsearch 1.6.0: `Makefile.win` of the tag misses 6 source files (`build_merge`, `boolean`, `rls`, `graph_snapshot`, `compaction_job`, `injection`); patch `D:/episteme/_installers/pg_textsearch/makefile-win-objs.patch`. MSVC needs `CL=/std:c17`. The `pg19-amd64` release asset is a Linux `.deb`.
- pg_turbovec: patch and Codeberg issue text in `D:/episteme/_installers/pg_turbovec/2.16.4/upstream/` (owner posts it).

## 10. Later phases

1. **Passage vectors in front of A (approach B).** Encode passages once with the MedCPT article encoder on rented hardware, store them in a quantized index (owner policy), use them to add paraphrased candidates to the BM25 set before the cross-encoder. Needs MCPg support for the chosen quantized extension (MCPg#381 for pg_turbovec).
2. **More sources:** Europe PMC manuscripts (JATS), Bookshelf, preprints, DailyMed and EPAR label sections (they already have sections), OpenAlex abstracts.
3. **Single store of PMC full text** (Q1 follow-up): move `fts_doc` / the PMC full-text index to the passages, replace the PMC `text` by a view or function, rework the corpus and graph readers, then null out `body_text` and REPACK.
4. **Narrower terms by default**, if measurement shows the recall gain is worth the cost.

## 11. Owner decisions (2026-11-26)

1. **Q1:** (b) keep both copies for now; single store in a follow-up design.
2. **Q2:** (a) article-level AND, passage-level ANY.
3. **Q3:** narrower descriptors only on request (`include_narrower`, default false).
4. Claude's calls accepted with the decisions: scope over the whole index (6.3), the full-text definition and strict tiers (6.3 step 4), separate re-rank budget (6.3 step 3), in-memory confirmation state (6.5).

## 12. Left to the builder

Names of internal helpers, the passage split thresholds (measured on the sample), the staging part format, the dedup query between PubMed and PMC, the cross-encoder batching, test fixtures (real JATS excerpts cut from the raw files), and the choice of parked minors within the cap.
