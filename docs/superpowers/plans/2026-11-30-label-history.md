# Label Change History Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Keep a fingerprint of every DailyMed label section per release and report label changes (US sections, EU revision dates) between two kept releases, so PBRER section 4 can name the changes in a reporting interval.

**Architecture:** The DailyMed extract keeps the full SPL effective date. A `dailymed snapshot` stage writes one partition of `episteme.label_section_release` per DailyMed release (own-text sha256 per section) and a `reg_release` row. Migration 0020 adds the table and the lookup `episteme_api.label_changes`, which compares the two releases that bracket a period and adds EU revision rows from the EMA medicines releases. The PBRER builder uses it for section 4.

**Tech Stack:** PostgreSQL 19.0, Python 3, psycopg 3, the existing DailyMed extractor/loader and the 0015 API pattern.

**Spec:** `docs/superpowers/specs/2026-11-30-label-history-design.md` (owner-approved 2026-11-30, including the six "Claude's call" items).

## Global Constraints

- PostgreSQL 19.x only; implementers have **no database**: write `pg`-marked tests; the controller runs them (only after the production passage chain ends).
- `src/episteme/config.py` is the only `os.environ` reader; parameters in config, not code constants.
- No new external downloads; no endpoint URLs outside `scripts/data/_lib/sources.env`.
- Restartable and audited: the snapshot writes its partition and its `reg_release` row in one transaction with an audit row (project audit pattern); a re-run for the same `release_id` replaces that partition only; a `release_id` older than the newest kept one is refused.
- Change rule, stated in every `label_changes` result: `changed = different sha256 of the whitespace-normalised section text`; normalisation = whitespace runs collapsed to one space, trimmed; case and punctuation kept; hash over the section's **own** text (its span minus the spans of its child sections).
- Section identity across releases: `(set_id, loinc_code, title_norm, occurrence)`, where `title_norm` = lower-cased, whitespace-normalised title and `occurrence` = 1, 2, … among the label's sections with the same `loinc_code` and `title_norm` in document order.
- Only DailyMed labels (`articles.source = 'dailymed'`) are fingerprinted; EU labels in `label_section` are excluded.
- Notes (exact text): `history starts <YYYY-MM-DD>; changes before it are not determinable`, `one release only in the period`, `history ends <YYYY-MM-DD>`, `effective before the period` (row flag), `EU: revision date only; no section-level history`, `net changes between two releases; a change made and undone between them is not visible`.
- Release id: `YYYY-MM-DD` of the newest raw input the DailyMed load used; monthly zips `dm_spl_monthly_update_<mon><yyyy>.zip` date to the last day of that month; daily zips `dm_spl_daily_update_<mmddyyyy>.zip` to their own date; full release zips `dm_spl_release_*` to their file modification date (builder confirms and documents).
- `reg_release` row: `dataset = 'dailymed_sections'`, `release_id`, `rows`, `status = 'loaded'`, `is_latest` (only the newest true).
- Safety LOINC codes (config `LABEL_SAFETY_LOINC`, builder confirms each against the loaded data): `34066-1` boxed warning, `34070-3` contraindications, `43685-7` warnings and precautions, `34071-1` warnings, `42232-9` precautions, `34084-4` adverse reactions, `34073-7` drug interactions, `43684-0` use in specific populations.
- Git: explicit `git add`; never `--no-verify`; `ruff format` + `ruff check`; subagents never run `uv add` / `uv sync`; worktree tests need `PYTHONPATH=$PWD/src` with the shared venv `../Episteme/.venv`; no `.venv` in the worktree (for the commit hooks put `../Episteme/.venv/Scripts` on PATH and set VIRTUAL_ENV).
- Commit messages end with:
  ```
  Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
  Claude-Session: https://claude.ai/code/session_01XrLEbkf9BAxrqFTBfcU48z
  ```

## Review Focus

