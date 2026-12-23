# GraphRAG design: SFT model and deterministic reference lookup (as built)

Status: as built on branch `docs/sft-reference-design`, 2026-11-10; the SQL lookup API (section 3.2), MCPg exposure and full-text search as built on branch `docs/graphrag-api-layer`, 2026-11-19 (spec `superpowers/specs/2026-11-17-graphrag-api-layer-design.md`). Design source: `superpowers/specs/2026-11-09-sft-and-reference-lookup-design.md` (the spec). Plan: `superpowers/plans/2026-11-09-sft-and-reference-lookup.md`. This document replaces the uploaded draft of `13-graphrag-design.md`. Where the code differs from the spec, this document states the code and marks the difference with **As built**.

Operator steps: `10-data-sources-runbook.md` section 5.17 (reference documents), section 5.19 (SQL lookup API, full-text indexes, reader MCPg instance) and section 6.4 (SFT data and training handoff). Licence classes: `02-data-sources.md` sections 2.2.1, 2.7 and 2.8. Open and deferred items: the drift log in `project-incubation-baseline.md` (entries 2026-11-10 and 2026-11-17).

## 1. Two parts and one rule

Episteme builds two parts:

1. **An SFT model as a GGUF.** A small open-weight model (1 to 4B) that writes medical text in the expected structure and style, calls tools, and abstains when it cannot settle a claim. Training runs on rented GPU hardware. This repo builds the training data and the evaluation, not the training run.
2. **A deterministic reference lookup.** Read-only functions that return exact, versioned facts and rules from the loaded public sources. Each fact carries its provenance.

**The route follows the type of claim.** A claim goes to the lookup when it names an entity that resolves (substance, product, trial or another keyed record) and asks for a field that the reference store holds (approval status, label section, safety action, trial status, FAERS count). All other claims stay with the model: mechanisms, clinical reasoning, terminology, structure and style. The model never overrides a lookup value. A claim that neither side can settle is returned as `unverified`. No confidence threshold for this class exists yet; it is set later from benchmark measurement.

Exact values (dates, codes, counts, identifiers, citations) come from the lookup, never from the model's weights. DailyMed labels and EPAR text stay out of the training corpus (`corpus_excluded_sources`). AACT stays out because it writes no `articles` rows (docs/02 section 2.2.1). For versioned facts the lookup is the only authority.

## 2. Claim records

Every lookup returns a `LookupResult` (`src/episteme/reference/claims.py`):

| Part | Content |
|---|---|
| `Claim` | `text`, `value`, `method` (`fetched`, `computed`, `mapped` or `inferred`), `provenance`, `confidence` in [0, 1] with `confidence_basis`, `alternatives` (only a `mapped` claim may have them) |
| `Provenance` | `source`, `release`, `source_file`, `record_key`, `jurisdiction` |
| `Coverage` | `matched` (count), `missing` (datasets with no data), `notes` (fixed texts such as `change history not determinable`) |

`LookupResult.to_json()` and `LookupResult.from_json()` give the form that the harness sends to the model and that Stage B examples store.

## 3. Reference store as built

The lookup reuses the tables of migration 0010 and the loaders. It adds no parallel tables.

| Need | Structure |
|---|---|
| Entity resolution | `substance`, `substance_xref` (UNII, synonyms, active moiety) |
| Releases | `reg_release`; a lookup reads only the `is_latest` release of a dataset |
| FDA and EMA records | `reg_record`, one partition per dataset and release |
| Labels | `label_section`, `label_substance` (DailyMed and the EU labels of `ema_epar`), `articles`, `article_body` |
| Trials | the latest `aact_r<id>` release schema (the `aact` views point at it) |
| Adverse events | `faers_*` tables, the per-quarter signal tables and `faers_moiety_quarter_outcome` (seriousness and outcome per moiety and quarter) |
| Literature | `article_mesh`, `mesh_tree`, `article_cites`, `article_chemicals`, `articles`, and the full-text indexes on `article_body` |
| Code lists | `code_current` (migration 0013) |

### 3.1 Lookup functions

All functions are read-only (SELECT only) and take keyword arguments `tenant` and `caller`. Version 1 does not use the two arguments; they keep the signatures stable. A missing relation, or a dataset with no `is_latest` release, is named in `coverage.missing`; the other datasets still answer. No function falls back to an older release.

**Substance scope.** Every PBRER lookup covers the whole moiety family of the input: the moiety and every salt or ester whose moiety it is (`src/episteme/reference/_scope.py`). So all sections of one draft cover the same substances.

| Function | Module | Reads | Notes |
|---|---|---|---|
| `resolve_entity` | `reference/resolve.py` | `substance`, `substance_xref` | Exact UNII or exact normalised name gives `fetched`, confidence 1.0. A name shared by n substances gives `mapped`, confidence 1/n, the others as alternatives. No match gives no claim and `missing = ("substance",)` |
| `approval_status` | `reference/lookups.py` | `fda_drugsfda`, `ema_medicines`, `ema_article57`, `ema_outside_eu` | Matches the family's names on `reg_record.substance_names` |
| `safety_actions` | `reference/lookups.py` | `fda_enforcement`, `ema_referrals`, `ema_dhpc`, `ema_psusa` | Filtered on `event_date` in the interval |
| `current_label` | `reference/lookups.py` | DailyMed (`label_section`, `label_substance`) | Claim value is the section title; record key `<article_id>#<loinc_code>`. Coverage note `change history not determinable`: the DailyMed extract keeps only the newest SPL version per `setId`. The note is dropped when `label_changes` has history for the interval (section 7) |
| `label_changes` | `reference/lookups.py` | `label_section_release`, `label_release` (DailyMed), `reg_release`, `reg_record` (`ema_medicines`) | Changes of the moiety family's labels between the two kept DailyMed releases that bracket the period, and EU revision dates. One claim per changed, added or removed section or label; claim value is the change kind (`section_changed`, `section_added`, `section_removed`, `label_added`, `label_removed`, `version_only`, `processing_change`, `eu_revised`); the claim flags `safety_section` (the nearest safety ancestor of the section, stored by the snapshot) and `effective_before_period`; record key `dailymed:<set_id>#<loinc_code>#<title_norm>#<occurrence>` (EU: the product number); the basis note states the change rule. The Python lookup calls the internal function, which returns one jsonb envelope; `_api.envelope_to_result` maps it. Runbook section 5.22 |
| `trials` | `reference/lookups.py` | `aact.intervention_substance`, `aact.studies` | Status, phase and results flag. **As built:** not filtered to the reporting interval |
| `faers_counts` | `reference/lookups.py` | FAERS per-quarter tables | Method `computed`. Every claim text ends with `(US public spontaneous reports (FAERS))`. Quarters that overlap the interval are counted whole |
| `literature` | `reference/literature.py` | `article_mesh`, `articles` | See section 6. **As built:** not filtered to the reporting interval |

`PBRER_DATASETS` in `lookups.py` names the datasets of each function; the coverage gaps use these names.

**As built (2026-11-19).** Each Python lookup now calls its SQL function in `episteme_api_internal` (section 3.2) and maps the rows to `Claim` and `LookupResult`. The signatures and result shapes did not change. The harness tools still run in-process through `episteme.harness.loop.make_call_tool`. MCPg reaches the same functions through the read-only reader instance (section 3.3).

**Changed on purpose with the SQL functions:** the UNII arm of `resolve_entity` applies only when `id_type` is NULL or `unii`; `release` is filled for resolve, FAERS and literature claims from `reg_release`, when a row for the dataset exists (none exists yet for `fda_substance` or `openfda_faers`, so those stay empty), and `source_file` for trials (from the AACT `_load_state`); `faers_counts` adds the seriousness and outcome split and the per-term counts; `literature` expands the topic to its descendant descriptors (`mesh_tree`); `current_label` also returns the EU labels of `ema_epar` (jurisdiction `EU`, record key `<article_id>#<code>#<ordinal>`); `lookup_code` adds the OID of the code system to the claim text. Name normalisation is one SQL function (`norm_name`: NFKC, then `lower`); `lower` differs from Python's `casefold` for a few characters (for example `ß`), an accepted change.

