# Passage Search with Context Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Return the passages that answer a confirmed MeSH-term question, with the article that holds each passage, ranked by BM25 (pg_textsearch) and the MedCPT cross-encoder, full-text articles first.

**Architecture:** A new passage table (`episteme.article_passage`), filled from the raw PMC JATS XML by a restartable `pmc passages` stage. Migration 0019 adds the table and two SQL lookups: `search_passages` (confirmed terms → BM25 candidates over passages and PubMed abstracts) and `article_passages` (the whole article in order). `question_mcp` gains a `search_passages` tool that re-ranks the candidates with the MedCPT cross-encoder inside its own budget and groups them by article.

**Tech Stack:** PostgreSQL 19.0 + pg_textsearch 1.6.0 (`USING bm25`, `<@>`, `to_bm25query`), pgvector 0.8.7 (existing), Python 3, psycopg 3, transformers + torch (CPU), MCP Python SDK (existing `question_mcp`).

**Spec:** `docs/superpowers/specs/2026-11-26-passage-search-design.md` (owner-approved 2026-11-26: Q1 b, Q2 a, Q3 on request).

## Global Constraints

- Server: PostgreSQL 19.x only; local DB commands use `PGDATABASE=episteme_test` and first confirm `select current_setting('server_version')` is `19.x`. Implementers have **no database**: write `pg`-marked tests; the controller runs them.
- pg_textsearch must be in `shared_preload_libraries`; migration 0019 **stops** with `0019 needs the pg_textsearch extension` when the extension is absent (same pattern as 0018 for `vector`). The extension is created by an operator as superuser (`extensions.sql`).
- BM25 index option: `WITH (text_config='english')`. Every SQL function that filters with `@@` through a BM25 index sets `default_text_search_config = 'pg_catalog.english'` as a function attribute (pg_textsearch rejects a Boolean index scan when it does not match).
- The BM25 ranking text lists each distinct term once (repeated words inflate the score).
- No text stored twice beyond the passage table: this PR does **not** change `body_text`, `fts_doc`, the PMC full-text GIN index or the `text` column (owner Q1 b).
- Descriptor logic (owner Q2 a): an article qualifies when **every** confirmed descriptor matches somewhere in it (any passage, or its abstract); its passages are candidates when they match **any** descriptor.
- Narrower descriptors only when `include_narrower = true` (owner Q3), from `mesh_tree`, capped by `narrower_max`.
- Tiers are strict: full-text articles (articles with rows in `article_passage`) first, then abstract-only. BM25 scores of the two indexes are never compared. A PubMed record whose PMID belongs to a full-text article in the result is not shown again.
- Never a partial result: a SQL step that would start after `time_budget_ms` returns no rows and a `not run:` note; a re-rank that would start a batch after `rerank_budget_ms` returns the BM25 order for all candidates with the note `not reranked: budget`.
- Repeatable: ties are broken by `article_id`, then `ord`. Every result states descriptors, query text, data release, index names, cross-encoder model and revision, the settings used, and the notes.
- `src/episteme/config.py` is the only `os.environ` reader; parameters live in config (env overrides follow the existing `EPISTEME_*` patterns), not in code constants.
- Restartability: every extract unit keys its checkpoint marker and stored `source_file` on `input_key(path, raw_dir)`, with a collision test. Writes carry audit rows in the same transaction as the change (project audit pattern).
- No new endpoint URLs outside `scripts/data/_lib/sources.env`; the check `grep -REn 'ftp\.|s3://|https?://' scripts/data/ | grep -v _lib/sources.env | grep -vE ':[0-9]+:\s*#'` stays empty.
- Cross-encoder: `ncbi/MedCPT-Cross-Encoder`, revision `71caf65d4927987813984f54c284405a13fcca49`, CPU, loaded from the local Hugging Face cache only; only `download_models` downloads.
- Defaults (config): `passage_min_words` 20, `passage_max_words` 300, `bm25_candidates` 200, `passage_scan` 2000, `rerank_max` 200, `rerank_budget_ms` 8000, `passages_per_article` 3, `max_articles` 20, `narrower_max` 50.
- Git: explicit `git add` paths; never `--no-verify`; `ruff format` and `ruff check` on changed Python before each commit; subagents never run `uv add` / `uv sync`. Worktree tests need `PYTHONPATH=$PWD/src`.
- Commit messages end with:
  ```
  Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
  Claude-Session: https://claude.ai/code/session_01XrLEbkf9BAxrqFTBfcU48z
  ```

