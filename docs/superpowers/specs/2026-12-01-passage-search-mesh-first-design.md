# Passage search: articles first (short design)

- **Status:** approved by the owner 2026-12-01 ("this looks good enough, please go ahead"); section 2b added from the plan probes the same day
- **Owner direction:** "Ok" (2026-12-01) to the MeSH-first redesign of the SQL step of `search_passages`, after the full-scale acceptance failed its gate.
- **Changes:** the candidate step of `episteme_api.search_passages` (migration 0019, `docs/superpowers/specs/2026-11-26-passage-search-design.md` section 6.3 steps 1-3). Everything after the candidates (cross-encoder re-rank, tiers, table weight, output, MCP tool) stays.

## 1. Why

The full-scale acceptance on `episteme` (35.9 M passages, 2026-12-01; `D:/episteme/_runlogs/stage38-passage-accept-prod/`) failed the gate: 5 of 41 questions `not run` (time budget), 4 repeat failures, SQL step median 12.3 s, call max 77 s. On the 308k acceptance set the same code took 1.5 s. Read-only profiling: one 51-operand chunk of "AKI with vancomycin" ran more than 300 s even with the plan on the BM25 index. At this size a Boolean-filtered, BM25-ordered scan of the whole passage table walks very long posting lists for common terms, and the top-k shortcut of pg_textsearch does not apply to our query shape. Scanning the whole collection is the wrong shape at 36 M rows.

## 2. Design (approach chosen by the owner: articles first)

1. **Candidate articles, per confirmed descriptor** (same terms, stated in the notes as today):
   - **MeSH route:** articles whose PubMed record is indexed with the descriptor (or, with `include_narrower`, a descriptor below it) in `episteme.article_mesh` (index `(descriptor_ui, pmid)`), mapped to PMC full-text articles through `articles.pmid`, and to PubMed abstracts directly.
   - **Text route:** the confirmed `tsquery` on the title + abstract full-text GIN indexes (`fts_doc`, the indexes `search_terms` uses), for articles not yet indexed with MeSH.
   - An article qualifies when **every** confirmed descriptor is satisfied by either route (owner decision Q2 a, article-level AND, unchanged in meaning). Each article states its basis (`mesh`, `text`, or both).
2. **Cap:** at most `candidate_articles` qualifying articles per tier (config, default 500), chosen newest first (year, then `article_id`); a full cap gives the note `capped: <n> newest articles of <tier>`. Repeatable.
3. **Passages of those articles only:** read through the primary key `(article_id, ord)`; a passage is a candidate when it matches **any** confirmed descriptor (`to_tsvector('english', text) @@ q_i`, as the article check does today). Abstract tier: the abstract of each qualifying PubMed article (title + abstract), as today.
4. **BM25 score without the big scan:** score each candidate passage with `text <@> to_bm25query(<rank text>, '<index>')`. pg_textsearch scores rows outside an index scan using the index's corpus statistics. The BM25 index is not used to search, only for the statistics. Keep the top `bm25_candidates` per tier by score, ties by `article_id`, `ord`.
5. **Unchanged after that:** the per-tier re-rank of the top 10 at 256 tokens, the table weight, strict tiers, PubMed de-duplication against returned full-text articles, the no-partial-result time budget, the provenance (adds `candidate_articles` and the per-article basis).

## 2a. Feasibility measured on `episteme` (read-only, 2026-12-01)

| Question shape | MeSH candidates (PMC) | Time | Passage scoring (BM25 outside the scan) | Time |
|---|---|---|---|---|
| AKI + vancomycin (two descriptors) | 4 | 1.4 s | 52 passages | 0.3 s |
| Stevens-Johnson syndrome | 38 | 1.3 s | 131 passages | 0.4 s |
| Myocardial infarction (broad; hits the 500 cap) | 500 | 1.8 s | 200 kept | 4.1 s |

The small two-descriptor counts show why the text route is needed as well: only open-access PMC articles with PubMed MeSH indexing are reached by the MeSH route.

## 2b. PubMed side: measured before the plan (read-only, 2026-12-01; `D:/episteme/_runlogs/stage39-meshfirst/`)

The section 2a numbers cover the full-text tier only. On the PubMed abstract tier (40 M records) the plain shape is too slow:

| Step (PubMed) | Myocardial infarction | AKI | Vancomycin |
|---|---|---|---|
| `article_mesh` PMIDs -> `article_body` newest 500 | 63.6 s | 16.6 s | 4.1 s |
| title/abstract GIN match, all years (count) | 296,216 rows, 21.3 s | 104,766, 18.1 s | 38,597, 4.4 s |
| `articles.mesh` GIN (descriptor names), years 2025-2029 | 2,886, 0.5 s | 2,952, 0.5 s | 633, 0.1 s |
| same, years 2020-2024 | 18,604, 3.2 s | 13,574, 2.3 s | 3,254, 0.5 s |
| title/abstract GIN match, years >= 2025, no year index | 15,798, 19.0 s | 8,849, 3.5 s | 2,543, 0.7 s |