### 3.2 SQL lookup API (`episteme_api`, migration 0015)

Two schemas. `episteme_api` holds the public functions: they call the internal ones, cut the result at the cap of their family and add a `note` row `truncated: <n> of <total>` (or `of more than <n>` when the internal call was already capped). `episteme_api_internal` holds the complete functions (the Python lookups and the PBRER harness use these), the helpers and the two settings tables. Every function is owned by `episteme_api_owner` and has `SET search_path = pg_catalog, pg_temp` and schema-qualified bodies. Every function that reads a table is `SECURITY DEFINER` (a test checks this); the pure helpers (`norm_name`, `licence_for`, `limit_for`) and `fts_doc` (`IMMUTABLE`, the index expression) are not. The lookup functions are `STABLE`. No function writes.

Every row carries its provenance. Claim functions return `claim_row`: `kind` (`claim`, `note` or `missing`), `claim_group`, `alt_rank`, `text`, `value`, `method`, `confidence`, `confidence_basis`, `source`, `release_id`, `source_file`, `record_key`, `jurisdiction`, `licence`. Article functions return `article_row`: `kind`, `article_id`, `source`, `title`, `year`, `score`, `relation`, `release_id`, `licence`, `note`, `source_file`. A `note` row holds a coverage note; a `missing` row names a source that is absent or not loaded. `licence` is the class of `LOOKUP_SOURCE_SUBSETS` (`commercial`, `pending`, `open_metadata`), or `unlisted` for a source not in that list. Rows tagged `pending` are returned with the tag; the SFT gate filters them.

| Function | Returns | Cap family (default, max) | Reads |
|---|---|---|---|
| `resolve_entity(p_text text, p_id_type text DEFAULT NULL)` | claims | `resolve` (10, 50) | `substance`, `substance_xref` |
| `substance_family(p_substance_key bigint)` | `substance_key`, `moiety_key`, `unii`, `preferred_name`, `source`, `release_id`, `licence` | none (one family) | `substance` |
| `approval_status(p_substance_key bigint)` | claims | `regulatory` (200, 1000) | `reg_record`, `reg_release`: `fda_drugsfda`, `ema_medicines`, `ema_article57`, `ema_outside_eu` |
| `safety_actions(p_substance_key bigint, p_from date, p_to date)` | claims | `regulatory` | `reg_record`: `fda_enforcement`, `ema_referrals`, `ema_dhpc`, `ema_psusa` |
| `current_label(p_substance_key bigint)` | claims | `label` (200, 2000) | `label_substance`, `label_section`, `articles` (`dailymed`, `ema_epar`) |
| `label_section_text(p_article_id text, p_section text)` | claims (the section text as value) | `label` | `label_section`, `article_body.body_text`; `p_section` is a code or a title |
| `label_changes(p_substance_key bigint, p_from date, p_to date)` (migration 0020) | claims | `label_changes` (200, 2000) | `label_section_release`, `label_release`, `reg_release`, `reg_record` (`ema_medicines`); the complete function is `episteme_api_internal.label_changes` (one jsonb envelope), the public one delegates and caps |
| `trials(p_substance_key bigint)` | claims | `trials` (200, 1000) | `aact_r<id>.intervention_substance`, `studies`, `_load_state` of the latest release |
| `faers_counts(p_substance_key bigint, p_from date, p_to date)` | claims | `faers` (500, 5000) | `faers_moiety_quarter`, `faers_quarter_totals`, `faers_moiety_quarter_outcome`, `faers_event_quarter`, `faers_term` |
| `literature_by_mesh(p_substance_key bigint, p_topic text, p_from_year int DEFAULT NULL, p_to_year int DEFAULT NULL)` | articles | `literature` (50, 500) | `article_mesh`, `mesh_tree`, `articles` |
| `graph_neighbours(p_article_id text, p_kind text)` | articles | `graph` (50, 500); scan bound `graph_scan` (20000) | `p_kind`: `cites`, `cited_by` (`article_cites`), `shared_mesh` (major-topic descriptors, rarest first), `trial` (AACT `study_references` by PMID), `label` (`article_chemicals` to the moiety family to `label_substance`) |
| `search_text(p_query text, p_sources text[] DEFAULT NULL)` | articles | `search` (20, 200); scan bound `search_scan` (5000 per partition) | the full-text indexes (section 6.1) |
| `lookup_code(p_system text, p_code text)` | claims | `code` (1, 1) | `code_current` |
| `match_terms(p_question text)` (migration 0018) | term rows: `kind`, `descriptor_ui`, `descriptor_name`, `matched_text`, `matched_term`, `term_kind`, `concept_relation`, `basis` (`exact`), `score`, `mesh_release`, `note` | `resolve` (10, 50); word-run bound `match_ngram_max` (8) | `mesh_term` |
| `suggest_terms(p_vector halfvec(768), p_model_revision text)` (migration 0018) | term rows, `basis` `medcpt`, `score` (inner product), best first | `suggest` (10, 50); `hnsw.ef_search` `suggest_ef_search` (200) | `mesh_term_vec` (HNSW index), `mesh_term` |
| `search_terms(p_descriptor_uis text[], p_sources text[] DEFAULT NULL)` (migration 0018) | articles, `relation` = the descriptor UI that found the article | `search` (20, 200); scan bound `search_scan`; time budget `time_budget_ms` | `mesh_term`, the full-text indexes (section 6.1) |

**Settings.** `episteme_api_internal.source_subset` (licence class per source) and `result_limit` (cap per family) are filled from `config.py` by `python -m episteme.reference.api_settings sync`, so `config.py` stays the only source. `graph_scan` and `search_scan` are not row caps: they bound the rows one call reads. The tunables are `EPISTEME_API_LIMIT_<FAMILY>=<default>,<max>`.

**Changes to these functions.** A migration that adds an API function, or drops and recreates one, must be followed by the roles file and `api_settings sync` (runbook section 5.19.4).

### 3.3 Exposure through MCPg