## Review Focus

1. A JATS file whose `<body>` has no `<sec>` (or no `<body>` at all, abstract only): passages get `section_path` `Body` / `Abstract`; a file with neither gives zero passages and no error (Task 2 tests `test_body_without_sections`, `test_no_body_no_abstract`).
2. A confirmed descriptor whose every term parses to an empty `tsquery` (stop words only): the call returns a note naming that descriptor and searches with the rest; when none is left it returns no rows and the note (Task 3 test `test_search_passages_empty_tsquery_descriptor`).
3. The re-rank budget runs out after some batches: the whole result falls back to BM25 order with `not reranked: budget`, never a mix (Task 6 test `test_rerank_budget_falls_back_whole`).
4. An article that is both a PMC full-text article and a PubMed abstract hit: it appears once, in the full-text tier (Task 3 test `test_search_passages_pubmed_dedup`).
5. `search_passages` with a `confirmation_id` that was never confirmed, or after a server restart: status `not_confirmed`, no database call (Task 6 test `test_search_passages_not_confirmed`).

---

### Task 1: Cross-encoder scorer and settings

**Files:**
- Modify: `src/episteme/config.py` (MedCPT block near line 163; settings dataclass near line 677; loader near line 963)
- Create: `src/episteme/reference/medcpt_rerank.py`
- Modify: `src/episteme/reference/medcpt.py` (`download_models`, `main`: accept `--model cross`)
- Modify: `docs/02-data-sources.md` section 2.8 (add the cross-encoder row next to the two MedCPT encoder rows; licence as stated in the model's `LICENSE` file — read it from the downloaded cache in the controller's local step and quote its class, expected public domain, US government work)
- Test: `tests/reference/test_medcpt_rerank.py`, `tests/test_config.py`

**Interfaces:**
- Produces: `config.MEDCPT_CROSS_MODEL = "ncbi/MedCPT-Cross-Encoder"`, `config.MEDCPT_CROSS_REVISION = "71caf65d4927987813984f54c284405a13fcca49"`; settings fields `passage_min_words`, `passage_max_words`, `rerank_max`, `rerank_budget_ms` (env `EPISTEME_PASSAGE_MIN_WORDS`, `EPISTEME_PASSAGE_MAX_WORDS`, `EPISTEME_RERANK_MAX`, `EPISTEME_RERANK_BUDGET_MS`, positive ints, defaults from Global Constraints).
- Produces: `class CrossEncoderScorer` with `@classmethod load(cls) -> CrossEncoderScorer`, `score(question: str, passages: list[str]) -> list[float]` (same order as `passages`, max length 512 tokens per pair, truncation of the passage only), `score_batches(question, passages, deadline: float, clock=time.monotonic) -> list[float] | None` (returns `None` when a batch would start after `deadline`; batch size `settings.medcpt_batch`), attributes `model: str`, `revision: str`.

- [ ] **Step 1: Write failing tests** in `tests/reference/test_medcpt_rerank.py` with a fake tokenizer/model injected through the constructor (`CrossEncoderScorer(tokenizer, model, model_id, revision)`):
  - `test_score_keeps_order`: scores come back in input order, one per passage.
  - `test_score_batches_none_when_deadline_passes`: with a fake clock that passes the deadline after the first batch, the result is `None`.
  - `test_score_batches_all_when_in_time`: equals `score(...)`.
  - `test_empty_passages`: `[]` in, `[]` out, model not called.
  - `@pytest.mark.slow test_real_model_ranks_relevant_first`: question "atorvastatin muscle damage"; passage about statin myopathy scores above a passage about malaria.
  - In `tests/test_config.py`: defaults and env overrides of the four new settings; a non-positive value raises `ConfigError`.