About half of the 2025+ PubMed records have no MeSH yet (1% sample: 9,587 of 19,981), so the text route matters most for the newest records.

Consequences for the build (Claude's calls, within section 2):
1. **Abstract tier: year bands, newest first.** The candidates are found band by band (the first band is year >= Y, Y = the current year, so future years are in it; then widths 1, 2, 4, 8, ... years down from Y; the last ranged band is year < its upper bound, so it holds year 0, the loader value for a record without a year; then year IS NULL, which is empty in production), and the walk stops after the band that fills the cap. The result is the same as "newest `candidate_articles` of all qualifying records" (bands are disjoint and walked in year order), but a broad descriptor reads only its recent records.
2. **Abstract tier MeSH route through `articles.mesh`** (the descriptor names of the PubMed record, GIN index, year partitions) instead of `article_mesh` (no year column). The names are the current `mesh_term` names of the descriptor (and of the added narrower ones); NLM updates the headings of existing records when MeSH renames a descriptor, so the current name matches. The full-text tier keeps the `article_mesh` route of section 2 (measured 1.8 s).
3. **New operator index `article_body_pubmed_year_idx`** (btree on `year`, built CONCURRENTLY with `fts_index`), so a band's text match reads only that band's rows (BitmapAnd with the GIN). Without it the abstract text route is not run and the note says `missing index: episteme.article_body_pubmed_year_idx` (no slow fallback). This adds an index; the stored data and the BM25 indexes do not change.
4. **Basis per row:** each row carries `basis`, an object {descriptor UI: `mesh` | `text` | `mesh+text`}; the MCP tool shows it on the article (an added field; nothing else changes in the tool).

## 3. Goals and limits

- **Goal:** every acceptance question under the 30 s reader timeout on `episteme`, with the SQL step in a few seconds; repeat check identical; no `not run` for two-descriptor questions.
- **Limit (stated in the notes):** an article that matches only through its body text, with no MeSH indexing and no title/abstract match, is not found. Every searched result has the note `limit: an article that matches only in its body text is not found` (not a refusal, not a result without a searchable descriptor). This is the cost of not scanning the whole collection. The `bm25_chunks` 64-operand split is no longer needed for searching (no index scan with a Boolean filter); it stays for other callers or is removed by the builder.
- **No change** to the stored data, the BM25 indexes or the MCP tool interface.

## 4. Claude's calls (to check)

1. Both routes (MeSH and title/abstract text), so recent articles without MeSH indexing are still found.
2. Cap of 500 newest qualifying articles per tier before passage scoring. Newest first is repeatable and favours current evidence; the note says when it applied.
3. Scoring candidates with BM25 outside the index scan (statistics from the index) instead of a filtered index scan.

## 5. Acceptance

The same 41-question run on `episteme` (runbook 5.21.7): 0 `not run` and 0 `cancelled`, 41/41 identical on repeat, call time p90 under 60 s, max under 120 s (owner decision 2026-12-02, see below); EXPLAIN of the candidate step shows index use on `article_mesh`, the FTS GIN indexes and the passage primary key, and no sequential scan of `article_passage`.

**Owner decision 2026-12-02 (relaxed gate).** The first gate was p90 under 15 s and max under 30 s. The run of 2026-12-02 on `episteme` (`D:/episteme/_runlogs/stage41-meshfirst-prod/accept2/`) completed 41/41: p50 16.1 s, p90 25.7 s, max 37.6 s; SQL median 9.1 s, re-rank about 7 s per call. 7 questions were `not run` (the 20 s time budget), 1 was `cancelled` (the reader's 30 s `statement_timeout`), and 4 repeat failures were all among those 8. The owner chose "p90 < 30 s, max < 60 s". For passage search only: a search budget of 45 s (limit family `passage_time_budget_ms`, migration 0023) and a database timeout of 60 s (`passage_statement_timeout_s`, set with `SET LOCAL` on the passage search call). The other lookups keep `time_budget_ms` (20 s) and the reader `statement_timeout` (30 s).

**Owner decision 2026-12-02 (accepted service level up to 120 s).** The gate under the 0023 limits (45 s budget, 60 s timeout) ran on `episteme` as accept3: 41/41 completed, 0 cancelled, 2 not_run (both hit the 45 s budget at 45 to 48 s), 1 repeat failure (one of those two), p50 15.5 s, p90 45.1 s, max 50.3 s. Eight questions need 31 to 50 s (SQL 23 to 47 s) on this hardware. The owner said: "Getting slower results is not a crime. Let's accept the current SLAs and proceed. I am okay with a 120 sec delay as well with the current hardware." So the gate is now p90 under 60 s and max under 120 s, with 0 `not run`, 0 `cancelled` and all repeats identical. For passage search only: `passage_time_budget_ms` 110 s and `passage_statement_timeout_s` 120 s. No migration: 0023 keeps its seed of 45000; `api_settings sync` writes 110000.
