# Passage search, articles first — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the whole-collection BM25 scan in `episteme_api.search_passages` with an articles-first candidate step, so every acceptance question on `episteme` (35.9 M passages, 40 M PubMed records) finishes well inside the 30 s reader timeout.

**Architecture:** New migration `0021_passages_articles_first.sql` adds the limit family `candidate_articles`, a helper `episteme_api_internal.passage_candidates` (qualifying articles per tier: MeSH route OR text route per descriptor, AND across descriptors, newest first, capped; PubMed walked in year bands), and a new body of `search_passages` that scores only the passages / abstracts of those articles with BM25 outside the index scan. `fts_index` gains a btree year index kind for `article_body_pubmed`. The re-rank, tiers, output and MCP tool stay; rows gain a `basis` field.

**Tech Stack:** PostgreSQL 19 PL/pgSQL, pg_textsearch 1.6.0 (`<@>`, `to_bm25query`), Python 3 (psycopg, pytest).

**Spec:** `docs/superpowers/specs/2026-12-01-passage-search-mesh-first-design.md` (sections 2, 2b, 3, 5). Background: `docs/superpowers/specs/2026-11-26-passage-search-design.md` section 6.3 (steps 1-3 superseded by this work).

## Global Constraints

- New migration number **0021** (PR #128 holds 0020). Never edit `0019_passages.sql` (applied on production). Copy the new function bodies into `src/episteme/data/db/schema.sql` (replace the 0019 `search_passages` there; add the helper and seed). Expect a `schema.sql` / `gate_migrations.py` conflict when #128 merges first: rebase and keep both.
- Article-level AND **before** the cap: per descriptor i, S_i = MeSH-route set ∪ text-route set; qualifying = ∩ S_i; only then newest-first cap. No LIMIT on any per-descriptor or per-route set.
- Newest first = `year DESC NULLS LAST, article_id COLLATE "C"`. Cap = `limit_for('candidate_articles')`, seed **(500, 5000)**, equal in `config.API_RESULT_LIMITS` (a test compares them). Full cap note: `capped: <n> newest articles of full_text` / `capped: <n> newest articles of abstract`.
- Full-text tier candidates: `articles` source `pmc` with at least one `article_passage` row. MeSH route: `articles.pmid IN (SELECT pmid FROM episteme.article_mesh WHERE descriptor_ui = ANY(<UI and its added narrower UIs>))`. Text route: `fts_doc(b.source, b.title, b.abstract, b.body_text, b.text_override) @@ q_i` on `article_body` source `pmc` (index `episteme.article_body_pmc_fts_idx`). No year bands.
- Abstract tier candidates: PubMed records (`article_body` source `pubmed`, article_id `pmid:<n>`), walked in year bands newest first (spec 2b.1). MeSH route: `articles a WHERE a.source = 'pubmed' AND <band on a.year> AND a.mesh && <names>`, names = `mesh_term` rows `term_kind = 'name'` of the UI and its added narrower UIs. Text route: same `fts_doc ... @@ q_i` on source `pubmed` with `<band on b.year>` (indexes `episteme.article_body_pubmed_fts_idx` and `episteme.article_body_pubmed_year_idx`).
- Year bands, abstract tier: Y = `extract(year from current_date)::int`. Band 1: `year >= Y`. Band 2: `[Y-1, Y)`. Band k ≥ 3: width 2^(k-2), directly below the previous band. A band whose lower bound would be < 1000 becomes `year < <its upper bound>` and is the last ranged band; then one band `year IS NULL`. Stop after the first band in which the running total of qualifying records reaches the cap; take the newest `cap` of the collected set.
- An index that is missing or not valid: note `missing index: <schema.name>` and that route is not run (never a slow scan). Passage BM25 index missing: the full-text tier is empty (as in 0019). Abstract BM25 index missing: the abstract tier is empty.
- Time budget unchanged: deadline `statement_timestamp() + limit_for('time_budget_ms')`; checked before each candidate band / route query and before each scoring query; a late step gives no rows in either tier, no capped notes, and the note `not run: time budget; search with fewer terms`.
- Scoring: `-(text <@> to_bm25query(<rank_text>, '<index>'))` on candidate rows only, through dynamic SQL with the extension schema (as 0019). Keep the top `limit_for('bm25_candidates')` per tier by score DESC, `article_id COLLATE "C"`, `ord`. A full-text passage is a candidate when `to_tsvector('english', text)` matches any q_i.
- Row `basis`: jsonb object {searched UI: `mesh` | `text` | `mesh+text`}, one key per searched descriptor. Same value on every row of one article.
- Provenance: drop `index_chunks`; add `candidate_articles` {`full_text`: n, `abstract`: n} (qualifying articles kept after the cap) and `year_bands` (abstract bands read). `settings`: replace `passage_scan` with `candidate_articles`. Everything else in the envelope keeps its 0019 meaning.
- `bm25_chunks` and the `passage_scan` family stay in the database (unused by `search_passages`); their tests stay.
- Function settings as 0019: `SECURITY DEFINER`, `search_path = pg_catalog, pg_temp`, `default_text_search_config = 'pg_catalog.english'`, `enable_seqscan = off`; all names schema-qualified.
- Project rules: `config.py` is the only `os.environ` reader; `ruff format` + `ruff check` on changed Python; explicit `git add`; never `--no-verify`. Implementers have no database: write pg tests, run only `pytest -m "not pg"`; the controller runs pg tests on `episteme_test`.

## Review Focus

1. A record that matches descriptor A only by MeSH and descriptor B only by text must qualify (mixed routes in the AND) — test in Task 2.
2. A newest qualifying article that is NOT among the newest N of one descriptor's own set must still be found (AND before cap) — test in Task 2.
3. Year-band walk gives exactly the all-years newest-N answer, including when the cap fills mid-band and when matches sit only in old years or have NULL year — test in Task 2.
4. A record without any MeSH heading (new PubMed record) is found by the text route; a record whose only match is in body text is not (stated limit) — test in Task 2/3.
5. Missing year index or FTS index: note, route skipped, no error, no sequential scan — tests in Tasks 2 and 3.

---

### Task 1: Year index kind in `fts_index`

**Files:**
- Modify: `src/episteme/data/db/fts_index.py`
- Test: `tests/data/test_fts_index.py` (existing; add to it)

**Interfaces:**
- Produces: CLI `python -m episteme.data.db.fts_index build --partition article_body_pubmed --kind year [--yes]` creating `episteme.article_body_pubmed_year_idx` (`CREATE INDEX CONCURRENTLY ... USING btree (year)`); `status` lists both kinds. `index_name(partition: str, kind: str = "fts") -> str`; `build_sql(partition: str, kind: str = "fts") -> sql.Composed`. `YEAR_PARTITIONS = ("article_body_pubmed",)`; `--kind year` with another partition exits 2.

- [ ] **Step 1: Failing tests**: `index_name("article_body_pubmed", "year") == "article_body_pubmed_year_idx"`; `build_sql(..., "year")` renders `CREATE INDEX CONCURRENTLY "article_body_pubmed_year_idx" ON "episteme"."article_body_pubmed" USING btree ("year")`; default kind unchanged (`_fts_idx`, same SQL as today); parser accepts `--kind year`, rejects `--kind year --partition article_body_pmc` with exit 2; free-space and quiet checks apply to both kinds.
- [ ] **Step 2: Run** `uv run pytest tests/data/test_fts_index.py -m "not pg" -v` → FAIL.
- [ ] **Step 3: Implement** (module docstring updated: the year index exists for the passage abstract tier, spec 2b.3).
- [ ] **Step 4: Run** the same → PASS; `ruff format` / `ruff check` on the files.
- [ ] **Step 5: Commit** `feat(db): fts_index builds the PubMed year index (passage abstract tier)`.

### Task 2: Migration 0021 — limit family and `passage_candidates`

**Files:**
- Create: `src/episteme/data/db/migrations/0021_passages_articles_first.sql` (this task: header, extension/0019 guard, seed, helper; Task 3 appends `search_passages`)
- Modify: `src/episteme/config.py` (`API_RESULT_LIMITS["candidate_articles"] = (500, 5000)` with a comment), `src/episteme/data/db/schema.sql`, `src/episteme/ops/gate_migrations.py` (entry `"0021_passages_articles_first.sql": ["function:episteme_api_internal.passage_candidates(text, text[], tsquery[], jsonb, integer, timestamp with time zone)"]` — use the exact regprocedure text the gate code expects), the migration lists in `tests/reference/test_api_roles.py` and `tests/reference/_pbrer_db.py` (add 0021), the roles file's `c_read` if the helper reads a table not yet listed (the roles test says which).
- Test: create `tests/data/test_migration_0021.py` (non-pg text checks + pg idempotent apply after 0019); pg behaviour tests in `tests/reference/test_api_passages.py`.

**Interfaces:**
- Produces:
  `episteme_api_internal.passage_candidates(p_tier text, p_q_uis text[], p_qs tsquery[], p_groups jsonb, p_cap int, p_deadline timestamptz) RETURNS jsonb`, `STABLE SECURITY DEFINER`, settings as Global Constraints.
  - `p_tier`: `'full_text'` or `'abstract'` (anything else: exception).
  - `p_q_uis[i]`, `p_qs[i]`: searched UI i and its tsquery (already OR-extended with narrower).
  - `p_groups`: `{"<searched UI>": ["<searched UI>", "<narrower UI>", ...]}`.
  - Returns `{"articles": [{"article_id", "source", "pmid", "pmcid", "year", "basis"}...] (newest first, at most p_cap), "capped": bool, "not_run": bool, "missing": [index names], "bands": int}`. `not_run` true: `articles` empty. `bands`: 0 for full_text.

- [ ] **Step 1: Non-pg tests** (`test_migration_0021.py`): seed line for `candidate_articles` equals `config.API_RESULT_LIMITS` (500, 5000); helper header has `SECURITY DEFINER`, `SET search_path = pg_catalog, pg_temp`, `SET enable_seqscan = off`; body uses `episteme.article_mesh`, `a.mesh OPERATOR(pg_catalog.&&)` or `a.mesh &&` on `episteme.articles`, the exact `episteme_api_internal.fts_doc(b.source, b.title, b.abstract, b.body_text, b.text_override) @@` expression, and names all three index names `episteme.article_body_pmc_fts_idx`, `episteme.article_body_pubmed_fts_idx`, `episteme.article_body_pubmed_year_idx`; no `LIMIT` inside a per-descriptor set (assert the only `LIMIT` uses `p_cap`); `schema.sql` contains the helper text byte-equal to the migration's; migration does not reference `0019` objects it would redefine except by `CREATE OR REPLACE`.
- [ ] **Step 2: pg tests** in `test_api_passages.py` (seed through the file's existing helpers; add rows to `articles`, `article_mesh`, `article_body`, `article_passage` as needed; create the year index in the fixture where the test needs it):
  - `test_candidates_mixed_routes_and`: record R1 has MeSH A (no text A) and text B (no MeSH B) → qualifies, basis `{A: "mesh", B: "text"}`; R2 matches only A → not returned.
  - `test_candidates_and_before_cap`: cap 2; descriptor A matches 5 records (years 2026..2022), B matches only the 2022 one and one 2026 one → result is exactly those two, newest first.
  - `test_candidates_bands_equal_all_years`: abstract tier, cap 3, qualifying records in years Y, Y-1, Y-5, Y-40, NULL → bands give Y, Y-1, Y-5; with cap 10 → all five, NULL last; `bands` counts the bands read (stops early with cap 3).
  - `test_candidates_text_route_finds_unindexed_record`: PubMed record with `mesh` empty, abstract contains the term → basis `text`.
  - `test_candidates_full_text_needs_passages`: PMC article matching A with no `article_passage` row → not a candidate.
  - `test_candidates_narrower_names`: group `{A: [A, A1]}`, record indexed with A1's name only → basis `mesh`.
  - `test_candidates_missing_year_index`: drop `article_body_pubmed_year_idx` → `missing` lists it, text route not run, MeSH route still works.
  - `test_candidates_deadline_past`: `p_deadline` = now − 1 s → `not_run` true, empty.
  - `test_candidates_capped_flag`: exactly cap qualifying → `capped` false; cap+1 → true.
- [ ] **Step 3: Run** `uv run pytest tests/data/test_migration_0021.py -m "not pg" -v` → FAIL.
- [ ] **Step 4: Implement** the seed and the helper. Approach: collect per-route id sets per descriptor with plain set queries (temp arrays or CTEs), union per descriptor with a route flag, intersect by counting descriptors per article (= cardinality(p_q_uis)), build `basis` with `jsonb_object_agg`. Abstract tier loops over bands (Global Constraints) and stops when the running count reaches `p_cap`; deadline checked before each route query.
- [ ] **Step 5: Run** the non-pg tests → PASS. Do not run pg tests (no database); list them in the report for the controller.
- [ ] **Step 6: Commit** `feat(api): 0021 passage candidates — articles first, MeSH or text per descriptor, newest first`.

### Task 3: Migration 0021 — new `search_passages`, row `basis`

**Files:**
- Modify: `src/episteme/data/db/migrations/0021_passages_articles_first.sql` (append `CREATE OR REPLACE FUNCTION episteme_api.search_passages(text[], boolean)` with the full header comment rewritten for the new steps), `src/episteme/data/db/schema.sql` (replace the 0019 body and its comment), `src/episteme/reference/passage_results.py` (`ARTICLE_KEYS` gains `"basis"`), `src/episteme/config.py` (comment on `passage_scan`: unused by `search_passages` since 0021).
- Test: `tests/data/test_migration_0021.py`, `tests/reference/test_api_passages.py`, `tests/reference/test_passage_results.py`, `tests/data/test_migration_0019.py` (its `search_passages` body assertions now read the 0019 file only — keep them; add none).

**Interfaces:**
- Consumes: `passage_candidates` (Task 2).
- Produces: same signature and envelope as 0019 plus row `basis`, provenance `candidate_articles` and `year_bands`, without `index_chunks` (Global Constraints).

Kept from 0019 verbatim: descriptor validation, narrower expansion and notes, `terms used` notes, q_any, rank_text, release lookup, extension-schema lookup, index validity notes, PubMed de-duplication against returned full-text articles, row shape and order, `matched_descriptors`.

- [ ] **Step 1: Non-pg tests**: new body has no `bm25_chunks`, no `p.text @@` / `abstract_doc(...) @@` index filter on the whole table (assert the passage query filters `p.article_id = ANY(`), calls `episteme_api_internal.passage_candidates(` twice (`'full_text'`, `'abstract'`), contains the two capped note formats, `'candidate_articles'` and `'year_bands'` in provenance, no `'index_chunks'`; `schema.sql` body equals the migration body; `ARTICLE_KEYS` contains `basis` and `order_results` copies it onto the article.
- [ ] **Step 2: pg tests** — update or retire, naming each in the report:
  - Retire (behaviour removed): `test_search_passages_over_64_operands_same_rows_as_reference`, `test_search_passages_capped_after_chunk_merge`, `test_search_passages_capped_scan` (replace with `test_search_passages_capped_candidates`: cap 1 → note `capped: 1 newest articles of full_text`).
  - Keep, adjust only where the envelope changed (`index_chunks`, `settings.passage_scan`): `article_level_and`, `passage_any`, `tiers_full_text_first`, `pubmed_dedup`, `empty_tsquery_descriptor`, `include_narrower_adds_child`, `narrower_cap`, `missing_index_note`, `repeatable`, `rank_text_distinct`, `budget_spent_gives_no_rows`, `refusals`, `reader_can_call_search_passages`.
  - Add `test_search_passages_mesh_only_article`: PMC article indexed with A (via `article_mesh`), title/abstract without A's terms, one paragraph with A's entry term → that paragraph returned, `basis` `{A: "mesh"}`; `test_search_passages_body_only_match_not_found` (spec 3 limit); `test_search_passages_basis_on_rows`; `test_search_passages_no_seqscan_plan`: `EXPLAIN` of the dynamic passage query shape (as built for one descriptor) shows `article_passage_pkey` and no `Seq Scan on article_passage`.
- [ ] **Step 3: Run** non-pg tests → FAIL; **Step 4: implement**; **Step 5: run** `uv run pytest -m "not pg" tests/data tests/reference tests/bench -q` → PASS; ruff on changed Python.
- [ ] **Step 6: Commit** `feat(api): 0021 search_passages scores only candidate articles (no whole-table BM25 scan)`.

### Task 4: Docs

**Files:**
- Modify: `docs/10-data-sources-runbook.md` (migration table row for 0021; section 5.21: new step "year index" — `python -m episteme.data.db.fts_index build --partition article_body_pubmed --kind year --yes` on `episteme_test` then `episteme`, one heavy job at a time; apply 0021 alone like 0019, then roles + `api_settings sync`; 5.21.7 acceptance targets from spec section 5), `docs/13-graphrag-design.md` section 6.3 (steps 1-3 replaced by the articles-first step; stated limit), `docs/project-incubation-baseline.md` (drift log entry: gate failure 2026-12-01, redesign, spec 2b calls, 2026-11-26 spec 6.3 steps 1-3 superseded, `bm25_chunks`/`passage_scan` kept unused), `docs/superpowers/specs/2026-11-26-passage-search-design.md` (one line under 6.3 pointing to the new spec).
- Test: `uv run pytest tests/docs -m "not pg" -q` (doc consistency tests).

- [ ] **Step 1: Edit** the docs (ASD-STE style: short sentences, one action per step; env keys only, no values).
- [ ] **Step 2: Run** the docs tests → PASS.
- [ ] **Step 3: Commit** `docs: passage search articles first (runbook 5.21, docs/13 6.3, drift log)`.

### Controller steps (not for implementers)

1. `episteme_test`: confirm `server_version` 19.x; apply 0019 if wiped, then 0021; roles; build the year index (`--kind year`); run `pytest -m pg tests/data/test_migration_0021.py tests/reference/test_api_passages.py tests/reference/test_api_roles.py tests/data/test_migration_0019.py`.
2. Final whole-branch review, one fix wave, PR.
3. Production, after merge and with nothing else heavy running (PR #128's 0020 + first snapshot go before or after, never at the same time): year index on `episteme`; 0021; roles; `api_settings sync`; the 41-question acceptance (runbook 5.21.7). Gate: 0 `not run`, 41/41 identical on repeat, call p90 < 15 s, max < 30 s, EXPLAIN of the candidate step uses `article_mesh` / `articles` mesh GIN / FTS GIN / year index / passage pkey, no `Seq Scan on article_passage`. Passage search goes live only when the gate passes.
