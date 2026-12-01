# Label change history: design

- **Status:** approved by the owner, 2026-11-30 (including the six calls marked "Claude's call")
- **Owner direction:** brainstorm of 2026-11-30 (item 3 of the owner's four-item order); builds on the reference-store decisions of 2026-10/11 (programme project 2)
- **Closes:** the gap `change history not determinable` of `current_label` and PBRER section 4 (`docs/13-graphrag-design.md` sections 3 and 7)

## 1. Intent

PBRER section 4, "Changes to reference safety information", must say which label sections changed in the reporting interval. Today the store keeps only the newest DailyMed label per `setId`, so the section says `change history not determinable`. This design keeps a light history from now on, so a later report can name the changes between two kept releases.

## 2. Owner decisions (2026-11-30)

1. **History from today onwards is enough.** No backfill: no FDA SrLC import, no download of past SPL versions.
2. **US labels: approach B.** One full snapshot per DailyMed release of a **section fingerprint** (one row per label section, with a hash of its text), not of the text. The existing label tables keep the latest text, unchanged.
3. **EU labels: option b.** No EU section text history. The EMA medicines feed, which is already kept as one `reg_record` partition per release, gives a revision signal per product (`revision_number`, `last_updated_date`, `european_commission_decision_date`). The report says "EU product information revised on <date>". A routine download of EU product information (option c) waits until a reliable route exists; then section-level EU snapshots are the obvious next step.
4. Earlier decisions still hold: default answers come from the latest release; each release is a full snapshot (no row-level change tracking); only the current release must stay on the main disk, and moving old releases to an archive disk stays manual.

## 3. Goals, non-goals, anti-goals

**Goals**
- A fingerprint snapshot of every DailyMed label section for each loaded DailyMed release, with a release record in `reg_release`.
- A lookup `label_changes(p_substance_key, p_from, p_to)` that compares the two kept releases that bracket the period and reports added, removed and changed labels and sections, with SPL versions and release dates.
- EU revisions for the same substance from the EMA medicines releases in the period.
- PBRER section 4 uses `label_changes` and states its basis; the `change history not determinable` note remains only when no two kept releases bracket the period.

**Non-goals**
- The old wording of a changed section (approach C; ruled out). The current wording is available through `label_section_text`.
- Backfill before the first kept release.
- Moving old snapshots to an archive disk (manual, later).
- Any change to `current_label`, `label_section_text`, the DailyMed loader output tables, the full-text indexes or passage search.

**Anti-goals**
- A false "no changes" when the period starts before the first kept release, or when a release is missing in the period: the lookup must say so.
- Counting a reformatting-only change as a safety change without saying how changes are detected (the hash rule is stated in every result).

## 4. Approaches considered

| | Chosen? | Summary | Why |
|---|---|---|---|
| A. Full snapshot of the label tables per release | No | `articles` / `article_body` / `label_section` / `label_substance` for DailyMed partitioned by release | ~2.3 GB a month and a deep rework of tables and loaders that other lookups (FTS, passages, graph) read |
| **B. Fingerprint snapshot per release** | **Yes** | New table of section fingerprints per release; existing tables unchanged | Gives what section 4 needs (which section of which label changed, in which version, when); ~0.3-0.4 GB a month; touches nothing else |
| C. B + old text of changed sections | No | Archive the previous text when a hash changes | Row-level change tracking, which the owner ruled out |

## 5. Facts the design rests on (checked 2026-11-30 on `episteme`)

- `episteme.articles_dailymed`: 140,626 labels; `id` = `dailymed:<setId>`; `source_record_id` = `<setId>.<version>`; `book_meta` holds `version` and `doc_type` (for example `34390-5`).
- `episteme.label_section`: 3,205,690 rows; columns `article_id, loinc_code, title, start_offset, end_offset, ordinal, product`. The section text is `substr(body_text, start_offset, …)` of the label's `article_body` row. The same table holds the EU labels of `ema_epar` (`article_id` prefix differs).
- `episteme.label_substance`: 479,444 rows (`article_id, unii, ndc_product`).
- `episteme.reg_release` has no DailyMed row today. The EMA medicines feed has release `2026-11` (2,754 records) in `reg_record_ema_medicines_*`.
- Raw DailyMed: the full release zips (`dm_spl_release_*`) plus monthly (`dm_spl_monthly_update_<mon><yyyy>.zip`) and daily (`dm_spl_daily_update_<mmddyyyy>.zip`) update zips. The extract keeps the highest version per `setId`.
- PBRER builder: `src/episteme/harness/pbrer.py` maps section `"4"` to `("current_label",)`; the gap note is `LABEL_HISTORY_GAP` in `src/episteme/reference/lookups.py` and in SQL `current_label` (0015).

## 6. Design

### 6.1 Fingerprint table

`episteme.label_section_release`, list-partitioned by `release_id` (one partition per DailyMed release; the partition layout follows the reference-store decision):

| Column | Meaning |
|---|---|
| `release_id` | the DailyMed release this snapshot belongs to (section 6.2) |
| `set_id` | from `articles.id` (`dailymed:<setId>`) |
| `spl_version` | `book_meta.version` |
| `effective_date` | the SPL document `effectiveTime` of that version (read by the snapshot step from the loaded label or the raw SPL; builder's choice of source, stated in the runbook) |
| `loinc_code`, `title` | from `label_section` (`ordinal` and `product` are NULL for DailyMed) |
| `occurrence` | 1, 2, … among the sections of this label with the same `loinc_code` and the same normalised title, in document order |
| `text_hash` | sha256 of the section's own text after normalisation (section 6.3) |
| `n_chars` | length of that normalised text |

Primary key `(release_id, set_id, loinc_code, title_norm, occurrence)` (**Claude's call:** `ordinal` is NULL for DailyMed, and one label repeats codes such as `42229-5`; matching by code + title + occurrence keeps one inserted unclassified section from shifting every later one into a false "changed"). Rows only for DailyMed labels (US); EU labels in `label_section` are excluded. About 3.2 M rows (~0.3-0.4 GB with indexes) per release.

### 6.2 Release identity and the snapshot step

- A DailyMed release is the state of the loaded DailyMed tables after a DailyMed load. Its `release_id` is the date of the newest raw input the load used (full release or the newest monthly or daily update zip), as `YYYY-MM-DD`, so a later load gets a later id.
- A new step `dailymed snapshot` (`run_pipeline.sh dailymed snapshot`, heavy, after `dailymed load`) builds the partition for that release id from the current tables, in one transaction with an audit row, and writes `reg_release` (`dataset = 'dailymed_sections'`, `release_id`, `rows`, `status = 'loaded'`, `is_latest`).
- Idempotent: a re-run for the same release id replaces that partition only. A release id older than the newest kept one is refused (snapshots are taken in load order).
- **Cadence (Claude's call):** a snapshot after every DailyMed load (monthly in practice; daily updates too when they are loaded). A release is a complete state, so comparing two releases shows every net change between them however many loads lie between; no release can be "missing". At ~0.35 GB per snapshot, even daily snapshots stay small. Monthly zips (`<mon><yyyy>`) date to the last day of that month; daily zips to their own date.
- **Complete loads only (Claude's call):** the step refuses (exit 1, names the cause) when the last DailyMed load did not finish: a failed or missing bucket marker, or failed inputs. Otherwise a partial load would show its missing labels as "removed", which would be a regulatory error. The 6 malformed setIds discarded by owner decision (2026-11-17) are absent from every release and so never show as removed.
- **First snapshot:** taken once from the DailyMed tables as they are today (release id from the newest raw input already loaded), so history starts now.

### 6.3 Normalisation and the change rule

- **Own text only (Claude's call):** a parent section's span includes its subsections (`spl.py`). The hash covers the section's own text, without the spans of its child sections, so a change in a subsection is reported once, at the smallest section that holds it, not again for every parent.
- The hash is over that text with whitespace runs collapsed to one space and leading and trailing space removed. Case and punctuation are kept: a changed word, number or dose is a change.
- A section is **changed** when the same `(set_id, loinc_code, ordinal)` has a different `text_hash` in the two releases; **added** or **removed** when it exists in one release only. A label is added or removed when its `set_id` exists in one release only. A label whose `spl_version` changed but whose sections all keep their hashes is reported as `version changed, no section text changed`.
- Every result states the rule: `changed = different sha256 of the whitespace-normalised section text`.

### 6.4 Lookup `label_changes`

`episteme_api.label_changes(p_substance_key bigint, p_from date, p_to date)` in the 0015 envelope (claims family `label`), SECURITY DEFINER, `search_path pg_catalog, pg_temp`:

1. **Releases.** The base release is the newest kept DailyMed release on or before `p_from`; the end release is the newest kept release on or before `p_to`. If no kept release is on or before `p_from`, the base is the first kept release and the note `history starts <first release date>; changes before it are not determinable` is added. If base = end, the note `one release only in the period` is added and no changes are reported. If the newest kept release is older than `p_to`, the note `history ends <newest release date>` is added.
   - **Effective dates (Claude's call):** the base is the newest release on or before `p_from`, so a change that became effective between that release and `p_from` would fall inside the comparison. Each changed row carries the `effective_date` of its new SPL version; rows whose new version took effect before `p_from` are kept but flagged `effective before the period`, and section 4 lists them apart. Net changes only: a change made and undone between two releases is not visible (stated in the coverage note).
2. **Labels.** The labels of the substance family are found the same way `current_label` finds them (`label_substance` by UNII of the family members), in both releases.
3. **US rows.** One claim row per changed, added or removed section, and per added or removed label: `set_id`, product, `loinc_code`, section title, kind of change, `spl_version` before and after, base and end release ids. Safety sections are flagged (`safety_section` true) by a LOINC list in config (boxed warning, contraindications, warnings and precautions, warnings, precautions, adverse reactions, drug interactions, use in specific populations; the builder confirms the codes against the loaded data).
4. **EU rows.** For EU products of the substance, found by both routes and stating which one matched (**Claude's call:** the EPAR route of `current_label` misses medicines with no loaded EPAR document, so the lookup also matches `ema_medicines` directly the way `approval_status` does), one row per product whose `revision_number` or `last_updated_date` differs between the EMA medicines releases that bracket the period, or whose `last_updated_date` falls in the period: `EU product information revised on <last_updated_date>` with the revision number. Note `EU: revision date only; no section-level history` on every EU row.
5. **Coverage.** `matched`, the release pair used, the change rule, and the notes above. No partial result: the 0015 time-budget pattern applies.

### 6.5 PBRER section 4

`pbrer.py` maps section `"4"` to `("current_label", "label_changes")` with the reporting interval of the report as `p_from` / `p_to`. The section text lists the changes (safety sections first) with their basis line. `current_label` keeps its gap note only when `label_changes` reports that history is not determinable for the whole period.

### 6.6 Grants, settings, docs

- Grants: the API owner reads `label_section_release`, `reg_release` and the EMA medicines partitions (existing pattern); the reader executes `label_changes`.
- Result limit family `label_changes` in `config.API_RESULT_LIMITS` (default and max set by the builder, same order as `label`).
- Runbook: the snapshot step after each DailyMed load, the first snapshot, sizes. `docs/13`: the lookup row, section 7 (section 4 now uses history), section 12 (later: EU section history when a download route exists; archive move). Drift log entry.

## 7. Acceptance

- The first snapshot on `episteme_test` (DailyMed tables seeded from `episteme`, read only) and on `episteme`: row count equals the DailyMed rows of `label_section`; time and size recorded.
- A synthetic second release on `episteme_test` (a copy of the first with known edits: one changed section, one added section, one removed label, one version-only change) gives exactly those rows from `label_changes`.
- A period that starts before the first kept release gives the `history starts` note; a period with one release gives the `one release only` note; a period past the newest release gives `history ends`.
- A repeated-code label (two `42229-5` sections) with a section inserted between them gives exactly one `added` row; a changed subsection gives one row, not one per parent; a change effective before `p_from` is flagged.
- The snapshot step refuses after a load with a failed bucket.
- A real second snapshot after the next monthly DailyMed load, compared with the first; counts recorded.

## 8. Constraints

PostgreSQL 19.x; `config.py` is the only `os.environ` reader; URLs only in `scripts/data/_lib/sources.env`; restartability and audit as in the other stages; one heavy job at a time (the passage rollout chain is running now: no `pg` tests or heavy jobs until it ends); no new external downloads; SDD execution.

## 9. Left to the builder

Partition naming, the exact LOINC list (from the loaded data), index choice on the fingerprint table, the migration number (next free after 0019), the snapshot implementation (SQL `INSERT … SELECT` with `sha256` over the section substring, batched by `set_id` prefix if one statement is too long), and test fixtures.