- [ ] **Step 2: Run** `PYTHONPATH=$PWD/src pytest tests/reference/test_medcpt_rerank.py tests/test_config.py -m "not slow" -q` — expect failures (module/attributes missing).
- [ ] **Step 3: Implement** `medcpt_rerank.py` (AutoTokenizer + AutoModelForSequenceClassification, `local_files_only=True` at the pinned revision, `torch.set_num_threads(settings.medcpt_threads)`, logits of the single output as the score) and the config entries; extend `download_models` to fetch the cross-encoder for `--model cross`.
- [ ] **Step 4: Run** the same command — PASS.
- [ ] **Step 5: Commit** `feat(reference): MedCPT cross-encoder scorer and passage settings`.

### Task 2: JATS passage parser

**Files:**
- Create: `src/episteme/data/pmc/passages.py`
- Test: `tests/data/test_pmc_passages.py`, fixtures `tests/data/fixtures/jats_passages/*.xml` (cut from real files under `D:/episteme/01_raw/pmc/oa_comm/xml` by the controller if the implementer has no access; minimum 4: nested sections, labelled abstract, figure + table captions, body without `<sec>`)

**Interfaces:**
- Produces: `@dataclass(frozen=True) class Passage: ord: int; section_path: str; kind: str; text: str; n_words: int` with `kind` in `{"title", "abstract", "paragraph", "caption", "table"}`.
- Produces: `parse_jats_passages(xml_path: Path, *, min_words: int, max_words: int) -> list[Passage]`.

Rules (spec 6.1): `ord` from 0 in document order; title first (`kind` `title`, path `Title`); abstract parts by labelled `<sec>` (`Abstract > Results`) else one passage `Abstract`; body `<sec>` nesting gives `A > B` from `<title>` texts; text outside any `<sec>` gets `Body`; one passage per `<p>`; `<fig>`/`<table-wrap>` captions as `caption`, table text (cells joined by ` | `, rows by `; `) as `table`, capped at `max_words`; whitespace normalised to single spaces; a paragraph over `max_words` is split at sentence ends (`. ` followed by an upper-case letter or digit) into pieces of at most `max_words`; a paragraph under `min_words` merges into the next paragraph of the same section (the last short one merges into the previous one). Back matter (`<back>`, references) is not passed. A parse error returns `[]` and the caller records the file as failed.