1. A label whose `effective_date` is unknown (loaded before Task 1): its changed rows carry `effective_date` NULL and no `effective before the period` flag, never a crash (Task 3 test `test_label_changes_unknown_effective_date`).
2. A label that repeats a code (two `42229-5` sections) with a section inserted between them: exactly one `added` row (Task 2 test `test_occurrence_keeps_repeated_codes_stable`).
3. A substance with no DailyMed labels but EU products: only EU rows, no error (Task 3 test `test_label_changes_eu_only`).
4. The snapshot run right after a DailyMed load that had failed inputs: refused with exit 1 and the cause (Task 2 test `test_snapshot_refuses_incomplete_load`).
5. `p_from > p_to` or NULL dates: one refusal note, no rows (Task 3 test `test_label_changes_bad_period`).

---

### Task 1: Keep the SPL effective date

**Files:**
- Modify: `src/episteme/data/dailymed/spl.py` (`parse_spl`: add `effective_date`), `src/episteme/data/dailymed/extract_dailymed.py` (~line 529: put `effective_date` into the row's `book_meta`)
- Test: `tests/data/test_dailymed_spl.py` (or the existing SPL test file), `tests/data/test_extract_dailymed.py`

**Interfaces:**
- Produces: `parse_spl(...)["effective_date"]` = `YYYY-MM-DD` string from `effectiveTime/@value` (first 8 digits), or `None` when absent or malformed; DailyMed `book_meta` gains `"effective_date"` (existing keys `version`, `doc_type` unchanged).

- [ ] **Step 1:** tests `test_parse_spl_effective_date` (`20240315123000` → `2024-03-15`; `2024` only → `None`; missing → `None`; `effective_year` unchanged) and `test_book_meta_has_effective_date`.
- [ ] **Step 2:** run them — FAIL.
- [ ] **Step 3:** implement.
- [ ] **Step 4:** run the SPL and extract test files — PASS. Note in the report: the extract's input hash / gate code hash changes, so the next DailyMed run needs a new `--sample` pass (project rule).
- [ ] **Step 5:** commit `feat(dailymed): keep the SPL effective date in book_meta`.

### Task 2: Migration 0020 table and the snapshot stage

**Files:**
- Create: `src/episteme/data/db/migrations/0020_label_history.sql` (table part), `src/episteme/data/dailymed/snapshot.py`, `scripts/data/dailymed/snapshot_dailymed.sh`
- Modify: `src/episteme/data/db/schema.sql`, `src/episteme/ops/gate_migrations.py` (0020 objects), `scripts/data/run_pipeline.sh` (stage word `snapshot`, wired for `dailymed` only, heavy, same pattern as `passages` for `pmc` and `embed` for `mesh`), `src/episteme/config.py` (`LABEL_SAFETY_LOINC` tuple)
- Test: `tests/data/test_migration_0020.py` (non-pg text + pg), `tests/data/test_dailymed_snapshot.py` (non-pg + pg), `tests/data/test_run_pipeline_snapshot.py`

**Interfaces:**
- Produces table `episteme.label_section_release (release_id text NOT NULL, set_id text NOT NULL, spl_version int NOT NULL, effective_date date, loinc_code text NOT NULL, title text NOT NULL, title_norm text NOT NULL, occurrence int NOT NULL, text_hash text NOT NULL, n_chars int NOT NULL, PRIMARY KEY (release_id, set_id, loinc_code, title_norm, occurrence)) PARTITION BY LIST (release_id)`, one partition per release named `label_section_release_<yyyymmdd>`, plus an index on `(set_id)` per partition (builder may choose more).
- Produces pure functions in `snapshot.py`: `normalise(text: str) -> str`, `own_spans(sections: list[tuple[int, int]]) -> list[list[tuple[int, int]]]` (for each section, its span minus the spans of sections strictly inside it), `fingerprint(body_text: str, sections: list[dict]) -> list[dict]` (rows with `loinc_code`, `title`, `title_norm`, `occurrence`, `text_hash`, `n_chars`), `release_id_of(paths: list[Path]) -> str` (newest input date per the Global Constraints naming rules).
- Produces CLI `python -m episteme.data.dailymed.snapshot [--release-id YYYY-MM-DD] [--force]`: reads DailyMed `articles` + `article_body` + `label_section` (`source = 'dailymed'`), computes the fingerprints in batches of labels (stream; bounded memory), and in **one transaction**: creates or truncates the partition for the release, COPYs the rows, upserts the `reg_release` row (`is_latest` moved to it), writes the audit row. Refuses (exit 1, cause printed): a `release_id` older than the newest kept one; an incomplete last DailyMed load (failed bucket markers or failed inputs in the processed `_ops` folder of `dailymed`; the builder finds where the extract and load record them and tests that path). `--release-id` overrides the computed id (for the first snapshot and tests).

- [ ] **Step 1: Write failing tests.** Non-pg: `test_normalise_collapses_whitespace_keeps_case`, `test_own_spans_excludes_children` (parent 0-100 with child 20-40 → `[(0,20),(40,100)]`), `test_occurrence_keeps_repeated_codes_stable` (two `42229-5` sections, then a third inserted between them in release 2 → comparing by key gives exactly one added key), `test_subsection_change_changes_only_child_hash`, `test_release_id_of_naming` (monthly `oct2026` → `2026-10-31`, daily `11042026` → `2026-11-04`, newest wins), `test_migration_0020_text` (partitioned table, PK columns). pg: `test_snapshot_writes_partition_and_release` (row count = DailyMed `label_section` rows of the fixture; `reg_release` row; audit row in the same transaction), `test_snapshot_rerun_replaces_partition_only`, `test_snapshot_refuses_older_release`, `test_snapshot_refuses_incomplete_load`, `test_eu_labels_not_fingerprinted`. Wiring: `run_pipeline.sh dailymed snapshot` resolves the wrapper (follow how the `pmc passages` wiring test proves it; `--dry-run` is refused for DB-writing stages by the existing DR-1 rule).
- [ ] **Step 2–4:** run — FAIL, implement, run non-pg — PASS (controller runs pg).
- [ ] **Step 5:** commit `feat(dailymed): label section fingerprints per release (0020, dailymed snapshot)`.

### Task 3: `label_changes` lookup

**Files:**
- Modify: `src/episteme/data/db/migrations/0020_label_history.sql` (function part), `src/episteme/data/db/schema.sql`, `src/episteme/data/db/grants/0015_api_tables.sql` (owner reads `label_section_release`; EMA medicines partitions per the existing pattern), `src/episteme/data/db/grants/0015_api_roles.sql` (reader EXECUTE), `src/episteme/config.py` (`API_RESULT_LIMITS["label_changes"] = (200, 2000)`)
- Test: `tests/reference/test_api_label_changes.py` (pg), `tests/data/test_migration_0020.py` (text checks)

**Interfaces:**
- Consumes: Task 2 table and `reg_release` rows; the 0015 helpers (`limit_for`, `note_row`, the claims envelope, the substance-family to UNII to `label_substance` route that `current_label` uses, and the EMA medicines route that `approval_status` uses).
- Produces `episteme_api.label_changes(p_substance_key bigint, p_from date, p_to date) RETURNS jsonb` (0015 claims envelope, family `label_changes`), SECURITY DEFINER, `search_path pg_catalog, pg_temp`. Row fields: `region` (`us`|`eu`), `set_id`, `product`, `loinc_code`, `title`, `change` (`section_changed`|`section_added`|`section_removed`|`label_added`|`label_removed`|`version_only`|`eu_revised`), `safety_section` (bool), `spl_version_before`, `spl_version_after`, `effective_date`, `effective_before_period` (bool), `base_release`, `end_release`, and for EU: `product_number`, `revision_number`, `last_updated_date`, `match_basis` (`epar`|`name`). Coverage: release pair, change rule, notes.
- Algorithm: as spec 6.4 steps 1-5 with the Global Constraints note texts; base = newest kept DailyMed release on or before `p_from` (else first kept release + `history starts` note); end = newest kept on or before `p_to`; base = end → `one release only in the period`, no change rows; newest kept older than `p_to` → `history ends`. Order: safety sections first, then `set_id`, `loinc_code`, `title_norm`, `occurrence` (deterministic). EU: products whose `revision_number` or `last_updated_date` differs between the EMA medicines releases bracketing the period, or whose `last_updated_date` falls in the period; every EU row carries the EU note. Time budget: the 0015 no-partial-result pattern.

- [ ] **Step 1: Write failing tests** (pg, fixture builds two releases with known edits: one changed safety section, one added section, one removed label, one version-only label, one repeated-code insertion, one change effective before `p_from`, one label with NULL effective date, plus two EMA medicines releases with one revised product): `test_label_changes_exact_rows`, `test_label_changes_safety_first_order`, `test_label_changes_history_starts_note`, `test_label_changes_one_release_note`, `test_label_changes_history_ends_note`, `test_label_changes_effective_before_period_flag`, `test_label_changes_unknown_effective_date`, `test_label_changes_eu_rows_and_note`, `test_label_changes_eu_only`, `test_label_changes_bad_period`, `test_label_changes_repeatable`, `test_reader_can_call_label_changes`. Non-pg text checks: SECURITY DEFINER + search_path; the change-rule text present.
- [ ] **Step 2–4:** run non-pg — FAIL, implement, run non-pg — PASS (controller runs pg).
- [ ] **Step 5:** commit `feat(db): label_changes lookup (US section history, EU revision dates)`.

### Task 4: Python lookup and PBRER section 4

**Files:**
- Modify: `src/episteme/reference/lookups.py` (`label_changes(conn, substance_key, from_date, to_date)` wrapper next to `current_label`), `src/episteme/reference/_api.py` (register), `src/episteme/harness/pbrer.py` (section `"4"` → `("current_label", "label_changes")`, pass the report interval), `src/episteme/harness/loop.py` (tool schema + description "Label changes between two kept releases (US sections, EU revision dates)."), `src/episteme/harness/check.py` (trigger terms for `label_changes`: "label change", "changes to reference safety information", "revised")
- Test: `tests/reference/test_lookups.py`, `tests/harness/test_pbrer.py` (or the existing PBRER tests), `tests/reference/test_harness_call_tool.py`

**Interfaces:**
- Consumes: Task 3 SQL function.
- Produces: `label_changes(conn, substance_key: int, from_date: date, to_date: date) -> ClaimsResult` (same result type as `current_label`); PBRER section 4 text: safety changes first, then other changes, then EU revisions, then the basis line (`changes between release <base> and <end>; <change rule>`) and the notes; `current_label`'s `change history not determinable` note appears only when `label_changes` reports `history starts` after the interval end or has no kept release at all.

- [ ] **Step 1:** failing tests with a fake connection/result: `test_label_changes_wrapper_passes_dates`, `test_pbrer_section4_uses_label_changes`, `test_pbrer_section4_gap_note_only_without_history`, `test_pbrer_section4_lists_safety_first`, `test_tool_registered_with_schema`.
- [ ] **Step 2–4:** FAIL, implement, PASS.
- [ ] **Step 5:** commit `feat(harness): PBRER section 4 reports label changes`.

### Task 5: Docs

**Files:**
- Modify: `docs/10-data-sources-runbook.md` (new section 5.22: 0020 apply alone like 0019, roles file, `api_settings sync` on each database; the first snapshot `python -m episteme.data.dailymed.snapshot --release-id <date of the newest loaded raw input>`; `run_pipeline.sh dailymed snapshot` after every DailyMed load; refusals; size per release ~0.35 GB; the new-`--sample` note from Task 1; migration table row 0020), `docs/13-graphrag-design.md` (lookup table row for `label_changes`; section 7 table: section 4 → `current_label`, `label_changes`; section 12: EU section history when a routine download exists, archive move), `docs/project-incubation-baseline.md` (drift-log entry 2026-11-30: owner decisions, the six Claude's calls, deferred items)
- Test: `tests/docs` must pass (update pinned counts if a docs test pins the migration list)

- [ ] **Step 1:** write the docs from the code as built (read the Tasks 1-4 code).
- [ ] **Step 2:** run `PYTHONPATH=$PWD/src ../Episteme/.venv/Scripts/python -m pytest tests/docs -q` — PASS; the URL check of the project is empty.
- [ ] **Step 3:** commit `docs: label change history (runbook 5.22, docs/13, drift log)`.