- **Reader instance.** `scripts/mcpg-episteme.sh <db> --reader` connects as `episteme_api_reader`: restricted mode, DDL and ALTER SYSTEM off, no secondary database. The role has USAGE on `episteme_api` and EXECUTE on its functions, and nothing in `episteme`, `episteme_api_internal` or the AACT schemas. Built-in `pg_catalog` functions stay available.
- **Guards.** The row caps of section 3.2; the scan bounds; a role-level `statement_timeout` (`EPISTEME_API_READER_STATEMENT_TIMEOUT_S`, default 30 s). The reader could raise its own session timeout with `SET`; MCPg's restricted mode is the wall there.
- **Grants.** `src/episteme/data/db/grants/0015_api_roles.sql` (superuser; roles, ownership, PUBLIC revokes), `0015_api_tables.sql` and `0015_api_aact.sql` (the owner role's reads; `api_settings sync` and the AACT load apply them). The reader password is the `.env` key `EPISTEME_API_READER_PASSWORD`, set by the operator.
- **Admin instances.** The everyday and admin MCPg instances are unchanged.

## 4. Versioned rule store

Rules from implementation guides and guidelines are held as packaged JSON, one file per IG version, under `src/episteme/reference/rules/data/`. Each file names its IG, version and source documents with their sha256. Every item keeps the clause of its source. Rule data is read-only after load. `load_rules(ig_id)` loads a file.

| Rule file | Source | Content |
|---|---|---|
| `ich_e2c_r2.json` | `E2C_R2_Guideline.pdf`, the E2C(R2) Q&A, and EU GVP Module VII (Rev 1) | The PBRER sections from the recommended table of contents (E2C(R2) 2.9.2): title page, executive summary, table of contents, sections 1 to 20, appendices A1 to A5, and the EU regional appendix A6 with A6.1 to A6.5 (`region: "eu"`). Each section has `required`, `mah_data` and `clause` |
| `ich_e2b_r3.json` | ICH E2B(R3) IG package v1.11: core data elements and business rules v1.00 (sheet `ICSR`), code lists v2.11, the reference instance | 223 data elements, 27 code lists, the conditional rules that the sheet states in a checkable form, and 71 rules listed under `manual` (not checked). Generated by `python -m episteme.reference.rules.build_e2b`; not edited by hand |

The E2C(R2) file holds the ICH section titles and clause numbers, with notes in our own words. The E2B(R3) file is generated from the ICH sheet and carries its data element names and its rule wording (`condition`, `text`) as published. The ICH notice allows reproduction and adaptation with ICH credit and marked changes, and the owner confirmed the ICH licence (2026-11-09; `02-data-sources.md` section 2.7.1). The `source_docs` of each file give the credit.

Checks:

- `check_sections(rules, headings, region=...)`: missing required section, wrong order (headings not in the longest ordered run of rule positions), duplicate section. Heading match is case-insensitive and punctuation-insensitive; the leading section number is optional.
- `check_mah_markers(rules, sections, strict=...)`: every `mah_data` section must hold the marker `MAH data required`. With `strict=True` (the PBRER gate), the marker must be the whole body.
- `check_icsr(xml_bytes, region=...)`: section 8.

**`mah_data` sections.** 5, 5.1, 5.2, 6, 6.1, 6.2, 6.3, 12, A1, A2, and in the EU appendix A6.3 and A6.4. Sections 6.1, 12, A6.3 and A6.4 go beyond the three groups of the spec (exposure, own case tabulations, CCSI). The source text supports each one; the owner agreed to keep them (2026-11-10).

## 5. Minimal harness

The full agent harness is programme project 6. PBRER v1 needs a minimal one (`src/episteme/harness/`):

- **Model server.** Any server with an OpenAI-compatible chat API and tool calls, for example the llama.cpp server with the GGUF. The URL is `EPISTEME_HARNESS_BASE_URL`.
- **Tool schema.** `TOOLS` in `harness/loop.py`: OpenAI-style function schemas for `resolve_entity` and the six lookups. `tenant` and `caller` are not in the schema: the loop adds them to each call and drops any value the model sends for them. Stage B tool examples use this same schema; their batch manifest records its hash (`TOOLS_SHA256`).
- **Loop.** `run(messages, call_tool=..., post=..., max_tool_calls=..., tenant=..., caller=...)` chats until the model answers. Each tool call counts toward `max_tool_calls`. When the caller does not give it, `run` reads `EPISTEME_HARNESS_MAX_TOOL_CALLS`. When the budget is spent, the loop asks once more with no tools. An argument error (`ToolArgumentError`) or a database error goes back to the model as a fixed text that names the tool; any other error stops the run. `make_call_tool(conn, ...)` needs an autocommit connection. On a connection that is not autocommit, a database error rolls the transaction back before it goes to the model.
- **Post-answer check.** `check_answer(answer, results)` in `harness/check.py` returns every date (`YYYY-MM-DD`, `DD Month YYYY`, `YYYY/MM/DD`, `DD/MM/YYYY` or `MM/DD/YYYY`), NDC, UNII, NCT id, PMID, EMA PSUSA procedure number (with or without `EMEA/H/C/`) and integer count above 9 in the answer that no claim value, claim text, record key, release id, coverage note or missing dataset states. A slash date with the day and month in unknown order passes when one of its two readings is stated.
- **Router.** `route_claim(claim, resolve)` returns `("lookup", <function>)` when the claim names an entity that `resolve` matches and holds a trigger term of `FIELD_TERMS`; else `("model", None)`. It makes no model call. It tries at most `max_candidates` candidate names; when the caller does not give it, it reads `EPISTEME_HARNESS_MAX_CANDIDATES`.

### 5.1 Question-answering harness (as built)

Built 2026-12-02 in `src/episteme/harness/qa/` (spec `superpowers/specs/2026-12-02-qa-harness-design.md`; plan `superpowers/plans/2026-12-02-qa-harness.md`). The PBRER harness above is not changed. The model is a setting: Qwen3-4B on a local llama.cpp server now, the fine-tuned model later. Operator steps: runbook section 5.23.

| Module | Role |
|---|---|
| `model.py` | The only place that builds the PydanticAI model (OpenAI-compatible, no client retries, temperature 0.0, seed 7). `check_server` reads `/v1/models` and refuses when the server is down or does not list `EPISTEME_HARNESS_MODEL`. It returns the models list and the `build_info` and `model_path` of llama-server `/props` for the trace snapshot. |
| `evidence.py` | The evidence store of one run (thread-safe) and `GAP_PREFIXES`, the one list of gap notes. |
| `tools.py` | The 13 tools: `translate_question`, `find_terms`, `search_passages`, `literature_by_terms`, `literature_by_substance`, `resolve_entity`, `approval_status`, `safety_actions`, `current_label`, `label_section_text`, `label_changes`, `trials`, `faers_counts`. |
| `plan.py` | The typed plan and its check. |
| `answer.py` | The typed answer, the post-answer checks and `finalize`. |
| `run.py` | One question end to end, the limits and the trace events. |
| `trace.py` | One JSON file per question. |
| `score.py` | Per-question scores and the stage-close gate. |
| `build_facts.py` | Freezes the required facts of the drug-fact questions. |
| `__main__.py` | The commands `ask`, `verify` and `build-facts`. |

**Tools.** Every tool calls a public `episteme_api.*` function as the reader role, through one reader connection with a lock (or the passage search of `QuestionService`). No tool takes SQL text. A descriptor UI must come from `translate_question` in the same run, a `substance_key` from `resolve_entity`, a label article id from `current_label`. A bad argument gives the model a precise retry message. A database error or any other exception in a tool becomes a gap note `tool error: <tool>: <first line>`; the run goes on. A tool result shown to the model is cut to `EPISTEME_QA_TOOL_RESULT_CHARS`: for `search_passages`, texts and titles are cut down to `EPISTEME_QA_TOOL_TEXT_FLOOR_CHARS` (400), then the last items in result order are dropped (gap note `capped: <k> of <n> items shown (result size)`); only a last item is cut below the floor. The other tools cut texts to nothing before they drop items: their items keep a `value`. The full result stays in the evidence store. Without a period in the question, the period is 1900-01-01 up to the run date, with the gap `period not given; used <from> to <to>`.

**Run.** Two typed model steps under one request budget. The plan step returns at most `EPISTEME_QA_MAX_SUBQUESTIONS` sub-questions and `EPISTEME_QA_MAX_HOPS` tools; the plan check rejects a tool outside the allowed set. The answer step returns `statements` (`text`, `cites`), `gaps` and `status` (`answered` or `no_supported_answer`). Limits: model requests, tool calls, wall clock. A limit gives status `limit` with no answer; any other exception gives status `error`. Failing checks are counted by our code: after `EPISTEME_QA_ANSWER_RETRIES` retries, `finalize` removes the failing statements and adds the gap `a statement was removed: not supported by the sources`. A failing model ends in `finalize` or `limit`, never in a framework retry error.

**Post-answer checks (per statement).**

1. It cites at least one id. Every cited id is in the evidence store of this run. A combined citation is parsed id by id (an id may hold commas); an id that differs only in case resolves when exactly one stored id matches; an id written in the text is also cited.
2. Every date, id and count that the existing `check.py` scanner finds is stated by the cited evidence or the question. Decimals are always checked. A single digit is checked only with a unit, a percent sign or `n =`. Plain counts are not checked (ruling R9).
3. At least 2 content words, with an overlap of at least `EPISTEME_QA_SUPPORT_MIN_OVERLAP` with the text of the cited evidence (lexical, stemmed, no second model). A negation in the statement must be in the cited evidence.
4. Each cited evidence item has provenance and a confidence basis. The harness attaches them; the model does not write them.

Whole answer: every gap note of the run is in `gaps` (a tool note that starts with a `GAP_PREFIXES` entry; method notes such as `terms used:` are not gaps); status `no_supported_answer` has no statements.

**Background part.** The answer may carry `background`: general medical knowledge that no tool result states. It is never cited. `background_findings` rejects an item with one of three problems: `citation in background` (an id of the text patterns or of the store), `quote in background` (a span in double quotes of 4 words or more) and `tool value in background` (a number that an evidence item states). `finalize` removes the failing items into `background_removed` and renders the rest under the heading "Background (not sourced; model knowledge)", after the statements and before the gaps. Background does not change `status`. In `ask` mode the trace stores only `background_count` and `background_removed` as counts.

**Scores and gate.** `tools_ok`, `terms_ok`, `facts_carried`, `invented`, `unsupported_removed`, `gaps_honest`. `invented` counts values and ids in the model's last answer, before `finalize` removes statements, not values fixed during retries (ruling R15); gaps the model writes are value-checked too. A fact is carried by a kept statement that holds its value and cites a result of the same tool that states it (ruling R17). `gaps_honest` reads only the model's own gaps, not the notes `finalize` adds (ruling R18). With `--repeat`, `invented_zero` and `no_errors` cover both runs (ruling R19). The gate (`score.gate`): `invented_zero`, `gaps_honest_all`, `tools_terms_90` (both `tools_ok` and `terms_ok` on the same question, ruling R16), `facts_carried_80`, `no_errors`, `repeatable_90`. The verification set is `tests/reference/data/qa_verification.json`: 41 literature, 12 drug-fact and 8 gap questions. The required facts are frozen from `episteme` by `build-facts` with their date.

**Trace and personal data.** One JSON file per question under `EPISTEME_QA_TRACE_DIR/<date>/`. `verify` stores full traces (the questions are ours). `ask` stores only an HMAC-SHA256 of the question (key `EPISTEME_QA_HMAC_KEY`, at least 32 characters) and the tool and check records with fixed labels; tool result digests and cites that are not evidence ids are HMACs too; `translate_question` writes no question log in `ask` mode (`QuestionService(log_dir=None)`). The hash-chained audit trail of `11-gxp-data-integrity.md` comes with the redaction gate, before any real user question.

**Stage result (2026-12-08).** On the prototype machine (Qwen3-4B, CPU, context 8192) the gate did not pass for capacity reasons: 21 of 49 questions hit the model request timeout and 3 exceeded the context; gaps were honest on every question, and the checks removed the one cited id that no tool gave. The owner accepted this as the prototype baseline; the gate is rerun on larger hardware. Details: drift log, `project-incubation-baseline.md`.

**Limits of this stage.** A running tool call is bounded only by the database statement timeout (passage search 120 s, other reader calls 30 s); a thread cannot be stopped. The `label_changes` questions of the verification set (gap-2, gap-6, gap-7, gap-8) cannot have change facts: `episteme` holds one DailyMed snapshot (2026-11-10), so they are gap questions until a second snapshot exists (ruling R13).

## 6. Literature retrieval without vectors

Exact lookup needs no vectors. **Corrected (2026-11-17):** pgvector 0.8.7 is installed on the PostgreSQL 19beta3 build machine; pg_search is not. No vector column or vector index is built on the literature. The MeSH vocabulary has vectors for term suggestions only (section 6.2).

**As built.** `literature(conn, substance_key, topic, ...)` (SQL function `literature_by_mesh`) matches a PubMed record when one of its MeSH descriptor names (`article_mesh`) equals a preferred name or synonym of a member of the substance family. `topic`, when given, matches the descriptor itself and every descriptor below it in `mesh_tree`, or a qualifier name of the same record (for example `adverse effects`; a topic that is no descriptor gives a note). Only the topic is expanded; the substance side keeps the v1 rule. Results are newest first, with record key `pmid:<pmid>`; `p_from_year` and `p_to_year` filter by year. The lookup needs the operator-built index `article_mesh_lower_name_idx` (runbook section 4.6).

**Citation and other edges.** `graph_neighbours` (section 3.2) goes one hop by live joins: citations both ways, articles that share a major-topic descriptor, trials that cite the PMID, and labels of the substances among the article's MeSH chemicals. No edge table is precomputed; that is decided from the use of this version.

### 6.1 Full-text search

- **Coverage.** Title and abstract for `pubmed`, `pmc`, `openalex` and `bookshelf`; title, abstract and the full stored text for `dailymed` and `ema_epar`. **As built:** `europepmc_preprint` is not covered: its rows are in `article_body_default` with the structured sources, which has no index. `pubchem` and the structured sources are not covered.
- **Mechanism.** One expression GIN index per `article_body` partition over `episteme_api_internal.fts_doc(source, title, abstract, body_text, text_override)` (`english` configuration). No column stores the vector, so no text is stored twice. The function reads the stored columns, because the virtual `text` (migration 0014) cannot be indexed.
- **Query.** `search_text` parses with `websearch_to_tsquery` only (input cut at 1000 characters). It searches only partitions with a valid index (the others give a note and a `missing` row), ranks the first `search_scan` matches of each partition with `ts_rank_cd`, and orders by score, then `article_id`.
- **Build.** One partition at a time, `CREATE INDEX CONCURRENTLY`, smallest first, with a free-space and a quiet-database check (runbook section 5.19.2).

### 6.2 Question to standard terms (as built)

Design: `docs/superpowers/specs/2026-11-24-question-to-mesh-terms-design.md` (owner direction of 2026-11-24). Operator steps: runbook section 5.20. It replaces the semantic search of the earlier plan. No article vectors are built: a search on article vectors cannot state the terms that it used.

**Owner rule.** Every search states the standard terms that it used and the exact query text, so the search can be repeated exactly. A missed record can be traced to the terms that were searched.

- **Vocabulary.** `episteme.mesh_term` holds the name and every entry term of every concept of each MeSH descriptor (desc2026), with `term_norm` (lower case; every character that is not a letter or a digit becomes a space; spaces collapsed; SQL and Python give the same result), the concept relation (`NRW`, `BRD`, `REL`, or NULL for the preferred concept) and `mesh_release`. The `mesh` graph phase fills it. One release is kept. Supplementary concept records are not loaded: substances go through `resolve_entity`.
- **Vectors.** `episteme.mesh_term_vec` holds one vector for each descriptor (name plus the scope note of the preferred concept) and one for each entry term. The MedCPT article encoder makes them (768 dimensions, `halfvec`, inner product, HNSW index). `run_pipeline.sh mesh embed` fills it in batches; a stopped run continues where it stopped. The stale delete and each batch write one audit row in the same transaction as their change. Each row stores the model, the model revision and the MeSH release.
- **Exact step.** `match_terms(question)` finds every MeSH term whose `term_norm` occurs in the question as a run of whole words, longest first, at most `match_ngram_max` words. A word is used by one match only. One-word stop words do not match. The words left over come back in one note `unmatched: <words>`.
- **Suggestions.** Only when words stay unmatched, the caller embeds the question with the MedCPT query encoder and calls `suggest_terms(vector, model_revision)`. The function gives the nearest descriptors (best score for each descriptor) with `basis` `medcpt` and the score. It refuses with one note when the revision is not the revision of the stored vectors (the caller passes the article-side revision of the active model), or when the vectors and the terms come from different MeSH releases.
- **Confirmed search.** `search_terms(descriptor_uis, sources)` builds one `tsquery` for each descriptor from its name and the terms of every concept (`websearch_to_tsquery` for each term, joined with OR) and runs it on the full-text indexes of section 6.1. One note for each descriptor states `terms used: <UI> <name>; query: <tsquery text>`. The candidates of each descriptor and source are the first `search_scan` matches by `article_id`, then ranked; a full candidate set gives the note `capped: first <n> matches by article_id of <source> for <UI>`. The same terms on the same data release give the same rows. When the time budget (`time_budget_ms`) is spent before a step starts, the function returns no article rows, only a note `not run: ...; search with fewer terms`. It never returns a partial result. At most 20 descriptors per call.
- **MCP server.** `episteme.reference.question_mcp` (`scripts/question-mcp.sh`) is a small stdio MCP server. It connects as `episteme_api_reader`. `translate_question(question)` runs the exact step, then the suggestions when needed, and returns the exact terms first, then the suggestions, with the basis, score, model revision and MeSH release of each, and a `confirmation_id`. `search_confirmed(confirmation_id, ...)` asks the person, not the agent, through an MCP elicitation form; only the ticked terms are searched (`search_terms`, and `literature_by_mesh` for each accepted descriptor when a substance key is given). A client without elicitation, a decline or a cancel gives no search. A search call that does not finish in the time budget (`not run:` or `partial:` note) gives the status `not_run` and no rows from that call; its notes stay in the provenance with the call that gave them. A confirmation from an older MeSH release gives `stale_confirmation` and no search. The result carries a provenance block: the question, every proposed term with its basis, the accepted and the rejected terms, the exact queries and the release ids. A local JSON-lines log (`EPISTEME_QUESTION_LOG_DIR`) keeps one line for each translation and each confirmation, with `confirmed_by: "user via MCP elicitation"`.
- **Model.** MedCPT (NCBI), pinned revisions in `config.py`; licence in docs/02 section 2.8. The models are downloaded once by an operator step. A term-model comparison over the acceptance list (`tests/reference/data/question_terms_acceptance.json`) chooses the model by measurement. **Decision (owner, 2026-11-26): keep MedCPT.** The comparison with `bge-base-en-v1.5` (41 questions, exact search, top-10 all / any) gave MedCPT 68.3% / 85.4% and bge-base 63.4% / 82.9%. MedCPT finds acronyms better (any-hit 92.3% against 69.2%); bge-base finds long descriptions better (86.7% against 66.7%). The person confirms the terms, so the top-10 shortlist counts most. The full results are in the drift log.
- **Vector-index policy (owner, 2026-11-26).** A heavy vector set uses a quantized index (the TurboQuant family). A small set stays on pgvector `halfvec` HNSW. The MeSH vocabulary (267,012 vectors) is a small set. The article-side vector sets of later phases are heavy sets (section 12).
- **Trial of 2026-11-26: pg_turbovec 2.16.4** (`D:/episteme/_runlogs/stage33-turbovec/results.json`). 267,012 MedCPT vectors (`halfvec(768)`), 200 queries, recall@10 against exact search:

  | index | size | build | recall@10 | query mean / p95 |
  |---|---|---|---|---|
  | pgvector HNSW | 547 MB | 73 s | 0.9925 | 1.26 ms / 2.37 ms |
  | pg_turbovec, flat 4-bit | 110 MB | 20 s | 0.9835 | 55.8 ms / 71.6 ms |

  The quantized index is 5 times smaller. At this size HNSW is faster and its recall is higher, so the vocabulary stays on pgvector. The extension builds on Windows with PostgreSQL 19 only with local patches (`D:/episteme/_installers/pg_turbovec/2.16.4/windows-msvc-local.patch`; one real fault: a 32-bit `off_t` seek offset). MCPg has no tools for it yet: feature request devopam/MCPg#381.
- **Why pgvector here.** The vocabulary index holds a few hundred thousand vectors. pgvector `halfvec` HNSW is small and recall is high enough at this size. A suggestion is a proposal for the person, not a search result, so the recall of the index does not decide what is searched.
- **Earlier findings kept.** Full-scope article vectors would be about 158 million vectors (2026-11-17). In the 1M-abstract bake-off (`D:/episteme/_bench/vecbench/REPORT.md`), TurboQuant with re-ranking reached recall 0.996 to 0.999 and pgvector `halfvec` HNSW 0.95 to 0.98 (about 586 GB at full scope). **Corrected (2026-11-26):** a TurboQuant-type extension now runs on PostgreSQL 19: pg_turbovec 2.16.4, with local patches on Windows (trial above).

### 6.3 Passage search with context (as built)

Design: `docs/superpowers/specs/2026-11-26-passage-search-design.md` (owner decisions of 2026-11-26 and 2026-11-27); the candidate step is replaced by `docs/superpowers/specs/2026-12-01-passage-search-mesh-first-design.md` (migration 0021). Operator steps: runbook section 5.21. Code: `src/episteme/data/pmc/passages.py` and `load_passages.py` (parse and load), `src/episteme/data/db/bm25_index.py` (index builds), migration 0019 (SQL), `src/episteme/reference/medcpt_rerank.py` (re-rank), `passage_results.py` (ordering), `question_mcp.py` (tool), `src/episteme/bench/passage_acceptance.py` (acceptance).

The question is the same as in section 6.2: a reviewer asks in their own words, the person confirms standard MeSH terms, and the search runs on the confirmed terms only. The new part returns the passages of articles, with their place in the article, so the reviewer can read the evidence and not only a list of records. The owner rule of section 6.2 holds: every result states the terms and the exact query text.

- **Decision.** Approach A: confirmed MeSH terms, BM25 (`pg_textsearch`), then the MedCPT cross-encoder. Approach B (stored passage vectors in a quantized index) comes later, in front of A (section 12).
- **Passage store.** `episteme.article_passage` holds one row for each passage of a PMC article: `article_id`, `source`, `ord`, `section_path` (for example `Results > Adverse events`; `Abstract` for abstract parts; `Body` when the XML has no section), `kind` (`title`, `abstract`, `paragraph`, `caption`, `table`), `text`, `n_words` and `source_file` (`input_key` of the XML file). `pmc passages` builds it from the raw JATS XML, because the stored `body_text` lost its structure. One passage is one paragraph. A long paragraph splits at sentence ends at `passage_max_words` (300). A short one merges with the next one of the same section below `passage_min_words` (20). Each PMC id bucket is one transaction with an audit row; a re-extract of one file replaces its passages only.
- **No text stored twice: not changed.** The passages hold the same words as `body_text`. Owner decision Q1 b: keep both copies for now (about 30 GB extra). This change does not touch `body_text`, `fts_doc`, the PMC full-text index or the `text` column. The single store is a follow-up design (section 12).
- **Abstract tier.** PubMed abstracts are not copied. A BM25 expression index on `article_body_pubmed` over `abstract_doc(title, abstract)` serves them. One abstract is one passage (`section_path` `Abstract`).
- **Query (articles first, migration 0021).** **Supersedes** steps 1 to 3 of section 6.3 of the 2026-11-26 spec (the scan of the whole passage and abstract indexes). Design: `docs/superpowers/specs/2026-12-01-passage-search-mesh-first-design.md`. Why: the full-scale acceptance of 2026-12-01 failed its gate (5 of 41 questions `not run`, SQL median 12.3 s, call maximum 77 s on 35.9 million passages). `episteme_api.search_passages(descriptor_uis, include_narrower)` builds one `tsquery` for each confirmed descriptor, as `search_terms` does (`descriptor_tsquery`). The helper `episteme_api_internal.passage_candidates` then finds the qualifying articles of each tier. Owner decision Q2 a is kept: an article qualifies when every confirmed descriptor is met, in the article, by its MeSH indexing (MeSH route) or by a match of the query in its title and abstract (text route); this AND runs before the cap. The newest `candidate_articles` (500) qualifying articles of a tier are kept (`year` descending, then `article_id`), and a full cap gives the note `capped: <n> newest articles of <tier>`. The abstract tier walks PubMed in year bands, newest first, on the year index `article_body_pubmed_year_idx`. Only the passages and abstracts of the kept articles are scored: a passage is a candidate when it matches any descriptor; the BM25 score is computed outside an index scan with the statistics of the BM25 index. Each row states its `basis` (`mesh`, `text` or `mesh+text` for each descriptor). The candidate step starts with the rarest descriptor (fewest `article_mesh` rows) and checks each other descriptor only on the articles still in the result, by key; the order does not change the result. **Stated limit:** an article that matches only in its body text, with no MeSH indexing and no title or abstract match, is not found; every searched result has the note `limit: an article that matches only in its body text is not found`. The abstract tier scores every qualifying record, also one found by MeSH only (BM25 score 0 is possible and `matched_descriptors` can be empty). `capped` can report a cap when exactly the cap qualify; it never misses one. The abstract tier bands on `articles.year` (MeSH route) and `article_body.year` (text route). The PubMed loader writes the same year to both, but `enrich_from_lite` updates `articles.year` (by PMCID) and never `article_body.year`, so the two can differ. Samples on `episteme` (2026-12-01): PubMed 0.1% (39,323 rows) and PMC 2% (18,693 rows) had 0 rows with two different years, 0 with year 0 and 0 with a NULL year. A record with two different years is found once (newest band wins) and may be missed in an AND of a MeSH descriptor and a text descriptor. Year 0 (the loader value for no year) is in the last ranged band; the `year IS NULL` band is empty in production. `bm25_chunks` and the `passage_scan` family stay in the database, unused by `search_passages`. Operator steps: runbook section 5.21.10.
- **Narrower terms.** Owner decision Q3: the descriptors below a confirmed descriptor in `mesh_tree` are added only when `include_narrower` is true. At most `narrower_max` (50) are added in all. A note lists them.
- **BM25 stage.** The filter is `text @@ query`. The order is `text <@> to_bm25query(<ranking text>, <index>)`. The ranking text lists each distinct word once, because the trial showed that repeated words count extra. Every function that filters through a BM25 index sets `default_text_search_config = 'pg_catalog.english'` (pg_textsearch refuses a Boolean index scan when it differs). Each tier keeps the first `bm25_candidates` (200) candidate passages by score. (Migration 0019 split a long query into chunks of at most 64 operands (`bm25_chunks`) and read the first `passage_scan` matches of the index. Migration 0021 does not search the index, so it needs neither; both stay in the database.)
- **Tiers.** Strict: full-text articles (articles with rows in `article_passage`) first, then abstract-only records. BM25 scores of the two indexes are never compared. A PubMed record whose PMID or PMCID belongs to a full-text article in the result is not shown again.
- **Re-rank.** The caller (`question_mcp`) scores `(question, passage)` pairs with `ncbi/MedCPT-Cross-Encoder` (pinned revision, CPU, local cache only, no contact to the Hub; only `medcpt download --model cross` downloads). **Decision (owner, 2026-11-27):** on the laptop CPU only the top `rerank_max` (10) BM25 candidates of each tier are scored, each pair cut to `rerank_max_tokens` (256) tokens (`EPISTEME_RERANK_MAX_TOKENS`). Below the top 10, the BM25 order stays. One `rerank_budget_ms` (8000) covers both tiers. The clock is checked before each batch: when a batch would start late, the call returns the BM25 order for all candidates with the note `not reranked: budget`, never a mix. The measured speeds are in runbook section 5.21.8.
- **Order and repeat.** Inside a tier, scored passages come first by cross-encoder score, then the others in BM25 order. **Decision (owner, 2026-11-30):** a raw table passage (`kind` `table`) counts with `table_passage_weight` (0.5, `EPISTEME_TABLE_PASSAGE_WEIGHT`): the selection of the top 10 and the BM25 order use `bm25_score * weight`, and the re-rank uses `sigmoid(cross-encoder score) * weight`; each passage states its `weight` and its raw scores. The SQL and the stated query do not change. An article takes the place of its best passage. The result has at most `passages_per_article` (3) passages for each article and `max_articles` (20) articles. Ties break by `article_id`, then `ord`. Each passage shows which score placed it (`scored_by`). The same terms on the same data release give the same result.
- **Never partial.** A SQL step that would start after `passage_time_budget_ms` (110 s; migration 0023 seeds 45 s and `api_settings sync` applies 110 s, owner decision 2026-12-02; the other lookups keep `time_budget_ms`, 20 s) returns no rows and the note `not run: time budget; search with fewer terms`. A missing or invalid BM25 index gives `missing index: <name>` and an empty tier, never a table scan.
- **Provenance.** Each result states the descriptors, the query text, the data release, the index names, the cross-encoder model and revision, the settings used and the notes.
- **Full context.** `episteme_api.article_passages(article_id)` returns the whole article in reading order, with the section path of each passage, and the identifiers (PMID, PMCID, DOI). No URL is stored in code.
- **Tool.** `question_mcp` has the tool `search_passages(confirmation_id, include_narrower, max_articles)`. It uses the terms that the person confirmed with `search_confirmed` (kept in memory, in the same process). A `confirmation_id` that was never confirmed, or that the server forgot after a restart, gives `not_confirmed` and no database call. A new MeSH release gives `stale_confirmation`. The tool writes one log line, like `search_confirmed`. The reader MCPg instance can call the SQL function directly; it has no re-rank.
- **Measured (2026-11-27, `episteme_test`).** `pmc passages --max-files 200`: 201 articles, 5,438 passages, 0 failed files. Acceptance set: 7,537 PMC articles with 307,708 passages and 129,523 PubMed abstracts. BM25 builds: passages 77 MB in 38 s, abstracts 57 MB in 33 s. 41 questions, each twice: 41 of 41 searched, 41 of 41 re-ranked, 41 of 41 identical on repeat. Whole call: median 8.4 s, p90 11.7 s, maximum 16.9 s (SQL median 1.5 s; re-rank median 6.8 s). Trial of pg_textsearch 1.6.0 on 728,563 PubMed title and abstracts, 30 MeSH queries, top 200: GIN with `ts_rank_cd` 304 MB, build 160 s, 247 ms mean (854 ms p95); BM25 331 MB, build 200 s, 40 ms mean (124 ms p95). The match sets are identical (11 of 11 queries with at most 200 hits); the top-20 overlap is 42% and the top-200 overlap 78%. MCPg has no tools for pg_textsearch yet: feature request devopam/MCPg#382.
- **Measured at full scale (2026-12-01, `episteme`, 35.9 million passages): gate failed** for the 0019 query (5 of 41 `not run`, 4 repeat failures, SQL median 12.3 s, call maximum 77 s; `D:/episteme/_runlogs/stage38-passage-accept-prod/`). The articles-first step replaces it; the gate is run again (runbook section 5.21.7).
- **Open.** The full passage build (about 25 to 38 million passages; passage index 6 to 10 GB; PubMed abstract index about 18 GB) waits for the delete of the old cluster `E:\pgdata`. One raw table passage ranked third for "MI with ibuprofen": decided 2026-11-30, table passages get the weight 0.5 (see Order and repeat).

## 7. PBRER v1

- **Input:** a substance (the `resolve_entity` result) and a reporting interval.
- **Facts:** `assemble_facts(lookup, substance, start, end, tenant=..., caller=...)` runs the lookups of `SECTION_SOURCES` and keeps one merged result per section. With no resolved substance, no lookup runs and every source section states the gap.
- **Skeleton:** `skeleton(facts, region=...)` gives every E2C(R2) section in rule order. A source section holds claim lines with provenance, or its coverage gaps (`Coverage gap: ...`, `Coverage note: ...`). A `mah_data` section holds `MAH data required` and nothing else. A prose section holds the placeholder `[skeleton] to be drafted from the facts in the sections above.`; a section with no mapped source holds `[skeleton] no public source is mapped to this section in v1.`
- **Gate:** `gate(draft, region=...)` runs `check_sections` and `check_mah_markers` (strict). A draft that fails is not shown as a draft; the findings are shown instead. `gate_parts` gives the two parts apart.

| PBRER section | Source (as built) | Route |
|---|---|---|
| 2 Worldwide marketing approval status | `approval_status` | Lookup |
| 3 Actions taken for safety reasons | `safety_actions` | Lookup |
| 4 Changes to reference safety information | `current_label`, `label_changes` (the interval as `p_from` and `p_to`). Safety-section changes in the interval first, then other US changes in the interval, the US changes effective before the interval (own heading), EU revisions, the current label sections, the basis line and the notes. The order uses the claim flags. The gap note of `current_label` stays only when no two kept releases bracket the interval | Lookup and gap |
| 7 Clinical trial findings | `trials` (all sponsors; not interval-filtered; a fixed coverage note says so) | Lookup |
| 9 Other clinical trials and sources | `faers_counts`, under the label `US public spontaneous reports (FAERS)` | Lookup, labelled public |
| 11 Literature | `literature` (not interval-filtered; a fixed coverage note says so) | Retrieval with citation |
| 5, 6, 12, A1, A2 and subsections; EU A6.3, A6.4 | none public | `MAH data required` |
| 15 to 19 and subsections | the facts above | Model prose |

**As built.** The gate does not reject `[skeleton]` placeholders in v1: a section not drafted is not an invented value. `unfilled_sections(draft)` lists them.

## 8. E2B(R3) ICSR scope

`check_icsr(xml_bytes, region="ich")` in `reference/rules/icsr.py` checks one ICSR batch against `ich_e2b_r3.json`:

- **In scope:** mandatory data elements; the conditional rules that the ICH sheet states in a checkable form; code lists; lengths and formats; date precision; batch and message header consistency; MedDRA code shape (8 digits) and a present MedDRA version. Malformed XML gives one `parse` finding, not an exception. XML with an external entity is refused.
- **Out of scope:** a full ICSR tool, gateway submission, acknowledgements, certification against FDA or EMA validators, and any MedDRA term lookup (MedDRA is licensed; Episteme holds no licence).
- **As built.** There is no XSD step. The example and reference instances of the IG package are the acceptance set. `region="fda"` and `region="eu"` return one finding each (`FDA regional rules not loaded`, `EU regional rules not loaded`).

## 9. SFT data path

Section 6.4 of `10-data-sources-runbook.md` has the operator steps. In short:

- **Base model.** 1 to 4B, Apache 2.0 or equivalent (`02-data-sources.md` section 2.8). The same evaluation runs on two sizes; size is chosen from measurement.
- **Stage A (continued pre-training).** `build_slice` in `src/episteme/sft/slice.py` samples the materialised corpus shards by weight (`EPISTEME_SFT_MIX_WEIGHTS`; empty means proportional). It refuses shards of `corpus_excluded_sources` and any row whose `subset` is not `commercial`. Tokens are whitespace tokens; the real tokenizer runs on the GPU host.
- **Stage B (instruction examples).** `generate_batch` in `src/episteme/sft/batch.py` writes four kinds: `grounded_qa`, `tool_draft`, `rule_check`, `abstain` (reason `MAH data required` or `unverified`). The teacher writes only the text around the grounding that the input row supplies. Each example passes deterministic checks before it is kept (`src/episteme/sft/checks.py`): format, citation quotes the passage, exact values, rule-store structure. A failure is counted by reason in the batch manifest and is not trained on.
- **Licence gate per row.** `grounded_qa` and `abstain` need `subset = commercial` and a source outside `corpus_excluded_sources`. `tool_draft` takes the licence from the data: every source named in the provenance of the tool results must be `commercial` in `config.LOOKUP_SOURCE_SUBSETS` (`02-data-sources.md` section 2.7.2). `rule_check` rows carry `source = pbrer_skeleton`, `subset = commercial` and the tool results of their skeleton; those claim sources pass the same check.
- **Teacher.** An OpenAI-compatible API (`TEACHER_BASE_URL`), DeepSeek by default. A hard token cap (`EPISTEME_TEACHER_BUDGET_TOKENS`) is checked before every request. The API key (`EPISTEME_TEACHER_API_KEY`) never reaches logs, `repr` or exception text. Only public data is sent.
- **Restart.** `requests.jsonl` is an append-only ledger of paid requests. A re-run skips rows that were kept or paid for and never truncates `examples.jsonl`.
- **Manifests.** Every slice, batch and training round writes a manifest (`src/episteme/sft/manifest.py`) with inputs, counts, teacher, budget used and a `config_hash`.

### 9.1 SFT round 1 (as built, 2026-12-09)

Spec: `superpowers/specs/2026-12-08-sft-round1-design.md`. Operator steps: `10-data-sources-runbook.md` section 6.5.

- **Example kinds.** The teacher writes `grounded_qa`, `background`, `abstain` and `tool_question` (`src/episteme/sft/batch.py`). `medquad` comes from MedQuAD without a teacher (`src/episteme/sft/medquad.py`; CC BY 4.0, the 9 collections with answers, one pinned commit). `tool_use` is a harness run with the teacher as the agent model (`src/episteme/sft/trajectories.py`): the plan step and the answer step become two training records.
- **Harness format.** `src/episteme/sft/render.py` renders every kind except `medquad` as a harness conversation in OpenAI chat format, with the harness tool schemas of one model profile. `grounded_qa` calls `translate_question`, then `search_passages`, then `final_result`. `abstain` and `background` call only `translate_question`, then `final_result`: a passage search for 4,000 records takes too long on the laptop. `medquad` stays plain chat. The `grounded_qa` passage is one chunk of a slice row, cut by the passage search chunker (id `<article id>#<n>`), within the tool reply cap. The answer gaps are the gap notes of the tool replies (the notes `finalize` would add). SFT trains one example per assistant turn, with the prompt rendered as at inference (thinking off) and the loss on the turn only; an example over `max_seq_len` is dropped and counted.
- **Licence.** As above, plus: an article or passage item in a `tool_use` run is licensed per row (its provenance `license` must map to `commercial`). `literature_by_terms` and `literature_by_substance` give no per-row licence, so runs that use them are dropped (fail closed).
- **Assembly.** `src/episteme/sft/dataset.py`: `convert` renders the batches, `assemble` samples each kind to its target and splits by source row (90/5/5, `split_of`). A record from MedQA, MedMCQA or PubMedQA stops the round. `cpt_chat.jsonl` holds the train records of the Stage A chat mix (5 percent).
- **Training.** `src/episteme/train/` (Unsloth, LoRA): `cpt` and `sft` read a config of `train/configs/`, save to a private Hub repository per stage at least every 30 minutes, resume from its `last-checkpoint`, and write a run manifest with the push count. SFT starts from the merged CPT model. `export` merges the SFT adapter onto it, writes GGUF (Q4_K_M, Q5_K_M) and the model card. `mcq` scores the evaluation-only benchmarks. The GPU host installs only `src/episteme/train/requirements-r1.txt` and runs with `PYTHONPATH=src`.
- **Keep rule.** `python -m episteme.harness.qa compare` applies spec section 7.3 to two `verify --repeat` results and the benchmark files.

## 10. Evaluation

- **Cases.** `build_cases` in `src/episteme/bench/pbrer_cases.py` builds one case per newest `ema_psusa` record whose substance names all resolve and all lead to one moiety family. Several substances of one family (for example a salt and its base) give one case. Interval: the 12 months before `event_date`. Expected facts and gaps come from the lookups at build time. Case id: `psusa-` plus the first 12 hex digits of the SHA-256 of the record key. A case counts only after the owner sets `reviewed_by_owner: true`.
- **Runner.** `python -m episteme.bench.runner --cases benchmarks/pbrer --out <dir>` scores the reviewed cases and writes `scores.json`: `sections_ok`, `mah_markers_ok`, `invented_values`, `facts_found`, `gaps_reported`.
- **Connection.** The runner connects through `dsn_from_settings` (the DB-mode guard) and `connect_kwargs` (the `application_name` tag), with autocommit and `default_transaction_read_only=on`.
- **As built.** The runner's command line scores the deterministic skeleton (no model call). This is the baseline that a model draft has to beat. A producer that drafts with the GGUF through the harness loop is not on the command line yet; code can pass one to `runner.main(produce=...)`.
- **Release gate (spec section 10).** A model ships only if it beats the base model with the same tools on these measures and has zero invented exact values.

## 11. Configuration

All keys are read in `src/episteme/config.py`. Endpoint URLs live in `scripts/data/_lib/sources.env`.

| Area | Keys |
|---|---|
| Teacher | `TEACHER_BASE_URL` (sources.env), `EPISTEME_TEACHER_API_KEY` (secret, in `.env`), `EPISTEME_TEACHER_MODEL`, `EPISTEME_TEACHER_BUDGET_TOKENS`, `EPISTEME_TEACHER_MAX_TOKENS`, `EPISTEME_TEACHER_REQUEST_TIMEOUT_S` |
| Stage A mix | `EPISTEME_SFT_MIX_WEIGHTS` (`source=weight,...`) |
| Harness | `EPISTEME_HARNESS_BASE_URL`, `EPISTEME_HARNESS_MAX_TOOL_CALLS`, `EPISTEME_HARNESS_MAX_CANDIDATES`, `EPISTEME_HARNESS_REQUEST_TIMEOUT_S` |
| Question-answering harness | `EPISTEME_HARNESS_MODEL` (`qwen3-4b`), `EPISTEME_QA_MAX_DESCRIPTORS` (3), `EPISTEME_QA_MIN_ARTICLES` (1), `EPISTEME_QA_TOOL_RESULT_CHARS` (6000), `EPISTEME_QA_TOOL_TEXT_FLOOR_CHARS` (400), `EPISTEME_QA_MAX_REQUESTS` (12), `EPISTEME_QA_QUESTION_TIME_S` (1200), `EPISTEME_QA_MAX_SUBQUESTIONS` (4), `EPISTEME_QA_MAX_HOPS` (3), `EPISTEME_QA_ANSWER_RETRIES` (2), `EPISTEME_QA_SUPPORT_MIN_OVERLAP` (0.5), `EPISTEME_QA_TRACE_DIR`, `EPISTEME_QA_HMAC_KEY` (secret, no default) |
| Benchmark | `EPISTEME_BENCH_TENANT`, `EPISTEME_BENCH_CALLER` |
| Passage search | `EPISTEME_PASSAGE_MIN_WORDS`, `EPISTEME_PASSAGE_MAX_WORDS`, `EPISTEME_RERANK_MAX` (10), `EPISTEME_RERANK_MAX_TOKENS` (256), `EPISTEME_RERANK_QUESTION_MAX_TOKENS` (64), `EPISTEME_RERANK_BUDGET_MS` (8000), `EPISTEME_BM25_MAINTENANCE_WORK_MEM` |
| Reference documents | `EPISTEME_EMA_DOC_MIN_INTERVAL_S`, `EPISTEME_REFERENCE_DOCS_MIN_INTERVAL_S`, `EPISTEME_REFERENCE_DOCS_ICH_PAGES`, `EPISTEME_REFERENCE_DOCS_API_PAUSE_S`, `EPISTEME_REFERENCE_DOCS_USER_AGENT`; sources.env: `ICH_API_BASE`, `ICH_FILES_BASE`, `MEDDRA_API_BASE`, `MEDDRA_PTC_TAXONOMY`, `EMA_BASE` |

Two policy constants have no environment key: `CORPUS_EXCLUDED_SOURCES` and `LOOKUP_SOURCE_SUBSETS`.

**As built.** The harness default URL is a code default (`DEFAULT_HARNESS_BASE_URL`, a loopback address); the teacher URL is in `sources.env`. The drift log records this split.

## 12. Later phases

- **Training rounds** on rented hardware: a small checked set, a round, a measurement, then the next batch. A round that scores worse never ships.
- **Full harness** (programme project 6): planner, step limits, MCPg tools.
- **Passage vectors in front of BM25** (approach B, section 6.3): encode passages once with the MedCPT article encoder on rented hardware, store them in a quantized index (the policy of section 6.2), and add paraphrased candidates to the BM25 set before the cross-encoder. It needs MCPg support for the chosen extension (devopam/MCPg#381).
- **Single store of PMC text:** move `fts_doc` and the PMC full-text index to the passages, replace the PMC `text` by a view or function, change the corpus and graph readers, then null out `body_text` and REPACK.
- **Narrower terms by default** in the passage search, if measurement shows that the recall gain is worth the cost.
- **More passage sources:** Europe PMC manuscripts (JATS), Bookshelf, preprints, DailyMed and EPAR label sections, OpenAlex abstracts.
- **Label history** (built 2026-11-30, runbook section 5.22): section 4 reports US section changes from fingerprints per DailyMed release, with no old text. Later: EU section-level history, when a routine download of EU product information exists (today the EU rows give the revision date only); the manual move of old releases to an archive disk. Not planned: the old wording of a changed section.
- **Regional ICSR rules** (FDA, EU) and an optional XSD step.
- **Other document types** after PBRER, one at a time: CSR, PLPS, ICF, DSUR, IB, patient narrative, eCRF, GRD. The owner chooses the order.
- **Research, later.** Ideas of the uploaded draft such as a fast "System 1" answer mode ("Mode 2") are research items only. This design makes no claim about their performance.

## 13. Document control

| Version | Date | Notes |
|---|---|---|
| v1 | 2026-11-10 | Written from the spec as built (plan Tasks 1 to 13). Replaces the uploaded draft |
| v2 | 2026-11-19 | SQL lookup API (`episteme_api`, migration 0015) as built, MCPg reader instance, full-text search, pgvector 0.8.7 installed, the semantic-search next spec with the bake-off result |
| v3 | 2026-11-25 | Section 6.2 as built: question to standard terms (migration 0018, `match_terms`, `suggest_terms`, `search_terms`, the `question_mcp` server); three rows in the 3.2 table |
| v4 | 2026-11-26 | Section 6.2: the term-model decision (keep MedCPT) with the comparison result |
| v5 | 2026-11-27 | Section 6.3: passage search with context as built (migration 0019, `pg_textsearch` BM25, cross-encoder re-rank, `search_passages`); section 6.2: the vector-index policy, the pg_turbovec trial and the correction on TurboQuant on PostgreSQL 19; section 12: later phases of the passage search |
| v6 | 2026-11-30 | Label change history as built: the `label_changes` lookup (migration 0020, `dailymed snapshot`); section 7 row 4; section 12 |
| v7 | 2026-12-01 | Label change history, final review: `processing_change`, claim flags, section 4 order with the early changes apart |
| v8 | 2026-12-01 | Section 6.3: the query step is articles first (migration 0021); steps 1 to 3 of the 2026-11-26 spec are superseded; the failed full-scale acceptance is recorded |
| v9 | 2026-12-02 | Section 6.3: passage search has its own time budget, `passage_time_budget_ms` 45 s (migration 0023, owner decision 2026-12-02) |
| v10 | 2026-12-02 | Section 6.3: passage time budget raised to 110 s (owner decision: accepted service level up to 120 s; applied by `api_settings sync`) |
| v11 | 2026-12-02 | Section 5.1: question-answering harness as built (`src/episteme/harness/qa`); section 11: its settings |
| v12 | 2026-12-09 | Section 9.1: SFT round 1 as built (plan `2026-12-08-sft-round1`) |