- [ ] **Step 1: Write failing tests**: `test_nested_section_paths`, `test_labelled_abstract_parts`, `test_captions_and_tables`, `test_body_without_sections` (path `Body`), `test_no_body_no_abstract` (title only), `test_long_paragraph_split_at_sentences` (every piece ≤ `max_words`, joined text equals the original modulo whitespace), `test_short_paragraph_merged`, `test_ord_is_dense_and_ordered`, `test_back_matter_excluded`, `test_malformed_xml_returns_empty`, `test_headings_not_glued` (no passage text starts with a section title run into the next word, e.g. the fixture's `Introduction` heading is in `section_path`, not in `text`).
- [ ] **Step 2: Run** `PYTHONPATH=$PWD/src pytest tests/data/test_pmc_passages.py -q` — FAIL.
- [ ] **Step 3: Implement** `parse_jats_passages` with `xml.etree.ElementTree` and the helpers of `episteme/data/jats.py` (`local_name`).
- [ ] **Step 4: Run** — PASS.
- [ ] **Step 5: Commit** `feat(pmc): JATS passage parser with section paths`.

### Task 3: Migration 0019 — passage table and lookups

**Files:**
- Create: `src/episteme/data/db/migrations/0019_passages.sql`
- Modify: `src/episteme/data/db/schema.sql`, `src/episteme/data/db/extensions.sql` (add `pg_textsearch`), `src/episteme/data/db/grants/0015_api_tables.sql` (API owner role: SELECT on `episteme.article_passage`), `src/episteme/ops/gate_migrations.py` (0019 objects), `src/episteme/config.py` (`API_RESULT_LIMITS` families below)
- Test: `tests/data/test_migration_0019.py` (pg + one non-pg text test), `tests/reference/test_api_passages.py` (pg)

**Interfaces:**
- Consumes: `episteme_api_internal.limit_for(family)`, the 0018 helpers that build one `tsquery` per descriptor (reuse the same internal function `search_terms` uses; refactor it out into `episteme_api_internal.descriptor_tsquery(descriptor_ui text) RETURNS tsquery` if it is inline, and make `search_terms` call it — no behaviour change, its tests stay green), `episteme.mesh_tree` for narrower descriptors.
- Produces table `episteme.article_passage (article_id text NOT NULL, source text NOT NULL, ord int NOT NULL, section_path text NOT NULL, kind text NOT NULL CHECK (kind IN ('title','abstract','paragraph','caption','table')), text text NOT NULL, n_words int NOT NULL, source_file text NOT NULL, loaded_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (article_id, ord))` plus btree index on `source_file`. The BM25 indexes are **not** in the migration (Task 5).
- Produces `episteme_api_internal.abstract_doc(title text, abstract text) RETURNS text IMMUTABLE` = `coalesce(title,'') || ' ' || coalesce(abstract,'')`; the abstract BM25 index and the query both use it.
- Produces `episteme_api.search_passages(p_descriptor_uis text[], p_include_narrower boolean DEFAULT false) RETURNS jsonb` in the 0015 envelope (`rows`, `notes`, `provenance`), SECURITY DEFINER, `search_path pg_catalog, pg_temp`, attribute `default_text_search_config = 'pg_catalog.english'`. Row fields: `tier` (`full_text`|`abstract`), `article_id`, `pmid`, `pmcid`, `doi`, `title`, `journal`, `year`, `license`, `ord`, `section_path`, `kind`, `text`, `bm25_score` (positive, = `-(text <@> q)`), `matched_descriptors` (text[]). Provenance: `descriptors`, `added_narrower`, `query` (the ANY tsquery text), `rank_text`, `indexes`, `settings` (the limits used).
- Produces `episteme_api.article_passages(p_article_id text) RETURNS jsonb` (all passages in `ord` order with paths, plus the article's identifiers and licence; a missing article gives a note).
- Produces result-limit families (config `API_RESULT_LIMITS`, `(default, max)`): `bm25_candidates` (200, 1000), `passage_scan` (2000, 10000), `passages_per_article` (3, 10), `max_articles` (20, 100), `narrower_max` (50, 200).

`search_passages` algorithm (spec 6.3, decisions Q2 a / Q3):
1. At most 20 descriptors (as `search_terms`); unknown UIs give a note. `q_i` = `descriptor_tsquery(ui)`, OR-extended with the narrower descriptors' `descriptor_tsquery` when `p_include_narrower` (at most `narrower_max` added in total; a full cap gives `capped: narrower ...`). A descriptor with an empty `q_i` gives the note `no searchable terms: <UI>` and is dropped; none left → no rows.
2. `q_any` = OR of all `q_i`; `rank_text` = distinct lower-cased words of all terms used, space-joined.
3. Full-text tier: `SELECT ... FROM article_passage WHERE text @@ q_any ORDER BY text <@> to_bm25query(rank_text, 'episteme.article_passage_bm25_idx'), article_id, ord LIMIT passage_scan`; keep rows whose article satisfies every `q_i` in some passage (EXISTS on `article_passage` by `article_id` with `text @@ q_i`); keep the first `bm25_candidates`. A full scan set gives `capped: first <n> passages by BM25`.
4. Abstract tier: same on `article_body_pubmed` with `abstract_doc(title, abstract)` and index `episteme.article_body_pubmed_abstract_bm25_idx`, requiring every `q_i` in the same abstract, excluding PMIDs whose PMC article has passages (join through `episteme.articles` `pmid`/`pmcid`).
5. A missing BM25 index gives the note `missing index: <name>` and that tier is empty (no sequential scan of 40 M rows).
6. Deadline `statement_timestamp() + time_budget_ms` checked before each step; a step that would start late → no rows, note `not run: time budget; search with fewer terms`.

- [ ] **Step 1: Write failing tests.** Non-pg: `test_0019_text_uses_abstract_doc_in_query` (the migration text calls `abstract_doc(` in `search_passages`), `test_0019_sets_text_search_config`. pg (`tests/reference/test_api_passages.py`, fixture builds a few `article_passage` rows, a `pubmed` row and both BM25 indexes in `episteme_test`): `test_search_passages_article_level_and` (an article with descriptor A in one paragraph and B in another is returned; an article with only A is not), `test_search_passages_passage_any` (its returned passages include the A-only paragraph), `test_search_passages_tiers_full_text_first`, `test_search_passages_pubmed_dedup`, `test_search_passages_empty_tsquery_descriptor`, `test_search_passages_include_narrower_adds_child` (and the note lists it), `test_search_passages_missing_index_note`, `test_search_passages_repeatable` (two calls, identical jsonb), `test_search_passages_rank_text_distinct`, `test_article_passages_in_order`, `test_search_terms_unchanged_after_refactor` (existing 0018 tests still pass), `test_reader_can_call_search_passages` (as `episteme_api_reader`).
- [ ] **Step 2: Run** non-pg tests — FAIL. (Controller runs pg tests after Step 4 on `episteme_test`.)
- [ ] **Step 3: Implement** the migration (idempotent, one transaction, stop message when `pg_textsearch` is absent), schema, grants, limits, gate objects.
- [ ] **Step 4: Run** `PYTHONPATH=$PWD/src pytest tests/data/test_migration_0019.py tests/reference/test_api_passages.py -m "not pg" -q` — PASS; controller: `-m pg` on `episteme_test` after applying 0019.
- [ ] **Step 5: Commit** `feat(db): 0019 passage table, search_passages and article_passages`.

### Task 4: `pmc passages` stage (extract + load)

**Files:**
- Create: `src/episteme/data/pmc/load_passages.py`, `scripts/data/pmc/passages_pmc.sh`
- Modify: `scripts/data/run_pipeline.sh` (stage word `passages`, wired for `pmc` only, heavy, same pattern as `embed` for `mesh`: usage line, allowed stages, wrapper lookup, `run_stage`), `docs/10-data-sources-runbook.md` (stage table)
- Test: `tests/data/test_pmc_load_passages.py` (non-pg + pg), `tests/data/test_run_pipeline_passages.py` (dry-run wiring)

**Interfaces:**
- Consumes: `parse_jats_passages` (Task 2), `input_key(path, raw_dir)`, the PMC bucket selection of `extract_pmc.py` (`buckets.py`, `_select_buckets`) so passages are processed per bucket, checkpoint markers (`checkpoint_markers.py`), the audit helpers used by the loaders, `stage_guard` / stop handling as `extract_pmc` uses them, settings `passage_min_words` / `passage_max_words`.
- Produces: `python -m episteme.data.pmc.load_passages [--raw-dir PATH] [--max-files N] [--sample] [--report]`; per bucket: parse every XML file, map its PMCID to the stored `article_id` (`pmcid:PMC…`, skip and count files with no loaded article), then in one transaction per bucket `DELETE FROM article_passage WHERE source_file = ANY(<input_keys>)`, COPY the rows, write the audit row, write the bucket marker. A re-run skips buckets with a marker whose input fingerprint matches; a changed file re-does its bucket.

- [ ] **Step 1: Write failing tests**: non-pg `test_source_file_is_input_key`, `test_input_key_collision` (two files with the same name in different sub-folders get different keys), `test_marker_skip_and_redo_on_change`, `test_unknown_pmcid_counted_not_loaded`, `test_failed_xml_recorded` (malformed file is listed in the failed inputs, others load); pg `test_reload_replaces_only_its_files`, `test_audit_row_in_same_transaction`; wiring `test_run_pipeline_passages_dry_run` (`run_pipeline.sh pmc passages --dry-run` resolves the wrapper; `mesh passages` exits 3).
- [ ] **Step 2: Run** non-pg tests — FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** non-pg tests — PASS; controller runs pg tests and a `--max-files 200` sample on `episteme_test`.
- [ ] **Step 5: Commit** `feat(pmc): passages stage — restartable JATS passage load`.

### Task 5: BM25 index tool

**Files:**
- Create: `src/episteme/data/db/bm25_index.py`
- Test: `tests/data/test_bm25_index.py`

**Interfaces:**
- Produces: `python -m episteme.data.db.bm25_index build --target {passages,pubmed_abstracts} [--yes] [--force] [--data-dir PATH]` and `status`. Index names and expressions: `episteme.article_passage_bm25_idx` = `USING bm25 (text) WITH (text_config='english')`; `episteme.article_body_pubmed_abstract_bm25_idx` = `USING bm25 ((episteme_api_internal.abstract_doc(title, abstract))) WITH (text_config='english')` on `episteme.article_body_pubmed`. Same checks as `fts_index.py`: PostgreSQL 19 only, extension present, free space ≥ 2× the table size, no other non-idle statements unless `--force`, plan printed without `--yes`; `maintenance_work_mem` from config (`EPISTEME_BM25_MAINTENANCE_WORK_MEM`, default `1GB`). Whether `CONCURRENTLY` is supported is checked by the controller in the pg test; if not, the tool builds without it and the runbook says the database must be quiet.

- [ ] **Step 1: Write failing tests**: non-pg `test_index_sql_matches_query_expression` (the abstract index expression text equals the one in the 0019 migration's `search_passages`), `test_refuses_non_19`, `test_free_space_check`, `test_plan_only_without_yes`; pg `test_build_and_status_on_small_table`.
- [ ] **Step 2–4:** run — FAIL, implement, run — PASS (pg by the controller).
- [ ] **Step 5: Commit** `feat(db): BM25 index builder for passages and PubMed abstracts`.

### Task 6: `question_mcp` `search_passages` tool

**Files:**
- Modify: `src/episteme/reference/question_mcp.py` (`QuestionDB` protocol + `ReaderDB.search_passages`, `QuestionService`, `build_server`)
- Create: `src/episteme/reference/passage_results.py` (pure ordering)
- Test: `tests/reference/test_question_mcp.py`, `tests/reference/test_passage_results.py`

**Interfaces:**
- Consumes: `episteme_api.search_passages` (Task 3), `CrossEncoderScorer` (Task 1).
- Produces: `order_results(rows: list[dict], scores: list[float] | None, *, passages_per_article: int, max_articles: int) -> list[dict]` — groups by `article_id`; tier `full_text` before `abstract`; inside a tier articles by best passage score (cross-encoder score when `scores` is given, else `bm25_score`), then `article_id`; passages by score, then `ord`; at most `passages_per_article` per article and `max_articles` articles. Each article dict: identifiers, `title`, `journal`, `year`, `license`, `tier`, `passages` (list of `section_path`, `kind`, `text`, `ord`, `score`, `bm25_score`), `read_more` = `{"lookup": "article_passages", "article_id": ...}`.
- Produces: `QuestionService.complete(...)` stores the accepted descriptor UIs and the MeSH release on the confirmation (in memory). `QuestionService.search_passages(confirmation_id: str, include_narrower: bool = False, max_articles: int | None = None) -> dict` with status `searched` | `not_confirmed` | `stale_confirmation` | `not_run`; result `{status, articles, provenance}` where provenance adds `reranked` (bool), `rerank_model`, `rerank_revision`, `notes`. Log line as `search_confirmed` (`_log`, `via: "search_passages"`).
- Produces MCP tool `search_passages(confirmation_id, include_narrower=False, max_articles=None)`; the server instructions mention it after `search_confirmed`.

- [ ] **Step 1: Write failing tests**: `test_order_results_tiers`, `test_order_results_caps`, `test_order_results_tie_breaks`, `test_order_results_bm25_when_no_scores`; service with fake DB and fake scorer: `test_search_passages_not_confirmed`, `test_search_passages_uses_accepted_terms_only`, `test_search_passages_stale_confirmation`, `test_rerank_budget_falls_back_whole`, `test_rerank_max_caps_pairs` (only the first `rerank_max` candidates by BM25 are scored; the rest keep BM25 order after them within their tier), `test_search_passages_log_line`, `test_sql_not_run_note_gives_not_run`.
- [ ] **Step 2–4:** run `PYTHONPATH=$PWD/src pytest tests/reference/test_passage_results.py tests/reference/test_question_mcp.py -q` — FAIL, implement, PASS.
- [ ] **Step 5: Commit** `feat(reference): search_passages tool — BM25 candidates re-ranked by MedCPT cross-encoder`.

### Task 7: Acceptance runner

**Files:**
- Create: `src/episteme/bench/passage_acceptance.py`
- Test: `tests/bench/test_passage_acceptance.py`

**Interfaces:**
- Consumes: `tests/reference/data/question_terms_acceptance.json` (41 questions), `QuestionService` with the real reader DB, scorer.
- Produces: `python -m episteme.bench.passage_acceptance --out DIR [--limit N]`: for each question, takes its `expected` descriptor UIs as the confirmed terms (the file's fields: `question`, `kind`, `expected`, `expected_names`), runs the service path that `search_passages` uses with the question text for the re-rank, `search_passages` twice, writes `sheet.md` (question, terms, top 3 articles with their top passage and section path, for the owner's spot-check), `results.json` (latencies of the SQL step and the re-rank, counts, `reranked`), and `repeat_ok` per question (both runs identical). Prints a summary line.

- [ ] **Step 1: Write failing tests** with a fake service: `test_sheet_lists_top3_with_paths`, `test_repeat_check_flags_difference`, `test_latency_fields_present`.
- [ ] **Step 2–4:** FAIL, implement, PASS.
- [ ] **Step 5: Commit** `feat(bench): passage search acceptance sheet and repeat check`.

### Task 8: Documentation and ride-along items

**Files:**
- Modify: `docs/13-graphrag-design.md` (new section 6.3 "Passage search with context (as built)"; section 6.2: the owner's vector-index policy of 2026-11-26 — quantized index for heavy vector sets, pgvector HNSW for small ones — the pg_turbovec trial numbers from `D:/episteme/_runlogs/stage33-turbovec/results.json`, and the correction that a TurboQuant-type extension now runs on PG 19 with local patches; section 12 later phases: passage vectors in front of BM25, single store of PMC text, narrower terms by default; document-control row)
- Modify: `docs/10-data-sources-runbook.md` (new section 5.21: pg_textsearch build on Windows — `CL=/std:c17`, the 6 missing objects in the tagged `Makefile.win`, the `.deb` asset; install without overwrite; `ALTER SYSTEM SET shared_preload_libraries = 'pg_stat_statements', 'pg_textsearch'` in list form with the warning; restart; `CREATE EXTENSION` per database; migration 0019; the passages sample then full run after the old-cluster delete; BM25 index builds with sizes and times; cross-encoder download; acceptance; migration table row for 0019)
- Modify: `docs/project-incubation-baseline.md` (drift-log entry 2026-11-26: brainstorm decisions, both trials with numbers, MCPg#381 and #382, the E:\pgdata note)
- Modify: the parked minors (spec 9.3), up to 5, each with its own test where it changes behaviour: `tests/data/test_migration_0016.py` restore of `search_rank_chars`; 0017 apply test asserts `search_rank_chars` = 2000; the redundant `DISTINCT` over `v_pmids` (in 0019 only if it touches that function — otherwise leave and record); the double space in the `terms used` note; the 1000-character cut that can split a word.

- [ ] **Step 1:** write the docs; for each code minor, a failing test first, then the fix.
- [ ] **Step 2:** run `PYTHONPATH=$PWD/src pytest -m "not pg" -q` — PASS; the URL check of Global Constraints is empty.
- [ ] **Step 3: Commit** `docs: passage search, vector-index policy, pg_textsearch runbook; parked minors`.
