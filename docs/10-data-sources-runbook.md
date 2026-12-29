# Episteme - Data Sources Operator Runbook

**Status:** Living document (SP5, v2). The single operator runbook for the acquisition and load pipeline.
**Purpose:** Run any wired source, first time or incrementally, against a database you are allowed to touch, and know what "good" looks like.
**Related:** `docs/12-source-inventory.md` (what is wired, per source), `docs/11-gxp-data-integrity.md` (audit trail, DB-mode guard, go-live), `docs/09-extraction-contract.md` (row contract), `docs/08-data-storage-principles.md` (schema, migrations).

Every command in a code fence below is meant to be pasted as-is from the repository root. `tests/docs/test_runbook_doc.py` checks that each `run_pipeline.sh` line is one the dispatcher accepts.

---

## 0. Read this first

### 0.1 What replaced the status board

The old dated "quick status board" is gone. Two documents replace it:

- **What exists and how it is licensed:** `docs/12-source-inventory.md` (static: class, stages wired, licence class and basis, cadence, script).
- **What is on this machine right now:** `scripts/data/source_inventory.sh` (machine-local: newest last sync stamp under the source's raw directory and `episteme.articles` row count per source; section 7).

Audit and integrity rules: `docs/11-gxp-data-integrity.md`. Row contract: `docs/09-extraction-contract.md`. Storage: `docs/08-data-storage-principles.md`.

### 0.2 Ground rules

1. **Agents and CI run against `episteme_test`, never `episteme`.** Prefix every pipeline command with `PGDATABASE=episteme_test`. A real environment variable beats `.env`, so the prefix always wins. Each Bash invocation is a fresh shell in most agent harnesses, so an earlier `export` does not persist: put the prefix on every command.
2. **Confirm the server before any DB step** (section 2.2). This machine can have more than one PostgreSQL installed (a PG 17 client is first on `PATH`); the pipeline database is the native PG19 (19.0) on `localhost:5433`.
3. **Shell:** Git Bash on Windows (or any bash). Run from the repository root; the default roots are relative paths (`./01_raw`, `./02_processed`, `./03_corpus`) and the `pmc` downloader writes to `<EPISTEME_RAW_ROOT>/pmc/oa_comm`.
4. **Never print `.env`.** It holds credentials. Section 1.3 shows how to check that a key is set without showing its value.
5. **Do not run a bulk download unbounded** unless that is the actual task. Use `--max-files N` (section 4.3) and read section 5 for which sources honour it.

### 0.3 Fast path: smallest real end-to-end run

Source: `openalex`, one works shard, through download, serialize and load (the structured chain; `graph` is not wired for `openalex`, section 4.2). It needs the `aws` CLI (section 1.1) and internet access to the public OpenAlex S3 bucket (`OPENALEX_S3` in `scripts/data/_lib/sources.env`); it does not touch `ftp.ebi.ac.uk`. An alternative literature chain on Europe PMC is at the end of this section.

Prerequisites: section 1.1 tools (including `aws`), `.env` (section 1), a reachable `episteme_test`, and migrations 0002 and 0003 applied (0004 recommended). Run the check in section 2.3 first and expect `t|t|t|t`; if it does not, apply the migrations there before step 3. `EPISTEME_ACTOR` is free text recorded on audit rows; for a test run `episteme_sys_admin` is what the repository's own tests use (the value is only recorded as text on audit rows, so any attributable name works). Because each Bash invocation is a fresh shell (section 0.2 rule 1), the commands below carry `EPISTEME_ACTOR=episteme_sys_admin` as an inline prefix, like `PGDATABASE`; a real environment variable beats `.env`, so the prefix always wins. If the preflight in step 1 prints `EPISTEME_ACTOR=MISSING`, nothing else is needed: the prefix supplies it. Without any value the dispatcher exits 2.

```bash
# 1. preflight: prints only "set" / "MISSING", never a value (expect all set)
bash -c '. scripts/data/_lib/common.sh; load_dotenv 2>/dev/null; for k in EPISTEME_ACTOR PGHOST PGPORT PGUSER PGPASSWORD EPISTEME_SYS_ADMIN_PASSWORD; do if [ -n "${!k:-}" ]; then echo "$k=set"; else echo "$k=MISSING"; fi; done'

# 2. confirm the server and database (expect: episteme_test|19.0, any 19.x)
PGDATABASE=episteme_test PSQL="/c/PostgreSQL/19.0/pgsql/bin/psql" bash -c '. scripts/data/_lib/common.sh; load_dotenv 2>/dev/null; PGPASSWORD="$EPISTEME_SYS_ADMIN_PASSWORD" "${PSQL:-psql}" -X -At -h "$PGHOST" -p "$PGPORT" -U episteme_sys_admin -d "$PGDATABASE" -c "select current_database(), current_setting(\$\$server_version\$\$)"'

# 3a. download one works_jsonl shard (the listing of the S3 prefix can take minutes)
PGDATABASE=episteme_test EPISTEME_ACTOR=episteme_sys_admin bash scripts/data/run_pipeline.sh openalex download --max-files 1

# 3b. serialize the shard into the biomedical staging subset
PGDATABASE=episteme_test EPISTEME_ACTOR=episteme_sys_admin bash scripts/data/run_pipeline.sh openalex serialize --max-files 1

# 3c. load the staged shard into episteme.articles
PGDATABASE=episteme_test EPISTEME_ACTOR=episteme_sys_admin bash scripts/data/run_pipeline.sh openalex load

# 4. check the audit chain (expect the line: audit chain OK)
PGDATABASE=episteme_test EPISTEME_ACTOR=episteme_sys_admin bash scripts/data/verify_audit_trail.sh 2>&1 | grep "audit chain"

# 5. see what landed (find the openalex line: rows should now be non-zero)
PGDATABASE=episteme_test bash scripts/data/source_inventory.sh 2>&1 | grep -v -e "couldn't stop" -e "^hint:"
```

Run steps 3b to 5 only if the previous step exited 0; `audit chain OK` does not prove data landed. What to expect, in order (stderr is timestamped `[INFO]` lines). Each `run_pipeline.sh` call is silent for about 20 seconds at startup (the `run_start` audit) before the prerequisites table appears; a full run of steps 3a to 5 took about 3 minutes in the second cold read:

- Every `run_pipeline.sh` run records `run_start` (no output) and prints a prerequisites table (`aria2c`, `aws`, `curl`, `hf`, ... `MISSING` rows are informational; a missing `aws` is not informational for this path).
- Step 3a: `stage: download`, then the `aws` progress line and a `download: s3://... to ...` line for the oldest `updated_date=` shard (a `.gz` of a few MB; it lands under `<raw>/openalex/data/jsonl/works/`; there is no separate listing line, and the step took about a minute), `write_sync_stamp`, then `pipeline done: openalex download`.
- OpenAlex entities: `<raw>/openalex/data/jsonl/` can hold every entity (authors, institutions, sources, concepts, funders and works). The serializer reads only the files under the `works` folder (`works/updated_date=*/part_*.gz`). If no `works` folder exists under the raw dir, it reads every matching file (fixture trees). The markers and keys do not change. The serializer prints `files=<N> workers=<W>` before it works and `progress <done>/<total>` every `EPISTEME_OPENALEX_PROGRESS_EVERY` files; with more than one worker it uses worker processes.
- Step 3b: the serializer prints `schema=... source=openalex`, `raw_dir=<path> workers=1`, then `done inputs=1 ok=1 failed=0 rows=<n> records_seen=<m> accepted=<n> rejected_non_biomedical=<k>`. `rows` is only the works tagged Medicine or Biology, so it is smaller than `records_seen`; the count depends on the shard, so do not compare it to a fixed number. Exit 1 with `ERROR: no openalex works_jsonl files under <dir>` means step 3a fetched nothing.
- Step 3c: one `ok <shard> rows=... event=load_commit` line and `done shards=1 failed=0`, then `pipeline done: openalex load`.

If a step fails: the dispatcher prints `stage failed: <name>` and `resume with: ...`; fix the cause and rerun that one command (serialize and load keep per-file and per-shard markers, so finished work is skipped). A failed download wrote nothing to the database. Common causes: `s3_fetch_first_n: awscli required` (install the AWS CLI), `listing failed` (no network path to S3), or a `PGDATABASE` prefix missing (section 3).

On Windows, psycopg pool shutdown noise can appear on stderr from `run_pipeline.sh` (at the start, from the `run_start` audit, and at the end), `verify_audit_trail.sh` and `source_inventory.sh`. Both forms were observed: `hint: you can try to call 'close()' explicitly or to use the pool as context manager` and `couldn't stop thread 'pool-1-...'`. It is harmless when the exit code is 0. They can bury the result line, and a `tail` may show only noise, so grep for the line you want (`audit chain OK`) as in step 4. The exit status after `| grep` is grep's, not the verifier's; the proof is the `audit chain OK` line itself. The inventory table in step 5 lists every wired source, not only `openalex`; rows from earlier work (for example another source with data) are expected, and `n/a` on sources with no data is normal.

**Alternative fast path: Europe PMC preprints.** This runs download, extract, load and graph for one bulk file (about 10,000 preprints, about 150 MB), but it depends on `ftp.ebi.ac.uk` being reachable from your machine (the bulk files `PPR<a>_PPR<b>.xml.gz`, about 1.5 GB in total). The base URL is the key `EUROPEPMC_PREPRINT_BASE` in `scripts/data/_lib/sources.env`; override it in `.env` if you have a mirror.

```bash
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh europepmc_preprint all --max-files 1
```

Expected: `stage: download` then `europepmc_preprint: files=<N> fetched=1 skipped=0 errors=0` (the first bulk file, about 150 MB; `--max-files` caps the files fetched), `stage: extract` then `done inputs=1 ok=1 failed=0 rows=<n> skipped_no_ppr_id=<a> skipped_no_text=<b> skipped_duplicate_id=<c>` (about 10,000 records in the first file), `stage: load` then one `ok <shard> ... event=load_commit` line per part and `done shards=<parts> failed=0`, then the retire step (`europepmc_preprint: no deleted part pending; nothing retired` on a first run), `stage: graph` then `done source_files=...`, and `pipeline done: europepmc_preprint all` with exit code 0. If the download fails, check reachability with `curl -I` against the base URL (`EUROPEPMC_PREPRINT_BASE`), retry later, or use the `openalex` path above. The `--dry-run` preview lists the bulk files found in the folder listing; an unreachable base is an error.

Exit codes of `run_pipeline.sh`: 0 success; 1 a stage failed (the message is `stage failed: <name>` and `resume with: ...`); 130 or 143 a stage was stopped (Ctrl-C, SIGTERM, or the parent watchdog; section 4.7); 2 usage error, missing `EPISTEME_ACTOR`, or `--force` without `--reason`; 3 unknown source, or a source and stage combination that is not wired (section 4.2). Failures that originate inside a stage wrapper (a missing endpoint key such as `OPENALEX_S3` or `COSMOS_API_BASE`, a bad `--max-files`, an unknown mode) exit 2 or 1 when the wrapper is run directly, but through `run_pipeline.sh` they surface as rc 1 (`stage failed: <name>`): every non-zero stage code other than 130 and 143 becomes 1. On Windows, Python stages may also print pool shutdown noise on stderr (`couldn't stop thread 'pool-1-...'` or a `hint: you can try to call 'close()'...` line; observed with `run_pipeline.sh`, `verify_audit_trail.sh` and `source_inventory.sh`, see section 0.3); they were not seen to affect the exit code.

If step 2 does not print `episteme_test|19.x` (19.0 now), stop: you are talking to a different server or database.

---

## 1. Environment and `.env`

Configuration is read from three places. Shell scripts load them in this order, last wins: `scripts/data/_lib/sources.env` (committed endpoint defaults) then `./.env` then the real environment. `src/episteme/config.py` is the only Python reader and ranks them real environment, then `.env`, then `sources.env`. In both, a real environment variable **with a non-empty value** beats `.env`.

### 1.1 Prerequisites

| Need | For | Check |
|---|---|---|
| Git Bash (or bash) | every `scripts/data/*.sh` | `bash --version` |
| Python venv `.venv` with `pip install -e ".[data]"` | all Python stages; scripts look for `.venv/Scripts/python.exe`, then `.venv/bin/python`, then `python`. Override with `PYTHON=/path/to/python`. | `.venv/Scripts/python.exe -c "import episteme"` |
| PostgreSQL 19 client (`psql`) | section 2 and the migration commands. Scripts prefer `/c/PostgreSQL/19.0/pgsql/bin/psql`; override with `PSQL=...`. | `"/c/PostgreSQL/19.0/pgsql/bin/psql" --version` |
| `curl` | every listing-based download, size checks | `curl --version` |
| `aria2c` | fast segmented downloads; without it downloads fall back to sequential `curl` (slow, warned) | `aria2c --version` |
| `aws` CLI (or `s5cmd`) | `openalex` only | `aws --version` |
| Hugging Face CLI (`hf`, or the older `huggingface-cli`) | `apollo`, `guidelines`, `hf_corpus` only | `hf --version` |

`scripts/data/_lib/check_prereqs.sh` prints this tool table (it never fails) at the start of every `run_pipeline.sh` run.

`hf_fetch` (`scripts/data/_lib/hf_download.sh`) downloads the pinned repo type only. It tries up to `EPISTEME_HF_TRIES` times (default 3, waiting `EPISTEME_HF_RETRY_DELAY` × attempt seconds, default 30); the CLI resumes the files it already has. It sets `HF_HUB_DOWNLOAD_TIMEOUT` and `HF_HUB_ETAG_TIMEOUT` to 60 s unless they are set. When the CLI says the repo "cannot be accessed", it exits 0 and returns the old local folder, so the step used to report success with nothing downloaded; `hf_fetch` treats that as a failed attempt. Behind a 401, 403 or 404 (a gated repo without `HF_TOKEN` or with its terms not accepted, a private repo, a wrong repo or type) it fails at once; behind a timeout, a lost connection or a hub 5xx it tries again.

### 1.2 Keys (names only)

Values are never shown in this document. Put them in `.env` (gitignored) or the real environment.

| Key | Meaning |
|---|---|
| `EPISTEME_ACTOR` | **Required** by `run_pipeline.sh` and every stage wrapper (the dispatcher and the wrappers exit 2 if unset). Identity recorded on every audit row (free text; for a test run `episteme_sys_admin` is acceptable). `source_inventory.sh` does not need it; `db/*.sh` do not use it. |
| `PGHOST`, `PGPORT`, `PGDATABASE`, `PGUSER`, `PGPASSWORD` | Connection used by the Python stages (role `episteme_app` at runtime). `PGDATABASE` is what the guard checks (section 3). |
| `EPISTEME_DB_PASSWORD` | Password `init_database.sh` sets for `episteme_app`. |
| `EPISTEME_SYS_ADMIN_PASSWORD` | Password of `episteme_sys_admin`, the DDL role used by `db/*.sh` and the migration commands below. |
| `POSTGRES_SUPERUSER`, `POSTGRES_SUPERUSER_PASSWORD` | Bootstrap role for `install_extensions.sh` and `init_database.sh`, for `tune_postgres.sh apply`, and for the MCPg admin server (operator only; see section 2). |
| `EPISTEME_API_READER_PASSWORD` | Password of `episteme_api_reader`, the login role of the read-only MCPg instance (section 5.19). The operator sets the role's password to this value; no file holds it. |
| `EPISTEME_API_READER_STATEMENT_TIMEOUT_S`, `EPISTEME_API_LIMIT_<FAMILY>`, `EPISTEME_FTS_LOCK_TIMEOUT_S` | Optional tunables of the SQL lookup API (section 5.19): the reader's `statement_timeout` (default 30 s, 0 = none), the row cap per function family (`<default>,<max>`), and the lock timeout of a full-text index build (default 0 = none). `api_settings sync` copies the first two into the database. |
| `EPISTEME_QUESTION_LOG_DIR` | Optional. Directory of the search log of the `question_mcp` server (section 5.20.4). Default `<data root>/_question_log`. |
| `EPISTEME_MEDCPT_THREADS`, `EPISTEME_MEDCPT_BATCH` | Optional tunables of the MedCPT encoders (section 5.20.3): torch threads (default 4) and texts per encoder batch (default 32). |
| `EPISTEME_ONTO_EMBED_BATCH` | Optional: ontology elements per transaction of `embed_terms` (default 32); `--batch` overrides it for one run. |
| `EPISTEME_PASSAGE_MIN_WORDS`, `EPISTEME_PASSAGE_MAX_WORDS`, `EPISTEME_RERANK_MAX`, `EPISTEME_RERANK_MAX_TOKENS`, `EPISTEME_RERANK_QUESTION_MAX_TOKENS`, `EPISTEME_RERANK_BUDGET_MS`, `EPISTEME_TABLE_PASSAGE_WEIGHT`, `EPISTEME_BM25_MAINTENANCE_WORK_MEM` | Optional tunables of the passage search (section 5.21.8): words per passage (20, 300), the BM25 candidates that the cross-encoder scores for each tier (10), the pair length in tokens (256), the question side of a pair (64), the re-rank budget (8000 ms), the weight of raw table passages (0.5), and the memory of a BM25 build (default `1GB`). |
| `EPISTEME_HARNESS_MODEL`, `EPISTEME_QA_MAX_DESCRIPTORS`, `EPISTEME_QA_MIN_ARTICLES`, `EPISTEME_QA_TOOL_RESULT_CHARS`, `EPISTEME_QA_TOOL_TEXT_FLOOR_CHARS`, `EPISTEME_QA_MAX_REQUESTS`, `EPISTEME_QA_QUESTION_TIME_S`, `EPISTEME_QA_MAX_SUBQUESTIONS`, `EPISTEME_QA_MAX_HOPS`, `EPISTEME_QA_ANSWER_RETRIES`, `EPISTEME_QA_SUPPORT_MIN_OVERLAP`, `EPISTEME_QA_TRACE_DIR` | Optional tunables of the question-answering harness (section 5.23.2): model name (default `qwen3-4b`), descriptor cap, article minimum, tool result size, text floor of a capped result, request limit, wall clock, sub-question cap, hop cap, answer retries, support overlap and trace folder. |
| `EPISTEME_QA_HMAC_KEY` | Secret key (at least 32 characters) of `python -m episteme.harness.qa ask` (section 5.23.5). No default: `ask` refuses without it. |
| `EPISTEME_COMPARE_API_KEY` | Secret key of the OpenRouter account for `python -m episteme.compare` (section 5.23.7). No default; never shown. |
| `EPISTEME_COMPARE_BUDGET_USD`, `EPISTEME_COMPARE_MAX_TOKENS`, `EPISTEME_COMPARE_MCQ_MAX_TOKENS`, `EPISTEME_COMPARE_MCQ_RETRY_MAX_TOKENS`, `EPISTEME_COMPARE_REQUEST_TIMEOUT_S`, `EPISTEME_COMPARE_MAX_CONSECUTIVE_ERRORS` | Optional tunables of the comparison: USD cap of the one ledger (default 6.0), `max_tokens` of one verify reply (default 1024), `max_tokens` of one MCQ reply (default 256), `max_tokens` of the one retry of an MCQ reply cut at that limit (default 1024), seconds per request (default 600), error rows in a row that stop a run (default 5). |
| `EPISTEME_COMPARE_LOOKUP_SAMPLE`, `EPISTEME_COMPARE_LOOKUP_SEED` | Optional. Size of the MCQ sample per benchmark for `mcq-lookups` (section 5.23.7; positive integer, default 100) and the seed of the draw (integer, default 20261229). |
| `COMPARE_BASE_URL` | Endpoint of the comparison API. Set in `scripts/data/_lib/sources.env` only (default `OpenRouter` API root), not in `.env`. |
| `MCPG_ALTER_SYSTEM_ALLOWLIST` | Optional. Comma-separated settings the MCPg admin server may change (default: the section 2.4 settings plus `max_parallel_maintenance_workers`). `scripts/mcpg-episteme.sh` sets `MCPG_ALLOW_ALTER_SYSTEM` itself: on for `--admin`, off otherwise. |
| `EPISTEME_DATA_ROOT` | Base of the three roots below (default `.`). |
| `EPISTEME_RAW_ROOT`, `EPISTEME_PROCESSED_ROOT`, `EPISTEME_CORPUS_ROOT` | Default `<data root>/01_raw`, `<data root>/02_processed`, `<data root>/03_corpus`. |
| `EPISTEME_LOCK_DIR` | Folder of the heavy-job and download locks (default `<data root>/_ops/locks`). |
| `EPISTEME_DB_MODE`, `EPISTEME_DB_TARGET`, `PGDATABASE_SECONDARY`, `EPISTEME_PRODUCTION_DATABASE` | The database-mode guard (section 3). |
| `NCBI_API_KEY` | Optional. Raises NCBI rate limits for the PMC downloader. |
| `EPISTEME_DOWNLOAD_THREADS` | Parallel aria2c jobs. Unset: 4 in the aria2c wrappers. The profile computes `download_threads` (16), but no wrapper reads it yet. |
| `EPISTEME_PMC_THREADS` | Threads of the `pmc` downloader (`--threads`). Unset: the profile's rule (48). |
| `EPISTEME_DUCKDB_MEMORY_LIMIT` | Memory cap for the serializers' DuckDB connections (unset: the profile's rule, 50% of the pipeline share, about 4 GB on a 16 GB machine; spills to `EPISTEME_DUCKDB_TEMP_DIR`). |
| `EPISTEME_DUCKDB_TEMP_DIR` | Spill root for those connections (default `<processed root>/_ops/_duckdb_tmp`). Set it to a fast local disk when the processed root is on a slow disk: the `pubchem` join spilled 31 GB at random-I/O speed to the USB HDD and slowed every other job on it (2026-10-18). |
| `EPISTEME_EXTRACT_WORKERS` | Worker processes per extract stage and the `openalex` serialize (unset: the profile's rule, the physical cores minus one, limited by memory; 3 on the 4-core laptop). `--workers N` on a module overrides it. |
| `EPISTEME_IO_CONCURRENCY` | Parallel reads or writes on the data disk. Unset: the profile's rule (2 on an HDD or an unknown disk kind; 4 x cores on an SSD). The profile reads it, but no stage uses it yet. |
| `EPISTEME_BATCH_ROWS` | Rows per write, fetch, load and graph batch. Unset: the profile's rule (50,000; 100,000 when RAM is 48 GB or more). A staging write batch also ends at 64 Mi characters of string values (`staging_writer.WRITE_BATCH_BYTES`), whatever its row count. The count is a proxy for bytes: a multi-byte UTF-8 character counts once; the strings inside list columns count too; other values are not counted. A batch never goes over the cap, except a single row that is larger on its own. |
| `EPISTEME_PART_ROWS`, `EPISTEME_PART_BYTES` | Row and byte caps of one part. The profile reads them. `pubchem serialize` writes parts (section 5.2). |
| `EPISTEME_PG_SHARED_BUFFERS`, `EPISTEME_PG_MAINTENANCE_WORK_MEM`, `EPISTEME_PG_WORK_MEM` | Values that `tune_postgres.sh` applies. Unset: the profile's rule (section 2.5). |
| `EPISTEME_SAMPLE_LIMIT` | Default for the extract/serialize `--max-files` when the flag is absent (default 0 = all files). |
| `EPISTEME_FETCH_BATCH` | URLs per batch in `http_fetch` (default 64). A download pauses between batches (section 4.8). A value that is not a positive number gives a WARNING and 64. |
| `EPISTEME_RUN_DIR` | Set by `run_pipeline.sh`: the folder of the run (`<processed root>/_ops/runs/<run id>`). It holds `status.json` and `failed_files.txt`. Leave it blank. |
| `EPISTEME_STOP_FILE` | Set by `run_pipeline.sh`: the stop-request file of the run (`<run folder>/stop.request`; without a run folder, a file in the temp folder). The runner writes it on Ctrl-C or SIGTERM, and the stage stops (section 4.7). Leave it blank. |
| `EPISTEME_RUN_ID` | Set by `run_pipeline.sh` for each invocation so all stages share one run id. Leave it blank. |
| `EPISTEME_INIT_FORCE` | `1` makes `init_database.sh` DROP and recreate the `episteme` schema. Destructive. |
| `OM_HOST`, `OM_JWT` | Optional OpenMetadata ingest; blank means skip. |
| `PYTHON`, `PSQL` | Interpreter and client overrides for the scripts. |
| Endpoint keys (`PUBMED_FTP_BASE`, `EUROPEPMC_BASE`, `EUROPEPMC_PREPRINT_BASE`, `CHEMBL_BASE`, `UNIPROT_MIRRORS`, `OPENALEX_S3`, `COSMOS_API_BASE`, ...) | Defaults live in `scripts/data/_lib/sources.env`. Override in `.env` or the environment; never edit a wrapper. |

Layout under the roots: raw downloads in `<raw>/<source>/` (nested for the Europe PMC feeds: `<raw>/europepmc/<preprints|manuscripts|id_mappings|lite_metadata|abstracts>/`), staging shards in `<processed>/staging/<source>/`, per-file markers under `<processed>/_ops/<source>/`, the audit JSONL mirror in `<processed>/_ops/_audit/`, corpus shards under `<corpus>/`. `last_sync_utc.txt` under a source's raw directory (possibly in a nested folder, e.g. `<raw>/openalex/data/jsonl/works/`) is the stamp `source_inventory.sh` reads; it reports the newest one found under the source's raw directory.

### 1.3 The `.env` file rules

- **Plain `KEY=value` lines only.** The shell loader (`load_dotenv` in `scripts/data/_lib/common.sh`) does **not** strip inline comments, so `KEY=value   # note` loads the value `value   # note`. Put comments on their own lines. It strips one matching pair of surrounding quotes, tolerates CRLF, and does not understand an `export ` prefix.
- `.env.example` currently carries inline comments on several lines (for example `EPISTEME_DATA_ROOT=.` followed by a comment). Strip them when you copy it to `.env`; the Python side tolerates them but the shell side does not.
- Values that contain spaces must be quoted.
- Check a key without printing it: the preflight command in section 0.3. `.env` is gitignored; never paste or commit it.

### 1.4 Windows notes

- `psql` on `PATH` may be an older version; pass `PSQL="/c/PostgreSQL/19.0/pgsql/bin/psql"` as shown.
- The field-shape `--report` mode (section 6.3) crashes with a `cp1252` encoding error on Windows consoles when a record contains non-ASCII text. Run it with `PYTHONIOENCODING=utf-8`.

---

## 2. Database setup

### 2.1 Roles and databases

Native PostgreSQL 19.0, `localhost:5433`, databases `episteme` (primary, production name) and `episteme_test` (secondary; agents and CI). Roles: `postgres` (bootstrap only), `episteme_sys_admin` (DDL, migrations, developer), `episteme_app` (pipeline runtime; INSERT and SELECT only on `_audit`).

Bootstrapping is an operator task and is normally already done. **Agents do not run these**; `init_database.sh` creates and touches *both* databases including production, and the guard does not cover raw `psql` scripts (docs/11 section 7):

```bash
bash scripts/data/db/install_extensions.sh
bash scripts/data/db/init_database.sh
```

- `install_extensions.sh` tries `CREATE EXTENSION vector` and `pg_search` in both databases. On the local PG 19.0 build, pgvector 0.8.7 is installed in both databases. The `pg_search` extension files are absent: the script prints the server error, defers to migration 0001, and still exits 0.
- `init_database.sh` is idempotent: roles and databases only if absent, `extensions.sql`, then `schema.sql` per database. An existing `episteme` schema is left alone unless `EPISTEME_INIT_FORCE=1`, which drops and recreates it (data loss). It needs `PGHOST`, `PGPORT`, `EPISTEME_SYS_ADMIN_PASSWORD` and `EPISTEME_DB_PASSWORD` and never echoes a password.

### 2.2 Confirm the server before any DB step (mandatory for agents)

```bash
PGDATABASE=episteme_test PSQL="/c/PostgreSQL/19.0/pgsql/bin/psql" bash -c '. scripts/data/_lib/common.sh; load_dotenv 2>/dev/null; PGPASSWORD="$EPISTEME_SYS_ADMIN_PASSWORD" "${PSQL:-psql}" -X -At -h "$PGHOST" -p "$PGPORT" -U episteme_sys_admin -d "$PGDATABASE" -c "select current_database(), current_setting(\$\$server_version\$\$)"'
```

The `PSQL` path is the PostgreSQL 19.0 client (`C:\PostgreSQL\19.0\pgsql\bin`). The scripts in `scripts/data/db/` prefer this path. Do not use the old 19beta3 client (`/c/Program Files/PostgreSQL/19/bin/psql`).

Expected on the local build: `episteme_test|19.0` (any `19.x`). Upgraded from 19beta3 to 19.0 on 2026-11-24 (`pg_upgrade --copy`, data in `E:\pgdata19`). Any other database name or version means you are on the wrong server or the wrong database: stop and fix `PGPORT`/`PGDATABASE` before continuing. (The check uses `select current_setting('server_version')` written with `$$` quoting so it survives the shell.)

Since SP6, running the automated test suite's `-m pg` tests (e.g. `PGDATABASE=episteme_test .venv/Scripts/python.exe -m pytest -m pg`) needs `TEST_PG_DSN`/`EPISTEME_SYS_ADMIN_PASSWORD` present as real shell environment variables *before pytest starts* — source `.env` into the shell first with `set -a; . ./.env; set +a` (never `cat`/print it), or `tests/data/conftest.py`'s `pg_conn` fixture finds `TEST_PG_DSN` unset and every pg-marked test silently skips rather than failing loudly.

### 2.3 Migrations: 0001 blocked, 0002-0018 applied by hand

Migrations live in `src/episteme/data/db/migrations/`. `scripts/data/db/migrate_database.sh [target_db]` applies them in order and records each in `episteme._migrations`, but it stops at the first failure:

| Migration | Adds | Status on the local build |
|---|---|---|
| `0001_add_chunk_vector_columns.sql` | `chunks.embedding` (pgvector) and `chunks.chunk_tsv` | **Stays not applied:** the `vector` part can be applied (pgvector 0.8.7 is installed on PG 19.0), but `pg_search` is absent. Needed only for Phase 1 retrieval. |
| `0002_container_and_book_parts.sql` | `articles.container_id` and `book_meta`, the `bookshelf` partitions, `article_parts` | Required before **any** load (the loader writes those columns) and before `graph`. |
| `0003_mesh_hierarchy.sql` | `episteme.mesh_hierarchy` | Required before `mesh` graph. |
| `0004_articles_load_indexes.sql` | `articles (source, source_file)` and `articles (id)` indexes (per partition) | Recommended before any large load: without them each per-file delete scans the whole `articles_default` partition. Apply it with **no load running**: `CREATE INDEX` on the partitioned parent blocks writes to every partition while it builds (`CONCURRENTLY` is not possible on a partitioned parent). |
| `0005_bulk_index_state.sql` | `episteme._bulk_index_state`, the bookkeeping of bulk-load mode (section 4.6) | Required before `load --bulk`. |
| `0006_pubmed_graph.sql` | Graph tables `article_comments`, `article_chemicals`, `article_keywords`, `article_authors`, `article_facets`, `mesh_tree`, `mesh_facet_rule` (seeded, rule_version 1) and `_graph_lineage`; new columns on `article_mesh` and `article_cites`; the `bulk_indexes` group `pubmed_graph` covers their secondary indexes | Required before `pubmed graph` and `mesh graph` (which fills `mesh_tree`). Needs schema 1.6 shards (docs/09 section 4.5). |
| `0007_pubmed_partition.sql` | `pubmed` LIST partitions: `articles_pubmed` (year ladder: 13 ranges plus a `DEFAULT` for a NULL or out-of-range year) and `article_body_pubmed` | A full `pubmed` reload can `TRUNCATE` these (an audited operator step for now; the loader still replaces shard by shard, fast while the partitions are empty) instead of deleting rows scattered through the default partition. **Precondition:** no `pubmed` row in `articles_default` / `article_body_default` (the `CREATE TABLE ... PARTITION OF` scans the default partition and fails otherwise), so on a loaded database purge `pubmed` first (one audited `DELETE ... WHERE source = 'pubmed'`). Apply with no load running. |
| `0008_pmc_bookshelf_default_partition.sql` | `DEFAULT` year partitions `articles_pmc_default` and `articles_bookshelf_default` | A `pmc` or `bookshelf` row with a NULL or out-of-range year lands there instead of failing its batch. No precondition and no scan of the year partitions; apply before the first `pmc` or `bookshelf` load. |
| `0009_apollo_pubchem_partitions.sql` | `apollo` and `pubchem` LIST partitions: `articles_apollo`, `articles_pubchem`, `article_body_apollo`, `article_body_pubchem` (no year split) | Keeps the loader's per-shard id deletes off the ~30-million-row default partition (an apollo shard spent an hour or more there). **Precondition:** no `apollo` or `pubchem` row in `articles_default` / `article_body_default` (the `CREATE TABLE ... PARTITION OF` scans the default partition and fails otherwise), so on a loaded database purge first (audited `DELETE ... WHERE source = ...`, and remove the purged shards' load markers `<processed root>/_ops/<source>/load_success/<shard>.ok` and their `episteme._lineage` rows, `WHERE source = '<source>'`, so the shards load again). Apply with no load running. |
| `0010_regulatory_sources.sql` | The regulatory sources: `reg_release`, `reg_record`, `substance`, `substance_xref`, the FAERS typed and signal tables, `recall_lot`, `label_section`, `label_substance`, and the `dailymed` and `ema_epar` LIST partitions (section 5.8 to 5.13) | Apply it only when **no load, graph or enrich job runs**: it scans the default partitions of `articles` and `article_body` under an exclusive lock. **Precondition:** this query returns no row: `SELECT 1 FROM episteme.articles_default WHERE source IN ('dailymed','ema_epar') LIMIT 1`. The file sets `lock_timeout = '60s'`. **On a lock timeout** (`canceling statement due to lock timeout`) nothing is applied (one transaction): find the session that holds `articles` or `article_body` (`pg_locks`, `pg_stat_activity`), let it finish or stop it, and apply the file again. Required before any `dailymed`, `ema`, `ema_epar`, `openfda` or `openfda_faers` load. |
| `0011_label_section_ordinal.sql` | `label_section` gains `ordinal integer` and `product text` (both nullable; NULL for DailyMed) for the EPAR SmPC sections | Idempotent, one transaction, `lock_timeout = '60s'`. Apply it when no `dailymed` or `ema_epar` load runs. Required before the first `ema_epar` load (the load writes `ordinal` and `product`). The sample gate checks its two columns before every `--sample load`, so apply it to `episteme_test` first |
| `0012_openalex_partitions.sql` | `openalex` LIST partitions `articles_openalex` and `article_body_openalex` (no year split); `_lineage.dedup_counts` (jsonb); expression indexes `articles_pubmed_doi_lower_idx` and `articles_pmc_doi_lower_idx` on `lower(doi)` of the `pubmed` and `pmc` partitions | Required before any `openalex` load: the load skips works that `pubmed` or `pmc` already hold and refuses to start without these objects (section 5.2, OpenAlex load). Two transactions, each with `lock_timeout = '60s'`. **Precondition:** no `openalex` row in `articles_default` / `article_body_default`; the file stops with `migration 0012: episteme.articles_default holds openalex rows` otherwise, so on a loaded database purge first (audited `DELETE ... WHERE source = 'openalex'`, then remove the purged shards' load markers and `episteme._lineage` rows, as for 0009). Apply with **no load, graph, enrich or query job running**. Transaction 1 creates the partitions: it scans `articles_default` and `article_body_default` (~15 GB) in full under ACCESS EXCLUSIVE, so every read and write of `articles` and `article_body` waits until it commits. Transaction 2 builds the two indexes (`maintenance_work_mem = '1GB'`, set in the file): it reads every `pubmed` and `pmc` row (~38 million on the E: NVMe disk: minutes to a few tens of minutes) and blocks writes to those partitions, not reads. The sample gate checks its markers before every `--sample load`, so apply it to `episteme_test` first |
| `0013_reference_codes.sql` | `episteme.code_system`, `episteme.code` and the view `episteme.code_current` (one current release per code system; a non-empty licence notice is required) | Required before `refmeta load` (section 5.18). Idempotent, one transaction, `lock_timeout = '60s'`. It does not lock `articles`. Apply it to `episteme_test` before the first test load |
| `0014_article_text_virtual.sql` | `article_body.text` becomes the stored column `text_override`; a new VIRTUAL column `text` reads the override or the join of `title`, `abstract` and `body_text` | Metadata only: no table rewrite, it takes seconds. It holds ACCESS EXCLUSIVE on `article_body` for a short time: apply it with no load running. Run `precheck --all` first (section 2.3.1). Idempotent, one transaction, `lock_timeout = '60s'` |
| `0015_api_layer.sql` | The SQL lookup API: schemas `episteme_api` (public, capped functions) and `episteme_api_internal` (settings tables, helpers, complete functions), and the FAERS table `faers_moiety_quarter_outcome` | Idempotent, one transaction. It builds no large index (the full-text and `article_mesh` indexes are operator steps, section 5.19). Apply it with no FAERS load running: it creates a FAERS table. After the roles file has run (section 5.19), re-apply it as `episteme_sys_admin` only through the membership that file grants. The roles file and `api_settings sync` follow it (section 5.19) |
| `0016_api_perf.sql` | Performance follow-up of the SQL lookup API: replaces `episteme_api_internal.literature_by_mesh`, `graph_neighbours` and `search_text`; adds the helper function `episteme_api_internal.year_windows` and seeds the result limits `literature_window` and `search_rank_chars` | Idempotent, one transaction. No table change. Light. Apply it to `episteme_test`, run `api_settings sync` at once, then do the same on `episteme` (section 5.19.1, step 12). The sync is still required: it applies the `EPISTEME_API_LIMIT_<FAMILY>` overrides. The functions no longer fail before it, because 0016 seeds the two new families (`literature_window` 5, `search_rank_chars` 10000). The covering indexes on `article_mesh` are operator steps (section 5.19.5) |
| `0017_api_no_timeouts.sql` | Second performance follow-up of the SQL lookup API: no call may pass the reader timeout. Replaces `episteme_api_internal.literature_by_mesh` and `search_text`; adds the helper `literature_topic_keep`; creates the table `episteme.mesh_qualifier` (the MeSH qualifier names); seeds the result limits `literature_topic_scan`, `literature_topic_chunk`, `time_budget_ms` and `search_work_mem_mb`; sets `search_rank_chars` to 2000 where the row still holds the 0016 seed | Idempotent, one transaction. Light. Apply it to `episteme_test`, then to `episteme`. Run the roles file as superuser after it (section 5.19.1, step 13.2): no other step re-runs it, and the new helper `literature_topic_keep` stays owned by `episteme_sys_admin` until it runs. Then run `python -m episteme.reference.api_settings sync` at once, on each database. Until the sync runs, topic calls fail with `permission denied for table mesh_qualifier`: the grants file adds `mesh_qualifier` to the read list of the API owner. Then run `run_pipeline.sh mesh graph` on `episteme` to fill `mesh_qualifier` (section 5.19.1, step 13.4) |
| `0018_question_terms.sql` | Question to MeSH terms: the tables `episteme.mesh_term` (MeSH descriptor names and entry terms) and `episteme.mesh_term_vec` (MedCPT vectors, `halfvec(768)`, HNSW index `mesh_term_vec_hnsw_idx`); the helper `term_norm`; the functions `match_terms`, `suggest_terms` and `search_terms`; seeds the result limits `match_ngram_max`, `suggest` and `suggest_ef_search` | Needs the `vector` extension (pgvector 0.8.7) in the database: the file stops with `0018 needs the vector extension` otherwise. Idempotent, one transaction. Light: the tables are empty until `mesh graph` and `mesh embed` fill them. Apply it to `episteme_test`, then to `episteme`. Then run the roles file as superuser, then `api_settings sync` (section 5.20.1) |
| `0019_passages.sql` | Passage search: the table `episteme.article_passage`; the helpers `abstract_doc`, `descriptor_term_queries`, `descriptor_tsquery` and `bm25_chunks`; the functions `episteme_api.search_passages` and `article_passages`; a new `search_terms` (the `terms used` note has no space before `;` when a descriptor has no name row); seeds `bm25_candidates`, `passage_scan`, `passages_per_article`, `max_articles` and `narrower_max` | Needs the `pg_textsearch` extension in the preload list and in the database: the file stops with `0019 needs the pg_textsearch extension` otherwise (section 5.21.2). Idempotent, one transaction. Light: the table is empty until `pmc passages` fills it. Apply it alone, not in the loop below, to `episteme_test`, then to `episteme`; then the roles file and `api_settings sync` (section 5.21.3). The BM25 indexes are operator steps (section 5.21.5) |
| `0020_label_history.sql` | Label change history: the partitioned tables `episteme.label_section_release` (section fingerprints per DailyMed release) and `episteme.label_release` (one row per label per release); the helper `episteme_api_internal.dmy_date`; the functions `episteme_api_internal.label_changes` (complete) and `episteme_api.label_changes` (capped); seeds the result limit `label_changes` | Idempotent, one transaction. Light: both tables are empty until the first `dailymed snapshot`. Apply it alone, as `episteme_sys_admin`, to `episteme_test`, then to `episteme`; then the roles file and `api_settings sync` (section 5.22.1) |
| `0021_passages_articles_first.sql` | Passage search, articles first: seeds the limit family `candidate_articles` (500, 5000); the helper `episteme_api_internal.passage_candidates` (the qualifying articles of one tier: MeSH route or text route for each descriptor, AND across descriptors, newest first, capped; PubMed in year bands); a new body of `episteme_api.search_passages` (it scores only the passages and abstracts of those articles; each row gains `basis`). `bm25_chunks` and the `passage_scan` family stay, unused by `search_passages` | Needs 0019 and `pg_textsearch`. Idempotent, one transaction. Light. Apply it alone, like 0019, to `episteme_test`, then to `episteme`; then the roles file and `api_settings sync` (section 5.21.10). The text indexes are operator steps: `article_body_pmc_fts_idx`, `article_body_pubmed_fts_idx` and `article_body_pubmed_year_idx` (section 5.21.10). Do not apply it while another heavy job runs |
| `0022_passages_probe_fence.sql` | Passage search, probe fence: a new body of `episteme_api_internal.passage_candidates`. Each text-route probe of a further descriptor reads the candidate rows by primary key in a subquery fenced with `OFFSET 0`, then tests the query. The probe runs in chunks of `probe_chunk` ids, with a deadline check before each chunk. Seeds the limit family `probe_chunk` (2000, 20000). The result does not change | Needs 0021 (the file stops with `0022 needs 0021` otherwise). Idempotent, one transaction. Light. Apply it alone after 0021, as `episteme_sys_admin`, to `episteme_test`, then to `episteme`; then the roles file and `api_settings sync` (section 5.21.10) |
| `0023_passage_time_budget.sql` | Passage search, relaxed go-live gate (owner decision 2026-12-02): a new body of `episteme_api.search_passages`. The deadline comes from the new limit family `passage_time_budget_ms` (45000, 45000) in place of `time_budget_ms`. `provenance.settings` gains `passage_time_budget_ms`; `time_budget_ms` there holds the same value. The other lookups keep `time_budget_ms` (20 s). The result does not change | Needs 0022 (the file stops with `0023 needs 0022` otherwise). Idempotent, one transaction. Light. Apply it alone after 0022, as `episteme_sys_admin`, to `episteme_test`, then to `episteme`; then the roles file and `api_settings sync` (section 5.21.10) |
| `0024_ontology_terms.sql` | Ontology term search (SFT round 2): tables `episteme.onto_term` (one row per label or synonym of MONDO, HPO, GO and Reactome elements) and `episteme.onto_term_vec` (MedCPT vectors, `halfvec(768)`, HNSW); the function `episteme_api.find_terms` (exact match first, then the nearest vectors; no conclusive match under the thresholds); seeds the limit family `terms` (10, 50). The tables and the function are not in `schema.sql` (they need pgvector). The owner SELECT grants are in `grants/0015_api_tables.sql` | Needs 0018 and the vector extension. Idempotent, one transaction. Light. Apply it alone, as `episteme_sys_admin`, to `episteme_test`, then to `episteme`; then the roles file and `api_settings sync` (30 limits). Then load and embed the terms (section 6.6 steps 2 and 3) |

Because `migrate_database.sh` dies at 0001 and never reaches 0002 to 0018, apply those seventeen directly (0004 with no load running, see the table). Apply 0019 alone, after pg_textsearch is installed (section 5.21). Apply 0020 alone (section 5.22), 0021 alone after it, 0022 alone after 0021 and 0023 alone after 0022 (section 5.21.10). All are idempotent (safe to re-run); applied this way they are **not tracked** in `episteme._migrations` (see the header of each file and docs/08 section 9). Use `episteme_sys_admin`, never `episteme_app`:

```bash
PGDATABASE=episteme_test PSQL="/c/PostgreSQL/19.0/pgsql/bin/psql" bash -c '. scripts/data/_lib/common.sh; load_dotenv 2>/dev/null; for f in 0002_container_and_book_parts 0003_mesh_hierarchy 0004_articles_load_indexes 0005_bulk_index_state 0006_pubmed_graph 0007_pubmed_partition 0008_pmc_bookshelf_default_partition 0009_apollo_pubchem_partitions 0010_regulatory_sources 0011_label_section_ordinal 0012_openalex_partitions 0013_reference_codes 0014_article_text_virtual 0015_api_layer 0016_api_perf 0017_api_no_timeouts 0018_question_terms; do PGPASSWORD="$EPISTEME_SYS_ADMIN_PASSWORD" "${PSQL:-psql}" -X -v ON_ERROR_STOP=1 -q -h "$PGHOST" -p "$PGPORT" -U episteme_sys_admin -d "$PGDATABASE" -f "src/episteme/data/db/migrations/$f.sql" || exit 1; done; echo migrations-applied'
```

Expect `migrations-applied` and exit 0. Check the result (expect `t|t|t|t|t|t|t|t`; the fourth column is 0004's `articles_id_idx`, the fifth is 0005's table, the sixth is 0011's `label_section.ordinal` the seventh is 0012's `articles_openalex` and the eighth is 0014's virtual `article_body.text`):

```bash
PGDATABASE=episteme_test PSQL="/c/PostgreSQL/19.0/pgsql/bin/psql" bash -c '. scripts/data/_lib/common.sh; load_dotenv 2>/dev/null; PGPASSWORD="$EPISTEME_SYS_ADMIN_PASSWORD" "${PSQL:-psql}" -X -At -h "$PGHOST" -p "$PGPORT" -U episteme_sys_admin -d "$PGDATABASE" -c "select to_regclass(\$\$episteme.article_parts\$\$) is not null, to_regclass(\$\$episteme.mesh_hierarchy\$\$) is not null, exists(select 1 from information_schema.columns where table_schema=\$\$episteme\$\$ and table_name=\$\$articles\$\$ and column_name=\$\$container_id\$\$), to_regclass(\$\$episteme.articles_id_idx\$\$) is not null, to_regclass(\$\$episteme._bulk_index_state\$\$) is not null, exists(select 1 from information_schema.columns where table_schema=\$\$episteme\$\$ and table_name=\$\$label_section\$\$ and column_name=\$\$ordinal\$\$), to_regclass(\$\$episteme.articles_openalex\$\$) is not null, exists(select 1 from pg_attribute where attrelid=\$\$episteme.article_body\$\$::regclass and attname=\$\$text\$\$ and attgenerated=\$\$v\$\$ and not attisdropped)"'
```

**Migration 0006 through MCPg.** Where the database is reached through the MCPg MCP server, apply 0006's DDL with `run_ddl` (it is idempotent). `run_ddl` refuses GRANT and REVOKE, so the operator then runs the file's single `REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON episteme.mesh_facet_rule FROM episteme_app;` line once as `episteme_sys_admin` (the psql loop above does this itself). The pipeline writes as `episteme_app`, so every other new table keeps the standard DML grants; only `mesh_facet_rule` is read-only to it, so facet rules change only through `episteme_sys_admin`. Check: `to_regclass('episteme.article_authors')` and `to_regclass('episteme._graph_lineage')` are not null, and `episteme.mesh_facet_rule` holds 31 rows.

#### 2.3.1 Article text without duplication (migration 0014)

Before 0014, each literature row stores its title, abstract and body twice. Migration 0014 makes `text` a virtual column. After 0014, a tool removes the stored copies and returns the disk space. Design: `docs/superpowers/specs/2026-11-16-article-text-virtual-design.md`.

The tool is `bash scripts/data/db/text_override.sh`. It connects as `episteme_sys_admin` and refuses any server except PostgreSQL 19. The wrapper needs the env keys `EPISTEME_ACTOR` and `EPISTEME_SYS_ADMIN_PASSWORD` (names only). The wrapper writes no log. Pipe each run to a log: `... 2>&1 | tee D:/episteme/_runlogs/<name>.log`.

1. Run `bash scripts/data/db/text_override.sh precheck --all` on the database BEFORE 0014. The result must say `ok`: no row with `text IS NULL` and a non-blank part, and no row with `text = ''`. Stop if it does not say `ok`. `precheck --all` reads every row of every `article_body` partition (about 370 GB) in one sequential scan per partition. It takes only ACCESS SHARE and it is a heavy sequential read: run it alone.
2. Apply `0014_article_text_virtual.sql` with no load running. Do steps 1 and 2 back to back. Once this branch is merged, the loader writes `text_override`, which exists only after 0014. Every production load into `article_body` then fails at COPY until 0014 is applied. Run no load between the precheck and 0014.
3. Run `bash scripts/data/db/text_override.sh report`. Note the sizes.
4. Do step 4a and step 4b for one partition at a time. Use this order: `article_body_dailymed`, `article_body_pmc`, then `article_body_pubmed` (owner go first), then `article_body_openalex` (owner go first). `NAME` is the full partition name. Run one heavy job at a time.
   - 4a. Run `bash scripts/data/db/text_override.sh nullout --partition NAME`, for example `bash scripts/data/db/text_override.sh nullout --partition article_body_dailymed`. It sets `text_override` to NULL where it equals the join. For `article_body_pubmed` and `article_body_openalex` add `--order physical` (see below). Each batch commits. The log shows `scanned=N nulled=M last_key=ID,SOURCE`.
   - 4b. Run `bash scripts/data/db/text_override.sh repack --partition NAME --yes-repack`. Run no load and no corpus job on that source during REPACK. REPACK writes a new copy of the partition before it drops the old one. Check that E: has free space at least the size of the partition (`report` shows it): about 71 GB for pubmed and 123 GB for openalex. REPACK holds ACCESS EXCLUSIVE on the partition for the whole rewrite. The tool sets `lock_timeout` first.
5. Write the sizes before and after each REPACK in the drift log (`docs/project-incubation-baseline.md`).

To resume a stopped `nullout`, run it again with `--start-after`. Pass the text after `last_key=` in the last log line (form `<article_id>,<source>`) to `--start-after ID,SOURCE`. A repeated batch changes nothing.

For the big partitions (`article_body_pubmed`, `article_body_openalex`) use `--order physical`: `bash scripts/data/db/text_override.sh nullout --partition NAME --order physical`. The key order reads heap pages scattered over the whole partition (about 180 s per 50,000-row batch on pubmed). The physical order walks block ranges in sequence (a TID Range Scan). It reads the block count once, then updates `--batch-blocks` blocks per transaction (default 4096, about 32 MB). The log shows `blocks=DONE/END nulled=M last_block=B`. To resume a stopped physical run, pass `--start-block B` with the `last_block` of the last log line. `--start-after` is refused in physical mode, and `--start-block` and `--batch-blocks` are refused in key mode (exit 2). The last line is the same in both orders: `nullout NAME: rows=N nulled=M`. In physical order, `rows` is the `reltuples` estimate at the start. Rows loaded after the start are not walked: the loader already writes them in the final form. Stop the key-order run and confirm in `pg_stat_activity` that no `UPDATE ... text_override` is active before you start `--order physical`. If two runs overlap, one can stop with a deadlock error (exit 1); resume it with its logged key or block. Run `repack` only after `nullout` finished: REPACK renumbers the blocks, so a logged block number is not valid after it.

Tunables (names only; defaults in `src/episteme/config.py`): `EPISTEME_TEXT_NULLOUT_BATCH_ROWS` (rows per batch), `EPISTEME_TEXT_NULLOUT_BATCH_BLOCKS` (blocks per physical step) and `EPISTEME_REPACK_LOCK_TIMEOUT_S` (seconds). `--batch-rows` and `--batch-blocks` override the first two for one run.

After 0014, `precheck` is for information only.

On a server where pgvector is installed, `bash scripts/data/db/migrate_database.sh episteme_test` applies 0001 through 0018 and tracks them. Do not run it on the local build.

### 2.4 Server settings for bulk loads

PostgreSQL's defaults suit a small shared server, not a single-user bulk load. On the local build (4 cores, 16 GB RAM, data directory on a 5,400 rpm USB HDD) these settings are recommended before a full load. The five memory and parallelism values come from the runtime profile (section 2.5); the table shows the values for this laptop. They are cluster-wide, so they apply to `episteme` and `episteme_test` alike.

| Setting | Default | Recommended | Restart | Why |
|---|---|---|---|---|
| `shared_buffers` | 128MB | profile: 15% of RAM, about 2.4GB | yes | keeps the hot index pages of `articles_default` in memory during loads |
| `max_wal_size` | 1GB | 16GB | no | fewer forced checkpoints during a load |
| `min_wal_size` | 80MB | 2GB | no | keeps recycled WAL segments instead of recreating them |
| `checkpoint_timeout` | 5min | 30min | no | fewer checkpoints, so fewer full-page images in the WAL |
| `wal_compression` | off | lz4 | no | compresses those full-page images (needs a build with lz4; the local PG19 has it) |
| `maintenance_work_mem` | 64MB | profile: 6% of RAM, about 1GB | no | faster `CREATE INDEX` and index rebuilds |
| `work_mem` | 4MB | profile: 32MB | no | per-sort memory; the profile keeps it small |
| `effective_io_concurrency` | 16 | profile: 2 on an HDD or an unknown disk kind; 200 on an SSD | no | prefetch depth that suits the disk |
| `max_parallel_workers_per_gather` | 2 | profile: cores / 2 | no | parallel query workers |
| `effective_cache_size` | 4GB | 8GB | no | planner hint only; allocates nothing |

`fsync`, `full_page_writes` and data checksums stay on (GxP data integrity, docs/11). Memory budget on 16 GB: the profile gives about 2.4 GB to shared buffers, about 1 GB to `maintenance_work_mem`, up to about 4 GB to DuckDB during a serialize, and the rest of the pipeline share to the Python workers. At least 25% of RAM stays free for the operating system and its cache. `max_wal_size`, `min_wal_size`, `checkpoint_timeout`, `wal_compression` and `effective_cache_size` stay fixed.

Check and apply with `scripts/data/db/tune_postgres.sh`. The script reads the five profile values from `python -m episteme.ops.profile show --format pg`; an `EPISTEME_PG_*` key overrides a value. `check` reads `pg_settings` as `episteme_sys_admin` and exits 1 if any setting differs, if a restart is pending, or if an `ALTER ROLE`/`ALTER DATABASE ... SET` override of one of these settings exists (it would beat the server value for, say, `episteme_app` sessions). `apply` needs the superuser, because `episteme_sys_admin` has no `ALTER SYSTEM` privilege (by design): it uses `POSTGRES_SUPERUSER` (default `postgres`) and `POSTGRES_SUPERUSER_PASSWORD` from `.env`, like `init_database.sh`, validates every name and value first (nothing is written if one is invalid), sets each value, reloads, and confirms each one is active or waiting for a restart. Every connection uses `PGCONNECT_TIMEOUT` (default 10 seconds). The everyday MCPg server cannot do this: it connects as `episteme_sys_admin`, and its `run_ddl` tool accepts only structural DDL and rejects `ALTER SYSTEM`.

**MCPg admin server (optional).** MCPg 0.8 adds `alter_system`, `alter_system_reset_all` and `reload_config` tools, plus a read-only `inspect_guc` that shows a setting's live value and whether it needs a reload or a restart. `scripts/mcpg-episteme.sh episteme --admin` starts MCPg as `POSTGRES_SUPERUSER` with those tools on, `MCPG_ACCESS_MODE=unrestricted`, no secondary database, and an allowlist (`MCPG_ALTER_SYSTEM_ALLOWLIST`). Without `--admin` the launcher always turns them off. Each change takes two calls: the first returns a warning and a confirmation token, and the second applies it with `confirm=true` and that token. `ALTER SYSTEM` is not transactional; a `postmaster` setting such as `shared_buffers` still needs a service restart. `alter_system_reset_all` clears every `ALTER SYSTEM` override, including the section 2.4 tuning; MCPg refuses it while any override is outside the allowlist. Do not change settings through MCPg while `tune_postgres.sh apply` runs: both write `postgresql.auto.conf`, and the last write wins.

Because every MCPg tool on the admin server runs as the superuser, keep it disabled and enable it in `/mcp` only while changing settings. Example entry (in `.mcp.json`, or in the user config with Git Bash's absolute path on Windows):

```json
"mcpg-admin": { "command": "bash", "args": ["scripts/mcpg-episteme.sh", "episteme", "--admin"], "env": {} }
```

Disable it when you add it. For a `.mcp.json` entry, list it in `disabledMcpjsonServers` in `.claude/settings.local.json`, for example `{"disabledMcpjsonServers": ["mcpg-admin"]}`. For a user-config entry, toggle it off in `/mcp` straight after adding it; Claude Code remembers that per project.

```bash
bash scripts/data/db/tune_postgres.sh check
bash scripts/data/db/tune_postgres.sh apply     # then restart the postgresql-x64-19 service
```

**Write-ahead log on a faster disk (recommended).** With the data directory on one slow HDD, the sequential WAL writes compete with the random table and index writes. Moving `pg_wal` to the internal NVMe SSD separates them. It is an operator task, run elevated, with the service stopped:

1. Stop `postgresql-x64-19` and confirm `postmaster.pid` is gone from the data directory.
2. Copy `<data>\pg_wal` to the new location (for example `C:\pgwal\episteme19\pg_wal`) and compare file counts and byte totals.
3. Grant the service account (`NT AUTHORITY\NetworkService`) full control of the new directory.
4. Rename `<data>\pg_wal` to `pg_wal.old` and create a junction in its place: `New-Item -ItemType Junction -Path <data>\pg_wal -Target C:\pgwal\episteme19\pg_wal`. This is the layout `initdb --waldir` creates on Windows.
5. Start the service, check that the server is not in recovery, run a `CHECKPOINT`, verify the audit chain, then delete `pg_wal.old`.

Cost: the database then depends on both drives; back-ups must cover both. `max_wal_size` is a soft target, not a cap: a load that writes WAL faster than checkpoints can recycle it, or WAL held back by archiving or a replication slot (neither is used on the local build), can grow `pg_wal` past it. Give the WAL disk generous headroom, at least twice `max_wal_size` (32 GB at 16GB; the local SSD has hundreds of GB free), and watch its size during the first large load. A full WAL disk stops all writes.

### 2.5 Runtime profile

The profile sets the memory and parallelism values of the pipeline from the hardware. It reads the physical cores, the RAM and the disk kind of the raw root, the processed root and the DuckDB spill folder. When it cannot find the disk kind, it uses the HDD rules. Detection runs once per process.

Show the profile:

```bash
.venv/Scripts/python -m episteme.ops.profile show                  # text (default)
.venv/Scripts/python -m episteme.ops.profile show --format json
.venv/Scripts/python -m episteme.ops.profile show --format pg      # the values for tune_postgres.sh
```

The first line of the text output shows the hardware and ends with `detected`. Each value line ends with its source: `rule` or `env`.

`effective_io_concurrency` follows the disk kind of the processed root, not of the PostgreSQL data directory. Run `tune_postgres.sh` from a checkout whose processed root is on the same kind of disk as the server's data (on production, both are on D:).

**An env key wins.** A set key always replaces the rule's value. An invalid value logs a warning, and the rule's value is used. The keys are in section 1.2: `EPISTEME_EXTRACT_WORKERS`, `EPISTEME_IO_CONCURRENCY`, `EPISTEME_DOWNLOAD_THREADS`, `EPISTEME_PMC_THREADS`, `EPISTEME_DUCKDB_MEMORY_LIMIT`, `EPISTEME_DUCKDB_TEMP_DIR`, `EPISTEME_BATCH_ROWS`, `EPISTEME_PART_ROWS`, `EPISTEME_PART_BYTES`, `EPISTEME_PG_SHARED_BUFFERS`, `EPISTEME_PG_MAINTENANCE_WORK_MEM` and `EPISTEME_PG_WORK_MEM`. A `--workers N` flag on a module wins over the key.

**Memory budget**

| Share | Rule | 16 GB laptop | 64 GB, 16 cores |
|---|---|---|---|
| OS and other applications | 25% of RAM, at least 3 GB | 4 GB | 16 GB |
| PostgreSQL `shared_buffers` | 15% of RAM, at most 16 GB | 2.4 GB | 9.6 GB |
| PostgreSQL `maintenance_work_mem` | 6% of RAM, at most 2 GB | 1 GB | 2 GB |
| PostgreSQL `work_mem` | 32 MB | 32 MB | 32 MB |
| Pipeline job (workers and DuckDB together) | the rest | about 8.5 GB | about 36 GB |
| DuckDB memory cap | 50% of the pipeline share | about 4 GB | about 18 GB |

**Parallelism and sizes**

| Value | Rule | Laptop (4 cores, HDD) | 16 cores, SSD |
|---|---|---|---|
| CPU workers (extract, serialize) | physical cores - 1, at least 1, and at most pipeline share / 1.5 GB | 3 | 15 |
| I/O concurrency on the data disk | HDD 2; SSD 4 x cores | 2 | 64 |
| Download threads per host | 16; PMC 48 | 16 / 48 | 16 / 48 |
| PostgreSQL `max_parallel_workers_per_gather` | cores / 2 | 2 | 8 |
| PostgreSQL `effective_io_concurrency` | HDD 2; SSD 200 | 2 | 200 |
| Batch rows (write, fetch, load, graph) | 50,000; 100,000 when RAM >= 48 GB | 50,000 | 100,000 |
| Part caps | 1,000,000 rows or 512 MB of staging data; 2,000,000 rows or 1 GB on an SSD with >= 32 GB RAM | 1M / 512 MB | 2M / 1 GB |

**Example (this laptop, from a worktree without `.env`).** In that worktree the data folders were on the internal SSD, so the profile applied the SSD rules (`io_concurrency` 16 and `pg_effective_io_concurrency` 200):

```
hardware: 4 cores, 15 GB RAM, disks {'raw': 'ssd', 'processed': 'ssd'}
os_reserve_bytes                           4262667264  rule
pipeline_bytes                             9173806859  rule
cpu_workers                                         3  rule
io_concurrency                                     16  rule
download_threads                                   16  rule
pmc_threads                                        48  rule
duckdb_memory_bytes                        4586903429  rule
batch_rows                                      50000  rule
part_rows                                     1000000  rule
part_bytes                                  536870912  rule
pg_shared_buffers_bytes                    2557600358  rule
pg_maintenance_work_mem_bytes              1023040143  rule
pg_work_mem_bytes                            33554432  rule
pg_max_parallel_workers_per_gather                  2  rule
pg_effective_io_concurrency                       200  rule
```

On the production layout, the data is on a USB HDD that Windows reports as `Unspecified`. There the disk kind is `unknown`, and the HDD rules apply. `io_concurrency` is then 2, and `effective_io_concurrency` is 2. Run `profile show` on the machine to see the real values.

The `--format pg` output gives `tune_postgres.sh` its five values: `shared_buffers`, `maintenance_work_mem`, `work_mem`, `effective_io_concurrency` and `max_parallel_workers_per_gather`. The profile never changes a running server. Only `tune_postgres.sh apply` does (section 2.4).

---

## 3. The database-mode guard

Full statement: `docs/11-gxp-data-integrity.md` section 7. Operator summary:

| Setting | Values | Effect |
|---|---|---|
| `EPISTEME_DB_MODE` | `read-only`, `restricted`, `unrestricted` | `restricted` (the default when unset) refuses to open a connection when the target database name equals `EPISTEME_PRODUCTION_DATABASE` (default `episteme`). `read-only` opens connections with `default_transaction_read_only=on`. `unrestricted` never refuses. Any other value is a config error. |
| `EPISTEME_DB_TARGET` | `primary` (default), `secondary` | `primary` uses `PGDATABASE`; `secondary` uses `PGDATABASE_SECONDARY` (must be set, else a config error). |
| `PGDATABASE_SECONDARY` | database name | The secondary target; `episteme_test` here. |
| `EPISTEME_PRODUCTION_DATABASE` | database name | The name the guard protects. Default `episteme`. |

Rules of use:

- **Agents and CI target `episteme_test`:** `PGDATABASE=episteme_test` on every command (or `EPISTEME_DB_TARGET=secondary`). With the shipped `.env` (`PGDATABASE=episteme`, mode `restricted`), a command without the prefix is refused with `Refusing to open a connection to production database 'episteme'`; nothing is written. Symptom in `run_pipeline.sh`: `WARN run_start audit failed; proceeding unaudited (... refused by the DB-mode guard ...)`, and DB-writing stages fail. Python stages that audit best-effort (extract, serialize) keep going and fall back to an unchained mirror line, so a missing prefix can also look like a quiet success; always check the `PGDATABASE` prefix first.
- The guard compares the **database name only**. It does not check the server, and it does not cover raw `psql` and `scripts/data/db/*.sh`. It is a safety rail, not an access control.
- Do not use `EPISTEME_DB_MODE=unrestricted` from an agent. The `.env` template ships `restricted`.
- **Go-live:** production runs set `EPISTEME_DB_MODE=restricted` in the environment (a development convenience of `unrestricted` must not be carried over) and follow the checklist in docs/11 section 8: verify the audit chain, confirm audit partitions exist for the current and coming months (only `_audit_202609`, `_audit_202610` and a default partition ship), protect the mirror directory, confirm server identity by hand. A deliberate production run uses a one-command override, `EPISTEME_DB_MODE=unrestricted`, prefixed on that command only.

---

## 4. Pipeline model

### 4.1 The dispatcher

```text
bash scripts/data/run_pipeline.sh <source> <stage> [--dry-run] [--force] [--reason REASON] [--max-files N] [--no-wait] [--skip-unit NAME] [--sample] [--skip-gate --reason REASON]
bash scripts/data/run_pipeline.sh corpus materialize
```

Stages: `all`, `download`, `extract`, `load`, `graph`, `materialize`, `enrich`, `serialize`, `embed` (`mesh` only, section 5.20), `passages` (`pmc` only, section 5.1). Sources are the keys of the `WRAPPER` table in `scripts/data/run_pipeline.sh` (all listed in `docs/12-source-inventory.md`), plus the alias `corpus` (materialize only).

Order of checks: usage (no source or stage: exit 2), then `EPISTEME_ACTOR` (exit 2), then argument validation (`--force` without `--reason`: exit 2; `--skip-unit` without `--reason`: exit 2; `--skip-unit` with any stage other than `extract`, `serialize` or `load` (for example `all` or `graph`), or with the `load` stage of `europepmc_id_mappings` or `cdisc_ct`: exit 2; `--skip-gate` without `--reason`, or with `--sample`: exit 2; `--sample` with any stage other than `extract`, `serialize` or `load`, or with `--bulk`, `--force`, `--dry-run`, `--max-files` or `--skip-unit`: exit 2; `--sample` without `PGDATABASE_SECONDARY`: exit 2), then an unknown source (exit 3; these dispatcher checks are the only place rc 2 and 3 come from, except the `--bulk` index drop and rebuild (section 4.7); a wrapper's own failures, including a missing endpoint key, surface as rc 1), an unrecognised stage word (usage, exit 2) and an unwired combination (exit 3; a `--dry-run` of a gated stage stops here, before any gate check), then the sample gate (section 4.9: a full run of a gated stage without a valid pass exits 2; a `--sample` run checks its rules, its sample staging and the migrations of the secondary database), then, for a single stage, the stage lock (section 4.8: a busy lock under `--no-wait` exits 75), then the audit bracket and the stage. All validation happens before any audit row, so a rejected command leaves no dangling `run_start`. A refusal by the lock also leaves no `run_start`.

Tokens the dispatcher does not recognise are not dropped: they are forwarded to the download wrapper as the MODE or repo argument (for example `parquet` for `openalex`, `all` for `chembl`, a repo id for `hf_corpus`) and to flags such as `--include-current` or `--since`. Only the download wrapper sees them.

### 4.2 Stage matrix

| Source class | download | extract | serialize | load | graph | enrich | materialize | all |
|---|---|---|---|---|---|---|---|---|
| `pmc` | yes | yes | no (exit 3) | yes | yes | yes | yes | download, extract, load, graph, materialize, enrich |
| Literature: `pubmed`, `apollo`, `europepmc_preprint`, `europepmc_manuscript`, `guidelines`, `bookshelf` | yes | yes | no | yes | yes | no | no | download, extract, load, graph |
| Structured: `chembl`, `uniprot`, `pubchem`, `clinvar`, `reactome`, `mesh`, `ontologies`, `openalex`, `cdisc_ct` | yes | no | yes | yes | `mesh` only | no | no | download, serialize, load (plus graph for `mesh`) |
| `europepmc_id_mappings` | yes | no | no | yes (to `episteme.id_map`) | no | no | no | download only |
| `europepmc_lite` | yes | no | no | no | no | yes | no | download only |
| `dailymed`, `ema_epar` | yes | yes | no | yes | no | no | no | download, extract, load (no graph stage; section 5.8, 5.10) |
| Reference feeds: `ema`, `openfda` | yes | no | no | yes (to `episteme.reg_record`) | no | no | no | download, load (section 5.9, 5.11) |
| `openfda_faers` | no (the zips come from `openfda download all_human`) | no | no | yes (typed tables, by generation) | no | no | no | not allowed (section 5.12) |
| `aact` | yes | no | no | yes (to its own schema per release) | no | no | no | download, load (section 5.16) |
| `refmeta` | yes | no | no | yes (to `episteme.code` / `code_current`) | no | no | no | download, load (section 5.18) |
| `europepmc_abstracts`, `hf_corpus`, `cdisc_bc`, `cdisc_usdm` | yes | no | no | no | no | no | no | download only |
| `ich`, `meddra_ptc`, `ema_guidance` | yes | no | no | no | no | no | no | download only (section 5.17) |
| `corpus` (alias) | no | no | no | no | no | no | yes | not allowed |

Two stages are wired for one source each and are not part of `all`: `mesh embed` (section 5.20) and `pmc passages` (section 5.1, PMC passages). Any other source exits 3 (`embed is wired for mesh only`, `passages is wired for pmc only`).

Any combination not marked yes exits 3 with a message such as `chembl extract is not in SP2 - SP4 (structured serialize)`. Row counts and table effects: `docs/09-extraction-contract.md`.

### 4.3 Flags

- **`--dry-run`** is supported on `download` only; any other stage (including `all`) exits 3 with `... writes the DB - --dry-run is supported on 'download' only`. A dry run writes no files and skips the whole audit bracket (`dry-run: skipping run_start/run_end audit bracket`). It is **not** always offline: most wrappers still list or probe the upstream over the network (`curl` listings, mirror and release probes; `cdisc_bc` makes two GitHub API calls and `cdisc_usdm` makes three, all counting against the unauthenticated 60 requests per hour limit). The Hugging Face wrappers (`apollo`, `guidelines`, `hf_corpus`) only echo what they would do. `hf_corpus` with no repo id is a soft no-op (exit 0) under `--dry-run` and an error otherwise.
- **`--max-files N`** bounds the run; the meaning is per stage:
  - `download`: caps the resolved file set (`pmc` translates it to `--limit`; default `--limit 10` when absent, `0` means all). Honoured by every source except `apollo`, `guidelines` and `hf_corpus` (the Hugging Face CLI resumes by itself; the flag is ignored with an INFO line).
  - `extract` and `serialize`: caps the number of input files parsed (default from `EPISTEME_SAMPLE_LIMIT`, `0` = all).
  - `all`: applies to its download, extract and serialize stages.
  - `load`, `graph`, `enrich`, `materialize`: ignored.
  - `openalex` download, specifically: empty or `0` means unlimited (the whole `s3 sync`); a positive integer fetches the first N shard files in byte order (oldest `updated_date=` partitions first, `manifest.json` excluded); a non-integer such as `abc` or `-1` makes the wrapper die with its own exit code 2 when run directly; through `run_pipeline.sh` the observable rc is 1 (`stage failed: download`, `resume with: ...`).
  - `pubmed`: each data file is two entries (the `.xml.gz` and its `.md5`), so `--max-files 2` is one data file with its checksum.
- **`--no-wait`** is for a stage that needs a lock. If the lock is busy, the run does not wait. It exits 75. The runner exports `EPISTEME_NO_WAIT=1`, so a Python stage also refuses a busy advisory lock with exit 75 (section 4.8).
- **`--sample`** runs one `extract`, `serialize` or `load` stage on a small raw slice of a gated source. It writes the gate report and, if the rules pass, the pass file. Section 4.9.
- **`--allow-partial --reason "<why>"`** is valid with `openfda_faers load` only. It lets a load go on with a partial input set or below the live floor, and writes one `force_override` audit row for each check it passes. `--force` does not pass those checks. Section 5.12. A sample run does not accept it.
- **`--skip-gate --reason "<why>"`** runs a gated stage that has no valid pass. It writes one `gate_override` audit row for each such stage. Section 4.9.
- **`--bulk`** is supported on `load` and `graph`: drop the secondary indexes of the stage's index group, run the stage, always rebuild them (section 4.6). `load` uses group `articles`; `graph` uses group `pubmed_graph` for every source. Any other stage exits with `--bulk is only valid with the load or graph stage`.
- **`--force --reason "<why>"`** re-does work that already has a success marker: extract and serialize reprocess, load reloads shards (the `load_articles` path records a `force_override` audit row with the reason), download wrappers delete and re-fetch the capped set. `--force` without a non-empty `--reason` exits 2 (`--force requires --reason`). Not every wrapper acts on `--force` (the Hugging Face wrappers and `europepmc_preprint` say so and ignore it). Forcing a reload is an audited exception: state a real reason.

### 4.4 Audit bracket and resume

Every non-dry run records `run_start` and, on completion, `run_end`, both with object = the source and a run id `<source>-<UTC timestamp>` shared by all stages of the invocation. On a stage failure the dispatcher records a `run_end` with reason `failed at stage <name>`, prints `resume with: run_pipeline.sh <source> <name>` and exits 1. A stopped stage (rc 130 or 143) gives the reason `stopped at stage <name>`, and the dispatcher exits with the same code. A stage lock that is busy under `--no-wait` gives the reason `refused: <kind> lock held by <run> (<stage>)` and exit 75 (section 4.8). A signal (rc 130 or 143) while the run waits for a stage lock gives the reason `stopped while waiting for the <kind> lock (stage <name>)`. A signal during the `--bulk` index drop or rebuild gives `stopped at stage <name> (bulk index drop)` or `stopped at stage <name> (bulk index rebuild)`. The rebuild reason applies to the rebuild after a successful stage (the main path). The rebuild that the exit handler runs after a failed or stopped stage holds stops (section 4.7), so it gives no such reason. Any other unplanned exit after `run_start` gives `failed ...` in the same form. Each path writes at most one `run_end`, and one whenever `run_start` was written; a dry run writes none. A signal while a single-stage run waits for its lock comes before `run_start`, so it writes no `run_end` (only the status `stopped`). A failed `run_start` or `run_end` (database down, refused by the guard) is only a `WARN`, so a run can complete without its bracket; verify (section 7). Extract and serialize stages keep a per-file success marker and skip finished files; `load` keeps a per-shard `load_success` marker. Re-running a stage is therefore the resume mechanism.

### 4.5 Per-stage arguments (what the dispatcher forwards)

| Stage | Receives |
|---|---|
| `download` | `--max-files N`, `--force --reason R`, tokens it does not recognise; `--dry-run` as `EPISTEME_DRY_RUN=1` |
| `extract`, `serialize` | `--max-files N`, `--force`; with `--skip-unit`, also each `--skip-unit NAME` and `--reason R` |
| `load` | `--force --reason R`; with `--skip-unit`, also each `--skip-unit NAME` (and `--reason R` once) |
| `graph` | `--force --reason R` when forced (reloads files whose graph hash is unchanged; `pubmed` only acts on it) |
| `enrich`, `materialize` | nothing |
| `passages` (`pmc`) | `--max-files N` (N XML files, not buckets), `--force` |

### 4.6 Bulk-load mode (`--bulk` on `load` and `graph`)

For a large load, `--bulk` drops the secondary indexes of an index group first and rebuilds them once at the end. Building an index once is much cheaper than updating it for every row:

```bash
bash scripts/data/run_pipeline.sh pubmed load --bulk
bash scripts/data/run_pipeline.sh pubmed graph --bulk
```

Index groups (`episteme.data.db.bulk_indexes.INDEX_GROUPS`):

| Group | Used by | Indexes dropped (on every partition) |
|---|---|---|
| `articles` | `<source> load --bulk` (the default group) | `articles_pmid_idx`, `articles_pmcid_idx`, `articles_doi_idx`, `articles_mesh_gin`, `articles_authors_gin`, `articles_publication_types_gin` |
| `pubmed_graph` | `<source> graph --bulk` | the 15 secondary indexes of `article_mesh`, `article_cites`, `article_comments`, `article_chemicals`, `article_keywords`, `article_authors` and `article_facets` (two each: the pmid or src_pmid index plus one lookup index; `article_mesh` has a third, `article_mesh_lower_name_idx`, see below) |

- **Never `openalex load --bulk`.** The `openalex` load skips works that `pubmed` or `pmc` hold by probing `articles_pmid_idx`, `articles_pmcid_idx` and the `lower(doi)` indexes of migration 0012. `run_pipeline.sh openalex load --bulk` exits 2 before any index drop, and the loader refuses a shard while any of these indexes is missing (section 5.2, OpenAlex load).
- **The two covering indexes of `article_mesh` are built by hand, once.** No migration creates them (`article_mesh` is partitioned and holds about 345 million rows; a plain `CREATE INDEX` in a migration transaction blocks writes for hours). The literature lookup (`literature_by_mesh`, migrations 0015 and 0016) and `graph_neighbours` need them as index-only scans. `graph --bulk` needs them to exist (`drop` stops with `covered index(es) of group 'pubmed_graph' not found` otherwise). The definitions are `article_mesh_lower_name_idx ON episteme.article_mesh (lower(descriptor_name)) INCLUDE (descriptor_name, pmid)` and `article_mesh_descriptor_ui_idx ON episteme.article_mesh (descriptor_ui, pmid)`. Build or swap them as section 5.19.5 says (no graph load running). `rebuild` runs the saved definition (`CREATE INDEX ... ON ONLY ...` turned into `ON`); it has no `CONCURRENTLY`, so it blocks writes to `article_mesh` while it runs. After that, `--bulk` drops and re-creates both with the other `pubmed_graph` indexes. After `graph --bulk`, run `VACUUM (ANALYZE) episteme.article_mesh` (section 5.19.4).
- **`graph --bulk` maps every source to `pubmed_graph`.** It is meant for `pubmed` (and `pmc`, which also writes `article_mesh` and `article_cites`). `mesh graph --bulk` would only waste an index rebuild.
- **Kept:** every `<table>_source_file_idx` (the per-file deletes use them), `articles_id_idx` and `articles_retrieved_at_brin`.
- **While the stage runs**, lookups on the affected tables are slow. Run nothing else against them.
- **Rebuild:** after the stage, `rebuild` re-creates each saved index on every partition and writes one `bulk_index_rebuild` audit row per index, in the same transaction as that index's build. `rebuild` takes no group: it rebuilds every pending row, whatever its group. `ANALYZE` runs after the last index and has no audit row. Expect tens of minutes on a full table.
- **Refusals:** `rebuild` refuses a saved definition that is not a parent index on an `episteme` table, contains `;`, or names a different index. It also refuses when an existing valid index of that name has a different definition. In each case it exits 1 and leaves that row pending. `drop` refuses (exit 2) while any rebuild is pending, whatever the group.
- **When it rebuilds:** always, after a successful, failed or interrupted (Ctrl+C) stage. The exit code is the stage's if it failed, else the rebuild's. A failed drop never starts the stage. A signal during the drop also rebuilds, because the drop may have finished.
- **Audit strings.** `bulk_index_drop` writes one row with object `<group> <comma-separated index names>`, for example `pubmed_graph article_mesh_pmid_idx,...`; before the groups existed the `articles` drop read `episteme.articles <names>`. `bulk_index_rebuild` writes one row per index with object `episteme.<table> <index>`.
- **Manual use.** `bash scripts/data/db/bulk_load_indexes.sh <action> [--group G]`: `drop` (default group `articles`; `--group articles|pubmed_graph`), `rebuild` (no group), `status` (exit 1 while a rebuild is pending, 3 on error). Use `rebuild` to finish after a failed rebuild.
- **Prerequisites:** migration 0005 (section 2.3), plus 0006 for the `pubmed_graph` group; `EPISTEME_ACTOR` (`drop` and `rebuild` both require it before doing anything) and `EPISTEME_SYS_ADMIN_PASSWORD`. The index work runs as `episteme_sys_admin`, the table owner, and the database-mode guard applies.

**After a hard kill** (Task Manager, `Stop-Process`, a crash), no trap runs and the indexes stay dropped. The saved state survives, and the next `--bulk` (either stage, any group) refuses to start (exit 2). Check and finish it:

```bash
bash scripts/data/db/bulk_load_indexes.sh status    # exit 0 when nothing is pending, 1 while a rebuild is pending, 3 on error, 2 if a required env key is missing
bash scripts/data/db/bulk_load_indexes.sh rebuild   # idempotent; safe to re-run
```

`status` exits 3 on an error, for example migration 0005 not applied (or 0006, for the `pubmed_graph` group), a refused connection or a guard-refused database. It exits 2 if a required env key (`EPISTEME_ACTOR`, `EPISTEME_SYS_ADMIN_PASSWORD`) is missing.

**Stopping runs:**

- **Extract (worker processes).** Stop the parent python *and its workers*: `taskkill /T /F /PID <parent pid>` (Linux/macOS: `pkill -TERM -P <parent pid>` for the workers, then `kill -TERM <parent pid>`; `kill -9` if they do not end). `Stop-Process` on the parent alone leaves the workers running. Files that finished keep their success markers; a re-run resumes from the rest.
- **A `--bulk` load or graph.** Stop the python load process, not the bash driver, so the driver's trap still rebuilds. If the driver was killed too, run `bulk_load_indexes.sh status`, then `rebuild`.

**Loader timing:** every `ok` line of a load ends with `read_sec=` (reading the shard and building rows), `copy_sec=` (inside `COPY`) and `rows_per_sec=` (over the whole shard, deletes included). When `read_sec` dominates, the client is the bottleneck; when `copy_sec` does, the database is.

**Loader id lookups:** the loader's id-keyed deletes (the `article_body` delete by shard id and the id-collision delete in `episteme.articles`) read the shard's ids from a temp table that holds them distinct and sorted. These two statements run with hash join, merge join and seq scan off, so they walk the `article_body` primary key and `articles_<source>_id_idx` in order. Without this the planner scanned the whole partition for each shard (287 s and 267 s per `pubchem` part, growing with the partition). The settings are back to their earlier values right after the two statements.

### 4.7 Failure rules

These rules apply to the `extract`, `serialize`, `load` and `graph` stages. Downloads keep their own rule: record the failure and continue.

**Fail fast.** A stage stops at the first unit that fails. A unit is one input file (extract, serialize) or one shard (load). The stage does not start the next unit. With more than one worker, the units already running finish or fail. The exit code is 1.

**Stop.** A stop (Ctrl-C, SIGTERM, the parent watchdog) is not a failure. The stage cancels the queued units, then exits 130 or 143. With a process pool (the extractors), the stage terminates the workers in flight and does not wait for their units to finish. A terminated unit has no success marker, so the next run does it again. With a thread pool (`executor="thread"`: the serializers of cdisc_ct, chembl, clinvar, mesh, ontologies, pubchem, reactome and uniprot), threads cannot be terminated: the units in flight finish (and write their markers) before the stage exits.

How a stop reaches the stage:

- To stop a run, send Ctrl-C or `kill -TERM <runner PID>` to `run_pipeline.sh`. Do not use `taskkill /T` on the stage tree.
- `run_pipeline.sh` runs each stage in the background and waits for it. On INT or TERM it writes the signal name to the stop-request file (`EPISTEME_STOP_FILE`, `<run folder>/stop.request`).
- On Linux and macOS the runner also sends one SIGTERM to the stage and to every process under it. A background stage starts with SIGINT ignored, so the runner sends SIGTERM for Ctrl-C too.
- On Windows (Git Bash) the runner sends no signal: there `kill` on a native process is a hard TerminateProcess. A `kill -TERM` to the runner then reaches only a Python stage under `stage_guard` (the Python mains of the extract, serialize, load and graph stages), through the stop file. For any other stage (a download wrapper, materialize, enrich) the runner waits for the stage to end. A console Ctrl-C still reaches a native child process directly.
- The parent watchdog of a stage under `stage_guard` reads the file every second. When the file appears, the watchdog stops the stage as a SIGTERM does: the stage cancels its statement and exits 143. If the stage is in a long statement and still runs 5 seconds later, the watchdog cancels the statement again. If a real SIGTERM already arrived, the watchdog does not stop the stage a second time.
- The runner waits for the stage (and on Linux and macOS for every process under it) to end. Then it writes the end state `stopped` and the `run_end` row, and releases the lock. The runner exits 130 (Ctrl-C) or 143 (SIGTERM). A second Ctrl-C does not make the runner exit early.
- A stop request is for the stage that runs now only. The runner removes an old stop-request file before each stage starts. After a stop, the Python steps of the EXIT handler (the `--bulk` index rebuild) do not see the request, so they run to their end.
- A stop while the runner waits for a stage lock takes effect only when the lock acquire returns.
- In a `--sample` run the stage runs under `gate run`. On a stop (SIGTERM or Ctrl-C) `gate run` waits up to 30 seconds for the stage to end on its own, ends the stage tree if it still runs, and writes the run record with `rc` 143 (130 for Ctrl-C) and `interrupted`. A stopped sample gets no pass.
- A stop during the exit handling (the end state, `run_end`, the lock release, the `--bulk` index rebuild) is logged and ignored, so the handling finishes. Do not stop a run during the bulk index rebuild. If you stop it there (a console Ctrl-C reaches the rebuild itself), finish the rebuild with `bash scripts/data/db/bulk_load_indexes.sh rebuild`. A `kill -TERM` to the runner cannot stop a hung rebuild in the exit handler (stops are held). End the rebuild process itself: on Windows `taskkill /PID <pid> /T /F`; on Linux/macOS `kill -TERM <pid>`, then `kill -9 <pid>` if it does not end. Then run `bash scripts/data/db/bulk_load_indexes.sh rebuild`.
- If the runner itself dies (a hard kill), the watchdog sees that the runner is gone within 10 seconds. It cancels the statement, terminates the child processes of the stage (the pool workers), and exits 143. The `heavy.lock` stays; the next run takes it over as stale.
- A stage that hangs and does not stop: end it with `taskkill /T /F /PID <stage PID>` (the `stage` PID in `status.json`). On Linux/macOS: `pkill -TERM -P <stage PID>`, `kill -TERM <stage PID>`, then `kill -9` for what is left. The runner then ends as well.

**Retries.** A transient error is retried 3 times. The waits are 30, 60 and 120 seconds. A load or graph unit takes its connection for each attempt from the pool. That connection can be a healthy idle one that the pool reuses. After a server restart, the pool can hand out dead idle connections, and each one uses up an attempt. If the third retry fails, the error is permanent and the stage stops.

- Transient: a PostgreSQL connection error (SQLSTATE class `08`), serialization failure (`40001`), deadlock (`40P01`), lock not available (`55P03`), operator intervention (`57P01` to `57P05`) and too many connections (`53300`). Also transient: a connect error with no SQLSTATE, and OS errors such as I/O error, time-out, connection reset or refused, a broken pipe, and the Windows codes 21, 64, 121, 1117 and 1231.
- Permanent: all other errors. A cancelled query (`57014`) is permanent. So are a missing file, a permission error and a bad row.
- A wrong password is a connect error with no SQLSTATE. It is treated as transient. The stage waits about 3.5 minutes (30 + 60 + 120 s) before it fails. Fix the password first, or stop the stage and start it again.

**`last_failure.json`.** A stage that stops on a unit writes `<processed root>/_ops/<source>/last_failure.json`. The file holds `run_id`, `stage`, `unit`, `error` and `at`. `run_pipeline.sh` puts the unit and the error in the `run_end` audit reason. To read the record:

```bash
python -m episteme.ops.failure show --source <source> --run-id <run_id>
```

The command prints `<unit>: <error>`. It prints nothing when the record belongs to another run. The unit name is what `--skip-unit` takes.

**Resume.** Run the same stage again:

```bash
bash scripts/data/run_pipeline.sh <source> <stage>
```

Units that are done are skipped. Extract and serialize use the success markers. Load and graph use the load and graph markers. The failed unit runs again.

**Skip a unit.** Use this only when a unit fails for a permanent reason and you accept to leave it out.

```bash
bash scripts/data/run_pipeline.sh <source> <stage> --skip-unit NAME --reason "TEXT"
```

- `--skip-unit` can be repeated. `--reason` is required. Only one named stage is allowed: `extract`, `serialize` or `load`. `all` and `graph` exit 2. Exception: the `load` stage of `europepmc_id_mappings` and `cdisc_ct` does not take `--skip-unit` and exits 2 (their loaders are not yet under these rules).
- The skip is for this run only. No marker stays. The next run tries the unit again.
- Each skipped unit writes one audited `unit_skip` row with your reason.
- NAME is the unit name from `last_failure.json`. For extract and serialize it is the `input_key` (the path under the raw directory). For load it is the shard file name.
- A bare file name works when exactly one input has that name. If two inputs share the name, use the `input_key`.
- A shard that already has a success marker is skipped as a `unit_skip` too, when you name it.
- A name that matches no unit exits 2, and nothing is audited. Under `run_pipeline.sh` the runner then exits 1 (see the exit codes below).

**Graph: a file that fails for a permanent reason.** The `graph` stage takes no `--skip-unit`. A failed file writes no `_graph_lineage` row, so every re-run tries it again. `--force --reason` does not help: the failing file fails again. What helps depends on the cause:

- The success marker or the relation files on disk are bad (a pre-1.6 marker, an unreadable marker, a missing or broken relation file). Rebuild them:
  1. Remove the file's extract success marker: `<processed root>/_ops/pubmed/success/<unit>.ok`.
  2. Run `extract` again. It redoes only that file.
  3. Run `graph` again.
- The raw input file is bad. Download it again first, then do the three steps above.
- In every other case, the graph stage stays blocked at that file. A graph `--skip-unit` is in the backlog.

**Exit codes.**

| Code | Meaning |
|---|---|
| 0 | The stage finished. |
| 1 | A unit failed (permanent, or transient after 3 retries). |
| 2 | Usage error, for example `--skip-unit` without `--reason`. |
| 130 | Stopped with Ctrl-C. The audit `run_end` reason is `stopped at stage <name>`. |
| 143 | Stopped with SIGTERM, or the parent runner died. |
| 75 | Refused: a lock is busy and `--no-wait` is set (section 4.8). `migrate_database.sh` and `bulk_load_indexes.sh` run directly always wait, so they never exit 75. In a `run_pipeline.sh` run with `--bulk` and `--no-wait`, the index drop exits 75 when the advisory lock is busy; the rebuild always waits. |

When a stage fails, `run_pipeline.sh` passes 130, 143 and 75 through (and 3 for the `ema` and `ema_epar` download stages: the verification page and the EMA rate-limit stop) and turns every other non-zero stage code into 1. So exit 2 and 3 come from its own argument checks before `run_start`, or from the `--bulk` index drop or rebuild, which keep their own code (section 4.6). For example, a `--skip-unit` NAME that matches no unit makes the stage exit 2 and `run_pipeline.sh` exit 1. The `run_end` reason still names the stage.

**Stop handling.** Ctrl-C and SIGTERM stop the stage at once. A load or graph stage first cancels the running SQL statement.

- With 1 worker, the unit in progress gets no success marker, so a re-run does it again.
- With more than 1 worker, a SIGTERM to the stage lets the units already in flight finish and write their success markers. The queued units do not start. A console Ctrl-C also reaches the pool workers, so units in flight can stop with no marker; a re-run redoes them.

To stop a stage, stop the process (Ctrl-C or SIGTERM), or cancel its statement (`pg_cancel_backend`, SQLSTATE `57014`). Do not use `pg_terminate_backend`. It gives `57P01`, which is transient, so the stage waits 30 seconds and retries.

**Parent watchdog.** Each stage runs a watchdog thread. It watches one process:

1. The runner. `scripts/data/_lib/common.sh` exports `EPISTEME_RUNNER_PID`. The outermost script sets it: under `run_pipeline.sh` it is the PID of `run_pipeline.sh`; a wrapper run directly gives its own PID. Under Git Bash the value is the Windows PID (`/proc/$$/winpid`).
2. If `EPISTEME_RUNNER_PID` is not set, is not an integer, or names a process that is not running when the stage starts, the stage logs a WARNING. It then watches its first ancestor that is not the venv launcher (`.venv/Scripts/python.exe` on Windows). On Linux that is the parent process. If no such process can be found, the stage logs a WARNING (`no process to watch`) and runs without a watchdog.

The watchdog checks the process every 10 seconds. It compares the process start time too, so a reused PID counts as gone. When the process is gone, the watchdog cancels the running statement (it waits at most 10 seconds for the cancel) and exits with 143. So the stage notices a dead runner within about 10 seconds, and exits within about 20.

On Windows, a hard kill of the runner (`taskkill /F`) leaves the stage's bash stub and the venv launcher alive. Only the runner PID lets the stage notice. Start stages through the wrapper scripts or `run_pipeline.sh`, so `common.sh` sets it.

A load that is run directly (not under `run_pipeline.sh`) owns its audit bracket: it writes its own `run_start` and `run_end`. If the watchdog exits such a load with 143, the `run_end` is not written, because `os._exit` skips it. The audit trail then holds a `run_start` with no `run_end`. Under `run_pipeline.sh` the runner owns the bracket, not the load.

**Orphan sweep.** Each connection sets `application_name` to `episteme:<run_id>:<pid>`. At the start of a load or graph stage, the sweep looks for backends that fit these rules:

- the `application_name` starts with `episteme:`;
- the backend belongs to the same database role;
- the backend is `active`;
- the client PID in the name no longer exists on this host.

The sweep cancels the running statement of each such backend. Each cancel writes an audited `orphan_cancel` row.

**Known limits.**

- A PID that another process has reused makes an orphan look alive. The sweep leaves it alone.
- The sweep checks PIDs on this host only. It assumes the clients run here.
- The sweep does not touch an orphan that is `idle in transaction`. That backend ends only when the server notices the closed socket.
- Downloads do not use these rules. They record a failed file and continue (section 4.8).

### 4.8 Locks, status and the queue

One heavy job runs at a time on this machine. A download may run beside a heavy job only until the heavy job needs the disk. The locks enforce this.

**Which lock a stage takes.**

| Stage | Lock |
|---|---|
| `download` | the download lock |
| `extract`, `serialize`, `load`, `graph`, `enrich`, `materialize` (also `corpus materialize`), `embed`, `passages` | the heavy lock |

- `migrate_database.sh` and `bulk_load_indexes.sh drop` or `rebuild` also take the heavy lock. `bulk_load_indexes.sh status` takes none.
- A `--dry-run` takes no lock and writes no status.
- A single stage takes its lock before `run_start` and holds it until the exit. With `all`, each stage takes its own lock and releases it at its end. A waiting job can run between two stages of an `all` chain.
- The Python stage (extract, serialize, load, graph) re-enters the lock of its wrapper. The run id and the runner PID are the same, so it does not wait for itself. A stage run directly, without `run_pipeline.sh`, takes the heavy lock itself with the run id `adhoc-<runner pid>`.
- `load`, `graph`, the `cdisc_ct` retire step and the `--bulk` index drop and rebuild also take a PostgreSQL advisory lock. Its key is `4994572608998821189`. It is per database. It is held on its own connection, and the server frees it when the process ends. A session that holds it makes this stage wait. While the stage waits for it, the status shows `long_statement` with the label `waiting for the advisory lock`, so `--stalled` uses the 60-minute limit for it, not 10 minutes. Under `--no-wait`, a busy advisory lock makes the stage exit 75.

**Waiting and refusing.**

- Without a flag, a job waits while the lock is busy. It checks every 5 seconds. It logs `waiting for the heavy lock: held by ...` at the start and every 5 minutes. When a running download blocks it, the line is `waiting for the heavy lock: download <run> (<stage>) has no pause point or has not reached one`. No order is promised between two waiting jobs.
- While `run_pipeline.sh` waits for a stage lock, the status shows `state` `running`, the stage that waits, and `unit` `waiting for the <kind> lock`. `--stalled` does not report such a wait as a stall (only a gone runner, as `crashed`).
- A heavy job that waits writes `heavy.request`. A running download sees it and pauses.
- A heavy job waits while a download is `running`. It does not wait for a download that is `paused`.
- A second download waits for the first.
- With `--no-wait`, a busy lock does not make the run wait. The run logs `refused: <kind> lock held by <run> (<stage>)`, sets the status `refused` and exits 75. A single stage writes no audit row. In an `all` chain, the earlier stages stay done, and the run writes `run_end` with the refusal as the reason.
- `migrate_database.sh` and `bulk_load_indexes.sh` have no `--no-wait`. Run directly, they always wait for the heavy lock and the advisory lock, so they never exit 75. In a `run_pipeline.sh` run with `--bulk` and `--no-wait`, the index drop sees `EPISTEME_NO_WAIT=1` and exits 75 when the advisory lock is busy (status `refused`). The rebuild always waits, so a refusal never leaves the indexes dropped.

To refuse instead of wait, add `--no-wait`:

```bash
bash scripts/data/run_pipeline.sh pubmed load --no-wait
```

**The lock files.** They are in `<data root>/_ops/locks/`. `EPISTEME_LOCK_DIR` overrides the folder.

| File | Meaning |
|---|---|
| `heavy.lock` | A heavy job holds the heavy lock. |
| `download.lock` | A download holds the download lock. Its `state` is `running` or `paused`. |
| `heavy.request` | A heavy job waits for the heavy lock. |

Each file is JSON with `kind`, `pid`, `create_time`, `run_id`, `stage`, `started_at` and `state`. Show them with:

```bash
python -m episteme.ops.lock status
```

The command prints one line per file. The line is `free`, or the holder (`run <id> (<stage>, pid <pid>, since <time>)`), with `stale` in front when the holder is gone.

**The stale rule.** The owner of a lock is a PID plus the create time of that process.

- The lock is stale when the PID is not running, or when the process with that PID has a different create time (Windows reused the PID).
- A file that cannot be parsed is stale after 60 seconds.
- A file that another process holds open (Windows) counts as live. The lock fails closed.
- A job that finds a stale lock deletes it and takes it. Only one job at a time does this. It logs `WARNING took over a stale heavy.lock from run ...`. The same happens after a hard kill: the lock stays, and the next run takes it over.
- Limit: a lock whose PID is alive but wrong is not detected as stale. This happens when the run took a wrong inherited `EPISTEME_RUNNER_PID`. Two direct runs that inherited the same wrong `EPISTEME_RUNNER_PID` get the same `adhoc-<pid>` run id and owner. The locks do not keep them apart: the second run re-enters the lock of the first.
- A process that this user may not inspect (access denied) counts as alive while its PID exists. The lock fails closed.

**Clear a lock by hand.** Do this only when:

1. `python -m episteme.ops.lock status` shows the lock as `stale`, or
2. you confirmed that the owner process is gone (for the wrong-PID case above).

Then delete the lock file. Never delete the lock of a live job.

**Download pauses.** A download pauses when a heavy job holds the heavy lock or waits for it. It pauses between units of work, never in the middle of one. While it pauses, `download.lock` has the state `paused`. When the heavy job has ended, the state returns to `running`.

| Download | Pause point |
|---|---|
| `http_fetch` (the aria2c and curl wrappers) | before each batch of `EPISTEME_FETCH_BATCH` URLs (default 64) |
| `pmc` (`download_pmc.py`) | before each submit batch of up to 2,000 articles |
| `s5cmd` and `aws s3 sync` (S3 sources) | none |
| `hf download` (Hugging Face sources) | none |
| `europepmc_preprint` (the bulk file downloader) | none |

For the downloads with no pause point, a waiting heavy job waits until the download ends. A pause point also needs a run id (`EPISTEME_RUN_ID`). Any download run outside `run_pipeline.sh` (a wrapper or the `pmc` downloader run directly) has no run id. It takes no download lock and never pauses.

**`failed_files.txt`.** A download records a file that failed and goes on with the next one. At the end, the stage exits 1 if any file failed.

- The file is `<processed root>/_ops/runs/<run id>/failed_files.txt` (the folder is `EPISTEME_RUN_DIR`). Without a run folder, `http_fetch` writes `.failed_files.txt` in the download folder, and it starts a new one at each run.
- A line of `http_fetch` is the URL, the relative path and the reason, separated by tabs. A line of the `pmc` downloader is the PMCID and the error, separated by a tab.
- To retry, run the same download again: `bash scripts/data/run_pipeline.sh <source> download`. A file that is complete is skipped. A failed file is fetched again. The `pmc` downloader tries a failed article again, because nothing marks it done.

**Status files.** Each non-dry run writes `<processed root>/_ops/runs/<run id>/status.json`.

| Field | Meaning |
|---|---|
| `run_id`, `source`, `stage` | The run and its current stage. |
| `state` | `running`, `done`, `failed`, `stopped` or `refused`. |
| `unit`, `units_done`, `units_total`, `eta_s` | The unit in progress and the count of units. |
| `rows_done`, `rate_rows_per_s` | Rows so far and their rate (stages that count rows). |
| `started_at`, `last_progress`, `heartbeat`, `updated_at` | `heartbeat` shows that the process is alive (every 30 seconds). `last_progress` shows that work moved: a unit, a batch or a phase ended. |
| `long_statement` | `label` and `since` while one long step runs (an aria2c batch, a long SQL statement). |
| `pids` | The PID and create time of the runner and of the stage process. |
| `reason` | Why the run is `failed`, `stopped` or `refused`. |

A status write that fails is logged as a WARNING and dropped. It never stops a stage. The runner writes the end state after the stage, so its value wins. A stage that is run directly writes its own end state.

**Which stages report progress.** These stages write `last_progress`:

- `extract` and `serialize`, through `run_per_file` (one record per input file);
- `load` (one record per shard);
- the `pubmed` graph (one record per file);
- the other graphs: the build is one transaction, marked as one long statement (`graph build <source>`);
- `bulk_indexes` drop and rebuild (each index is one long statement);
- `http_fetch` downloads (one record per batch);
- the `pmc` downloader (one record per submit batch).

These stages report no progress: the `s5cmd`, `aws` and `hf` downloads, the `europepmc_preprint` downloader, `materialize`, `enrich` and `europepmc_id_mappings load`. For them, a `--stalled` result after 10 minutes means only "no progress signal". Check the process before you act.

Show the runs, one line each (run id, source, stage, state, unit, done/total, `last_progress`):

```bash
python -m episteme.ops.status
python -m episteme.ops.status --stalled
```

`--stalled` prints only the runs that are not finished and look stuck. It exits 1 if it finds one, else 0. A run is stalled when:

1. its runner process is gone (`crashed`), or, for a run with no runner entry (a stage run directly), its stage process is gone, or
2. it made no progress for 10 minutes, or
3. it made no progress for 60 minutes while `long_statement` is set.

A run in `done`, `failed`, `stopped` or `refused` is never stalled. Nor is a run that waits for a stage lock (`unit` `waiting for the <kind> lock`), unless its runner is gone. The heartbeat does not count as progress.

**The queue.** `run_queue.sh` runs several `run_pipeline.sh` steps one after the other.

```bash
bash scripts/data/run_queue.sh "pubmed:extract,load,graph" "pmc:extract"
```

- Each argument is `<source>:<stage>[,<stage>...]`. The steps run in the order given. The script checks every argument first. If one is wrong, nothing runs and the exit code is 2.
- A step is done when `run_pipeline.sh` exits 0 and the step log holds the line `<time> [INFO] pipeline done: <source> <stage>` as a whole line. Any other result stops the queue with `STOPPED at <source> <stage> (rc=<n>)` and exit 1. The queue does not skip a step and does not retry it.
- Before each step, the queue compares the code with the code at the start: the git `HEAD`, the content of the changes in `scripts/data` and `src` (the diff against `HEAD`), and the names and content of the untracked files there. An edit to a file that was already changed at the start counts too. If it differs, the queue stops with `STOPPED at <source> <stage>: code changed since the queue started` and exit 1. Without git, the queue logs a WARNING and runs without this check.
- The queue takes no lock and writes no status file. Each step does. Each step waits for a busy lock.
- The logs are in `<processed root>/_ops/queue/queue-<UTC time>/`: `queue.log` and one `NN-<source>-<stage>.log` for each step. Print the folder with `python -m episteme.ops.status queue-dir --queue-id <id>`.
- After a stop, find the cause in the log of the last step. Fix it, then start a new queue with the steps that remain. Units that are done are skipped.
- Exit 0: all steps done. Exit 1: the queue stopped. Exit 2: usage error.

### 4.9 The sample gate

A full run of a gated stage needs a valid pass. The pass comes from a sample run: the same stage, run on a small slice of the raw files. The gate measures the output of the sample and checks it against the rules of the source. A source that fails the rules gets no pass.

**What is gated.** A source is gated for a stage when `src/episteme/ops/gate_rules/<source>.json` has a section for that stage. These sources have a rules file:

| Source | Gated stages | Slice of the raw files | Slice cap |
|---|---|---|---|
| `bookshelf` | `extract`, `load` | Only packages of at most 1 GB. Up to 20 packages spread evenly through the list (all of them if there are 20 or fewer), plus the package at the 99th percentile of size. | 2 GB |
| `europepmc_manuscript` | `extract`, `load` | The first baseline package by name, the newest baseline package by date, the newest incremental package by date, and the `.filelist.csv` or `.filelist.txt` files of each. | 1 GB |
| `apollo` | `extract`, `load` | In each of three groups, the smallest file of at least 10 MB. The groups are `train/pretrain` `*_qa.json`, `train/pretrain` `*_text.json`, and `train/sft` files whose name starts with `medical`. | 4 GB |
| `pubchem` | `serialize`, `load` | The first 2 × `part_rows` CIDs and `part_rows` CIDs from the middle of `CID-SMILES`. Each sibling file is cut to the same CIDs. | 1 GB |
| `pmc` | `extract`, `load` | Three buckets of 50,000 PMC ids: the largest by XML bytes, the median by XML bytes, and the one with the most superseded versions (ties: the lowest bucket number). Each brings its metadata and XML files, also the lower versions. | 4 GB |
| `dailymed` | `extract`, `load` | New outer zips cut from the full releases: the prescription label with the largest XML (among the 200 largest inner zips), the prescription label with the most products (among the 20 largest XMLs), and one OTC label (the median by inner zip size). The inner zips and their member names are copied unchanged. | 1 GB |
| `ema_epar` | `extract`, `load` | The document feed cut to the 6 largest downloaded PDFs, plus one scanned-looking PDF (the most bytes per page among the next 50, at least 100,000 bytes per page) if one exists. | 2 GB |
| `ema` | `load` | Every feed file directly under `<raw>/ema/`. The EPAR PDFs are not part of it. | 1 GB |
| `openfda` | `load` | The zips of the five `drug/*` reference feeds. Not `drug/event`, `drug/label` or `other/substance`. | 2 GB |
| `openfda_faers` | `load` | The oldest quarter whole, the quarter nearest to 2012q3 whole (the AERS-to-FAERS change), the largest zip of the newest quarter, and all zips of the year that holds the most bytes. The last part lets the signal build run on a year-sized partition. | 32 GB. The whole raw set is about 105 GB, so the largest year and the other picks are far above a small cap. If the slice is over the cap the run refuses (exit 2) and the message names `EPISTEME_SLICE_MAX_BYTES_OPENFDA_FAERS`; set that key to change the cap. |
| `aact` | `load` | The newest release zip, whole (`20261103_export_ctgov.zip`, 2.4 GiB): the file is one unit, so the sample loads all of it into `episteme_test`. | 4 GB |

- A source with no rules file is not gated.
- The `pubchem` slice is cut, not linked: the cut files are new files with the same relative paths. Only the first primary file is cut when more than one exists.
- The stages `download`, `graph`, `enrich` and `materialize` are not gated.
- A slice keeps the path of each file relative to the raw folder of the source. The `input_key` and the row ids are therefore the same as in a full run.
- If a group has no file, a file is missing, or the slice is over its cap, the run refuses (exit 2).
- The `dailymed` and `ema_epar` slices are cut like the `pubchem` one: new files, with the member names of the originals. The `ema_epar` feed file lists only the chosen documents, so none counts as not downloaded.

**Regulatory sources in the gate.**

- **Loads without staging.** `ema`, `openfda`, `openfda_faers` and `aact` read the raw files in their load, so there is no sample extract. `--sample load` builds the slice itself, then loads. The runner passes `--force` to these loads on its own, so that a marker or a fingerprint of an earlier sample cannot make the load do nothing. You still may not pass `--force` with `--sample`.
- **Measures come from the database,** not from staging shards: `rows` (the sum of `rows_affected` of this run's load audit rows: an event sum, not a row count, because the `recall_lot`, per-zip and per-generation rows are in it; it only shows that the run did work, so `min_rows` stays 1), `rows_by_dataset`, `meta_total_equals_rows`, `xref_coverage_pct` per dataset, `failed_inputs`, `peak_rss_mb`. A load that did nothing has `rows` 0 and fails `min_rows`.
- **Two rule keys are new:** `meta_total_equals_rows` (every feed holds as many rows as its `meta.total_records`; EMA JSON feeds) and `min_xref_coverage_pct` (per dataset, the share of distinct normalised substance names that have a `name` row in `substance_xref`; a dataset with no value fails).
- **AACT measures and rules.** `aact` reads the load summary that its `load_commit` audit row holds for this run (so a load that did nothing has none, and its rules fail), and the live `aact.studies` view. Rules: `max_empty_tables` (0: a table with no row), `min_counts` (`counts.tables_with_rows_or_upstream_empty` at least 49, and `studies` at least 1; the floor is the 52 tables of the dictionary less `mesh_headings`, `mesh_terms` and `study_searches`, which the zip leaves out. A table absent from the zip never enters the load state, so it cannot count as a table without rows. The loader fails before any table loads when another dictionary table is missing from the zip, so the floor holds), `max_orphan_share_pct` is a measure only when every table but `studies` has an orphan count or is listed in the summary's `missing_nct_id` (the tables without an `nct_id` column: `search_terms`), `studies_equal_distinct_nct_id`, `max_orphan_share_pct` (5.0, the largest share of rows per table whose `nct_id` is not in `studies`; the loader's own limit is `EPISTEME_AACT_MAX_ORPHAN_SHARE`), `min_xref_coverage_pct` for `aact_intervention` (0: the share of interventions that `resolve_names` tied to a substance (`substance_key`, with its active moiety in `moiety_key`) is recorded, not limited), `max_peak_rss_mb` (2048), `min_rows` (1) and `max_failed_inputs` (0). A table is empty upstream when its zip member has the header line only (the 2026-11-03 export ships `search_results.txt` so). The loader and the measures list such a table in `upstream_empty_tables`. It does not count in `empty_tables` if its name is in `EPISTEME_AACT_MAY_BE_EMPTY_TABLES` (default `search_results`). Such a table counts as met in `counts.tables_with_rows_or_upstream_empty` (the report keeps the raw `tables_with_rows` as well), so a correct load passes the 49 floor. A header-only table that is not in the list fails the load (the previous release keeps serving); the gate counts it in `empty_tables` as a second line. The rule `max_upstream_empty_tables` (1) limits the number of upstream-empty tables. A table with data rows upstream and no loaded row fails `max_empty_tables`. The loader refuses a release in which `studies` has no rows.
- **EPAR section share (report only).** The `ema_epar` extract report holds `documents_with_sections`, `documents_without_sections` and `sections_share_pct`: the `product-information` documents with and without SmPC section rows. No rule limits them. Set a floor from the first sample.
- **Substance data first.** Load the FDA substance data (section 5.11) into `episteme_test` before the `ema` and `openfda` samples. Without it the coverage is 0 and the rules fail.
- **The sample bypasses the whole-issue checks** of the loaders, because its slice is partial on purpose: FAERS when its database target is the secondary database (`run_pipeline.sh --sample` sets it), and DailyMed and EPAR when the processed root is under `_sample` (`<processed root>/_sample/<source>/02_processed`).
- **FAERS memory and temp use.** The `openfda_faers` report records `peak_rss_mb` and `db_temp_bytes_run`. `peak_rss_mb` is the memory of the client process tree only. The signal build is SQL that runs on the server, so its memory is not in it: the server memory of the build is bounded by `work_mem`, and **the gate does not measure server memory**. `db_temp_bytes_run` is the temp bytes the database wrote during the run: `gate run` reads `pg_stat_database.temp_bytes` before and after the stage, and the report holds the difference. No manual reset is needed. It has no rule yet. The report also gives the largest year (`largest_year`, `largest_year_reports`) and the signal rows. A build that makes nothing fails the rule `min_counts` (at least 1 report, pair row, event row and report in the largest year).
- **Rules start provisional.** The rules file format has no comment field, so this list is the record. Set each value from the first sample, then edit the rules file (the pass is then written again):
  - all six sources: `max_peak_rss_mb`;
  - `dailymed` extract: `max_empty_text_pct`;
  - `ema_epar` extract: `max_empty_text_pct`, and no `max_failed_inputs` slack: documents with no text (`no_text`, a scan) are reported apart as `no_text_documents` and are not counted in `failed_inputs`, so they cannot hide another failure (the empty-text rule sees their rows);
  - `ema`, `openfda`, `openfda_faers`: every value of `min_xref_coverage_pct` (an anchor dataset of each source, `ema_medicines`, `fda_ndc` and `faers_drug_entry`, has a minimum above 0 so that a missing substance load fails; the others are 0, which only requires a measure);
  - `min_rows` of the three loads (1: some work was done);
  - `aact` load: `min_counts` (`tables_with_rows_or_upstream_empty` 49), `max_orphan_share_pct` (5.0) and the floor of `aact_intervention` (0; read the real share at the sample and set a floor);
  - `ema_epar` extract: a floor for `sections_share_pct` (none now).

**Run a sample.** Run the extract, then the load. Each command takes the stage lock like a normal run.

```bash
bash scripts/data/run_pipeline.sh bookshelf extract --sample
bash scripts/data/run_pipeline.sh bookshelf load --sample
```

- `--sample` needs one named stage (`extract`, `serialize` or `load`). It does not accept `all`, `--bulk`, `--force` or `--dry-run`.
- `--sample` does not accept `--max-files` or `--skip-unit`. The slice is the file selection of a sample run. With one of these flags the run exits 2 with `--sample cannot be used with <flag>`.
- `--sample` needs the key `PGDATABASE_SECONDARY` in the environment. Without it the run exits 2.
- A sample `extract` builds the slice first. It deletes the earlier sample output of that source and starts clean.
- A sample `load` loads every shard of the sample staging again. It needs the sample extract first. Without the sample staging it exits 2.
- Before a sample `load`, the runner checks the secondary database (see "The migration check").
- A sample run that fails a rule exits 1 with `sample gate: no pass for <source> <stage>`. The failed rules are printed above that line.
- When a sample run fails its rules, the runner deletes the old pass of that source and stage.

**Where the files are.** All sample files are in `<processed root>/_sample/<source>/`. The pass is in the production processed root.

| File | Content |
|---|---|
| `<processed root>/_sample/<source>/slice.json` | The files of the slice (`files`), the units of work of the stage (`inputs`), their total size, and how many were hard-linked or copied. For `europepmc_manuscript`, `inputs` holds the `.tar.gz` archives only, not the `.filelist` files. |
| `<processed root>/_sample/<source>/01_raw/`, `02_processed/`, `03_corpus/` | The sample input and output. |
| `<processed root>/_sample/<source>/run_record_<stage>.json` | The time, the exit code and the peak memory of the stage, and the code hash and rules hash taken before the stage started. |
| `<processed root>/_sample/<source>/02_processed/_ops/runs/<run id>/status.json` | The run status of the sample run. It is under the sample processed root, not under the production `_ops/runs/`. |
| `<processed root>/_sample/<source>/gate_report.md` and `gate_report.json` | The report of the last sample run. |
| `<processed root>/_ops/<source>/gate/<stage>.pass` | The pass. |

The slice uses a hard link to each raw file where the file system allows it. Otherwise it uses a copy. The runner never deletes anything outside `<processed root>/_sample/`.

**What a sample run changes.**

- It sets `EPISTEME_DB_TARGET=secondary`. The `run_start` and `run_end` audit rows and the load go to `episteme_test`.
- It sets `EPISTEME_DB_MODE=restricted`, whatever the shell or `.env` says (also `unrestricted` or `read-only`). The DB-mode guard then refuses the production database, also when `PGDATABASE_SECONDARY` names it by mistake. `episteme_test` is allowed in this mode.
- It redirects only the raw, processed and corpus roots, to the sample folder. The data root and the lock folder stay as in production. A sample run and a production heavy job therefore never run at the same time.

**After pg tests.** The pg tests clear `episteme.substance` and `episteme.substance_xref` of `episteme_test` at teardown (key identity restarted). After a pg test run, load the substance data again (`scripts/data/openfda/load_substance.sh`) before a `--sample` load of `ema`, `openfda` or `openfda_faers`: the run refuses with fewer than `EPISTEME_SAMPLE_MIN_SUBSTANCES` (1000) rows. Re-apply any migration the pg tests removed (section 2.3) in the same step.

**The migration check.** Before a sample `load`, the runner checks that `episteme_test` has the objects of the migrations 0002 to 0010. It checks the objects, not `episteme._migrations`: production has an empty `_migrations` table, because the migrations were applied by hand (section 2.3). Migration 0001 is deferred: pgvector is not on the server. The check prints each migration that lacks an object. Then the run exits 2. If the check itself fails (for example, the database is not reachable), the run exits 1.

To add the missing migrations, use the per-file procedure of section 2.3. Do it once, and only with the operator's go-ahead.

1. Apply 0002 to 0010 to `episteme_test` as `episteme_sys_admin`, with the loop in section 2.3.
2. Apply 0004 with no load running: its `CREATE INDEX` blocks writes to every partition while it builds.
3. Run the check query of section 2.3.

Do not use `migrate_database.sh` on the local build: it stops at 0001 (pgvector) and applies nothing after it.

Migration 0004 drops its indexes on purpose during a bulk load. The check can show 0004 as missing while a bulk load runs.

**What the pass holds.** The pass file holds the package version, the git commit, the time, the path of the report, and two hashes:

- The code hash covers every `episteme` module that the stage imports (also modules that a function imports inside its body) and the wrapper script of the stage. It does not cover third-party packages, data files or other scripts. The runner itself (`scripts/data/run_pipeline.sh` and `scripts/data/_lib/common.sh`) is not covered.
- The rules hash covers the rules file.

The runner takes both hashes once, before the stage starts (`gate run`). The pass holds these hashes. If the code or the rules change before the report, the sample gets no pass, and the report shows `code_hash: the stage code changed during the sample run` or `rules_hash: the rules changed during the sample run`.

A change in the code of the stage, in its wrapper, or in the rules file makes the pass invalid. The `load` stage of every source uses `episteme.data.load_articles` and the wrapper `load_<source>.sh`. A change to the loader therefore invalidates the load pass of every gated source.

**What a refusal looks like.** A full run of a gated stage without a valid pass exits 2 before `run_start`. The log shows, for each such stage, `gate: no valid pass for <source> <stage> (<reason>)` after the time stamp and `[ERROR]`. The last line is `gate: refused; run '<script> <source> <stage> --sample' until it passes, or use --skip-gate --reason REASON`. With `all`, the runner checks each stage of the chain. The reason for a missing pass is `no pass`, `code changed` or `rules changed`.

When a sample run fails its rules, the runner deletes the old pass of that source and stage.

**Skip the gate.** Use this only when a pass is not possible. A reason is mandatory.

```bash
bash scripts/data/run_pipeline.sh bookshelf extract --skip-gate --reason "<why>"
```

- The runner writes one `gate_override` audit row for each gated stage that has no valid pass. The event is described in `docs/11-gxp-data-integrity.md`.
- The runner writes the row before `run_start`. It needs the database for this. If the write fails, the run stops with exit 1.
- The row goes to the production database. The write therefore needs the same DB mode as the full run itself: `EPISTEME_DB_MODE=unrestricted`. In `restricted` mode the guard refuses the write, and the run exits 1.
- `--skip-gate` cannot be used with `--sample`.

**Read `gate_report.md`.**

1. Open `<processed root>/_sample/<source>/gate_report.md`.
2. Read the line `Result: PASS` or `Result: FAIL`.
3. Read the list `Failed rules`. Each line names the rule, the measure and the limit.
4. Read the table `Measures`. It shows every measure, also those that no rule reads.
   The table rounds decimals to 6 significant digits. The rules compare the exact values: 1 empty text in 25,000 rows (0.004 %) fails `max_empty_text_pct: 0`. `gate_report.json` holds the exact values.
5. A line `<rule>: the measure is missing` means the gate could not compute the measure. A missing measure always fails.
6. A line `run record: the command exited with rc N` means the stage itself failed.
7. A line `code_hash: ...` or `rules_hash: ... changed during the sample run` means the code or the rules changed while the sample ran. Run the sample again.
8. A line `run record: no code hash` means the run record does not come from `run_pipeline.sh --sample`. Run the sample with the runner.

The main measures:

| Measure | Meaning |
|---|---|
| `rows`, `rows_per_input` | Rows in the sample staging, and rows for each unit of work (the `inputs` of `slice.json`). |
| `text_bytes_per_input_byte` | Bytes of `text` for each byte of input. |
| `duplicate_ids` | Rows minus distinct `id` values (`distinct_ids`). |
| `duplicate_ids_in_shard` | Duplicate `id` values inside one staging shard. The loader cannot load these: the `article_body` key `(article_id, source)` stops the shard. A duplicate across two shards (an id that a later archive issues again) loads once. |
| `empty_text_pct` | Percent of rows with no text in `text`, `body_text` or `abstract`. |
| `extract_status_pct` | Percent of rows for each `extract_status` value. |
| `null_pct` | Percent of rows with an empty value, for each article column. |
| `license_counts` | Rows for each `license` value. |
| `failed_inputs` | Inputs that failed. It is 0 when the stage exits 0. |
| `rows_loaded`, `orphan_bodies`, `rows_loaded_equals_staging` | Load only. The loaded rows of the slice, the `article_body` rows of the source that have no `articles` row, and whether the loaded rows equal the distinct staging ids (`distinct_ids`). The loader keeps one row for each id: a re-issued id under another `source_file` replaces the older row. `orphan_bodies` covers the whole source, so leftover rows of earlier samples count. |
| `elapsed_s`, `peak_rss_mb`, `rows_per_s` | The cost of the stage. No rule reads them. Use them to plan the full run. |

**Change a threshold.** Edit the rules file. This invalidates the pass of the source (the rules hash changes), so run the sample again. Write the reason for the change in the drift log.

The gate refuses a rules file that names something it does not know:

- a stage that the gate cannot hash for the source (only `extract` and `load` for the three gated sources),
- a rule key that is not in the list of rules,
- a `max_null_pct` column that is not an article column (`ARTICLE_COLUMNS` in `src/episteme/data/article_schema.py`),
- a `max_status_pct` status other than `ok`, `empty`, `partial` or `dropped`.

`gate check` then exits 2. A full run and a sample run of that source then refuse with exit 2. The log names the file and the unknown name.

**Exit codes.**

| Exit | Case |
|---|---|
| 1 | An operational failure before `run_start`: a slice I/O error, a failed migration check, a failed `gate_override` write, the processed root cannot be read, or a `gate check` that crashes in a sample run (an answer that the runner does not know). Also a sample run that fails its rules or whose code or rules changed during the run, after the stage ran. |
| 2 | A refusal before `run_start`: no valid pass, a slice refusal, missing migrations, a `--sample` on a stage with no rules, a `--sample` load without sample staging, a bad flag combination (including `--sample` with `--dry-run`, `--max-files` or `--skip-unit`), `--sample` without `PGDATABASE_SECONDARY`, or a rules file that the gate refuses (`gate check` exits 2). |
| 3 | A `--dry-run` of a gated stage. It stops at the existing dry-run guard before any gate check. |

---

## 5. Sources

Each block gives what it is, where it lands, the first-time commands, the incremental commands, and known failures. Licence and cadence per source: `docs/12-source-inventory.md`. All commands carry `PGDATABASE=episteme_test`; downloads need internet access. "Incremental" means: rerun the same commands. Downloaders skip size-matched files; extract, serialize and load skip files that already have a success marker.

### 5.1 Literature (download, extract, load, graph)

Row contract and status rules: `docs/09-extraction-contract.md`. Load and graph need migration 0002; `pubmed` graph also needs 0006 (section 2.3).

#### PubMed (`pubmed`)

Citation and abstract XML: baseline (annual) and daily update files, from `PUBMED_FTP_BASE`. Not full text. Raw: `<raw>/pubmed/baseline/` (mode `baseline`, the default), `<raw>/pubmed/updates/` (mode `updates`, the upstream `updatefiles` directory) and the published checksums under `<raw>/pubmed/md5/`.

```bash
# first time (bounded): one baseline file plus its checksum
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh pubmed download --max-files 2
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh pubmed extract --max-files 1
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh pubmed load
# graph: mesh first (it fills mesh_tree, which pubmed graph requires), then pubmed
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh mesh graph
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh pubmed graph

# whole baseline in one go (large; unbounded)
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh pubmed all

# incremental: daily update files
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh pubmed download updates
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh pubmed extract
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh pubmed load
```

**Graph and facets (schema 1.6).** `extract` writes the six relation files next to each shard (docs/09 section 4.5). `pubmed graph` loads them per raw file in one transaction: it deletes that file's earlier edge and facet rows, COPYs the six relations, derives the file's facets and writes one `graph_commit` audit row plus the `_graph_lineage` row. A failed file rolls back alone (an unreadable, e.g. truncated, success marker fails that file with `unreadable success marker`). The stage then stops at that file and exits 1 (section 4.7); later files are not touched. If no pubmed graph files are found at all, it prints `WARNING: no pubmed graph files found under <processed_dir>` to stderr and exits 1. The wrapper `graph_pubmed.sh` passes no directory arguments: the processed root comes from `config.py` (`EPISTEME_PROCESSED_ROOT`, else `EPISTEME_DATA_ROOT/02_processed`), the same as extract; a direct `--processed-dir` after the wrapper still overrides it. A file whose `graph_sha256` in `_graph_lineage` is unchanged is skipped; `pubmed graph --force --reason "<why>"` reloads it and is audited (`force_override`); `run_pipeline.sh` forwards `--force --reason` to the graph wrapper. `pubmed graph` refuses to start when `mesh_tree` is empty (run `mesh graph` first), and refuses a shard with no graph info (`re-extract with schema >= 1.6`). `--force` is only acted on for `pubmed`; for any other graph source it prints `NOTE: --force has no effect for source <src> graph` to stderr and nothing is audited. `extract` redoes any file whose success marker lacks `graph_relations` even without `--force`; a file with a 1.6 marker is skipped. Add `--bulk` for a full-baseline load (section 4.6).

MeSH facets (`condition`, `test`, `demographic`, `special_population`, `drug`) live in `article_facets`, a plain table kept current per file (no materialized views). The rules are rows in `mesh_facet_rule` (rule_version 1 is seeded by migration 0006; edit them as `episteme_sys_admin` only, and bump `rule_version`). After a rule change or a new MeSH release:

```bash
PGDATABASE=episteme_test .venv/Scripts/python.exe -m episteme.data.graph_builder facets --status
PGDATABASE=episteme_test .venv/Scripts/python.exe -m episteme.data.graph_builder facets --rebuild
```

`--status` prints `rule_version`, `stale_rows`, `stale_files` and `files`, and exits 1 when any `article_facets` row carries an older `rule_version` than the newest rule, else 0. `--rebuild` recomputes one source file per transaction, with one `graph_commit` audit row per file (and a `force_override` row per file with `--force`); it is restartable (files already at the newest `rule_version` are skipped), and `--rebuild --force --reason "<why>"` redoes every file. `--force` without `--reason` exits 2.

**Data-quality audit.** Read-only, no database access (DuckDB over the shards and graph files):

```bash
.venv/Scripts/python.exe -m episteme.data.audit.pubmed_audit [--processed-dir DIR] [--raw-dir DIR] [--out-dir DIR] [--sample-files N] [--memory-limit 2GB] [--duckdb-temp DIR]
```

It writes `pubmed_audit.json` and `pubmed_audit.md` under `<processed>/_ops/pubmed/audit/` (override with `--out-dir`) and prints the report path. `--sample-files N` (default 5) is the number of raw files re-read for the DOI probe, which compares each record's stored DOI with the record's own `ArticleIdList`. The default `--memory-limit` is 2GB, deliberately below the profile's DuckDB cap (about 4 GB on a 16 GB machine) so the audit can share the machine with PostgreSQL; `--duckdb-temp` is the spill directory. The report also carries `graph_btree_max_bytes` (the longest value in bytes per btree-indexed graph column: `mesh.descriptor_ui`, `cites.src_pmid`, `cites.dst_pmid`, `comments.ref_pmid`, `chemicals.substance_ui`, `keywords.keyword`, `authors.orcid`; keys `columns`, `max`, `limit` = 2000 and `over_limit`) and `shards_without_graph` (pubmed shards whose success marker lacks `graph_relations` or whose six graph files are not all present). Exit codes: 0 pass; 1 when any btree column exceeds 2000 bytes, when `shards_without_graph` is above 0, when the DOI probe did not run (its status is not `ok`, for example no raw directory) or found a mismatch; `--sample-files 0` skips the probe, so only the first two conditions can fail it. Each failing condition prints a `WARNING:` line. Treat exit 1 as a failed gate.

**Rollout order for the full baseline** (spec `docs/superpowers/specs/2026-10-14-pubmed-graph-design.md`):

1. Finish any pending index rebuild (`bulk_load_indexes.sh status` reports `pending=0`).
2. Apply migration 0006 (section 2.3, including the operator REVOKE).
3. Trial on one file (`pubmed26n1300`): extract it, run the audit, graph it; inspect the graph files and the DOI fix.
4. Re-extract all 1,334 files with `--force --reason "schema 1.6"`.
5. Audit again. Stop here for review before loading.
6. `pubmed load --bulk --force --reason "schema 1.6: DOI and retraction fixes"`.
7. `mesh graph`, then check the seed descriptor UIs of `mesh_facet_rule` against the production `mesh` rows (read-only; the fixtures hold no real MeSH), then `pubmed graph --bulk`.
8. Verify: the audit chain (`verify_audit_trail.sh`), every index valid with its `bulk_index_rebuild` audit row, `facets --status`, `neighbours` for each kind, `articles_for_mesh` with descendants, and facet counts per facet.

Verify downloaded checksums locally (offline): `bash scripts/data/pubmed/verify_pubmed.sh all`; add `--repair` to re-fetch failures. Exit 1 iff a file fails; a missing `.md5` alone is a warning.

| Issue | Mitigation |
|---|---|
| Checksum mismatch after a download | `bash scripts/data/pubmed/verify_pubmed.sh all --repair` re-fetches only failed or checksum-less files |
| Early PMIDs have no abstract | Normal; short title-only records are `extract_status=partial` (docs/09) |
| Extract reports no input files | Nothing downloaded under `<raw>/pubmed/` yet, or `EPISTEME_RAW_ROOT` points elsewhere than where the download wrote |

#### PMC commercial open access (`pmc`)

Full-text JATS from the public AWS bucket `PMC_S3_BUCKET` (per-article objects with `metadata/PMC{id}.{version}.json`), licence-filtered to the commercial-friendly set. Raw: `<EPISTEME_RAW_ROOT>/pmc/oa_comm/` (`metadata/`, `xml/`, `filelists/`). `pmc` also owns `materialize` and `enrich`.

The article list comes from the bucket's daily S3 inventory (`inventory-reports/pmc-oa-opendata/metadata/<date>/manifest.json` and the `csv.gz` files it names; the bucket README section 5.2). It lists every article version (about 8 million). The downloader saves the inventory under `filelists/inventory/<date>/` (when the newest one cannot be read, it tries the next two older dates and deletes a damaged file), then checks each PMCID's versions from the highest down and keeps the first with a commercial licence. A version already on disk (metadata JSON and XML, neither empty) ends the check without a request, so a stopped run restarts cheaply and a newer version is still found. A PMCID with no commercial version goes into `filelists/noncommercial.txt` as `PMC{id}.{highest version}`; a re-run skips it until the inventory shows a newer version. Delete that file to check every PMCID again. A failed metadata request (anything but a 404) is a failure: the PMCID is not recorded, no older version is chosen in its place, and the run exits 1; run it again to retry. `--max-files N` stops after N downloads. NCBI ESearch is the fallback only when no inventory can be read, and it refuses a request for more than 9,999 ids (ESearch returns no id past that position); on that path and with a local `--filelist`, each PMCID's versions come from a listing of its `PMC{id}.` prefix.

**Extract in buckets and parts.** `pmc extract` groups the metadata files by a fixed PMC id range: a bucket holds 50,000 ids (`bucket = id // 50000`). Each article keeps only its highest version. A bucket is the unit of work, so the 935k articles become about 270 buckets (fewer non-empty), not 935k units.

- **Names.** A bucket key is `pmc_b0021` (four digits). A part is `pmc_b0021__part00001`. The staging shards are `<processed>/staging/pmc/pmc_b0021__part00001.parquet`. A part ends at the row or byte cap of the profile (`part_rows`, `part_bytes`, section 2.5). The manifest of a bucket is `<processed>/_ops/pmc/buckets/pmc_b0021.json`.
- **Flags.** `--max-files N` means N buckets for `extract` (one bucket is up to 50,000 ids). The article-count meaning (N articles) is for `download` only. With `all`, the same number goes to both stages. `--skip-unit` takes a bucket key (for example `--skip-unit pmc_b0021 --reason "..."`).
- **Resume and redo.** A bucket stores a fingerprint of its files (the `input_key`, size and mtime of each metadata file and its XML). A bucket with a success marker and the same fingerprint is skipped. A changed fingerprint redoes the whole bucket: there is no resume inside a bucket. The old parts of a redone bucket are replaced, and a part that is no longer written is retired.
- **Failed articles.** A broken article does not fail its bucket. It gets a failed marker (its own `input_key`) in the same `failed/` folder, and the bucket marker lists it in `failed_articles` and `failed_articles_count`. The next run tries the bucket again only if the fingerprint changed or `--force` is used.
- **Retire after load.** An extract that replaces parts writes the names to retire under `<processed>/_ops/pmc/retire_pending.d/` (one file per bucket). `load_pmc.sh` runs `episteme.data.pmc.retire` after a good load. It deletes the rows of the old parts, then clears the pending file. A load that fails leaves the file for the next run.
- **Old per-article state.** A processed folder that holds the old state (shards or markers named after `metadata__PMC*`) must be cleaned, and its rows retired, before the first bucket run. The production folder has none (checked 2026-10-28).
- **Sample.** `pmc extract --sample` and `pmc load --sample` use three buckets (section 4.9): the largest by XML bytes, the median, and the one with the most superseded versions.
- **Rules.** The thresholds in `gate_rules/pmc.json` are provisional. Check them on the first sample. `max_failed_inputs` counts failed buckets plus failed articles: `pmc extract` writes `<processed>/_ops/pmc/failed_inputs.json` (`run_id`, `failed_inputs`) at the end of each run, and `gate run` reads it when the `run_id` is its own. The exit code of the stage does not change.

```bash
# download: --max-files counts articles (here 20; the default cap is 10, 0 = everything)
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh pmc download --max-files 20
# extract: --max-files counts buckets, not articles (1 = one bucket of up to 50,000 ids)
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh pmc extract --max-files 1
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh pmc load
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh pmc graph

# offline preview of the download plan (nothing resolved, nothing written)
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh pmc download --dry-run

# full pipeline including corpus materialization and OpenMetadata manifest (unbounded)
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh pmc all
```

**PMC passages (`pmc passages`).** The stage parses the JATS XML under `<raw>/pmc/oa_comm/xml/` into passages (title, abstract parts, body paragraphs, figure and table captions, tables) and loads them into `episteme.article_passage` (migration 0019). Run it after `pmc load`: a file whose article (`pmcid:PMC<id>` in `article_body`, source `pmc`) is not loaded is counted as `missing_articles` and not loaded. It is not part of `pmc all`. It takes the heavy lock and the advisory lock. The sample gate has no rule for it: use `--max-files`, not `--sample`.

- **Unit.** The PMC id bucket of the extract stage (`pmc_b0021`). Only the highest version of each PMC id is read. Each bucket is one transaction: copy the new rows into a temp table, delete the old passages of the bucket's files (by `source_file` = `input_key` of the file, or of a file of the last run that is no longer on disk, or by the article id, so a new version replaces the old one), insert the new rows, one `load_commit` audit row (object `pmc passages <bucket>`), commit. A file that fails to parse or read keeps its old passages. The bucket width (`EPISTEME_PMC_BUCKET_IDS`) is stored in `<processed>/_ops/pmc_passages/bucket_width.json` at the first run; a run at another width stops before it writes anything. The bucket marker is written after the commit, under `<processed>/_ops/pmc_passages/` (apart from the extract markers).
- **Resume and redo.** A bucket with a marker and the same fingerprint (`input_key`, size and mtime of each XML file) is skipped. A changed, added or removed file redoes the bucket. A bucket that had missing articles is done again when one of them is loaded later. `--force` redoes every bucket. The run stops at the first failed bucket; run it again to resume.
- **Failed files.** A file that does not parse gets a failed marker (its `input_key`) and is listed in `<processed>/_ops/pmc_passages/failed_inputs.json`; its bucket still loads. A file that parses but holds no title, abstract or body text is counted as `no_passages`, not failed.
- **Flags.** `--max-files N` reads the first N XML files in bucket order (not N buckets); the last bucket is then partial, and a later full run redoes it. Run directly, the module also takes `--sample` (N files, default 200, spread over the buckets, plus the largest file) and `--report` (parse only, print counts, write nothing, no database).
- **Words per passage.** `EPISTEME_PASSAGE_MIN_WORDS` (default 20) and `EPISTEME_PASSAGE_MAX_WORDS` (default 300).

```bash
# a 200-file sample on the test database
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh pmc passages --max-files 200
# parse only (no database, no writes)
python -m episteme.data.pmc.load_passages --report --sample --max-files 200
```

Optional `NCBI_API_KEY` (section 1.2) for higher ESearch limits (fallback path only). `pmc enrich` writes the OpenMetadata manifest; ingest happens only if `OM_HOST` is set (otherwise the manifest file only).

| Issue | Mitigation |
|---|---|
| NCBI removed the legacy `oa_comm` / `oa_noncomm` prefixes, their filelists, the FTP `oa_bulk` packages and the baseline packages in the week of 2026-08-24 | The downloader uses the bucket inventory, the per-article layout and the metadata JSON |
| The inventory is regenerated daily, lags the bucket, and is kept for 30 days | A version listed but already removed is reported as `metadata not found` and does not fail the run |
| Full set is millions of articles (about 2 requests per article; 48 threads by default, each keeping its connection open) | Bound with `--max-files`; for a full pull (`--max-files 0`) use a long-lived session and re-run after a stop |
| Authors or journal missing | JSON alone is incomplete; the extractor reads the JATS XML |

#### Apollo corpus (`apollo`)

Hugging Face dataset `APOLLO_HF_REPO` (`FreedomIntelligence/ApolloCorpus`). Raw: `<raw>/apollo/`. Needs the Hugging Face CLI. The download ignores `--max-files` and `--force`; only extract honours `--max-files`.

```bash
# preview (offline; prints what it would download)
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh apollo download --dry-run

# first time
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh apollo download
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh apollo extract --max-files 5
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh apollo load
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh apollo graph
```

| Issue | Mitigation |
|---|---|
| Neither `hf` nor `huggingface-cli` found | `pip install -U "huggingface_hub[cli,hf_transfer]"`; the prerequisites table shows which is present |
| Sparse bibliographic fields | Expected for this corpus; docs/12 lists the licence class and the open commercial-use diligence |

#### Europe PMC preprints (`europepmc_preprint`)

EBI publishes the preprint full text as bulk files `PPR<a>_PPR<b>.xml.gz` at `EUROPEPMC_PREPRINT_BASE` (8 files of 148 to 269 MB on 2026-10-31; each holds one `<articles>` root of JATS `<article article-type="preprint">` records, about 10,000 in the first file). The folder also holds `pprid.txt.gz` and a privacy notice; the pipeline does not use them. Raw: `<raw>/europepmc/preprints_bulk/PPR<a>_PPR<b>.xml.gz`. The old per-id route (one `fullTextXML` request per preprint, `<raw>/europepmc/preprints/PPR*.xml`, `.harvest_state`) is removed; those files stay on disk but nothing reads them.

**Download.** The downloader reads the folder listing and takes every name that matches `PPR<a>_PPR<b>.xml.gz` (no fixed list: a new range file is found by the pattern). A file that is already in the raw folder with the size the server states is skipped. Other files go to `<name>.part` and are renamed when complete; a stopped download resumes from the `.part` file. `--max-files N` caps the files fetched in one run, `--force` fetches again, `--dry-run` lists and writes nothing. The wrapper accepts `--max-files`, `--force`, `--raw-dir`, `--dry-run`.

**Extract.** One bulk file is one unit (key `PPR<a>_PPR<b>`, from `input_key`). The extractor streams the file record by record (memory is one record) and writes bounded parts `PPR<a>_PPR<b>__partNNNNN`, capped by the runtime profile's `part_rows` and `part_bytes`, as `pmc` does. The unit marker holds a fingerprint (size, mtime and sha256): a file with the same size and mtime is skipped without being read; on a change the sha256 decides (same bytes: the marker is refreshed and the unit is skipped), a changed file is written again from part 1 and the rows of its deleted parts that were loaded are retired by the `retire` step that `load` runs after a good load. `--max-files N` takes the first N bulk files (a unit is about 10,000 records, so a sample run of one file is about 10,000 rows). The row `id` is `doi:<doi>` when the record has a DOI, else `europepmc_preprint:<PPR id>`; the loader replaces a row of the same `id` under another `source_file`, so the preprints loaded from the per-id files are replaced, not doubled. A unit key pads the two ids of the file name to 8 digits (`PPR00007001_PPR00208218`), so the shards sort, and load, in range order. When two records carry one DOI (the `id`), the first in a file is kept and the other is counted in `skipped_duplicate_id`; across two files the row of the higher range loads last and stays. A record is skipped and counted (never fatal) when it has no `PPR<n>` article id (`skipped_no_ppr_id`), neither body nor abstract text (`skipped_no_text`), or an id that the same file already used (`skipped_duplicate_id`). Licence: from the first `<license>` element (its text and `xlink:href`); CC BY and CC BY-ND are `commercial`, CC BY-NC and CC BY-NC-ND are `text_mining`, no recognisable licence is `open_metadata`.

```bash
# preview (lists the bulk files; writes nothing)
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh europepmc_preprint download --dry-run

# first time, bounded (one bulk file)
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh europepmc_preprint all --max-files 1

# stage by stage
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh europepmc_preprint download --max-files 1
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh europepmc_preprint extract --max-files 1
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh europepmc_preprint load
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh europepmc_preprint graph

# incremental: same download command; size-matched files are skipped
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh europepmc_preprint download
```

`--sample extract` reads the largest bulk file (rules: `gate_rules/europepmc_preprint.json`, thresholds provisional until the first sample). With `--force`, a file is replaced only after the new one is complete, and only the files that `--max-files` lets through are fetched; a `.part` file as big as the file, or a 416 answer, starts the fetch again. A file that fails to download counts in `errors=` and the run goes on; the next run resumes it. A bulk file that cannot be parsed gets a failed marker and the extract stage exits 1.

#### Europe PMC author manuscripts (`europepmc_manuscript`)

Author-accepted manuscript tarballs from `EUROPEPMC_MANUSCRIPT_BASE`; text-mining licensed, not for commercial mixing by default policy. Raw: `<raw>/europepmc/manuscripts/`. Positional modes on download: format `xml` (default) or `txt`; scope `all` (default), `baseline` or `incr`.

```bash
# first time, bounded: two incremental archives
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh europepmc_manuscript download incr --max-files 2
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh europepmc_manuscript extract --max-files 2
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh europepmc_manuscript load
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh europepmc_manuscript graph

# baseline set (multi-GB tarballs; check free disk first)
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh europepmc_manuscript download baseline
```

| Issue | Mitigation |
|---|---|
| HTTP 503 from the Europe PMC edge | Transient; rerun later (the origin path is correct). The downloaders retry inside `aria2c`/`curl` |
| Very large baselines | Check free disk; interrupted runs resume, size-matched files are skipped |

#### Bookshelf (`bookshelf`)

NCBI LitArch open-access book packages; the wrapper reads the package list from `file_list.txt` (falling back to `file_list.csv`) under `BOOKSHELF_BASE` because the hashed tree has no usable directory listing. Raw: `<raw>/bookshelf/packages/`. Needs migration 0002 (bookshelf partitions, `article_parts`). A dry run can list thousands of urls.

```bash
# first time, bounded
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh bookshelf download --max-files 3
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh bookshelf extract --max-files 3
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh bookshelf load
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh bookshelf graph
```

#### Guidelines (`guidelines`)

Hugging Face dataset `GUIDELINES_HF_REPO` (`epfl-llm/guidelines`); rows are `unknown` licence, subset `other` (docs/12). Raw: `<raw>/guidelines/`. Download ignores `--max-files`. The dataset is gated: accept its terms on the dataset page with your Hugging Face account, and put a read token in `.env` as `HF_TOKEN`.

```bash
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh guidelines download
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh guidelines extract --max-files 5
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh guidelines load
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh guidelines graph
```

#### Europe PMC support feeds (no corpus rows)

**`europepmc_id_mappings`**: the PMID / PMCID / DOI table (`PMID_PMCID_DOI.csv.gz`, about 340 MB) from `EUROPEPMC_ID_MAPPINGS_BASE`; loaded into `episteme.id_map`, not `episteme.articles`. Raw: `<raw>/europepmc/id_mappings/`. Monthly upstream refresh.

```bash
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh europepmc_id_mappings download
gzip -dc 01_raw/europepmc/id_mappings/PMID_PMCID_DOI.csv.gz | head -3
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh europepmc_id_mappings load
```

Integrity check (mandatory before load): the `head` above must show the header `PMID,PMCID,DOI` and real rows. A payload holding error text (an earlier audit found Oracle `ORA-`/`SP2-` error text saved as the file) is a corrupt source: delete it and re-download. The load is idempotent (`ON CONFLICT DO NOTHING`), so a rerun of an unchanged file inserts no new rows; `--force` is accepted and does nothing.

**`europepmc_lite`**: `PMCLiteMetadata.tgz` (about 2 GB), weekly. It enriches existing `episteme.articles` rows (journal, year); it creates no rows, so load an article source first. Raw: `<raw>/europepmc/lite_metadata/`. The UPDATE rewrites a row only when journal, year or mesh would change, so a re-run writes no new row versions. `enrich` commits after each tar member (and after every `EPISTEME_LITE_COMMIT_BATCHES` batches inside a member) and writes a marker per finished member under `<processed>/_ops/europepmc_lite/load_success/`, named from the input key of the tgz, the position of the member in the archive and the member name. The marker holds the target database (name, server address, port) and the run time, so a marker made against another database does not count. A re-run skips finished members. After you load new articles, run `enrich --force --reason <text>` to enrich them from members that are already finished (`run_pipeline.sh` passes `--force` and `--reason` to the wrapper). A new tgz (other size or mtime) is processed again. `--force` redoes all members. The output shows `rows_matched` (pmcids in the feed) and `rows_updated` (rows that changed) apart.

```bash
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh europepmc_lite download
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh europepmc_lite enrich
```

**`europepmc_abstracts`**: preprint abstract zips from `EUROPEPMC_ABSTRACTS_BASE`; download-only. The current, still-accumulating month is deferred (`abstracts: deferring current (unpublished) month`) unless `--include-current` is passed, because upstream lists the file before it is fetchable.

```bash
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh europepmc_abstracts download
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh europepmc_abstracts download --include-current
```

| Issue | Mitigation |
|---|---|
| Interrupted 2 GB lite download | Rerun the same command; `aria2c -c` resumes (curl fallback also resumes) |
| Only the current month listed for abstracts | Deferred by design; retry next month, or pass `--include-current` deliberately |
| Corrupt id-mappings payload | Section above: `head` check, delete, re-download |

### 5.2 Structured databases (download, serialize, load)

Structured sources are serialized into declarative-prose rows in `episteme.articles`. `serialize` is the structured counterpart of `extract` and takes `--max-files N` and `--force`. `--max-files` on `serialize` bounds the number of input files parsed, so bound the download first (it decides which files exist). Licence overrides are recorded in `docs/12-source-inventory.md`: for `mesh`, `pubchem`, `clinvar` and `cdisc_ct` the serializer sets `public_domain` as an explicit, source-anchored governance override (decision 2026-09-19; extended to `cdisc_ct` 2026-09-28 — set in `ct_parse.build_rows`, called by `serialize_cdisc_ct.py`; `license_raw` keeps the upstream text; see docs/09 and docs/12). The `cdisc_bc` licence is UNVERIFIED and no serializer is planned until CDISC confirms it (section 5.5).

| Source | Download modes (positional) | Notes |
|---|---|---|
| `chembl` | `default` (SQLite + SDF + chemreps + ancillaries), `all` (adds postgresql/mysql/h5/fps dumps) | Files are taken in a fixed priority order (licence, readme, checksums, release notes, SQLite tarball, SDF ...) so a small `--max-files` gets ancillaries first |
| `uniprot` | none | Swiss-Prot only (no TrEMBL). Probes the mirrors in `UNIPROT_MIRRORS`. File order puts small ancillaries and the FASTA first, so `--max-files 4` is a usable FASTA-only set |
| `pubchem` | `compound_extras` (default), `rdf_compound`, `compound_full`, `all_nlp` | Directory listing under `PUBCHEM_BASE`; very large modes |
| `clinvar` | `tsv` (default), `vcf38`, `vcf37`, `xml`, `all` | Listing under `CLINVAR_BASE` |
| `reactome` | none | Flat current-release directory |
| `mesh` | optional 4-digit year (default current year, then previous) | Resolves `desc<year>.gz`; the only structured source with a graph stage (`mesh_hierarchy`, needs migration 0003) |
| `ontologies` | none | GO, HPO, MONDO (`.obo` and `.owl`) and UCUM from fixed URLs. UCUM is downloaded but not serialized |
| `openalex` | `works_jsonl` (default), `works_parquet`, `jsonl`, `parquet`, `full` | S3 prefix under `OPENALEX_S3`; needs the `aws` CLI (or `s5cmd` for an unbounded sync). An unknown mode makes the wrapper die (rc 2 directly, rc 1 through the dispatcher). Bounded fetch below |

First-time and incremental blocks (bounded where the option is real):

```bash
# uniprot: usable FASTA-only set, then serialize and load
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh uniprot download --max-files 4
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh uniprot serialize --max-files 1
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh uniprot load

# chembl: ancillaries and release notes only (first 5 files of the priority list)
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh chembl download --max-files 5

# pubchem, clinvar, reactome: one file each to try the wiring
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh pubchem download compound_extras --max-files 1
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh clinvar download tsv --max-files 1
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh reactome download --max-files 2

# mesh: full chain, small (one descriptor file); needs migration 0003 for graph
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh mesh all

# ontologies: first fixed item only (go.obo), then serialize and load
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh ontologies download --max-files 1
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh ontologies serialize
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh ontologies load

# incremental for any structured source: rerun download, then serialize and load;
# to reprocess everything after an upstream release, force with a stated reason
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh chembl serialize --force --reason "reprocess after ChEMBL release"
```

`chembl serialize` and `chembl load` need the full SQLite release, not the bounded ancillary set above; the bounded `chembl` command only exercises the download wiring.

#### OpenAlex bounded fetch

`openalex` is the largest source (hundreds of GB unbounded). Bound it with `--max-files`:

```bash
# preview which first shard would be fetched (lists the whole S3 prefix, which can take minutes; writes nothing)
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh openalex download --dry-run --max-files 1

# fetch the first works_jsonl shard, then serialize (biomedical subset) and load
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh openalex download --max-files 1
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh openalex serialize --max-files 1
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh openalex load

# or the three stages in one go
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh openalex all --max-files 1
```

Semantics of `--max-files` for `openalex download`: empty or `0` runs the unlimited sync; a positive integer fetches that many shard files, oldest `updated_date=` partition first (byte order), skipping files already present at the right size, never counting `manifest.json`; a non-integer (`abc`, `-1`) dies with a message naming the value: exit 2 from the wrapper run directly, but rc 1 through `run_pipeline.sh` (`stage failed: download`). The serializer keeps only works tagged Medicine or Biology at the top concept level.

#### OpenAlex load: only works that pubmed and pmc do not hold

Owner decision 2026-11-11. The serializer keeps `ids.pmid` and `ids.pmcid` of each work (as `pmid`, bare digits, and `pmcid`, `PMC<digits>`) next to the DOI. Real snapshots carry `ids.pmid` (`https://pubmed.ncbi.nlm.nih.gov/<digits>`) but no `ids.pmcid`, so `pmcid` stays empty for now and `skipped_pmcid` is 0. The `openalex` load then skips a work when a `pubmed` or `pmc` row has the same `pmid`, else the same `pmcid`, else the same DOI (compared in lower case on both sides). Per shard, the loader COPYs the rows into temporary tables. Then, per key, it builds a sorted table of the shard's distinct key values, finds the values that `pubmed` or `pmc` hold (index probes in key order, into the `pubmed` and `pmc` partitions only), and deletes the rows with those values. It inserts the rest into `articles_openalex` and `article_body_openalex`. Other sources load as before.

- **Counts.** Each shard's `ok` line and load marker carry `rows_in`, `skipped_pmid`, `skipped_pmcid`, `skipped_doi` and `loaded` (`rows` is `loaded`). A work is counted once, under its first matching key. The `load_commit` or `load_replace` audit row holds the five counts in `new_value`, and the shard's `episteme._lineage` row holds them in `dedup_counts` (jsonb, migration 0012; NULL for sources other than `openalex`, `pubmed` and `pmc`; a `pubmed` or `pmc` row holds only `{"swept_openalex": n}`, so `dedup_counts IS NOT NULL` does not mean an `openalex` row: filter on `source`); `rows_affected` and `episteme._lineage.rows_inserted` are `loaded`.
- **Order.** Load `pubmed` and `pmc` in full first. The skip compares with what is in the database at the time of the shard.
- **Reverse sweep.** A `pubmed` or `pmc` load removes the `openalex` rows that it duplicates. Per shard, after the load, it deletes each `openalex` row whose `pmid`, `pmcid` or `lower(doi)` matches a row of the shard. The probe reads `episteme.articles_openalex` directly. The result, the `ok` line and the audit `new_value` carry `swept_openalex` (the number of `openalex` rows removed). The shard's `episteme._lineage.dedup_counts` holds `{"swept_openalex": n}`. The sweep needs migration 0012 and the three key indexes of `articles_openalex` (`articles_openalex_pmid_idx`, `articles_openalex_pmcid_idx`, `articles_openalex_doi_idx`; `--bulk` drops them with the `articles` indexes). It raises without the partitions or `dedup_counts`.
- **Sweep with `--bulk` (Ruling R2).** While `openalex` rows exist, load `pubmed` and `pmc` without `--bulk`. `run_pipeline.sh` refuses `pubmed` or `pmc` `load --bulk` with exit 2 before it drops any index. The loader refuses too, as a second line. A database with migration 0012 and no `openalex` rows may use `--bulk`: the sweep is skipped (count 0), and a later `openalex` load dedups by itself. A sweep after a bulk rebuild is deferred (drift log).
- **Check after the load.** Run `SELECT count(*) FROM episteme.articles_openalex WHERE doi <> lower(doi)`. The result must be 0. The serializer lower-cases the DOI, and the sweep compares `lower(doi)`.
- **No `--bulk` for `openalex`.** `run_pipeline.sh openalex load --bulk` exits 2 before any index drop (`openalex does not support --bulk ...`). The `articles` bulk group drops `articles_pmid_idx`, `articles_pmcid_idx` and `articles_doi_idx`; without them each shard would read the `pubmed` and `pmc` partitions in full. The loader also refuses a shard while any of them, migration 0012's two `lower(doi)` indexes or the `openalex` partitions are missing (`the pubmed/pmc dedup needs ...`). Finish a pending rebuild first (`bash scripts/data/db/bulk_load_indexes.sh rebuild`).
- **Old shards.** The serializer marks each shard (parquet metadata `episteme.dedup_ids=1`). The load fails a shard without the mark (`<shard> was staged before the serializer kept ids.pmid/ids.pmcid ...`): such a shard has `pmid` empty and would skip by DOI only. Serialize again with `--force` (step 3). The serializer needs pyarrow and stops without it (`openalex serialize needs pyarrow ...`); the load fails a JSONL shard for the same reason.
- **pmid source.** Only PubMed's own URL (`http(s)://pubmed.ncbi.nlm.nih.gov/<digits>`) or a bare number gives a `pmid`; an `ids.pmid` on any other host is ignored.
- **Restart.** Unchanged: a shard with a `load_success` marker is skipped; a re-run of a shard deletes its earlier `openalex` rows and loads it again, so the counts repeat.

Rollout of the change (2026-11-11), on a quiet disk:

1. Apply migration 0012 to `episteme_test`, then to `episteme`, with no load, graph, enrich or query job running (section 2.3). If `openalex` rows are in the default partitions, purge them first and remove the load markers (`<processed root>/_ops/openalex/load_success/*.ok`) and `episteme._lineage` rows of every purged shard; otherwise the full load skips those shards. Then, as `episteme_sys_admin`, run `VACUUM (ANALYZE) episteme.articles_pubmed, episteme.articles_pmc;` (fresh statistics and visibility maps for the probes).
2. Check the id shapes on real data before the long re-serialize. The normalisers give an empty `pmid` or `pmcid` for a shape they do not know, so a wrong shape fails silently (only the DOI would match). Run the report (it writes nothing) on one recent partition: `PYTHONIOENCODING=utf-8 bash scripts/data/openalex/serialize_openalex.sh --report --raw-dir <raw>/openalex/data/jsonl/works/updated_date=<recent date> --max-files 1`. In the table, `pmid` must have a non-null share above 0 (2026-11-11 samples: about 0.5% to 15% per partition). Stop if it is 0.0 and report the raw `ids` values. `pmcid` is 0.0 on current snapshots: OpenAlex works carry no `ids.pmcid` (none in about 150,000 sampled); this is expected.
3. Serialize again with `--force`, because every row now carries `pmid` and `pmcid`: `bash scripts/data/run_pipeline.sh openalex serialize --force --reason "openalex rows gain pmid/pmcid for the pubmed/pmc dedup"`.
4. Probe one shard. Load markers are in the processed root, not in the database, so a probe into `episteme_test` through the real processed root would write the marker that makes the real load skip that shard. Test probe: copy one staged shard to `<scratch>/staging/openalex/`, then `PGDATABASE=episteme_test bash scripts/data/openalex/load_openalex.sh --processed-dir <scratch> --only <shard file name>`. Production probe: `bash scripts/data/openalex/load_openalex.sh --only <shard file name>` on a shard with no marker. (`openalex` has no gate rules, so there is no `--sample` run.) Read the `ok` line: on `episteme`, where `pubmed` and `pmc` are loaded, `skipped_pmid` must be greater than 0 for a shard from a recent `updated_date=`; stop and report if it is 0. On `episteme_test` the counts depend on what that database holds. Note the time per shard. Expect about one minute per shard of about 100,000 to 160,000 rows (2026-11-12: 58 s; about 30 hours for 1,868 shards). A production probe can also load from a scratch processed root (as for the test probe, without `PGDATABASE`): no marker lands in the real root, and the full load later deletes and re-copies that shard's rows by `source_file`.
5. Full load: `bash scripts/data/run_pipeline.sh openalex load` (add `--force --reason ...` if `openalex` shards were loaded into `episteme` before this change and their markers remain). Record the measured overlap (the sum of the `skipped_*` counts over `rows_in`) in the drift log. Then run the DOI check of the "Check after the load" item.

| Issue | Mitigation |
|---|---|
| `s3_fetch_first_n: awscli required` | Install the AWS CLI; a positive `--max-files` uses `aws`, an unbounded sync uses `s5cmd` if present, else `aws` |
| `no S3 tool` on an unbounded run | Install `s5cmd` or `awscli` |
| `uniprot: no mirror reachable` | All probed mirrors failed `reldate.txt`; check network or `UNIPROT_MIRRORS` |
| `mesh: ... none returned HTTP 200` | NLM layout changed; the wrapper warns and exits 0 with nothing resolved. Check `MESH_BASE` |
| Serializer prints `ERROR: no *.fasta.gz ... under <raw dir>` | Nothing downloaded yet, or the bounded set did not include the FASTA (uniprot needs `--max-files 4` or more) |

#### pubchem: bounded parts

`pubchem serialize` reads `CID-SMILES` and its sibling files in one pass. Each file is sorted by CID. The serializer joins the files as a stream. It holds no table in memory and writes no spill files.

The output of one primary file is a sequence of parts. A part is a shard of its own. A part holds at most `EPISTEME_PART_ROWS` rows and at most `EPISTEME_PART_BYTES` estimated bytes. The estimate is the UTF-8 length of the `text` of each row plus 256 bytes of overhead. A row that does not fit in the bytes that are left ends the part and starts the next part. One exception: a single row larger than `EPISTEME_PART_BYTES` goes alone in its own part, so that part is over the byte cap. The gate rule `parts_within_caps` lets such a single-row part pass. The parts are `<input_key>__part00001`, `<input_key>__part00002` and so on. The part number has at least 5 digits: part 100000 is `__part100000`. The name of a part is its `source_file`, its shard stem and its success marker.

Each part has one `serialize_commit` audit row. The serializer writes the audit row of a part before the success marker of the part. A stop between the two leaves an audited part without a marker: the next run writes that part again and audits it again (a duplicate audit row, never a missing one). After the last part, the primary file gets its own success marker. This marker records the names of the parts (`parts_list`) and the input fingerprint (`inputs`). A unit with 0 rows writes no part and no audit row.

**Resume.** A rerun resumes by CID range, not by row count:

1. The serializer keeps the longest run of parts that have a marker and a shard, and whose CID ranges follow each other.
2. It deletes every part above that run. It deletes the markers first, then the shards. It also deletes the serialize, failed and load markers of each deleted part.
3. It skips the records up to the last kept CID.
4. It writes the next parts.

If the caps changed, the serializer logs a warning. No CID is lost or written twice, because the part boundary is a CID.

Each part marker and the primary success marker record the name, size and mtime of the primary file and of each sibling file it used. If one of these changed (for example after a new download), the serializer logs a warning and deletes all parts of the unit, with their load markers, as `--force` does. Then it writes the unit again. This also applies to a unit that is complete: a plain `serialize` compares the primary success marker with the current files before it skips the unit, so a new download needs no `--force`. A primary success marker without `parts_list` and `inputs` (written before parts) does not skip the unit: the serializer writes the unit again.

**Sort check.** Each file must be sorted by CID, with one line per CID. The serializer reads every sibling file to its end, also after the last CID of the primary file. A CID that is not greater than the CID before it, in any file, stops the unit with `PubchemInputError`, which names the file and the line. The unit does not succeed.

**`--force`.** `--force` deletes the primary marker and all parts of the unit, then serializes the unit again.

**Load.** Run `pubchem serialize` to completion before `pubchem load`: the loader loads every staged shard, also one that a stopped serialize left without a success marker. `pubchem load` loads each part as one shard in one transaction. Use a plain `load` for the full load. Do not use `--bulk`. The indexes on `pmid`, `pmcid` and `doi` are partial `WHERE ... IS NOT NULL` btrees, and the GIN indexes get only a NULL entry for a `pubchem` row. A `pubchem` load therefore adds almost nothing to them. `--bulk` drops the indexes of the parent table and rebuilds them over every source, which costs far more than the load.

**Retire.** A rebuild or a resume can delete parts that were loaded (a smaller input, other caps). The serializer deletes their shards and markers, but their rows stay in the database: a plain `load` replaces only the parts it loads. So, before the serializer deletes a part that has a load marker, it adds the name of the part to `_ops/pubchem/retire_pending.json`. A part without a load marker was never loaded and is not recorded.

After `load_articles` exits 0, `load_pubchem.sh` runs `python -m episteme.data.pubchem.retire`. The retire step:

1. Reads `retire_pending.json`. With no file or an empty list, it stops. It takes no lock and sends no query.
2. Takes the heavy lock of the `load` stage. The serializer writes the file under the same lock. It reads the file again and sorts each name into one of three groups:
   - The part has a load marker (with or without a success marker): a load replaced the rows of the name after the serializer recorded it. The name is dropped. The serializer records a name before it deletes the load marker of the part, so a load marker that is still there belongs to a later load (or, after a stop, to the old part, which the next serialize records again).
   - The part has a success marker but no load marker: the part was written again but not loaded yet (for example after `load --skip-unit`). The name stays pending. Nothing is deleted.
   - The part has neither: the part is gone. Its rows are deleted.
3. If there are names to delete, takes the advisory lock and deletes the `pubchem` rows of `episteme.articles` and `episteme.article_body` whose `source_file` is one of these names (`source_file = ANY(...)`, which uses the `(source, source_file)` index). It writes one `load_replace` audit row. The row gives the deleted names in `old_value` (`{"source_files": [...]}`) and the count in `rows_affected`. Then it commits.
4. Still under the heavy lock, removes from the file only the names that it deleted or dropped.

A stop between steps 3 and 4 leaves the names in the file. The next retire deletes them again (0 rows): this is safe. A stop during the delete cancels the statement. A `retire_pending.json` that is not a JSON list of names stops the retire step with exit 1, before any query. Rows from before parts (`source_file` is the bare `<input_key>`) are not covered.

The code hash of the `pubchem` load gate covers the retire step (`gate.hash_modules`), so a change to it voids a `pubchem` load pass.

**Gate.** The rules are in `src/episteme/ops/gate_rules/pubchem.json`. The serialize rules include `max_peak_rss_mb` and `parts_within_caps`. There is no speed rule: the report shows `rows_per_s`, but compute capacity varies. Run the sample before a full run:

```bash
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh pubchem serialize --sample
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh pubchem load --sample
```

Run these only when no production run is going.

| Issue | Mitigation |
|---|---|
| `pubchem: the primary file has no CID lines` (sample) | The `CID-SMILES` file is empty or every CID is empty. Download it again. |
| `CID ... after ...: the file is not sorted by CID` | A file is not sorted. Download it again. |
| A part is missing its shard after a stop | Rerun `serialize`. The resume keeps the parts before the gap and writes the rest. If the primary file already has its success marker and the input files did not change, a plain rerun skips the unit: use `--force --reason "<why>"` to write the unit again. |

### 5.3 Volatile sources (download only)

These are download-only by design (Phase 1 retrieval material; docs/12). No serializer, no rows in `episteme.articles`. `dailymed` and `openfda` are listed here for their download modes only: both also have load stages now (section 5.8 and 5.11), and `ema` and `ema_epar` are in section 5.9 and 5.10. Outputs land in `<raw>/<source>/` with a `last_sync_utc.txt` stamp.

| Source | Modes | Notes |
|---|---|---|
| `dailymed` | `index`, `monthly`, `fullparts`, `all` (default) | Scrapes `.zip` hrefs from DailyMed SPL resource pages under `DAILYMED_BASE` |
| `openfda` | `label` (default), `drug`, `all_human`, `substance`, `all` | Reads zip URLs out of the catalog JSON at `OPENFDA_CATALOG` |
| `aact` | none | Scrapes date-keyed daily snapshot links from `AACT_DOWNLOADS`; a page whose layout changed resolves 0 links and exits 0 without a stamp. The load is in section 5.16 |

```bash
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh dailymed download index --max-files 1
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh openfda download label --max-files 1
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh aact download --max-files 1
```

| Issue | Mitigation |
|---|---|
| A single DailyMed page 404s | Warned and skipped; the rest of the modes continue |
| AACT `resolved 0 download links` | Page layout change; tracked as deferred follow-up, not a hard failure |

### 5.3.1 Zip files: size-skip and the `.verified` marker

A zip passes the size-skip only with a marker `<file>.verified`. The marker holds the byte size, the modification time and the word `full`. The download script writes it after the full CRC test of the zip passes. A marker is never written for a file that did not pass that test.

- Marker present and size and time match: the zip is skipped with no test.
- No marker, or a marker that no longer matches: the script runs the full CRC test. A pass writes the marker. A failure moves the zip to `_bad_<date>/` (marker removed) and the zip is fetched again.
- Reason: a stopped segmented download can leave a zip of full size with a complete central directory and an unfetched middle. The central directory check passes such a zip. On 2026-11-10 six DailyMed release zips were in this state.
- Directories whose name starts with `_` or `.` (for example `_bad_<date>/`) are not source data. The extractors and loaders do not read zips from them. The `.verified` files are not source data either.
- First run after this change: each existing zip gets one full CRC test, then the marker.
- The time in the marker has nanosecond precision (read with Python `os.stat`; GNU `stat` is the fallback; BSD `stat` gives whole seconds only).
- If the zip changes during the full test, the script does not skip it and does not write a marker. It fetches the zip again (a fresh download is recorded as failed).
- If no test tool works (no Python and no `unzip`), the script does not skip the zip. It logs a WARN and fetches it again. This is not fatal.
- A dry run reads the size with `stat`, not `wc -c`.
- The script reads the size and time before the full test. It writes the marker only if they are the same after the test.
- A dry run never reads the zip. With no marker it logs "would verify", moves nothing and writes nothing.
- Without Python, the script uses `unzip -t`. Any non-zero exit of `unzip` means damaged. This includes exit 1 (warnings only): it is treated as damaged on purpose, to be safe. The script keeps a file untested only when no tool works.
- Every place that deletes or replaces a downloaded file (`--force`, a restart of an unfinished download, quarantine) also deletes `<file>.verified`.

### 5.4 Acquisition mechanism (`hf_corpus`)

A generic Hugging Face fetch: `<repo_id>` is an argument, not an endpoint variable. Optional `[output_subdir] [revision]` follow it; `--repo-type dataset|model` selects the type (default `dataset`). Output: `<raw>/hf_corpus/<output_subdir>` (default: the repo id with `/` replaced by `_`), with `hf_repo_id.txt` and a stamp. `--max-files` and `--force` are ignored. Licence depends on the repo you pass and is not recorded by the pipeline.

```bash
# preview: with no repo id a dry run is a soft no-op (exit 0)
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh hf_corpus download --dry-run

# fetch a repo (replace the placeholder; review its licence first)
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh hf_corpus download <repo_id>
```

### 5.5 CDISC Biomedical Concepts (`cdisc_bc`)

CDISC Biomedical Concepts and SDTM dataset specialisations from the public GitHub repository `cdisc-org/COSMoS` (`export/` folder, CSV and XLSX). **Download-only; there is no serializer.** No modes; a stray positional token makes the wrapper die (rc 1 through the dispatcher).

- **Pinned to one commit.** Each run resolves the latest commit SHA of `main` first, then lists and fetches `export/` at that SHA, so one run is internally consistent.
- **`PROVENANCE.txt`** is written beside the data in `<raw>/cdisc_bc/`: source repo URL, `commit_sha`, `retrieved_at`, and the licence note. The repository `LICENSE` file is stored beside it and does not count against `--max-files`.
- **Licence: UNVERIFIED.** The repository `LICENSE` is MIT (repository code); the README grants CC-BY-4.0 to documentation and minutes only and states nothing for the `export/` data files. No serializer exists or is planned until CDISC confirms a licence for `export/` directly; this source is excluded from any training corpus in its current state. Verify before any redistribution (docs/12).
- **Re-fetch:** size-matched files are skipped and a same-size change under a new commit is not detected, so after an upstream update run with `--force --reason "..."`.
- Even `--dry-run` makes two GitHub API calls (commit and listing). Unauthenticated GitHub allows 60 requests per hour; hitting the limit fails the stage (rc 1 through the dispatcher) with `cannot resolve the latest commit ... (GitHub API rate limit?)`.

```bash
# bounded first run: two data files plus LICENSE and PROVENANCE.txt
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh cdisc_bc download --max-files 2

# preview (network: GitHub API only; writes nothing)
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh cdisc_bc download --dry-run

# after an upstream commit, force a refetch
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh cdisc_bc download --force --reason "refetch after COSMoS update"
```

Sample success (bounded first run): exit code 0. Without `aria2c` you see a WARN that it was not found and downloads fall back to sequential `curl`; that is expected. The run ends with `write_sync_stamp: ./01_raw/cdisc_bc/last_sync_utc.txt` and `pipeline done: cdisc_bc download`, and `<raw>/cdisc_bc/` then holds `LICENSE`, `PROVENANCE.txt`, `export/` and `last_sync_utc.txt`.

### 5.6 CDISC Controlled Terminology (`cdisc_ct`)

CDISC Controlled Terminology as published quarterly by NCI EVS: one tab-separated file per package (fixed order SDTM, SEND, ADaM, Define-XML, Protocol). `--max-files N` on `download` takes the first N packages of that fixed order; on `serialize` it takes the first N packages **present locally** (`discover_cdisc_ct_files` only ever considers packages actually found under `<raw>/cdisc_ct/`, in that same fixed order) — not a fixed set of five, since a prior bounded `download` may not have fetched every package. `download`, `serialize` and `load` are wired in the dispatcher (section 4.2); there is no `graph` stage. Downloads need `evs.nci.nih.gov` reachable — there is no offline path for this source.

- **Layout:** `<raw>/cdisc_ct/<Package>/<YYYY-MM-DD>/<Package>_Terminology.txt`, the date taken from the file's `Last-Modified` header (release dates differ per package — SDTM/SEND/ADaM/Define-XML and Protocol are not guaranteed to land on the same date). Each release folder also holds `PROVENANCE.txt` (source URL, `Last-Modified`, `retrieved_at`, NCI's licence statement) and `last_sync_utc.txt`. Older release folders are **never deleted** from disk (retire only removes database rows, below); they stay for provenance and a re-run does not re-fetch a size-matched file.
- **Content-Type gate, not HTTP status:** NCI's download site is a JavaScript app — a missing path answers **HTTP 200** with a small `text/html` fallback page, not a 404. The wrapper `HEAD`s each package's URL first and requires `Content-Type: text/plain`; anything else (including the HTML fallback), an unreachable host, or a downloaded file whose first line is not the exact 8-column header is a WARN naming the package, and the wrapper moves on leaving that package's raw tree untouched — **none of these set the run's exit code to failure**, only an actual fetch or move-into-place failure does (below). If `evs.nci.nih.gov` is unreachable, every package WARNs this way and the stage still exits 0 having fetched nothing; on a first run this only surfaces later, at `serialize` (`ERROR: no CDISC CT release files under <dir>`); on a quarterly re-run it is a silent no-op — `serialize` and `load` skip via their existing markers and `retire` keeps the old release. Treat an all-WARN download the same as `--dry-run` output on `europepmc_preprint` (section 0.3): a `0`/nothing-fetched result is a problem to check, not nothing to do.
- **Atomic download:** each file is fetched to `<Package>_Terminology.txt.part` in the release folder and only `mv`'d into place (as `<Package>_Terminology.txt`) after the header check passes; a stale `.part` is removed before a retry so `curl`'s resume can't append to it. A failed or discarded fetch leaves no partial file at the real path and removes an empty release/package directory it may have just created.
- **Serialize:** discovers, per package, only the **newest** `YYYY-MM-DD` release directory (older ones are ignored, never re-parsed). One row per codelist per package (large codelists split into parts of at most 200 terms, each part repeating the codelist header). `--report` prints a field-shape table without writing a shard, marker, manifest or audit row (section 6.3).
- **Licence:** `public_domain` governance override (decision 2026-09-28): NCI states CDISC Terminology is free to use without licensing restrictions; `license_raw` keeps that statement, `subset` resolves to `commercial`. Set in `ct_parse.build_rows`, not `serialize_cdisc_ct.py` (docs/09 section 6.3, docs/12).
- **Load (per package's newest shard only):** `load_cdisc_ct.sh` first runs `python -m episteme.data.cdisc_ct.retire --print-current-shards`, which prints one staging shard file name per package — the shard belonging to that package's newest **locally discovered and already-serialized** release. Those names are forwarded to `python -m episteme.data.load_articles --source cdisc_ct` as repeated `--only NAME`, so an older release's shard sitting in the same staging directory (left over from before the newest one was discovered/serialized) is never loaded, even under `--force` or after a retry — loading it would let the older release's stable ids briefly overwrite the newer release's rows. If no current shard is found for any package, nothing is loaded and the wrapper says so, then still runs retire.
- **Retire (per package, DB-verified):** only if the load step exits 0 does `load_cdisc_ct.sh` run `python -m episteme.data.cdisc_ct.retire`. Retire looks at every package it can currently find under the local raw tree and handles each **independently**:
  - a package present locally **and** whose newest release has already loaded (a `load_success` marker for its staging shard exists) is then further **verified against the database itself** before anything is deleted: (a) `select count(*) from episteme.articles where source='cdisc_ct' and source_file=<kept file>` must equal the row count recorded in that release's `load_success` marker (or be greater than zero, if the marker carries no usable count), and (b) the database must hold no row for that package dated **newer** than the kept release. Either check failing skips the package (prints a warning naming it, deletes nothing) — this guards against a local raw tree/marker that is stale or wrong relative to what is actually in the database. Once verified, the package's older releases' rows are deleted from `episteme.articles`/`article_body` (scoped to that package's own `source_file` prefix, so one package's retire can never touch another's rows), in one `load_replace` audit event per package;
  - a package present locally but whose newest release has **not** loaded yet: skipped for this run, with a printed reason — its old rows stay in place until the new ones are in;
  - a package **absent** from the local raw tree (for example after a `--max-files`-bounded download on this machine, or one that has never been fetched here) is **never touched** — its existing rows, if any, are left alone.

  A quarter therefore fully replaces the previous one per package, not as one all-or-nothing swap across all five packages.

```bash
# preview (HEAD requests only; writes nothing)
PGDATABASE=episteme_test EPISTEME_ACTOR=episteme_sys_admin bash scripts/data/run_pipeline.sh cdisc_ct download --dry-run

# first time: fetch every package's current release, then serialize and load (which also retires)
PGDATABASE=episteme_test EPISTEME_ACTOR=episteme_sys_admin bash scripts/data/run_pipeline.sh cdisc_ct download
PGDATABASE=episteme_test EPISTEME_ACTOR=episteme_sys_admin bash scripts/data/run_pipeline.sh cdisc_ct serialize
PGDATABASE=episteme_test EPISTEME_ACTOR=episteme_sys_admin bash scripts/data/run_pipeline.sh cdisc_ct load

# bounded first try: SDTM only (first package in fixed order)
PGDATABASE=episteme_test EPISTEME_ACTOR=episteme_sys_admin bash scripts/data/run_pipeline.sh cdisc_ct download --max-files 1
PGDATABASE=episteme_test EPISTEME_ACTOR=episteme_sys_admin bash scripts/data/run_pipeline.sh cdisc_ct serialize --max-files 1
PGDATABASE=episteme_test EPISTEME_ACTOR=episteme_sys_admin bash scripts/data/run_pipeline.sh cdisc_ct load

# quarterly re-run once NCI publishes new releases: same commands: download lands the
# new dated folders (packages whose Last-Modified is unchanged are size-skipped),
# serialize picks up each package's newest release, and load's retire step then
# deletes each package's previous release once its new one has loaded
PGDATABASE=episteme_test EPISTEME_ACTOR=episteme_sys_admin bash scripts/data/run_pipeline.sh cdisc_ct download
PGDATABASE=episteme_test EPISTEME_ACTOR=episteme_sys_admin bash scripts/data/run_pipeline.sh cdisc_ct serialize
PGDATABASE=episteme_test EPISTEME_ACTOR=episteme_sys_admin bash scripts/data/run_pipeline.sh cdisc_ct load
```

What each prints: `download` logs one `cdisc_ct: <Package> release <date> fetched` line per package fetched (or `... up to date` when size-matched, or a WARN naming the reason for a skipped package — unreachable host, non-`text/plain` Content-Type, or unexpected header), then exits 0 unless a package's fetch or the final move into place actually failed, in which case it exits 1 after trying the remaining packages. A WARN-only run (nothing reachable) still exits 0 with nothing fetched. `serialize` prints `schema=... source=cdisc_ct`, then `done inputs=<n> ok=<n> failed=0 rows=<n>` (`inputs` is the number of packages whose newest release was discovered, capped by `--max-files`). `load` first prints, if there is nothing current to load, `cdisc_ct: no current (locally discovered + serialized) shards to load`; otherwise one `ok <shard> rows=... event=load_commit` line per package's newest shard only (an older shard in the same staging directory is never mentioned — it is neither loaded nor reported as a failure). Then the retire step's own lines: `<Package>: <basename> not loaded yet (no load_success marker) -- skipped` for a package it is not yet safe to retire, `<Package>: skipped -- <reason>` when the local raw tree/marker disagrees with the database itself (the DB row count for the kept release doesn't match its marker, or is zero; or the database holds a release for that package dated newer than the local newest), `<Package>: retired <n> article(s); kept <basename>` for a package it did retire, and a final `retired <total> article(s) across <n> package(s)` (or `no CDISC CT release files under <dir>; nothing to retire` when the local raw tree is empty, or `no loaded CDISC CT release to retire against; nothing retired` when every discovered package is still unloaded).

| Issue | Mitigation |
|---|---|
| A package logged as `not available (Content-Type '...')` | Normal for a package NCI has not published under that exact path right now; rerun later or check `CDISC_CT_BASE` in `scripts/data/_lib/sources.env` |
| `could not reach NCI for <Package>` on every package, download exits 0 | `evs.nci.nih.gov` is unreachable from this machine; nothing was fetched even though the stage reported success — check network access and retry before trusting a "done" download. On a quarterly run treat this the same way as `--dry-run`'s "would harvest 0 ids" (section 0.3): `0` fetched is a problem, not nothing to do |
| `<Package>: <basename> not loaded yet (no load_success marker) -- skipped` from retire | Its `load` step for that package's shard has not succeeded yet in this environment; rerun `load` once the shard is present under `<processed>/staging/cdisc_ct/` |
| `<Package>: skipped -- db row count ... marker recorded ...` or `... db holds a newer release ...` from retire | The database disagrees with the local raw tree/marker for that package (stale local state, a marker from a different environment, or a newer release loaded elsewhere) — re-download and re-serialize that package's current release before retrying, or investigate why the database's row count/newest date differs from what is local |
| `no CDISC CT release files under <dir>; nothing to retire` | Nothing has been downloaded and serialized into a shard yet for any package on this machine |
| Retire ran but an older release's rows are still there for one package | Check that package's newest release actually has a `load_success` marker (section 4.4) and that the database-verification checks above pass; a `--max-files`-bounded run only lands and loads the packages it capped to, so the others are correctly left alone |

### 5.7 CDISC USDM (`cdisc_usdm`)

CDISC's Unified Study Definitions Model from the public GitHub repository `cdisc-org/DDF-RA`: the `Deliverables/` folder of the latest release (OpenAPI spec, USDM controlled terminology, implementation guide PDF, CORE rules, UML model and data dictionary; about 15 MB for `v4.0.0`). **Download-only; there is no serializer.** No modes; a stray positional token makes the wrapper die (rc 1 through the dispatcher).

- **Pinned to one release.** Each run resolves the latest release tag, then that tag's commit SHA, then lists the whole tree at that SHA in one call; every file is fetched at the SHA. Files land in `<raw>/cdisc_usdm/<release-tag>/`, for example `<raw>/cdisc_usdm/v4.0.0/Deliverables/API/USDM_API.json`. A new release gets its own folder; older release folders are never touched.
- **`PROVENANCE.txt`** is written in the release folder: `source_repo`, `release_tag`, `commit_sha`, `retrieved_at`, and the licence and corpus-status notes. The repository `LICENSE` and `README.md` (which carries the licence wording) are stored beside it and do not count against `--max-files`.
- **Licence: UNVERIFIED.** The README grants MIT to code and scripts and CC-BY-4.0 to content files like documentation and minutes; the USDM model files are named in neither. No serializer exists or is planned until CDISC confirms a licence for the model files; this source is excluded from any training corpus. Verify before any redistribution (docs/12).
- **Re-fetch:** size-matched files are skipped, so a same-size change under a moved tag is not detected; run with `--force --reason "..."` in that case. If a release tag is moved or re-published, always use `--force --reason "..."` — otherwise a size-mismatched file is resumed onto the old local copy rather than replaced.
- Every run, `--dry-run` included, makes three GitHub API calls (release, commit, tree). Unauthenticated GitHub allows 60 requests per hour; hitting the limit fails the stage (rc 1 through the dispatcher) with `cannot resolve ... (GitHub API rate limit?)`.

```bash
# bounded first run: two data files plus LICENSE, README.md and PROVENANCE.txt
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh cdisc_usdm download --max-files 2

# preview (network: GitHub API only; writes nothing)
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh cdisc_usdm download --dry-run

# force a refetch of the current release
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh cdisc_usdm download --force --reason "refetch USDM release"
```

Sample success (bounded first run): exit code 0. Without `aria2c` you see a WARN that it was not found and downloads fall back to sequential `curl`; that is expected. The run ends with `write_sync_stamp: ./01_raw/cdisc_usdm/last_sync_utc.txt` and `pipeline done: cdisc_usdm download`, and `<raw>/cdisc_usdm/<release-tag>/` then holds `Deliverables/`, `LICENSE`, `README.md` and `PROVENANCE.txt`.

---

### 5.8 DailyMed labels (`dailymed`)

DailyMed labels become `episteme.articles` rows (source `dailymed`, licence `public_domain`, see `docs/09-extraction-contract.md` section 6.4). The chain is download, extract, load. There is no graph stage: the label tables are loaded with the labels.

```bash
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh dailymed download fullparts --max-files 1
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh dailymed extract
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh dailymed load
```

- **Input.** The full release zips (`dm_spl_release_human_rx_partN.zip`, `dm_spl_release_human_otc_partN.zip`) and the update zips (`dm_spl_{monthly,weekly,daily}_update_*.zip`). Each holds inner zips with one XML label each. The highest version of a `setId` wins, across releases and updates.
- **Which kinds.** `EPISTEME_DAILYMED_KINDS` lists the kinds that the extract reads: `prescription` and `otc`. Animal, homeopathic and remainder releases and the indexing files are never read. A change of the setting needs a new extract.
- **Units.** 256 fixed buckets by the first two hex characters of the `setId`. A bucket is written in parts `dailymed_bXX__partNNNNN`, capped by the part rows and bytes of the runtime profile. A bucket whose manifest is unchanged is skipped.
- **Guards.** The extract refuses before it writes anything, when:
  - the part numbers of a release kind do not run from 1 without a gap (a part is missing), or
  - the share of the known labels that this scan no longer holds is over `EPISTEME_DAILYMED_MAX_WITHDRAWN_SHARE` (a withdrawal guard; with no earlier state there is no limit).
  The override is `--force --reason "<why>"`. It writes a `force_override` audit row. A sample run skips both guards.
- **Held buckets.** A known label whose inner zip cannot be read, with no other readable copy, is not withdrawn. Its whole bucket is held: it is not written again, it is listed as failed (`held_buckets` in the summary), and its old parts and rows stay. Fix the zip, then run the extract again.
- **Old update zips.** An update zip that stays on disk keeps a label that a new full release dropped. When a full release is replaced, delete the older update zips (older than the new release) before the extract.
- **Retire.** A label that is in no zip of the scan leaves its part. The load wrapper then runs the retire step, only after a good load: it deletes the rows of the retired parts and their label rows, with an audit row. The guards above sit in the extract, before any part is removed.
- **Failed labels.** A label with a corrupt inner zip or XML is left out, listed in its bucket and counted in `failed_inputs`. The run goes on. A corrupt OUTER zip stops the run before it writes.
- **Failure names.** `<processed>/_ops/dailymed/failed_inputs.json` holds the count (`failed_inputs`, which the gate reads) and `failed_files`: one `{file, error}` per failure, sorted by file. A label is named by its input key (`<outer zip>__<member path>`), a held or failed bucket by its bucket key (`dailymed_bXX`). Never an absolute path. The scan and each bucket list at most 100 labels; the count stays complete.
- **Accepted failures: 6 rejected setIds.** The full extract of 2026-11-10 rejected 6 labels with `setId is missing or not a UUID`. The owner decided (2026-11-17) to discard them. They were never loaded, so no row is deleted. Do not retry them and do not fix them by hand. A later run lists them by name in `failed_files`; they are expected there.
- **Gate.** `dailymed` is gated for `extract` and `load` (section 4.9).
- **Label history.** After every good load, run `run_pipeline.sh dailymed snapshot` (section 5.22). The extract now keeps the SPL `effective_date` in `book_meta`.

### 5.9 EMA feeds (`ema`)

The EMA open-data feeds are reference data in `episteme.reg_record` (section 5.13), not articles. Twelve feeds cover medicines, post-authorisation, orphan designations, PIPs, PSUSAs, referrals, DHPCs, shortages, maximum residue limits, herbal medicines and opinions outside the EU (eleven JSON feeds) and Article 57 (an Excel workbook). The document index of the EPARs (`ema_epar_documents`) is a thirteenth file, fetched and loaded the same way.

```bash
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh ema download
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh ema load
```

- **Download.** One file at a time. `EPISTEME_EMA_DELAY_SECONDS` seconds pass between two requests (default 5, was 2). The stage runs inside `stage_guard` without a lock: a stop request (`EPISTEME_STOP_FILE`) or a dead parent ends it cleanly with exit 143 or 130. Files already written stay. The URLs come from the `EMA_*` keys of `scripts/data/_lib/sources.env`. The time of each request is kept in `<raw root>/_pacing/<host>.json` (the file of a host is shared by this downloader and by `ema_guidance`, section 5.17, because both use the EMA host; each downloader keeps its own interval: the feed delay here, the `ema_guidance` interval there), so a new run waits for what is left of the delay since the last run's last request. A `Retry-After` of the last throttle is carried to the next run, within the throttle cap. This is exact for the same downloader and approximate across the two EMA downloaders (each subtracts its own interval). An unreadable or unwritable file is a warning, never a stop. Delete the file to reset the wait. A file is written under a temporary name and renamed when it is whole. Each feed has a success or failed marker, so a re-run skips finished feeds. A file that is cut short is tried once more, then marked failed; the other feeds still run.
- **The verification stop (exit 3).** EMA can answer an automated request with a human-verification page (status 200 and HTML). That page is never data. The stage writes a failed marker for the feed, stops at once, and exits 3 with `FeedVerificationError`. It does not retry and it does not try to get around the check. What to do:
  1. Wait. Do not run the download again in a loop.
  2. Raise `EPISTEME_EMA_DELAY_SECONDS` if the delay was short.
  3. Run `ema download` again later. Finished feeds are skipped, so the re-run resumes with the feed that stopped.
  4. If the page returns every time, tell the owner. A person can fetch the file by hand into `<raw>/ema/<feed name>.json` (`.xlsx` for Article 57); the loader reads the file as it is.
- **The throttle pause.** HTTP 429 and 503 are a throttle, not a failure of the file. The whole run pauses and the same file is asked for again. The retry does not use one of the attempts of the file. The wait is the `Retry-After` header (seconds or an HTTP date) when EMA sends it, capped by `EPISTEME_EMA_MAX_BACKOFF_SECONDS`. Without the header the wait is `EPISTEME_EMA_BACKOFF_SECONDS`, doubled for each throttle in a row, capped by `EPISTEME_EMA_MAX_BACKOFF_SECONDS`. A successful download resets the count. The wait is done in slices of 1 s at most, so a stop request ends it at once. The least wait is 1 s.
- **The rate-limit stop (exit 3).** After `EPISTEME_EMA_MAX_THROTTLES` throttles in a row the stage writes a failed marker for the feed (`RateLimited`), stops, and exits 3 with the message `EMA rate limit: run again later; fetched files are kept`. What to do: wait, then run `ema download` again. Finished feeds are skipped. Exit 3 has two causes: the verification page and the rate-limit stop. The message tells which one. `run_pipeline.sh` passes this exit 3 through for `ema download` and `ema_epar download` (every other stage code except 130, 143 and 75 becomes 1); `run_queue.sh` treats any non-zero code as a stop. Non-finite values (`inf`, `nan`) of the wait keys are refused: the default is used and a warning is logged.
- **Forced refresh and leftovers.** When a forced refresh (`--force`) of a file fails for any reason, its success marker is removed (the old file may stay), so the next run fetches it again. At the start of a run the stage removes the temporary files (`.<name>.<pid>.tmp`) of processes that are no longer running.
- **Herbal feed.** `ema_herbal` has 251 rows and declares `meta.total_records` 204 (the rows include exact duplicates). The download stores the file with both numbers in its marker. The load drops exact duplicate rows before it compares the count with the declared total.
- **Article 57 header.** The workbook has a header row below some title rows (row 7 in the file seen). The parser takes the first row that has at least three of the known column names as the header. If no row qualifies the feed fails with `no header row found`.
- **Load.** One release per feed, cut by the `cadence` of `src/episteme/data/regulatory/feeds.toml`. The load fails a feed when the rows (after duplicates) differ from its `meta.total_records`, and the old latest release then stays latest. Section 5.13 has the rules of `reg_record`.
- **Gate.** `ema` is gated for `load` (section 4.9).

### 5.10 EMA EPAR documents (`ema_epar`)

The English EPAR PDFs of the types product information, assessment report and RMP summary become `episteme.articles` rows (source `ema_epar`, licence `permissive`, `license_raw` holds the EMA terms). **Credit EMA** wherever a copy is shown. The chain is download, extract, load.

```bash
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh ema_epar download
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh ema_epar extract
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh ema_epar load
```

- **Order.** Run `ema download` first: it fetches the document index that lists the PDFs. `ema_epar download` then fetches the PDFs listed there, one at a time, `EPISTEME_EMA_DELAY_SECONDS` apart. A PDF is checked (header and trailer) before it is renamed into `<raw>/ema/epar/<id>.pdf`.
- **The verification stop.** It works as for the feeds (section 5.9). Exit 3, the PDFs fetched so far stay, nothing is retried. A re-run resumes: a stored PDF is not fetched again.
- **The throttle pause and the rate-limit stop.** They work as for the feeds (section 5.9). HTTP 429 and 503 pause the whole run (`Retry-After`, else a doubling backoff, both capped), and the same PDF is asked for again without using one of its attempts. After `EPISTEME_EMA_MAX_THROTTLES` throttles in a row the stage writes a failed marker for the PDF (`RateLimited`), keeps every PDF already fetched, and exits 3 with `EMA rate limit: run again later; fetched files are kept`. A re-run resumes with that PDF.
- **Stop.** The stage runs inside `stage_guard` without a lock. A stop request or a dead parent ends it with exit 143 or 130; the PDFs written before stay (each is written under a temporary name and renamed), and the PDF in flight leaves no partial file.
- **Extract.** A document goes to bucket `int(id) // EPISTEME_EPAR_BUCKET_IDS`. The bucket depends on the id alone, so a document that appears or leaves never moves another one. The text comes from `pypdf`, page by page. A document over `EPISTEME_EPAR_MAX_PAGES` pages or `EPISTEME_EPAR_MAX_BYTES` bytes is not read.
- **Failed documents.** Each failure is listed in its bucket with a reason: `pdf_parse_error`, `over_limit`, `unreadable_file`, `no_text` or `not_downloaded`. All are counted in `failed_inputs` except `no_text`, which the gate counts apart (`no_text_documents`). A document with no extractable text (an image-only scan) keeps its row with `extract_status = empty` and no body.
- **Guards.** The extract refuses before it writes anything when the feed has a different number of rows than its `meta.total_records`, or when the share of the known documents that the feed no longer lists is over `EPISTEME_EPAR_MAX_WITHDRAWN_SHARE`. The override is `--force --reason "<why>"` (audited). A sample run skips both.
- **Held buckets.** A known document whose file is missing holds its bucket: it is not written again and its row is not dropped. So does a known document that had a row and changed, when its new file cannot be read: the bucket keeps its parts and its marker, is listed in `held_buckets`, and the next run tries again.
- **Size cap at download.** A PDF over `EPISTEME_EPAR_MAX_BYTES` is stopped as soon as its declared length or the stream passes the cap. The partial file is deleted, the document gets a failed marker (`over_limit`), it is not retried, and the other documents go on.
- **SmPC sections.** The extract reads the numbered headings of Annex I (the SmPC) of each `product-information` document, with the start of Annex II as the end of Annex I, and writes them to `label_section` through the label sidecar of the part. One row per section per product; a PDF with several SmPCs gives one row per section per product, with `ordinal` and `product` set. The code is the LOINC code of the DailyMed subject where one exists (for example 4.1 is `34067-9`), else `smpc:<number>`. A document where no heading is found gets no section rows and is counted. The section rule version is in the fingerprint of `product-information` documents only, so a rule change re-extracts them and no other type. See section 5.16 for the counts.
- **Offline subset (no download).** `--offline-subset` extracts only the PDFs already on disk (35 of the 20,342 documents the feed lists on 2026-11-17: 23 product information, 9 assessment reports, 3 RMP summaries). No EMA request is made. The flag changes no guard: an absent PDF is counted as `not_downloaded`, as without the flag. It only records `"offline_subset": {"present": n, "listed": m}` in the run marker and the summary. The dispatcher does not forward the flag, so run the wrapper itself (`bash scripts/data/ema/extract_ema_epar.sh --offline-subset`, section 5.19). Expect about 4,600 `not_downloaded` failed markers and a `failed_inputs` count of the same size (the extract of 2026-11-23 gave `failed_docs` 4636, all `not_downloaded`). The absent documents form no bucket, and the extract exits 0. The gate does not read this count: `max_failed_inputs` is checked on the `--sample` run, whose slice lists only documents with a PDF on disk, and a full run is gated by that valid pass.
- **EU label links.** `load_ema_epar.sh` runs the load, then the retire step, then the link step `python -m episteme.data.ema.epar_links`. A shard load replaces the `label_substance` rows of its articles, so the links run after every load. A `product-information` document links when its `ema_medicines` record is `Human` and each `;` part of the active substance matches exactly one substance with a UNII (exact normalised match on `substance_xref` names, method `ema_name_exact`; no fuzzy match). Veterinary products are loaded as text and never linked. The link report is `<processed>/_ops/ema_epar/runs/label_links_<run_id>.json` (`label_documents`, `linked_documents`, `unlinked_by_reason`). The method is in the report and in the `load_commit` audit row; `label_substance` has no method column. The step runs as `episteme_app` and needs EXECUTE on `episteme_api_internal.norm_name`: apply the roles file (section 5.19) before the first link step.
- **Generated EU medicine records.** `bash scripts/data/ema/build_ema_medicine_records.sh` writes one `ema_epar` article per EU medicine (about 2,754) from the loaded `ema_medicines` and `ema_epar_documents` releases: name, active substance, INN, ATC, therapeutic area, indication, status and dates, and the list of its EPAR documents. Article id `ema_medicine:<product number>`. The parts are `ema_epar_medicines__partNNNNN` (one bucket); the run marker `<processed>/_ops/ema_epar/runs/medicine_records_<run_id>.json` names both feed releases. A re-run with the same releases writes nothing (`--force` writes again). Load the parts with `ema_epar load`. The EPAR extract does not touch these parts, and they do not retire the PDF articles. Same licence as the EPAR rows; not in the training corpus (`corpus_excluded_sources`).
- **Gate.** `ema_epar` is gated for `extract` and `load` (section 4.9).

### 5.11 openFDA reference feeds (`openfda`) and the FDA substance data

`openfda download all_human` fetches `drug/*` (the FAERS zips are among them). `run_pipeline.sh openfda all` with no mode downloads the wrapper's default mode, `label`, only: the regulatory load needs `openfda download all_human` and `openfda download substance` (section below) first. `openfda load` reads five feeds of those zips into `episteme.reg_record`: `fda_enforcement`, `fda_ndc`, `fda_drugsfda`, `fda_orangebook` and `fda_shortages`. The field names of `fda_orangebook` were checked against a real file (2026-11: substance `products.active_ingredients.name`, product `products.application_number`); those of `fda_shortages` are not yet checked: until the first sample, their keys hash the whole row.

```bash
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh openfda download all_human
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh openfda load
```

After a good `fda_enforcement` release, the load builds the `recall_lot` rows of that release (the lots in the free text `code_info`, and the substances of each recall). The step runs last, so it sees this run's `fda_ndc`. It also runs when the release was skipped as current, so that a re-run repairs a crash before it. A failure of the step is a failed unit of the run. `lot_matches` reports `recall_lots_built: false` when a release has no rows, so zero recalls is not read as "no recall".

**FDA substance data (`other/substance`).** This file anchors the US/EU bridge: the UNII, every synonym, the RxCUI and ATC codes and the active-moiety links. It has its own download mode and its own wrapper, and it is not a source of `run_pipeline.sh` (and so not gated).

```bash
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh openfda download substance
PGDATABASE=episteme_test bash scripts/data/openfda/load_substance.sh
```

- **One file per run.** The loader refuses more than one file. It treats the file as the whole dataset.
- **A reload deletes this dataset's gone `substance_xref` rows.** The xref rows of this dataset that are no longer in the file are deleted, so a stale link cannot form a false combination. Rows of other sources stay. `substance` rows and their keys are never deleted, and a key is never reused.
- **EMA names.** After each good EMA feed release, `ema load` matches the release's `substance_names` to the FDA names by exact normalised match (`resolve_names`, source `ema`, no fuzzy match). A match is an `ema_name` row of `substance_xref`. It runs in the release's transaction, and the counts (`names_matched`, `names_unmatched`) are in the `ok` line, the load marker and a `load_commit` audit row. A name that does not match is counted, not stored. After a substance reload, resolve the EMA names again: `run_pipeline.sh ema load --force --reason "<why>"`. FAERS has its own bridge (section 5.12).
- **Order: substance first, in each database.** Load the substance data into a database before its `ema`, `openfda` and `openfda_faers` loads, in `episteme_test` and again in `episteme`: the `xref_coverage_pct` gate measures read `substance_xref`, and a FAERS load refuses an empty `substance` table.
- **Skips need the database.** A loader skips a file or release only when its load marker matches AND the target database holds the work (`substance_xref` rows of `fda_substance`; a `reg_release` row with status `loaded`). The marker name holds the database name, so a load into `episteme_test` never makes a production load skip.
- **NDC keys.** A product key has 9 digits (labeler 5 and product 4, zero-padded: `fda_ndc` `product_ndc` and the DailyMed `label_substance.ndc_product`); a package key has 11. Join a label to `fda_ndc` on the 9-digit key.

### 5.12 FAERS (`openfda_faers`)

FAERS is loaded from the `drug/event` zips that `openfda download all_human` fetched, into typed tables, by generation. `openfda_faers` has a `load` stage only (it is not in the `WRAPPER` table of the dispatcher, and it has no download of its own).

```bash
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh openfda_faers load
```

- **Manual refresh.** FAERS is a full reissue, and nothing schedules it. When openFDA publishes a quarter, run `openfda download all_human`, then `openfda_faers load`. A load of an unchanged input set is a no-op (`current`).
- **Generation swap.** The load does not edit the live tables. It builds new tables (`faers_report_<gen>`, `faers_drug_<gen>`, `faers_reaction_<gen>`), copies one zip per transaction, de-duplicates by report id, builds the indexes and the signal tables, and then swaps the new generation in with one rename transaction. A reader sees the old generation until the swap and the new one after. The swap waits for its lock at most `EPISTEME_FAERS_LOCK_TIMEOUT_S` seconds. If a reader holds a lock, the swap fails with `GenerationSwapError`: the old generation keeps serving, the built generation stays, and a re-run goes on from there.
- **Whole-issue checks.** A swap replaces everything, so a partial input set must not go live. Two checks run:
  - By file name, before any work: each quarter folder must hold exactly parts `1..N of N` with one `N`, and no quarter may be missing between the earliest and the latest present. A stopped download, `--max-files` and a stale `-of-0009` next to a new `-of-0010` all fail it.
  - Before the indexes: a new generation with fewer reports than the share `EPISTEME_FAERS_MIN_LIVE_SHARE` of the live count stops. With no live generation there is no floor. The built generation stays for the re-run.
- **`--allow-partial --reason`.** The override of both checks (and of the signal checks below). It writes one `force_override` audit row with the reason for each check it passes. `--force` alone does not pass them. `--force --reason` only starts a new generation although the data is current.

```bash
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh openfda_faers load --allow-partial --reason "2026 q3 not yet published"
```

- **A failed drop of the old generation.** After the swap the load drops the old tables. If a transaction holds them, the drop fails with a warning that names the tables. The new generation is live, and the run does not fail. To retry, run `openfda_faers load` again when no transaction holds the tables: each run first drops what an earlier swap left behind.
- **Resume.** A fingerprint of the parser version and the `input_key`, size and modification time of every input decides: an unfinished generation with this fingerprint is resumed (zips with a progress row are skipped), a live generation with it is current, anything else starts fresh. Other unfinished generations are dropped.
- **`recall_lot` refresh.** After the load (also when the generation was current), the CLI builds the `recall_lot` rows of the latest `fda_enforcement` release. With no such release it prints `no latest fda_enforcement release: recall_lot not built`. Load `openfda` first.
- **No separate rebuild command.** The signal tables are built with the generation, and they swap with it. A normal run bridges new drug entries only. A corrected link (a substance reload that moves a name) reaches the signals with `openfda_faers load --force --reason "<why>"`: it starts a new generation and bridges every entry again (`redo`), so the moved link replaces the old one. If that run stops during the bridge, run it again **with** `--force`: a resume without it bridges only the entries that have no bridge row, so the batches the stopped run had not reached keep their old links.
- **Empty signals never swap in.** The load refuses to start when `episteme.substance` is empty in the target database, and refuses the swap when the bridge tied no drug row of the generation to a substance or `faers_pair_quarter` would have no row. To recover after loading the substance data, run `openfda_faers load --force --reason "<why>"`: it starts a new generation and bridges every entry again. The refusal message names this step. A sample run does not skip these checks. `--allow-partial --reason` passes them (one `force_override` audit row each).
- **Pair cap and batch size.** `EPISTEME_FAERS_PAIR_DRUG_CAP` leaves out of the pair counts the reports that list more moieties than the cap (they are counted in `reports_over_pair_cap`). `EPISTEME_FAERS_BRIDGE_BATCH_ROWS` sets the entries per transaction of the bridge.
- **Memory and temp use.** The de-duplication across years and the signal build sort large sets. The sample slice therefore holds the largest year whole (section 4.9), and its report records the client peak memory and the database temp bytes of the run (the server memory of the build is bounded by `work_mem` and is not measured).
- **Seriousness and outcome table (migration 0015).** The signal build also fills `faers_moiety_quarter_outcome`: reports (not reactions) per moiety, quarter, FDA seriousness (`serious`, `non_serious`, `unknown`, from `faers_report.serious`) and outcome code (from the `serious_*` flags; `none` when no flag is set). Only the suspect role counts (openFDA does not split primary and secondary suspect). The table is empty until the next signal build, and `faers_counts` says so in a note. Rebuild it once after 0015 (section 5.19): `--sample` first, then a forced load, which starts a new generation. A generation left unfinished before 0015 has no outcome table, and its resume fails (`signal tables missing`): start it again with `--force --reason "<why>"`. Apply the roles file and `api_settings sync` only while no FAERS generation is unfinished.
- **Gate.** `openfda_faers` is gated for `load` (section 4.9). A sample run (`db_target` secondary) skips the whole-issue checks, because its slice is partial on purpose.

### 5.13 `reg_record`: loading, latest and plans

`episteme.reg_record` holds the records of all reference feeds, `LIST (dataset)` then `LIST (release_id)`. `episteme.reg_release` has one row per release and a flag `is_latest`.

- **One release is one partition.** The load creates the partitions of a release, loads, builds the indexes, checks the counts and only then moves `is_latest`. A failed release never becomes latest, and the old latest keeps serving. A reload of the same release id replaces its partition.
- **`--only`.** To load part of a source, name the feeds. `--only` is a flag of the wrapper, and `run_pipeline.sh` does not forward it:

```bash
PGDATABASE=episteme_test bash scripts/data/ema/load_ema.sh --only ema_pip --only ema_orphan
```

- **A missing input fails that feed.** A configured feed with no file is a failed feed (a red run), not a feed with zero rows. Use `--only` while only some files are downloaded.
- **Lock timeout.** The partition DDL waits at most `EPISTEME_REG_LOCK_TIMEOUT_S` seconds for its lock. A reader with an open transaction cannot hang a load: the feed fails and a re-run loads it.
- **The pruning rule for queries.** Read the latest release first (`latest_release(conn, dataset)`), then pass `dataset` and `release_id` as values. Never join `reg_release` inside the query: the planner would then open every partition. With values, the plan reads one leaf.
- **Plan checks.** `scripts/data/regulatory/check_plans.py` prints `EXPLAIN` for the six queries of the design (section 8) and exits 1 when a plan has the wrong shape. It only reads: the connection and the transaction are read only, and it never runs the six statements. One probe runs: whether `label_substance` holds a UNII and whether any joins `substance`. Check 4 reads `substance` (by `moiety_key`) to `label_substance` (by `unii`) to `label_section`, since no fact table stores a resolved key, and it fails when labels exist and none joins. Run it on `episteme_test` after the samples, and on full data with `EPISTEME_DB_MODE=read-only`:

```bash
PGDATABASE=episteme_test uv run python scripts/data/regulatory/check_plans.py --dataset fda_ndc
```

### 5.14 Settings of the regulatory sources

All of them are read in `src/episteme/config.py` (the only module that reads the environment). The defaults are in that file. Names only:

| Key | What it sets |
|---|---|
| `EPISTEME_EMA_DELAY_SECONDS` | Seconds between two EMA requests (feeds and PDFs); default 5 (was 2) |
| `EPISTEME_EMA_BACKOFF_SECONDS` | First wait after a 429 or 503 without `Retry-After`; doubles per throttle in a row; default 60 |
| `EPISTEME_EMA_MAX_BACKOFF_SECONDS` | Cap of every throttle wait, `Retry-After` included; default 600 |
| `EPISTEME_EMA_MAX_THROTTLES` | Throttles in a row that stop the stage with exit 3; default 5 |
| `EPISTEME_EMA_READ_TIMEOUT_SECONDS` | Seconds a read from EMA may stall before the request fails (a stop during a stalled read waits at most this long); default 60 |
| `EPISTEME_EMA_CONNECT_TIMEOUT_S` | Seconds a connect to EMA may take (default 30) |
| `EPISTEME_REFERENCE_DOCS_CONNECT_TIMEOUT_S`, `EPISTEME_REFERENCE_DOCS_READ_TIMEOUT_S` | Connect and read timeouts of the `ich`, `meddra_ptc` and `ema_guidance` downloads (defaults 30 and 120) |
| `EPISTEME_REFERENCE_DOCS_MAX_UNPACKED_BYTES` | Size cap of an unpacked reference archive (default 2 GiB) |
| `EPISTEME_REFERENCE_DOCS_MAX_WAIT_S` | Longest wait for a `Retry-After`, in a run or carried from the last run (default 900) |
| `EPISTEME_REFERENCE_DOCS_FALLBACK_THROTTLE_WAIT_S` | Wait after a throttle without `Retry-After` (default 30) |
| `EPISTEME_DAILYMED_COPY_BATCH_ROWS` | Rows per COPY batch of the DailyMed load (default 20000) |
| `EPISTEME_PMC_SUBMIT_BATCH` | Downloads in flight per batch of `pmc download` (default 2000) |
| `EPISTEME_SFT_SLICE_BATCH_ROWS`, `EPISTEME_SFT_SLICE_ROWS_PER_PART` | Rows per read batch and per part file of the SFT slice (defaults 2048 and 50000) |
| `EPISTEME_BOOKSHELF_MAX_PACKAGE_BYTES` | Size cap of one Bookshelf package (default 1 GiB) |
| `EPISTEME_APOLLO_MIN_BYTES` | Smallest `apollo` file that the sample slice accepts (default 10 MiB) |
| `EPISTEME_REG_LOCK_TIMEOUT_S` | Seconds the `reg_record` partition DDL waits for its lock |
| `EPISTEME_FAERS_LOCK_TIMEOUT_S` | Seconds the FAERS swap waits for its lock |
| `EPISTEME_FAERS_MIN_LIVE_SHARE` | Floor of a new FAERS generation, as a share of the live report count |
| `EPISTEME_FAERS_PAIR_DRUG_CAP` | Most moieties of one report in the pair counts |
| `EPISTEME_FAERS_BRIDGE_BATCH_ROWS` | Drug entries per transaction of the bridge |
| `EPISTEME_RECALL_MAX_RANGE_LOTS` | Most lots one written range may expand to |
| `EPISTEME_DAILYMED_KINDS` | DailyMed kinds that the extract reads |
| `EPISTEME_DAILYMED_MAX_WITHDRAWN_SHARE` | Share of the known labels that a scan may drop |
| `EPISTEME_EPAR_MAX_PAGES`, `EPISTEME_EPAR_MAX_BYTES` | Size limits of one EPAR PDF |
| `EPISTEME_EPAR_MAX_WITHDRAWN_SHARE` | Share of the known documents that the feed may drop |
| `EPISTEME_EPAR_BUCKET_IDS` | Width of an EPAR bucket, in document ids (a change rebuilds every bucket) |
| `EPISTEME_SAMPLE_MIN_SUBSTANCES` | Minimum rows in `episteme.substance` of the target database for a `--sample` load of `ema`, `openfda` or `openfda_faers` (default 1000); below it the run refuses (exit 2) and names `scripts/data/openfda/load_substance.sh` |
| `EPISTEME_LITE_BATCH_SIZE`, `EPISTEME_LITE_COMMIT_BATCHES` | `europepmc_lite enrich`: rows per UPDATE batch (default 2000) and batches per commit inside a tar member (default 50) |
| `EPISTEME_OPENALEX_PROGRESS_EVERY` | `openalex serialize` prints `progress <done>/<total>` to stdout every N files (default 25) |
| `EPISTEME_AACT_MAY_BE_EMPTY_TABLES` | Comma separated AACT tables that may be header-only in the export (default `search_results`); another header-only table fails the gate |
| `EPISTEME_AACT_MAX_ORPHAN_SHARE` | Largest share of rows per AACT table whose `nct_id` is not in `studies` (default 0.05); a breach fails the load and the previous release keeps serving |
| `EPISTEME_LOAD_BATCH_BYTES`, `EPISTEME_WRITE_BATCH_BYTES` | Byte caps of a load batch and of a staging write batch |
| `EPISTEME_PMC_BUCKET_IDS` | Width of a PMC bucket (a change rebuilds every bucket) |
| `EPISTEME_SLICE_MAX_BYTES_<SOURCE>` | Size cap of the sample slice of one source (for example `..._OPENFDA_FAERS`) |

### 5.15 How to word the results (agents and consumers)

- **Fixed combinations.** A product that is a fixed combination lists several moieties in one entry. The pair counts then contain pairs of moieties that belong to one product. Say that these pairs come from a fixed combination. Do not report them as an interaction found in the data.
- **Unmatched names.** A name that matches no substance is counted, not stored. State the count as a gap in coverage. Do not guess a match.
- **`recalls_no_substance`.** The recalls of the release that no route could tie to a moiety. They cannot appear in the recall list of any substance. A zero count of recalls for a substance is therefore not proof that none exist; quote this number next to it.
- **`substance_method`.** How a recall was tied to a substance: `openfda` (the record's own names or UNIIs), `ndc` (an NDC in the text, against the latest `fda_ndc`), or `product_text` (exact names found in the product description, the weakest). A wrong link is worse than a gap, so name the method when you quote a recalled lot.
- **Lots.** A recall without a lot, and a lot the rules refuse, are reported as gaps, not as "no lot recalled".

---

### 5.16 AACT trials (`aact`)

The ClinicalTrials.gov snapshot of AACT loads as reference data: one full schema per release. The agent looks trials up in these tables. `aact` writes no `episteme.articles` rows, so it cannot reach the training corpus. The chain is download, then load. The zip is already on disk for the first release (`<raw>/aact/20261103_export_ctgov.zip`); the load needs no download.

```bash
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh aact load --sample
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh aact load
```

- **Beta limits (owner).** This cut has no trial version history: the agent says that amendments (site additions, eligibility, procedures and schedule of assessments, dosing and endpoint changes) are not covered. It has no EMA scientific guidelines, no FDA Complete Response Letters and no OpenAlex author, source or institution loaders. No new download was added.
- **Release.** The release id is the `YYYYMMDD` at the start of the zip name, checked as a date. The data goes to the schema `aact_r<YYYYMMDD>`: one table per file, with the columns of the file header, all `text`. `studies` also gets a typed `<column>_as_date` copy of each date column of the dictionary. An empty or bad date is NULL and is counted per column.
- **Views.** The schema `aact` holds one view per table, plus `intervention_substance`, over the latest release. The load recreates the views and the `reg_release` row (`dataset = 'aact'`) in one transaction. Readers never see a half state. A failed or partial load leaves the previous release serving.
- **Load.** Each file streams from the zip and is never unzipped to disk. One transaction loads one table. A marker per table follows `input_key` and the database name. A re-run resumes at the first table not done. After the last table the load builds the indexes, runs `ANALYZE`, checks the rows, maps the intervention names, and then switches the views.
- **Row checks.** `studies` must hold as many rows as distinct `nct_id`. A table with no row fails the load. Per table, the share of rows whose `nct_id` is not in `studies` (an orphan) must be at most `EPISTEME_AACT_MAX_ORPHAN_SHARE`. AACT has known orphans, so the default is 0.05, not 0. A breach keeps the previous release and fails the run. A table without an `nct_id` column (`search_terms`) has no orphan count; the load summary lists it in `missing_nct_id`. The tables `mesh_headings`, `mesh_terms` and `study_searches` are not in the zip: the load reports them and does not fail. Our NLM MeSH covers the first two. Any other table of the dictionary that is missing from the zip fails the load before a table loads.
- **Dictionary.** The package holds a copy of the AACT data dictionary. A column only in the file is loaded and reported. A column only in the dictionary is reported. A deprecated column is loaded. None of these fails the load.
- **Interventions to moieties.** The distinct names of `interventions.name` and `intervention_other_names.name` go through `resolve_names` (source `aact`): an exact normalised match, no fuzzy match. `intervention_substance` holds the matches: `substance_key` (the matched substance) and `moiety_key` (its active moiety, `substance.moiety_key`, or the substance itself when that is NULL). Join `moiety_key` to the first key column of the FAERS signal tables (`substance_key` there holds the moiety key) to put trial and FAERS data side by side. The load reports the unmatched names and the share of interventions with a match. State both as a gap in coverage. Load the FDA substance data (section 5.11) first: without it every intervention is unmatched.
- **Indexes.** Each table has an index on `nct_id`. The name and term columns have indexes on `left(col, 500)`, so one long value cannot stop an index. A query must compare `left(name, 500)` to use them. `study_references` also has an index on `pmid` (the `trial` kind of `graph_neighbours`). Loads from 2026-11-17 build it; on a release loaded before, create it once (section 5.19).
- **API grants.** The view switch also grants the SQL lookup API owner role (`episteme_api_owner`) USAGE and SELECT on the new `aact_r<id>` schema and revokes them on the older ones (`grants/0015_api_aact.sql`). No manual step follows an AACT load. A failure of this step is named in the error and keeps the old release serving.
- **Trial adverse events next to FAERS.** `reported_events` holds an event term and the participants affected and at risk per arm. State a trial rate with its denominator, and say that a FAERS report count is another kind of evidence.
- **Switch to a release.** Put the zip of the release under `<raw>/aact/` and run `aact load`. The load takes the newest release zip. To load a named zip, pass `--zip` to the dispatcher. It forwards the flag to `aact load` only and refuses it for any other source or stage and with `--sample`. The gate pass check applies as for any full run:

```bash
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh aact load --zip /path/to/20261103_export_ctgov.zip
```

- **Repeat, refusal and force.** The same zip with the same input (the `input_key`, size and modification time) is skipped. The same release id with other content is refused. A release older than the latest is refused, because the views must not move back without notice. To override a refusal, add `--force --reason "<why>"` (one `force_override` audit row). A forced reload of a finished release keeps the old copy as `aact_r<YYYYMMDD>_prev_<time>` until the new one switches in, and drops it after a good switch. After a failed switch the copy stays and keeps serving.
- **Back to the newest release after a forced older load.** A forced load of an older release makes it latest. A plain `aact load` of the newest zip after that skips (the newest release is already finished) and does not switch the views back. To switch back, run `PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh aact load --zip /path/to/<newest>.zip --force --reason "<why>"`. This reloads the whole newest release (about the time of a full load) and drops its replaced `_prev_` copy after the good switch.
- **`WARN aact: the replaced schemas of release <id> stay: <error>`.** The load and the switch succeeded, but dropping the replaced copy failed (for example a lock timeout). The `aact_r<id>_prev_<time>` schema still uses disk and no view reads it. Drop it by hand, with the owner role and no `aact` load running: first confirm that no view reads it (`SELECT definition FROM pg_views WHERE schemaname = 'aact' AND definition LIKE '%aact_r<id>_prev_%'` returns no row), then run `DROP SCHEMA aact_r<id>_prev_<time> CASCADE;`.
- **Drop an old release schema.** The code never drops the schema of another release. Drop one by hand, only after a newer release is latest, with the owner role and no `aact` load running. First confirm that no view reads it: `SELECT definition FROM pg_views WHERE schemaname = 'aact' AND definition LIKE '%aact_r20261003%'` returns no row. Then run `DROP SCHEMA aact_r20261003 CASCADE;` (replace the date). Do the same for a failed release schema that you do not want to resume, and for a `_prev_` copy that a failed switch left behind. Delete the `reg_release` row of a dropped release only if you want it out of the history.
- **EPAR section counts.** The `ema_epar` extract counts the `product-information` documents with and without SmPC sections (`documents_with_sections`, `documents_without_sections` in the extract result and in `failed_inputs.json`). A `product-information` document with no text (a scan) is in neither count: it is counted apart as `documents_no_text`, and it is also a `no_text` failed document. The gate report shows the share as `sections_share_pct`. A document without sections is a gap: the agent compares US and EU sections only for documents that have them. Real EPAR text decides the heading rules at the sample: check the shape of the headings of the sample documents, then set a floor.
- **Gate.** `aact` is gated for `load` (section 4.9). The sample loads the whole file into `episteme_test` and takes about the time of a full load. Run it when the disk is quiet, and run one heavy job at a time.

### 5.17 Reference documents (`ich`, `meddra_ptc`, `ema_guidance`)

These sources fetch the official ICH, MedDRA Points to Consider and EMA guidance documents, so that rules for safety reporting are built from official files and not by hand. They are download-only: no extract, no load, no corpus row. All three use one wrapper, `scripts/data/reference_docs/download_reference_docs.sh`, and one module, `episteme.data.reference_docs.acquire`.

```bash
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh ich download --dry-run
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh ich download
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh meddra_ptc download
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh ema_guidance download --max-files 2
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh ema_guidance download --budget-s 540
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh ich download --force --reason "ask ICH again for changed files"
```

- **Where the files go.** `<raw>/<source>/<rel_path>`. `ich` uses one folder per guideline code (`E2A/`, `E2C(R2)` as `E2C_R2`) and one folder per page for links in page text. `meddra_ptc` and `ema_guidance` keep the files flat. A `.zip` is unpacked to a sibling folder named after the zip. A member that would leave that folder is refused (zip-slip): the zip is deleted, nothing is written to the manifest, and the run ends with exit 1 after the other files.
- **Manifest.** `<raw>/<source>/_manifest.jsonl` has one line per stored file: `source`, `url`, `rel_path`, `title`, `sha256`, `bytes`, `fetched_at`, `version`, `step_date`, `licence`, `input_key`, `members` (zip member count, else null) and `supersedes`. `input_key` is the path relative to the raw root, as for every other source. Two files with the same `input_key` stop the run before any request.
- **Adoption.** A file that already sits at its `<raw>/<source>/<rel_path>` and has no manifest line is adopted: the manifest gets a line with `adopted: true` (sha256 of the file on disk) and no request is made. Files fetched by hand under another layout must be moved into this one first. `--adopt-only` makes no request at all: it adopts the files on disk and leaves the rest, so use it first on a tree of hand-fetched files. The log (INFO by default) shows one line per file (`adopt`, `skip` or `fetch`, with `in_manifest` and `on_disk`) and a `summary:` line with the counts.
- **Resume.** A file whose url is in the manifest, and whose stored file still has the recorded size and sha256, is skipped without a request. A run that stops (exit 3) is resumed by running the same command again.
- **Changed files.** `--force --reason "<why>"` asks upstream again for every file. The same bytes add nothing. New bytes for the same url are kept as a new file with a date suffix (`name.<yyyymmdd>.pdf`), the old file stays, the manifest gets a new line with `supersedes`, and the run logs `version change`.
- **Pace.** `ich` and `meddra_ptc` wait `EPISTEME_REFERENCE_DOCS_MIN_INTERVAL_S` (default 2) between requests. `ema_guidance` waits `EPISTEME_EMA_DOC_MIN_INTERVAL_S` (default 60). EMA answers non-browser clients with HTTP 429 at low rates. On a 429 or 503 the run waits for `Retry-After` and tries that file once more. A second throttle in a row, a `Retry-After` of more than 15 minutes, or `--budget-s` used up ends the run with exit 3. For `ema_guidance` these also end the run with exit 3: an HTML page where a document should be (the verification page), HTTP 403 (a block), and a connection error or timeout. For `ich` and `meddra_ptc` an HTML answer, a 403 or a connection error fails that file only; the run goes on and ends with exit 1. Fetched files stay. The time of the last request is kept in `<raw root>/_pacing/<host>.json`, so a new run waits for the rest of the interval, and a `Retry-After` carries to the next run (bounded by `EPISTEME_REFERENCE_DOCS_MAX_WAIT_S`, default 900). The EMA connect timeout is `EPISTEME_EMA_CONNECT_TIMEOUT_S` (default 30). `ema_epar download` (section 5.10) does not use this file. Never fetch EMA through a browser to get round the limit. Never request `/search/` (robots.txt, CAPTCHA). The SPOR API is out of scope.
- **Chunks for EMA.** Run `ema_guidance download --budget-s 540` (under 10 minutes) until the manifest holds all 55 paths. The list is `src/episteme/data/reference_docs/ema_documents.txt` (paths only; the host is `EMA_BASE` in `sources.env`).
- **Plans.** `ich` reads the ICH node API for each page in `EPISTEME_REFERENCE_DOCS_ICH_PAGES` (default: the E2B(R3) package page, `efficacy-guidelines`, `quality-guidelines`). Video files are not fetched. `meddra_ptc` reads the English guidance list and takes the Points to Consider item only (Word, PDF and spreadsheet files, and the best-practices document). `--dry-run` for these two still calls the API. The ICH plan waits `EPISTEME_REFERENCE_DOCS_API_PAUSE_S` (default 1) between API calls. A file link is kept only when its host is the host of `ICH_API_BASE` or `ICH_FILES_BASE` (`ich`) or of `MEDDRA_API_BASE` (`meddra_ptc`); other hosts are logged and dropped. No source fetches a path under `/search`. Two files with one name in one folder get a short hash of the url in the name.
- **User-Agent.** A fixed project string (`EPISTEME_REFERENCE_DOCS_USER_AGENT`). It holds no e-mail address.
- **Licence.** ICH and MedDRA Points to Consider documents carry the ICH public-licence notice: use with ICH credit, mark every change, do not imply ICH endorsement (docs/02 s2.7.1; confirmed by the owner 2026-11-09). EMA: reuse with credit. MedDRA terminology is licensed and out of scope. Each manifest line carries the licence text.
- **Exit codes.** 0 done; 3 stopped, run again; 1 done but some files failed (HTTP error, short read or refused zip); 2 bad arguments.

## 6. Materialize, ingest and field-shape checks

### 6.1 `corpus materialize`

Writes the pretraining corpus shard under `<corpus>/` from `episteme.articles` in Postgres, with a `corpus_materialize` audit event. The sources in the config list `corpus_excluded_sources` (`src/episteme/config.py`: `dailymed`, `ema_epar`) are left out: regulatory reference text is looked up, not trained on. `corpus materialize` and `pmc materialize` run the same script (`scripts/data/materialize_corpus.sh`). No `--dry-run` (exit 3). It reads the database, so the guard applies. By default decontamination uses the mock question list; the real evaluation sets need `--no-sample-only` on the Python module and downloaded datasets.

```bash
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh corpus materialize
```

For SFT round 1 use the bounded `--sampled` mode instead. The whole-corpus path above reads about 260 M rows into RAM and is kept for tests only. The sampled mode:

- Reads a fixed-size sample of each source in bounded memory.
- Takes the word budget of each source from `EPISTEME_SFT_MIX_WEIGHTS`.
- Reads the whole sample of each source. It does not stop at the budget: a stop would drop the newest years.
- Drops near-duplicates and contaminated rows. An evaluation item is its question and its options in one text. A row is contaminated if it shares a 13-gram with an item, a PubMedQA context or a PubMedQA long answer. For an item under 13 words, an 8-gram is enough. Items under 8 words are not checked: the manifest counts them per benchmark (`eval_unchecked`).
- Writes the same layout: `<corpus>/pretrain/source=<s>/year=<y>/part-NNN.parquet`.
- Never reads the sources in `corpus_excluded_sources`, even if they have a weight. The manifest names them.

Before the command, check the server version: `select current_setting('server_version')` must give `19.x`.

```bash
python -m episteme.data.corpus_materializer --sampled --target-words 2000000 \
  --eval-file medqa=D:/episteme/eval/medqa_test.jsonl \
  --eval-file medmcqa=D:/episteme/eval/medmcqa_dev.jsonl --cop-base 0 \
  --eval-file pubmedqa=D:/episteme/eval/pubmedqa_pqal.json
```

- `--sampled` needs `--target-words`, `EPISTEME_SFT_MIX_WEIGHTS` and all three `--eval-file` values. If one is missing, the command exits with code 2. `--mock-eval` replaces the eval files with mock questions: use it for tests only. `--mock-eval` runs only when the connected database is `episteme_test` (`select current_database()`); on another database the command exits with code 2.
- The run id (`EPISTEME_RUN_ID`, default `materialize-<UTC time>`) must match `^[A-Za-z0-9._-]+$` and must not contain `..`. Another run id gives exit code 2.
- The audit actor (`EPISTEME_ACTOR`) is checked before the first read. If it is not set, the command stops before it reads a source.
- `--sampled` refuses `--pg-dsn` and `--no-sample-only` (exit code 2). Set `PGDATABASE` to choose the database.
- A source name in `EPISTEME_SFT_MIX_WEIGHTS` must have only lower-case letters, digits and underscores. Another name gives exit code 2.
- `--cop-base 0` is for the MedMCQA dev file of this project (its `cop` column starts at 0).
- `--seed` (default 1) sets the sample. The same seed gives the same sample.
- `--out-root` sets the corpus folder (default `<corpus>/`).
- The knobs are in `.env.example`:
  - `EPISTEME_CORPUS_OVERSHOOT` (1.5): the budget of each source is its share of `--target-words` times this factor.
  - `EPISTEME_CORPUS_PILOT_PERCENT` (0.05): the first pilot sample percent.
  - `EPISTEME_CORPUS_PILOT_MIN_ROWS` (200): the pilot grows x10 until it has this many rows, or until 100 percent.
  - `EPISTEME_CORPUS_PART_ROWS` (50000): the rows of one part.
  - `EPISTEME_CORPUS_PART_BYTES` (268435456, 256 MiB): the text bytes held in all part buffers together. Over it, the largest buffer is written as a part.
  - `EPISTEME_CORPUS_ROW_GROUP_ROWS` (2048): the rows of one Parquet row group.
  - `EPISTEME_CORPUS_CURSOR_ROWS` (1000): the rows of one cursor fetch.
- The corpus is larger than `--target-words`: about `--target-words` times the overshoot, or more, because the whole sample is read. Plan the disk space for it. `build_slice` takes the final sample.
- The eval files are in `D:/episteme/eval/`. Their provenance and sha256 are in `D:/episteme/eval/README.md` (outside the repository).

The command prints one line per source (status, rows read, kept, dropped as duplicate, dropped as contaminated, words kept, budget, shortfall) and the manifest path (`<corpus>/pretrain/_manifest-<run id>.json`). The `_DONE.json` of each source also holds `sample_percent`, `pilot_percent` and `pilot_rows`.

Restart rules:

- A source is written to `.tmp-source=<s>/` and renamed when it is done. A killed run leaves no partial parts in `source=<s>/`.
- Run the same command again to continue. A done source with the same config hash is skipped.
- If the budget, seed or eval files of a done source changed, the command refuses and names the source. Add `--force-source <s>` to redo that source. Repeat the flag for more sources.
- A change of one weight in `EPISTEME_SFT_MIX_WEIGHTS` changes the budget of every source (the weights are divided by their sum). Then every done source refuses.
- `--force` alone redoes every source, done or not. This takes hours.
- `shortfall_words` above 0 is not a fault by itself. Act only when `words_kept` is less than `budget_words` divided by `EPISTEME_CORPUS_OVERSHOOT`: below that, `build_slice` cannot fill the share of the source.
  - If `sample_percent` of the source is below 100, the pilot estimate was too high. Raise `EPISTEME_CORPUS_PILOT_MIN_ROWS` (or `EPISTEME_CORPUS_PILOT_PERCENT`) and run again with `--force-source <s>`. These two knobs are not in the config hash, so the other done sources stay done.
  - If `sample_percent` is 100, the source is smaller than its budget. No knob helps. Lower its weight, or accept the smaller share and record it.
  - Do not raise `EPISTEME_CORPUS_OVERSHOOT` for one source: it is in the config hash of every source.
- If the pilot finds no rows even at 100 percent, the command stops and names the source. The source has no commercial, extracted rows with a body: remove its weight.
- If the rename of a finished source fails (on Windows, a file in use), the command stops and keeps `.tmp-source=<s>/` with its `_DONE.json`. Run the same command again: it finishes the rename and does not read the source again.
- The near-duplicate index holds only kept rows, in a fresh run and on a resume: duplicate and contaminated rows never enter it. On a resume, all done sources enter the index before the first source is written.
- An unreadable `_DONE.json` (for example, a killed write) is logged, and the command redoes that source.
- One run at a time per output root. A run holds the lock file `<corpus>/pretrain/_RUN.lock` (process id and start time) and deletes it at the end, also on an error. A second run on the same output root exits with code 2 and names the lock file. If no run is active (the process was killed), delete the lock file, then run again.
- A `source=<s>/` folder of a source that has no budget in this run (for example, a weight removed from `EPISTEME_SFT_MIX_WEIGHTS`) is not changed. The command logs a warning, and the manifest names it in `stale_sources`. `build_slice` reads every `source=<s>/` folder. Use a new `--out-root` for each round, or delete the stale folders before `build_slice`.

### 6.2 `load_articles`

`load` for every literature and structured source is `python -m episteme.data.load_articles --source <source>`, wrapped per source by `scripts/data/<source>/load_<source>.sh`. It reads every shard under `<processed>/staging/<source>/` (`*.parquet`, then `*.jsonl`), commits one transaction per shard, writes a `load_success` marker, and prints `ok <shard> rows=N deleted=N body_deleted=N event=...`, `skip <shard>` for an already-loaded shard, or `FAIL <shard>: <error>`. Exit 0 when nothing failed, 1 if any shard failed, 2 for `--force` without `--reason`. With no shards it prints `no shards under <dir>` and exits 0. Run inside `run_pipeline.sh` it does not add its own bracket (the dispatcher's run id is shared).

To load without the dispatcher (no `run_start`/`run_end` from the dispatcher; the loader adds its own):

```bash
PGDATABASE=episteme_test .venv/Scripts/python.exe -m episteme.data.load_articles --source europepmc_preprint
```

### 6.3 Field-shape `--report` (parse only, writes nothing)

Every extractor and serializer (`apollo`, `bookshelf`, `europepmc_manuscript`, `europepmc_preprint`, `guidelines`, `pubmed`, `chembl`, `uniprot`, `pubchem`, `clinvar`, `reactome`, `mesh`, `ontologies`, `openalex`, `cdisc_ct`) has a `--report` mode that parses in memory and prints a field-shape table with no shard, marker, manifest or audit row. The dispatcher does not forward `--report`; call the wrapper directly. On Windows set `PYTHONIOENCODING=utf-8` (known on Windows: the default `cp1252` console encoding has crashed this mode on non-ASCII text; the variable is a precaution and harmless elsewhere):

```bash
PYTHONIOENCODING=utf-8 bash scripts/data/uniprot/serialize_uniprot.sh --report --max-files 1
PYTHONIOENCODING=utf-8 bash scripts/data/pubmed/extract_pubmed.sh --report --max-files 1
```

Run it after each new download or parser change as the smoke check.

### 6.4 SFT data and training handoff

This section builds the training data on the laptop and hands it to a rented GPU host. Training itself is out of the repo's scope this round. For SFT round 1 (training, export and evaluation in the repository) follow section 6.5; the steps below are the earlier handoff. Design: `13-graphrag-design.md` section 9. Licence rules: `02-data-sources.md` sections 2.7 and 2.7.2. In v1, `build_slice` and `generate_batch` have no command line: call them from Python, as shown. Use one new output folder per round, outside `<corpus>/`.

**1. Materialize the corpus.** Section 6.1. The shards land under `<corpus>/pretrain/source=<source>/year=<year>/`.

```bash
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh corpus materialize
```

**2. Build the Stage A slice.** `build_slice` reads the shards as streams. It refuses the shards of `corpus_excluded_sources` and every row whose `subset` is not `commercial`. `EPISTEME_SFT_MIX_WEIGHTS` sets the mix (`source=weight,...`; empty means proportional to the tokens of each source). Tokens are whitespace tokens.

```python
from pathlib import Path
from episteme.config import get_settings
from episteme.sft.slice import build_slice

s = get_settings()
out = Path("<round folder>")
build_slice(s.corpus_root, out, target_tokens=<target tokens>, weights=s.sft_mix_weights,
            excluded=s.corpus_excluded_sources, seed=1)
```

Output: `<round folder>/stage_a/part-*.parquet` and `<round folder>/stage_a/manifest.json` (kind `slice`, with each input shard, its row and token counts, and a `config_hash`).

**3. Generate the Stage B batches.** Run `generate_batch` once per kind (`grounded_qa`, `tool_draft`, `rule_check`, `abstain`), each into its own folder. Set these keys in `.env` first (names only here): `EPISTEME_TEACHER_API_KEY`, `EPISTEME_TEACHER_MODEL`, `EPISTEME_TEACHER_BUDGET_TOKENS`, `EPISTEME_TEACHER_MAX_TOKENS`, `EPISTEME_TEACHER_REQUEST_TIMEOUT_S`. The endpoint is `TEACHER_BASE_URL` in `sources.env`. Start with a small budget.

```python
from episteme.sft.batch import generate_batch
from episteme.sft.teacher import Teacher

teacher = Teacher.from_settings(get_settings())
generate_batch(teacher, rows, "grounded_qa", 200, out / "stage_b" / "grounded_qa")
```

- **Input rows.** Every row needs an `id`. `grounded_qa`: `text`, `source`, `subset` (rows of the Stage A parts fit). `abstain`: also `reason` (`MAH data required` or `unverified`). `tool_draft`: `task`, `tool_calls` and `tool_results` (lookup results from the harness). `rule_check`: `document` (a PBRER draft, heading to body) with `source = pbrer_skeleton` and `subset = commercial`, and the `tool_results` the skeleton was built from (their claim sources are checked as for `tool_draft`, `02-data-sources.md` section 2.7.2). No code builds `tool_draft` or `rule_check` rows yet.
- **Licence gate.** A row that fails the licence rule is counted as `licence` or `licence_pending` and is never sent to the teacher.
- **Output.** `examples.jsonl` (kept examples, each with its source row, teacher and tool-schema hash), `requests.jsonl` (append-only ledger of paid requests) and `manifest.json` (kind `batch`: kept and rejected counts per reason, `budget_used`, `stopped`).
- **Stop and resume.** `stopped` is empty when `n` examples are kept, `exhausted` when the rows run out, `budget` at the token cap, `error` when an error ends the run. Run the same call again to resume: kept and paid rows are skipped, and the tokens in the ledger count against the budget. The files are never truncated. An earlier manifest is kept as `manifest.run-<k>.json`.

**4. Copy to the GPU host.** Copy these and nothing else:

- `<round folder>/stage_a/` (the parts and the slice manifest);
- `<round folder>/stage_b/<kind>/examples.jsonl` and `manifest.json` for each kind.

Keep `requests.jsonl` on the laptop as the audit record. Never copy `.env` or any key.

**5. Train (on the GPU host, out of repo scope).** Train in rounds: a small checked set, a round, a measurement, then the next batch. Write a manifest of kind `round` for each round (`episteme.sft.manifest.write_manifest`): the inputs with their manifests, the base model, the settings and the budget used. Keep a held-out split of the Stage B examples for evaluation.

**6. Export the GGUF.** Merge the adapter into the base model. Quantise to `Q4_K_M` and `Q5_K_M`. Write a model card with these fields (spec section 9.5):

- the base model and its licence;
- the training slice and the licence classes of its sources;
- the teacher (provider and model);
- the evaluation scores.

**7. Evaluate on the laptop.** Serve the GGUF with the llama.cpp server (OpenAI-compatible API, tool calls on). Set `EPISTEME_HARNESS_BASE_URL` to its `/v1` address; the harness loop (`episteme.harness.loop.run`) posts there. Then run the benchmark runner on the reviewed cases:

```bash
PGDATABASE=episteme_test .venv/Scripts/python.exe -m episteme.bench.runner --cases benchmarks/pbrer --out <scores folder>
```

- The runner reads the database read-only. It runs only cases with `reviewed_by_owner: true`; the others are counted as `skipped_unreviewed`.
- **Limit in v1.** The command line scores the deterministic skeleton, which is the baseline. A producer that drafts with the GGUF is not on the command line yet; code can pass one to `episteme.bench.runner.main(produce=...)`. Scoring the GGUF from the command line is deferred (drift log, 2026-11-10).
- No case files exist yet. The cases are built with `episteme.bench.pbrer_cases.build_cases` after the full loads, and the owner reviews each one.

### 6.5 SFT round 1 (proof round)

This section runs the first training round from the laptop to the measured result. Design: `docs/superpowers/specs/2026-12-08-sft-round1-design.md`. As built: `13-graphrag-design.md` section 9. Code: `src/episteme/sft/` (laptop), `src/episteme/train/` (GPU host), the configs in `train/configs/` and the Colab notebook `train/notebooks/r1_rehearsal.ipynb`.

Where each step runs:

| Steps | Where | Database |
|---|---|---|
| 1 to 7 | laptop | `episteme`, read-only |
| 8 | Colab free tier (T4) | none |
| 9, 10, 13, 15 | RunPod pod (A100 80 GB) | none |
| 11, 12, 14, 16 | laptop | `episteme`, read-only (step 12) |

One heavy job at a time on the laptop (section 4.8). The database never leaves the laptop. Only public data goes to the Hub, Colab and RunPod: the slice, the examples and tool results.

#### 6.5.1 Accounts, credentials and budget

The owner opens the accounts and adds the credit. Claude does not create accounts and does not handle payment.

- RunPod: an account with at most USD 65 of credit for GPU time.
- Hugging Face: a token with write access to private repositories.
- Google: an account for Colab.
- DeepSeek: the teacher key.

Credentials (names only; never write a value into the repository, a notebook, a log or a manifest):

| Name | Where it lives | Used by |
|---|---|---|
| `HF_TOKEN` | laptop environment or the `hf` CLI login; the Colab secret store; the RunPod pod environment | Hub pushes and downloads |
| `RUNPOD_API_KEY` | the `runpodctl` configuration on the laptop | pod start and stop from the laptop |
| `GOOGLE_CLOUD_PROJECT` | the `gcloud` configuration on the laptop | the `colab` CLI (optional; the browser works too) |
| `EPISTEME_TEACHER_API_KEY` | `.env` on the laptop only | teacher batches and trajectory capture |

CLIs: `hf`, `runpodctl`, `gcloud`, `colab`. The `train` package reads no environment key itself: `huggingface_hub` reads `HF_TOKEN`.

Budget (spec section 8):

| Item | Cap |
|---|---|
| Whole round (GPU and teacher) | USD 100 |
| Teacher (DeepSeek), all teacher jobs together | USD 35 |
| GPU credit on RunPod | USD 65 |

Stop rules:

- Every paid job has a hard time limit at the pod level: each command runs under `timeout`, and the job chain ends with `runpodctl stop pod`, so the pod stops itself, also after a failure (step 9). The config value `max_hours` is the soft limit inside training: the run saves and stops at it.
- Checkpoints go to the Hub at least every 30 minutes (`checkpoint_every_minutes`; a config with more than 30 is refused). A lost pod costs less than half an hour of training.
- After the first paid hour, use the measured throughput to estimate the whole round again. If the estimate is above USD 100, cut the 1.7B run first. If it is still above USD 100, cut the Stage A token count.
- Write the spend into the round notes after each job (step 16).

#### 6.5.2 Hub repositories

All repositories are private. The configs hold bare names; the training code adds the namespace of the token owner (`whoami`). Below, `<hf user>` is that namespace.

| Repository | Type | Content |
|---|---|---|
| `episteme-sft-r1-data` | dataset | `sft_r1/` (real round) and `sft_r1_rehearsal/` (rehearsal). The layout mirrors the `data/` folder of the configs. |
| `episteme-qwen3-4b-r1-cpt`, `episteme-qwen3-1.7b-r1-cpt` | model | Stage A: checkpoints, adapter, run manifest |
| `episteme-qwen3-4b-r1`, `episteme-qwen3-1.7b-r1` | model | Stage B: checkpoints, adapter, run manifest; after export also `merged/`, `gguf/`, `README.md` (model card) and `export.json` |
| `episteme-sft-r1-rehearsal-cpt`, `episteme-sft-r1-rehearsal-sft` | model | the Colab rehearsal |

Each stage has its own repository, so a resume never takes a checkpoint of the other stage.

A run keeps only the newest checkpoint on the Hub. After each push, the run deletes the old uploads (`prune_hub_history`, on by default). A prune never runs while a push of the same run is in flight. The prune keeps only the files that the `main` branch uses: do not keep files on other branches of a run repository. Do not run `export` into a run repository while its training run is still active. To keep the old uploads, set `"prune_hub_history": false` in the config. Old uploads cannot be downloaded again after a prune; a resume reads only `last-checkpoint`. Colab check (2026-12-19): 18 pushes left 7 files (2.74 GB, 0 old uploads), and `--resume` from the pruned repository worked.

#### 6.5.3 Steps

Set `EPISTEME_RAW_ROOT=D:/episteme/01_raw` on the laptop. Use one round folder outside `<corpus>/`: below it is `D:/episteme/sft_r1`, and the rehearsal folder is `D:/episteme/sft_r1_rehearsal`. Keep run logs in `D:/episteme/_runlogs/sft-r1/`.

**1. Materialise the corpus.** Section 6.1 (the `--sampled` mode), on `episteme`. It is a heavy job: run it alone. This step reads the real data, so it uses `episteme`, not `episteme_test`.

1. Check the server version: `select current_setting('server_version')` must give `19.x`.
2. Set `EPISTEME_SFT_MIX_WEIGHTS` to the approved mix: `pmc=0.82,openalex=0.08,bookshelf=0.04,europepmc_preprint=0.03,mesh=0.01,reactome=0.01,ontologies=0.01`. `europepmc_manuscript` and `uniprot` hold `text_mining` rows only, and `guidelines` holds `other` rows, so they have no commercial rows to sample.
3. Run a sample of 2,000,000 words, as shown in section 6.1 (`--target-words 2000000`), into a pilot corpus folder (`--out-root D:/episteme/sft_r1_pilot_corpus`).
4. Check the per-source table and the manifest. Look at `shortfall_words`, `dropped_contam` and `dropped_dup`.
5. Measure the Qwen3 tokens per word on this sample (step 2, items 2 and 3).
6. Set `--target-words` to 150 to 200 M Qwen3 tokens divided by the ratio.
7. Run the real corpus into `<corpus>/` with the same eval files.

**2. Build the Stage A slice.** `build_slice` reads the corpus of step 1 and counts whitespace words, not model tokens. So first measure the ratio of Qwen3 tokens to words:

1. Build a small pilot slice (for example 2,000,000 words) from the pilot corpus into `D:/episteme/sft_r1_pilot`.
2. On Colab, count the Qwen3 tokens and the words of 1,000 rows of one pilot part. Qwen3-4B and Qwen3-1.7B share the tokenizer.
3. Record the ratio in the round notes.
4. Set the word target: 150 to 200 M Qwen3 tokens divided by the ratio.
5. Build the real slice from the real corpus into the round folder.

```python
# Colab: tokens per word on 1,000 rows of a pilot part
import pyarrow.parquet as pq
from transformers import AutoTokenizer

tok = AutoTokenizer.from_pretrained("Qwen/Qwen3-4B")
rows = pq.read_table("<pilot part>.parquet", columns=["text"]).column("text").to_pylist()[:1000]
words = sum(len(t.split()) for t in rows)
tokens = sum(len(tok(t, add_special_tokens=False)["input_ids"]) for t in rows)
print(tokens / words)
```

```python
# laptop: the real slice
from pathlib import Path
from episteme.config import get_settings
from episteme.sft.slice import build_slice

s = get_settings()
build_slice(s.corpus_root, Path("D:/episteme/sft_r1"), target_tokens=<words>,
            weights=s.sft_mix_weights, excluded=s.corpus_excluded_sources, seed=1)
```

**3. Generate the teacher batches.** Run `generate_batch` (section 6.4 step 3) once per kind, each into `D:/episteme/sft_r1/stage_b/<kind>/`:

| Kind | Input rows | Ask for (n) |
|---|---|---|
| `grounded_qa` | one passage of each row of the Stage A parts: `passage_rows` (below) | 5,000 or a little more |
| `background` | rows of the Stage A parts | 2,000 or a little more |
| `abstain` | rows of the Stage A parts, each with `reason` (`MAH data required` or `unverified`) | 2,000 or a little more |
| `tool_question` | the seed rows of `tool_question_seeds` (below) | about 1,500 (the capture drops some) |

- The budget check reads the ledger of the job's own folder. Give each teacher job (these four and step 5) its share of USD 35, and set `EPISTEME_TEACHER_BUDGET_TOKENS` to that share in tokens before the job.
- After each job, add the `budget_used` of all batch manifests and write the sum in the round notes.
- `grounded_qa` rows: `episteme.sft.passages.passage_rows(<slice rows>, seed=1)` cuts each slice row with the passage search chunker (`EPISTEME_PASSAGE_MIN_WORDS`, `EPISTEME_PASSAGE_MAX_WORDS`) and keeps one passage, with the id `<article id>#<n>`. The teacher sees that passage and cites its id. The rendered `search_passages` reply holds it within `qa_tool_result_chars`; `convert` refuses a record whose passage the cap would cut (`invalid`). The passages of an article and the article row go to one split.
- `tool_question` seed rows: drug names from the database and literature topics (titles of the slice). Substances of the verification set are left out.

```python
from episteme.harness.qa.build_facts import DEFAULT_SET, load_set
from episteme.sft.trajectories import tool_question_seeds, verification_substances

verification = load_set(DEFAULT_SET)
seeds = tool_question_seeds(<psycopg connection to episteme>, <n drug>, <slice titles>,
                            verification_substances(verification), seed=1)
```

**4. Download MedQuAD and build its examples.** The download runs once per pinned commit (`MEDQUAD_COMMIT`); a second run is refused.

```python
from episteme.sft.medquad import build_examples, download

folder = download(s.raw_root, settings=s)
build_examples(folder, Path("D:/episteme/sft_r1/stage_b/medquad"), 3000, seed=1)
```

**5. Capture the `tool_use` trajectories.** The teacher runs as the agent model of the harness, on the laptop, against `episteme`. Set `EPISTEME_HARNESS_DISABLE_THINKING=0` for DeepSeek during this step only. Load the kept `tool_question` examples of step 3 as questions. The capture drops questions too close to the verification set, and runs that fail a harness check or the licence check. Article and passage evidence passes the licence check when its licence maps to `commercial` or marks no rights (missing, empty or `unknown`); any other marked licence (`CC BY-NC`, `text_mining`, `NLM` and so on) drops the run. When `finalize` removed statements, gaps or background items, the capture keeps the checked answer: the removed items go from the `final_result` call, without the "a statement was removed" gap note. A run with no statement left is dropped. `lineage.trimmed` and the manifest count `kept_trimmed` show these runs. A run whose last answer turn does not hold exactly one `final_result` call, or whose call does not match the checked answer, is dropped as `answer_mismatch`. Run the sample into its own folder: a re-run skips every question that has a `paid` line in the folder.

```python
from datetime import date
import json
from episteme.harness.qa.model import build_teacher_model
from episteme.harness.qa.run import reader_tools_factory
from episteme.reference.question_mcp import ReaderDB, reader_conninfo
from episteme.sft.examples import ToolQuestion
from episteme.sft.trajectories import capture_trajectories

lines = Path("D:/episteme/sft_r1/stage_b/tool_question/examples.jsonl").read_text("utf-8")
questions = [ToolQuestion(**json.loads(x)["example"]) for x in lines.splitlines() if x.strip()]
db = ReaderDB(reader_conninfo(s), s.passage_statement_timeout_s)
capture_trajectories(questions, Path("D:/episteme/sft_r1/stage_b/tool_use"), settings=s,
                     model_factory=lambda: build_teacher_model(s),
                     tools_factory=reader_tools_factory(db, s, date.today(), None),
                     verification=verification, budget_tokens=<tokens>, today=date.today())
```

`model_factory` builds a new teacher model for each question: each run has its own event loop, and a model used for a second run fails with "Event loop is closed" (status `error`).

`tool_use` records are training records already. One question gives two records (plan and answer), so 1,000 questions give up to 2,000 records.

**6. Convert and assemble.** `convert` renders the teacher batches and MedQuAD as training records. The harness kinds need the `translate_question` reply as the model sees it; take it from the harness tools on `episteme`. Then `assemble` samples each kind to its target and splits by source row (90/5/5). Pass `cpt_tokens` (the `tokens_kept` of the slice manifest), so the chat mix of Stage A is 5 percent of the slice.

```python
from episteme.harness.qa.evidence import EvidenceStore
from episteme.sft.dataset import DEFAULT_TARGETS, assemble, convert

tools = reader_tools_factory(db, s, date.today(), None)
b = Path("D:/episteme/sft_r1/stage_b")
paths = convert({k: b / k / "examples.jsonl" for k in ("grounded_qa", "abstain", "background", "medquad")},
                Path("D:/episteme/sft_r1/converted"),
                translate=lambda q: tools(EvidenceStore()).translate_question(q))
paths["tool_use"] = b / "tool_use" / "examples.jsonl"
assemble(paths, Path("D:/episteme/sft_r1/round"), targets=DEFAULT_TARGETS, seed=1,
         cpt_tokens=<tokens_kept of the slice manifest>)
```

Read `round/manifest.json`: the counts per kind and split, and the `shortfall` of each kind.

**7. Push the data repository.** Build the rehearsal data first: a small slice (for example 2,000,000 words) into `D:/episteme/sft_r1_rehearsal`, and `assemble` of the same converted files with small targets (for example 50 per kind and 20 for `tool_use`, so the train split holds a `tool_use` record) into `D:/episteme/sft_r1_rehearsal/round`. Then write the two model cards into the round folder: `D:/episteme/sft_r1/card-4b.json` and `D:/episteme/sft_r1/card-1.7b.json`, each with `round` (for example `"r1"`), `data_repo` (for example `"episteme-sft-r1-data"`), `slice_manifest_hash` (the `config_hash` of the slice manifest), `licence_classes` and `scores: {}`. `export` refuses a card without `round` and `data_repo`: a missing key fails after SFT in the pod chain. The upload puts them in `data/sft_r1/` on the pod, where step 9 reads them; the scores come after step 13. Then upload. Never upload `requests.jsonl` (the paid-request ledgers stay on the laptop as the audit record), `.env` or a key.

```bash
hf repos create <hf user>/episteme-sft-r1-data --repo-type dataset --private  # then check it is private: hf upload creates a missing repository public
hf upload <hf user>/episteme-sft-r1-data D:/episteme/sft_r1 sft_r1 --repo-type dataset --exclude "**/requests.jsonl"
hf upload <hf user>/episteme-sft-r1-data D:/episteme/sft_r1_rehearsal sft_r1_rehearsal --repo-type dataset --exclude "**/requests.jsonl"
```

**8. Rehearse on Colab.** Open `train/notebooks/r1_rehearsal.ipynb` in Colab with a T4 runtime. Put `HF_TOKEN` in the Colab secret store. Run all cells in one runtime: the SFT config starts from the merged CPT model on the runtime disk. The rehearsal uses Qwen3-0.6B in fp16. Record each check in the round notes:

1. The pinned versions of `src/episteme/train/requirements-r1.txt` install.
2. The chat template renders the tools, with thinking off (inspect one rendered sample). Every SFT example prompt ends with the empty think block. Record whether the training template is the inference template of the tests (`tests/train/data/qwen3_chat_template.jinja`).
3. The resume from the Hub works: the notebook kills the CPT run, deletes the local run folder, and starts again with `--resume`.
4. The Hub `last-checkpoint` `global_step` matches the newest local checkpoint.
5. The run manifest shows `pushes.checkpoint_jobs` above 0 and no failed push.
6. `save_pretrained_merged` works after 4-bit training (the `-merged` folder exists).
7. The SFT `output_dir` holds the final adapter.
8. The GGUF files of the Unsloth list of quants are where `export` looks for them (`export.json` lists `gguf/` files for `q4_k_m` and `q5_k_m`).
9. `mcq --limit 20` gives a result file.

Or run it from the laptop with the Colab CLI (`colab`, 0.8.1):

- Start the runtime: `colab new -s r1reh --gpu T4`.
- Run each notebook cell with `colab exec -s r1reh --timeout 0`. Give the code on stdin.
- Give the token with `--env "HF_TOKEN=$HF_TOKEN"`. Run the command in the shell where you sourced `.env` (`set -a; . ./.env; set +a`). Never type the value. This replaces the secret-store cell.
- Send the MedQA file with `colab upload`.
- At the end, run `colab stop -s r1reh`.
- On Windows, set `PYTHONIOENCODING=utf-8`. Unsloth prints emoji, and the CLI fails on cp1252.
- In Git Bash, set `MSYS_NO_PATHCONV=1`. Without it, `/content/...` becomes a Windows path.

The 2026-12-19 rehearsal used about 2.3 compute units.

Judge two open minors here and record the decision:

- Minor 2: after a resume on a new disk, CPT tokenizes the whole slice again. Note the time. If it is long for the real slice, keep the run folder on the pod volume.
- Minor 3: CPT merges a run that stopped at its time limit. Decide whether a partial Stage A is good enough to go on with.

Do not start step 9 until every check passes.

**9. Train on RunPod.** Start one pod: A100 80 GB, a CUDA 12 PyTorch template, a volume of at least 200 GB at `/workspace`, and `HF_TOKEN` in the pod environment. Work only under `/workspace`: a stopped pod keeps its volume, not its container disk.

- Do not `pip install` the repository package: its pins (`datasets`) conflict with Unsloth. Install `requirements-r1.txt` and run with `PYTHONPATH=src`.
- `export` needs cmake and a C++ compiler: Unsloth builds llama.cpp on the first GGUF save.
- Run CPT, its merge, SFT and export of one size on the same pod. SFT starts from `init_model`, the merged CPT folder on the pod disk, and `export` merges the SFT adapter onto it.
- Run the 4B model first, then the 1.7B model (cut the 1.7B run first when over budget).
- Export reads the card of its size: `data/sft_r1/card-4b.json` or `data/sft_r1/card-1.7b.json` (written in step 7).
- SFT trains one example per assistant turn: the prompt is the history as the server renders it at inference (thinking off), the loss is on the turn only. An example longer than `max_seq_len` (8192) is dropped, not cut. Read `counts.train_dropped_over_length` and `counts.train_examples` of the SFT run manifest: if the drops are more than 5 percent of `train_examples + train_dropped_over_length`, set `max_seq_len` to 16384 in the SFT config and run SFT again.
- The SFT run ends with the loss on the held-out split (`test_file`, `round/test.jsonl`): `metrics.test_loss` in the run manifest (spec 7.2). Record it in the round notes.
- The SFT `timeout` must cover `max_hours`, the evaluation of each epoch and the test evaluation (they run after the training clock stops). Per-turn examples make the validation and test sets about 3 times the record count. Read the evaluation time in the rehearsal and set the timeout from it: a kill during the test evaluation loses the run manifest and stops the chain before export.
- Round 1 (2026-12-19): both SFT runs used `max_seq_len` 16384 with `per_device_batch` 2 and `grad_accum` 8 (the same effective batch). The 4B SFT stopped at its 3 h `max_hours` after about 1.35 of 2 epochs, so its learning rate did not decay fully. The 1.7B SFT did all 3410 steps in about 2.1 h. Give the 4B SFT time for its full epochs (about 4.5 h on an A100 SXM).
- Round 1: CPT took 8.0 h (4B) and 3.1 h (1.7B); the whole chain was about 18 pod hours (USD 39.64). The pod stops itself: inside the pod, `runpodctl stop pod "$RUNPOD_POD_ID"` works with the pod's own key (`get pod` does not).

```bash
apt-get update && apt-get install -y cmake build-essential
cd /workspace && git clone --depth 1 --branch main <repository url> Episteme && cd Episteme
pip install -r src/episteme/train/requirements-r1.txt
export PYTHONPATH=src
hf download <hf user>/episteme-sft-r1-data --repo-type dataset --include "sft_r1/*" --local-dir data
(timeout 12.5h python -m episteme.train cpt --config train/configs/r1-qwen3-4b-cpt.json   && timeout 3.5h python -m episteme.train sft --config train/configs/r1-qwen3-4b-sft.json   && timeout 2h python -m episteme.train export --sft-run train/configs/r1-qwen3-4b-sft.json --card data/sft_r1/card-4b.json)   2>&1 | tee /workspace/r1-4b.log; runpodctl stop pod "$RUNPOD_POD_ID"
```

- Start the chain in `tmux` or with `nohup`, so it does not end with the SSH session. The pod stops itself when the chain ends, whatever the result. A failed step stops the chain.
- Then start the pod again (`/workspace` is kept) and run the same chain with `train/configs/r1-qwen3-1.7b-cpt.json` and `train/configs/r1-qwen3-1.7b-sft.json`, export with `--card data/sft_r1/card-1.7b.json` (CPT limit `timeout 6.5h`, log `/workspace/r1-1.7b.log`).

- After the first paid hour, read the steps per hour from the log and estimate the round again (stop rules, section 6.5.1).
- A lost pod: start a new one and run the same command with `--resume`. It downloads the Hub `last-checkpoint` of that stage.
- A lost volume after CPT: the merged CPT folder is gone. Run `cpt --resume`: it trains again from the last Hub checkpoint (at most 30 minutes) and writes the merged folder again. Then run SFT.
- After each job, write the wall hours and USD of the job into the round notes.

**10. Serve the GGUF on the pod.** Steps 10 to 13 need no A100: the GGUF files and `merged/` are on the Hub. Use a cheaper GPU pod for them when the price is lower. On every pod (the training pod too), download `gguf/*` and `merged/*` of each SFT repository (`hf download <hf user>/<repository> --include "gguf/*" "merged/*" --local-dir /workspace/models/<repository>`). The paths of steps 10 and 13 are in that folder.

Build llama.cpp `b12402` (the baseline build) with CUDA, and serve one model at a time:

```bash
export PATH=/usr/local/cuda/bin:$PATH HF_UI_VERSION=b12402
git clone --depth 1 --branch b12402 https://github.com/ggml-org/llama.cpp /workspace/llama.cpp
cmake -S /workspace/llama.cpp -B /workspace/llama.cpp/build -DGGML_CUDA=ON -DLLAMA_CURL=OFF -DCMAKE_CUDA_ARCHITECTURES=86 && cmake --build /workspace/llama.cpp/build --target llama-server llama-quantize -j
/workspace/llama.cpp/build/bin/llama-server -m <gguf> --host 127.0.0.1 --port 8080 -c 16384 -ngl 99 --jinja --no-webui --alias <EPISTEME_HARNESS_MODEL>
```

- The build needs `nvcc` on `PATH` (the PyTorch image keeps it in `/usr/local/cuda/bin`) and `HF_UI_VERSION`: the shallow clone cannot find the version of its web UI files, and the build stops without it. Set `CMAKE_CUDA_ARCHITECTURES` to the GPU (86 for A40 and A6000, 80 for A100, 89 for L40S and RTX 4090).
- Steps 12 and 13 need only the GGUF files once step 13 is done: download `gguf/*Q4_K_M.gguf` alone for a verify-only pod.
- To restart a server, use `pkill -x llama-server`. `pkill -f llama-server` also matches the SSH command that runs it and ends that session.

| Model | GGUF (Q4_K_M for all four) |
|---|---|
| Qwen3-4B base | the file of section 5.23.1 (check its sha256) |
| Qwen3-1.7B base | a Qwen3-1.7B Q4_K_M file; record its source repository, revision and sha256 in the round notes. Round 1 made it on the pod from `Qwen/Qwen3-1.7B` at `70d244cc86ccca08cf5af4e1e306ecf908b1ad5e`: `convert_hf_to_gguf.py --outtype bf16`, then `llama-quantize ... Q4_K_M` (b12402); sha256 `3dad4f583cb896fe27b1f7069207ff1b7f444891ffa29caff56c3cd9f1dc36e6`, the same on two pods |
| Qwen3-4B tuned | `/workspace/models/episteme-qwen3-4b-r1/gguf/episteme-qwen3-4b-r1.Q4_K_M.gguf` |
| Qwen3-1.7B tuned | `/workspace/models/episteme-qwen3-1.7b-r1/gguf/episteme-qwen3-1.7b-r1.Q4_K_M.gguf` |

The server listens on loopback only. Give each model its own alias, for example `qwen3-4b-base` and `qwen3-4b-r1`. PydanticAI chooses the tool-schema profile from this name, and the training records use the profile of `qwen3-4b` (`RENDER_MODEL` in `src/episteme/sft/render.py`). So start every alias with `qwen3-`, and do not put `o3`, `4o` or `4.1` in it.

**11. Open the SSH tunnel and set the harness keys.** On the laptop:

```bash
ssh -N -L 8080:127.0.0.1:8080 root@<pod address> -p <pod ssh port> -i <key file>
```

Then set, for each model:

- `EPISTEME_HARNESS_BASE_URL`: the tunnel end, `http://127.0.0.1:8080/v1` (the default).
- `EPISTEME_HARNESS_REQUEST_TIMEOUT_S`: fitted to GPU speed (for example 120). The trace snapshot records it.
- `EPISTEME_HARNESS_MODEL`: the alias of the served model.
- `EPISTEME_HARNESS_DISABLE_THINKING=1`: thinking off, as in the baseline.

Only prompts and tool results cross the tunnel. The database stays on the laptop.

**12. Run `verify --repeat` for each model.** Four runs: base and tuned, at both sizes. Use a separate `--out` for each run. The run is bound by the database (passage search up to 120 s), so the pod waits for many hours. Time the first run, multiply the pod hours by the hourly rate, and put the result into the estimate of the round (stop rules). Run step 13 on the pod during these runs: the GPU holds the GGUF server and one 16-bit model at the same time.

```bash
uv run python -m episteme.harness.qa verify --repeat --out D:/episteme/_runlogs/sft-r1/verify-<model>
```

- Round 1: each run took 48 to 100 minutes on an A40 (USD 0.59/h); the four runs and the benchmarks cost about USD 6.
- Run the four runs as one script in a process of its own (on Windows, `Start-Process` of Git Bash), not as a background task of an agent session: a session can end a background task when the laptop is low on memory, and the tunnel goes with it. A `verify` run cannot resume; a run whose tunnel dropped shows many `error` rows of about 2 s and must run again.
- Retry each SSH call (3 tries) and the tunnel. Do not stop the pod on a failure that can pass: a stopped RunPod pod can lose its GPU to another user, and then it cannot start again ("not enough free GPUs on the host machine"). Round 1 lost two pods that way and set up a third. Stop the pod only when the work is done or failed for good.
- An `error` row with `exceed_context_size_error` is a conversation longer than the server context (`-c 16384`). It counts as an error for the model: do not raise `-c` for one model only.

**13. Score the evaluation-only benchmarks on the pod.** Run this step while step 12 runs. Copy the MedQA (4-option test split, JSONL), MedMCQA (dev split, JSONL) and PubMedQA (PQA-L, `ori_pqal.json`) files to `/workspace/mcq/` with `scp`. The operator supplies these files. They are evaluation only: never under `01_raw`, never in training data. Run each benchmark for the four models, with the same data file and the same `--limit` for base and tuned:

```bash
python -m episteme.train mcq --model Qwen/Qwen3-4B --revision <commit> --benchmark medqa --data /workspace/mcq/<medqa file> --out /workspace/eval/qwen3-4b-base-medqa.json
python -m episteme.train mcq --model /workspace/models/episteme-qwen3-4b-r1/merged --benchmark medqa --data /workspace/mcq/<medqa file> --out /workspace/eval/qwen3-4b-r1-medqa.json
```

- MedMCQA: check whether `cop` counts from 1 or 0 and set `--cop-base`.
- Copy `/workspace/eval/` to the laptop.
- Put the accuracies into `data/sft_r1/card-4b.json` and `data/sft_r1/card-1.7b.json` (`scores`, `{"base": x, "tuned": y}` per benchmark) and upload each card alone: `python -m episteme.train export --sft-run <SFT config> --card data/sft_r1/card-<size>.json --card-only`. It also writes the new README hash into `export.json`.
- `--card-only` needs no GPU and no training packages: run it on the laptop with `uv run` and the repository config (`train/configs/r1-qwen3-<size>-sft.json`; only its stage and `hub_repo` are read). It updates `export.json` only when the file is in `--out-dir`: download `export.json` from the model repository into that folder first. Write the round manifest (step 16) before, and put its hash into the card as `round_manifest_hash`. The hash is the `config_hash` that `write_manifest` returns, not the sha256 of the file. The card file must give `round` (for example `"r1"`) and `data_repo` (for example `"episteme-sft-r1-data"`). `render` refuses a card without them (`KeyError`).

**14. Apply the keep rule.** On the laptop, once per size. Always pass the three benchmark files on both sides: without all three the model is not kept (reason `no benchmark evidence`).

```bash
uv run python -m episteme.harness.qa compare --base <base verify dir> --tuned <tuned verify dir> --base-mcq <3 files> --tuned-mcq <3 files> --out D:/episteme/_runlogs/sft-r1/compare-<size>.json
```

Exit 0: the tuned model is kept. Exit 1: it is not kept. Exit 2: an input cannot be read, or the base and tuned benchmark files differ in benchmark, `n` or `limit`. The Markdown table is written next to the JSON.

**15. Stop the pod.** Stop it as soon as the last `verify --repeat` run and the last `mcq` run end (`runpodctl stop pod <pod id>`). A stopped pod still pays for its volume: remove the pod when the round is closed and the Hub holds every result.

**16. Write the round manifest.** Use `episteme.sft.manifest.write_manifest` with kind `round`. Record:

- the inputs: the slice, batch, convert, round, run and export manifests, each with its `config_hash`;
- the GPU hours and USD of each job, and the total;
- the teacher tokens and USD (the sum of `budget_used`);
- the rehearsal checks and the minor decisions of step 8;
- the four `verify --repeat` folders, the benchmark files and the two keep decisions.

Keep it in `D:/episteme/_runlogs/sft-r1/` and upload it to the data repository. Report the round to the owner: all four models side by side, kept or not.

### 6.6 SFT round 2

This section runs round 2: ontology term search, harness fixes, a new verify set, teacher practice runs, SFT from the round 1 CPT models, and the keep rule r2. Design: `docs/superpowers/specs/2026-12-21-sft-round2-design.md`. Plan: `docs/superpowers/plans/2026-12-21-sft-round2.md`. Code: `src/episteme/data/ontologies/` (terms), `src/episteme/sft/round2.py` (data plan), `src/episteme/harness/qa/` (harness, verify, judge, compare), the plan file `train/sft/r2-round.json` and the configs `train/configs/r2-qwen3-4b-sft.json` and `train/configs/r2-qwen3-1.7b-sft.json`. The drift log (2026-12-21, round 2) holds the rulings.

Where each step runs:

| Steps | Where | Database |
|---|---|---|
| 1 to 4 | laptop | `episteme_test`, then `episteme` |
| 5 to 10 | laptop | `episteme`, read-only (step 5 only checks the set) |
| 11 | RunPod pod (A100 80 GB) | none |
| 12 to 14, 16 | evaluation pod and laptop | `episteme`, read-only (step 13) |
| 15 | laptop | none (reads result files) |
| 17 to 19 | laptop | none |

One heavy job at a time on the laptop (section 4.8). The accounts, the credentials and the Hub rules of sections 6.5.1 and 6.5.2 apply. The Hub repositories of round 2 are private: `episteme-sft-r2-data` (dataset), `episteme-qwen3-4b-r2` and `episteme-qwen3-1.7b-r2` (models). Set `EPISTEME_RAW_ROOT=D:/episteme/01_raw`. Use the round folder `D:/episteme/sft_r2` and keep run logs in `D:/episteme/_runlogs/sft-r2/`.

#### 6.6.1 Budget and stop rules

| Item | Cap (USD) |
|---|---|
| Whole round, all in (owner 2026-12-20) | 120 |
| Teacher capture | 50 to 60 |
| SFT of both sizes and export | 25 to 35 |
| Evaluation pods | 10 to 15 |
| Contingency | about 15 |

- The item ranges are not additive: the cap is USD 120 all in.
- The USD 120 include the RunPod balance that carries over from round 1 (USD 34.17 on 2026-12-21).
- Spend no money at the Hub: no recurring plan. Prune old uploads (section 6.5.2).
- Before the first teacher run, do OWNER GATE 2 (step 7). Before any spend above the cap, stop and ask the owner.
- Write the spend into the round notes after each job.

#### 6.6.2 Steps

**1. Apply migration 0024.** Do it on `episteme_test`, then on `episteme`. First confirm that `select current_setting('server_version')` gives `19.x` (section 2.2). Apply only `0024_ontology_terms` as `episteme_sys_admin`, with the command of section 5.20.1 step 1 and `for f in 0024_ontology_terms`. Expect `migrations-applied`. The migration creates `episteme.onto_term` and `episteme.onto_term_vec`, the function `episteme_api.find_terms`, and the limit family `terms` (10, 50). Then run the roles file (section 5.19.1 step 2) and the settings sync:

```bash
PGDATABASE=episteme python -m episteme.reference.api_settings sync
```

Expect `30 limits`.

**2. Load the terms.** The raw files are in `01_raw/ontologies/` (MONDO, HPO, GO) and `01_raw/reactome/`. Run a sample first, one system at a time:

```bash
PGDATABASE=episteme_test python -m episteme.data.ontologies.load_terms --raw-root D:/episteme/01_raw --system mondo --sample 500
```

Check the row counts with ANALYZE, not a full count. Then load each system on `episteme`, without `--sample`:

```bash
PGDATABASE=episteme python -m episteme.data.ontologies.load_terms --raw-root D:/episteme/01_raw --system mondo
```

Repeat for `hpo`, `go` and `reactome`. A system that is loaded for the same release is skipped; `--force` loads it again. Loaded releases (2026-12-21): MONDO `releases/2026-10-06`, HPO `hp/releases/2026-09-01`, GO `releases/2026-07-26`, Reactome sha `f6d7a2bf89b5`. Obsolete elements are not current. The load keeps their replacement pointer.

Licence of each system, as the loader records it:

| System | Licence | Subset |
|---|---|---|
| `go` | CC BY | `commercial` |
| `mondo` | CC BY | `commercial` |
| `hpo` | `unknown` | `open_metadata` (HPO terms of use: flagged for the release review) |
| `reactome` | CC0 | `commercial` |
| `mesh` | public domain (governance override) | `commercial` |

**3. Embed the terms.** The vectors use MedCPT (article encoder for the terms, query encoder for the question). One heavy job: run it alone, in a process of its own (not as a background task of an agent session). On this laptop (CPU) it runs at about 8 to 9 texts per second, so the full run takes about 11 hours. It restarts where it stopped. Run a sample first:

```bash
PGDATABASE=episteme_test python -m episteme.data.ontologies.embed_terms --system hpo --limit 200
PGDATABASE=episteme python -m episteme.data.ontologies.embed_terms --system mondo
```

Repeat for `hpo`, `go` and `reactome`. `--batch` sets the elements per transaction (default: the setting `EPISTEME_ONTO_EMBED_BATCH`, 32); `--limit` sets the most elements per system. Run `ANALYZE episteme.onto_term, episteme.onto_term_vec` at the end. Read the log in `D:/episteme/_runlogs/sft-r2/embed_terms.log`.

**4. Tune `find_terms`.** The `score` of a vector term is a cosine (-1 to 1) of the MedCPT query encoder on both sides, not the raw inner product of the database. `find_terms` asks the database for `find_terms_candidates` candidates (environment key `EPISTEME_FIND_TERMS_CANDIDATES`, default 50, allowed 1 to 50), encodes the query once, encodes the `label` and the `matched_text` of the candidates in one call, scores each candidate with the better of the two cosines, sorts by score, and returns them all to the rule; `find_terms` keeps the first `find_terms_keep` (`EPISTEME_FIND_TERMS_KEEP`, default 10, allowed 1 to the candidate count) after the rule. The thresholds below apply to the cosine score. An exact match has no score and skips the re-score. `find_terms` returns `no conclusive match` when the best score is under `find_terms_min_score` or when the best element leads the best other element of its own system by less than `find_terms_min_margin` (the same concept in two vocabularies is not a near tie) (settings; environment keys `EPISTEME_FIND_TERMS_MIN_SCORE` and `EPISTEME_FIND_TERMS_MIN_MARGIN`; the defaults are 0.95 and 0.03, tuned on 2026-12-22 with the rulings R15 and R16; R16 chose them inside the R15 best set, not the tie-break pair that the command prints). The conclusive rule looks at all re-scored candidates (up to `find_terms_candidates`); `find_terms` applies the rule first and then keeps the first `find_terms_keep` terms. The thresholds come from the entries of the verify set that are marked `tune: true` and carry `find_text` and `find_systems`:

```bash
uv run python -m episteme.harness.qa tune-terms --set tests/reference/data/qa_verification_r2.json
```

The command prints the chosen pair with its right and wrong counts, the best pairs (each with right and wrong counts) and the outcome of each entry. It changes nothing. The pair is chosen by ruling R15: fewest wrong conclusive answers first (a `db_only` or `both` entry that is conclusive with a top element that is not expected, or a conclusive `no_answer_db` entry), then most right answers, then the higher `find_terms_min_score`, then the higher `find_terms_min_margin`. Report the tune rows and the held-out vector rows apart. Write the pair into the settings defaults (`config.py`) or into the `.env` keys. Then run `sync` again (step 1). The score rows of the verify set are the entries without `tune`: they are not used for the thresholds.

The model sends the medical name of a concept to `find_terms` when it knows one, the most specific name first. When `find_terms` gives no conclusive match, it tries the broader medical name, then the described words (owner, OWNER GATE 1, 2026-12-22). A verify entry can have `fallback_elements`: a broader term that is accepted only when the specific term is not found. The row field `element_level` is `specific` or `fallback`. The summary key `element_fallback` counts the fallback answers apart. In `tune-terms`, a conclusive top element in `fallback_elements` counts as right. Training must not hold the ids of `fallback_elements`. Entry db-03 has `HP:0001319` (Neonatal hypotonia) first and `HP:0001252` (Hypotonia) as fallback.

**5. Build the verify set and run the baseline.** The set `tests/reference/data/qa_verification_r2.json` has five kinds: `both`, `model_only`, `db_only`, `no_answer_model`, `no_answer_db` (spec 7.1). The owner approves the fixed set (OWNER GATE 1). Do not change the set after the approval. Check each `no_answer_db` question against the database: no element may be above the thresholds. Do not run the base models here: this needs a paid pod and a paid judge call before OWNER GATE 2. The baseline is the base-model run of step 13, which runs all four models with `--judge`.

**6. OWNER GATE 1: done.** The owner approved the verify set before the teacher capture. Do not start step 7 without this approval.

**7. OWNER GATE 2: DeepSeek top-up.** Send a push notification to the owner. Ask for a DeepSeek top-up of about USD 55 to 60. The balance on 2026-12-21 was USD 4.99. Then wait. Do not start a teacher run before the owner confirms the top-up. The price in `train/sft/r2-round.json` (`teacher_usd_per_m_tokens` 0.54) is the round 1 blended upper bound: check the current DeepSeek price before this gate, and change the plan file when it differs. `budget_tokens` (100 M) must stay below the budget in USD divided by the price (the plan check refuses a value above it).

**8. Pilot: 50 runs of each kind.** The plan `train/sft/r2-round.json` holds seven question kinds: the five of the verify set, `drug_fact` and `literature`. The pilot runs `pilot.per_kind` (50) questions of each kind. Its results size the full capture, so the pilot comes before the cost check. (The first plan had a sample of 20 runs; the pilot of 50 per kind replaces it, ruling R11.)

1. Print the pilot counts: `uv run python -m episteme.sft.round2 counts --pilot`.
2. Write the topic files. For `literature`: one topic per line (titles of the slice, as in round 1). For `no_answer_model`: a JSONL file of `{"source", "topic"}` rows, with the sources `loinc`, `edqm` and `after_cutoff` (topics of sources that were left out of training and that no tool reaches; events after the data cut-off). The controller supplies this file.
3. Write the pilot seed rows:

```bash
uv run python -m episteme.sft.round2 seeds --pilot --out D:/episteme/sft_r2/pilot/seeds.jsonl --literature-topics D:/episteme/sft_r2/literature_topics.txt --no-answer-topics D:/episteme/sft_r2/no_answer_topics.jsonl
```

4. Turn the seed rows into questions with `generate_batch`, kind `tool_question`, as in section 6.5 step 3. Give the job its share of the budget: set `EPISTEME_TEACHER_BUDGET_TOKENS` before the job. Questions near the verify set are dropped by the capture.
5. Capture the runs. Capture has no command line: run `capture_trajectories` as in section 6.5 step 5, with `verification=load_verification(2)` and the folder `D:/episteme/sft_r2/pilot/tool_use`. Set `EPISTEME_HARNESS_DISABLE_THINKING=0` for DeepSeek during capture only.

```python
from datetime import date
import json
from pathlib import Path
from episteme.harness.qa.model import build_teacher_model
from episteme.harness.qa.run import reader_tools_factory
from episteme.reference.question_mcp import ReaderDB, reader_conninfo
from episteme.sft.examples import ToolQuestion
from episteme.sft.round2 import load_round2
from episteme.config import get_settings
from episteme.sft.trajectories import capture_trajectories, load_verification

s = get_settings()
plan = load_round2()
verification = load_verification(2)
lines = Path("D:/episteme/sft_r2/pilot/tool_question/examples.jsonl").read_text("utf-8")
questions = [ToolQuestion(**json.loads(x)["example"]) for x in lines.splitlines() if x.strip()]
db = ReaderDB(reader_conninfo(s), s.passage_statement_timeout_s)
capture_trajectories(
    questions,
    Path("D:/episteme/sft_r2/pilot/tool_use"),
    settings=s,
    model_factory=lambda: build_teacher_model(s),
    tools_factory=reader_tools_factory(db, s, date.today(), None),
    verification=verification,
    budget_tokens=plan["budget_tokens"],
    today=date.today(),
)
```

   The capture keeps a run only when its plan names at most 3 tools. It drops a run that fails a harness check, a run with a repeated statement, and a run that fails the licence check (section 6.5 step 5; `_licence_allowed` and `_term_allowed` in `src/episteme/sft/trajectories.py`). Use a new folder for each run. A re-run skips each question that has a `paid` line in the folder.

**8a. Pilot result and fixes (Task 16, 2026-12-23).** The first pilot ran 347 runs. It kept 181 runs and used 14.3 M tokens. The sizing gave 520 kept rows of 2182 wanted. At these rates the full capture costs about ten times the teacher budget. Task 16 fixes the cause:

- The plan size is 3 tools (`EPISTEME_QA_MAX_HOPS`, was 5).
- The plan prompt tells the model when to use memory and when to use a lookup. It names one search tool for a literature question.
- The answer prompt tells the model to call only the planned tools, and to call each search tool at most twice. It gives the answer for a question that needs an exact value and has no tool.
- The question writer asks for one fact of a drug, for mechanism questions in the `model_only` kind, and for guideline contents for an event after the cut-off.
- A `no_answer_model` run is kept when its status is `no_supported_answer` and it has a gap. Background text is allowed. The reject reason `no_answer_status` replaces `no_answer_with_background`.
- The ledger shows more. A `paid` line of a run that ended at a limit has `limit` (`type` and `reason`). An `outcome` line of a rejected run has `detail`.

Run the pilot again:

1. Write about 15 questions for each kind that the fixes changed, and 10 for each other kind.
2. Use a new output folder, for example `D:/episteme/sft_r2/pilot2`.
3. Run the capture off-peak (see the rule below). Keep the cost under USD 2.
4. Write the results file as in step 9.
5. Run `round2 size` again.

Re-pilot result (2026-12-23): 90 runs, 67 kept, 1.79M tokens. Tokens per kept run: literature 28k, drug_fact 22k, model_only 44k, no_answer_model 35k, both 39k, db_only 10k, no_answer_db 20k. `round2 size`: 3000 kept rows need 89.1M of 100M tokens.

The re-pilot led to two more fixes (spec section 13.1). (1) Background may hold names with digits (IL-18, CYP3A4, type 2 diabetes). `check_background` and the answer rule block exact values (dose, count, rate, date, year, code, id, decimal), not digits. (2) A `drug_fact` seed is a substance with at least one record in the latest release of an approval dataset (`fda_drugsfda`, `ema_medicines`, `ema_article57`, `ema_outside_eu`). A short check of about 20 `drug_fact` and `model_only` runs follows these fixes.

Off-peak rule: run the teacher capture only outside the DeepSeek peak hours. The peak hours are 01:00-04:00 and 06:00-10:00 UTC, Monday to Friday.

**9. Cost check, then the full capture.** After the pilot, read `requests.jsonl` and `examples.jsonl` of the pilot folder. For each question kind, count the paid runs (`event` `paid`, field `question_kind`) and the mean `tokens` of a paid run. The `outcome` lines have no `question_kind`: join each `outcome` line to its `paid` line on `id`, then count the kept runs (`outcome` `kept`) per kind. Write the result as JSON (`{"both": {"runs": 50, "kept": <n>, "mean_tokens": <n>}, ...}` for all seven kinds) and size the capture:

```bash
uv run python -m episteme.sft.round2 size --pilot-results D:/episteme/sft_r2/pilot/results.json
```

The command prints the seed counts per kind, `kept_rows` (the `tool_use` target for `assemble`), `expected_tokens` and the shares (`tool_use_share`, `lookup_share`: the lookup kinds only, and `abstain_share`). It refuses when a kind was never kept (fix its questions or rules first), when the shares cannot be met, or when `budget_tokens` pays for too few rows. Compare `expected_tokens` times the price with USD 50 to 60. If it is above, stop and ask the owner. Then write the full seed rows with the same command as step 8, without `--pilot` (the counts come from the sizing: copy them into `full_seeds` of the plan file first; `questions` stays as it is, because it is the mix that `size` reads), generate the questions, and capture them into `D:/episteme/sft_r2/stage_b/tool_use`. The teacher cap for the whole capture is USD 60. After each job, add the `budget_used` of the batch manifests and write the sum into the round notes. After a new sizing, write the new counts into `full_seeds` again. The re-test after Task 17 (2026-12-23) gave 20 runs, 16 kept and 370k tokens. The owner approved the full capture (about 89M tokens, teacher cap USD 60).

**Full capture: one process, and the re-run (owner 2026-12-26).** The first full capture ran in slices of 150 questions (`run_sliced_capture.sh`). Each slice was a new process. The reason was a memory leak: a torch call from a new worker thread left 3 native threads and about 50 MB behind, and one process stopped with exit 139 after 3,157 runs. `QuestionService` now runs every model call on one worker thread (spec section 13.2). One process is enough: do not slice the capture. Watch the memory of the process at the start. After the merge, do the re-run in four steps. The re-run uses the code of this change. The last part of the capture data comes from this code.

  - **(a) Select the 73.** Read `stage_b/tool_use/requests.jsonl`. Take each `outcome` line with `reason` `tool_use_mismatch`. Join it to the `paid` line with the same `id`. Keep the question when its `question_kind` is `no_answer_model`. Write the `tool_question` lines of these questions, in the original order, to one file in `D:/episteme/sft_r2/stage_b/tool_use_rerun`. Keep the list of the 73 ids in the same folder, for audit.
  - **(b) Run the 378 unpaid questions.** These are the questions that have no `paid` line in `stage_b/tool_use/requests.jsonl`. Run them into `D:/episteme/sft_r2/stage_b/tool_use` with `budget_tokens` 95,000,000 (the value of the first full capture). The ledger of this folder skips the paid ids, and its budget counts the 77.35 M tokens that are already used, so the cap holds.
  - **(c) Run the 73.** Run them into `D:/episteme/sft_r2/stage_b/tool_use_rerun` with `budget_tokens` 3000000 (73 questions at about 35 k tokens, plus a margin). The folder has its own ledger.
  - **(d) Join before step 10.** Do not pass the two folders to `assemble` separately (see step 10).

**10. Convert, assemble and upload the data.** Before `assemble`, join `stage_b/tool_use/examples.jsonl` and `stage_b/tool_use_rerun/examples.jsonl` into one file (`stage_b/tool_use_joined.jsonl`) and pass that file as `paths["tool_use"]`. Convert the reused round 1 batches (`grounded_qa`, `background`, `medquad`, `abstain`) as in section 6.5 step 6. Do not reuse the round 1 `tool_use` records: they teach plans of 5 tools. Assemble with the targets and the share bounds of the plan:

```python
from episteme.sft.dataset import assemble
from episteme.sft.round2 import load_round2

plan = load_round2()
asm = plan["assemble"]
targets = dict(asm["targets"]); targets["tool_use"] = <kept_rows of the sizing>
paths["tool_use"] = Path("D:/episteme/sft_r2/stage_b/tool_use_joined.jsonl")  # the joined file (see above)
assemble(paths, Path("D:/episteme/sft_r2/round"), targets=targets, seed=1,
         max_share=asm["max_share"], min_lookup_share=asm["min_lookup_share"],
         train_estimate={"epochs": 2, "max_seq_len": 16384, **plan["train_estimate"]})
```

`assemble` refuses a round in which the lookup records are under 30 percent of the train records or `abstain` is over 8 percent. A lookup record belongs to a run that called a tool other than `final_result`; `model_only` and `no_answer_model` runs call none, so they do not count. Read `round/manifest.json`: the counts (`train_lookup` is the lookup record count), `lookup_share`, the `shortfall` of each kind, and `train_tokens` (the estimate for the `max_hours` of the configs). Write the two model cards (`card-4b.json`, `card-1.7b.json`, as in section 6.5 step 7), with `round` "r2" and `data_repo` "episteme-sft-r2-data". Upload the folder, without `requests.jsonl`:

```bash
hf repos create <hf user>/episteme-sft-r2-data --repo-type dataset --private  # then check it is private: hf upload creates a missing repository public
hf upload <hf user>/episteme-sft-r2-data D:/episteme/sft_r2 sft_r2 --repo-type dataset --exclude "**/requests.jsonl"
```

**11. Train and export on one A100 pod, 4B first.** Start one pod as in section 6.5 step 9 (A100 80 GB, a volume of at least 200 GB, `HF_TOKEN` in the pod environment, the same install rules). Round 2 has no CPT step. SFT starts from the merged round 1 CPT model (`init_model` in the configs: `data/sft_r1/runs/r1-qwen3-<size>-cpt-merged`). The round 1 CPT repositories (`episteme-qwen3-<size>-r1-cpt`) hold the adapter, not a merged model. Make the merged folder on the pod first. Download the CPT root adapter (the final step; for the 4B, `counts.steps` 1540 in its `manifest.json`). Load it with `FastLanguageModel.from_pretrained(<CPT repo>)`: the adapter is loaded onto the pinned `base_model` revision of the round 1 CPT config. Merge it with Unsloth `save_pretrained_merged(<dir>, tokenizer, save_method="merged_16bit")` into `init_model`. Do not use `cpt --resume`: it trains again and pushes into the round 1 repositories. Then download the data:

```bash
hf download <hf user>/episteme-sft-r2-data --repo-type dataset --include "sft_r2/*" --local-dir data
(timeout 6h python -m episteme.train sft --config train/configs/r2-qwen3-4b-sft.json && timeout 2h python -m episteme.train export --sft-run train/configs/r2-qwen3-4b-sft.json --card data/sft_r2/card-4b.json) 2>&1 | tee /workspace/r2-4b.log; runpodctl stop pod "$RUNPOD_POD_ID"
```

- The 4B config has `max_hours` 5 and 2 epochs: the 4B run needs its full epochs (about 4.5 h on an A100 SXM). The `timeout` covers `max_hours`, the evaluation of each epoch and the test evaluation (section 6.5 step 9).
- Then run the same chain with `train/configs/r2-qwen3-1.7b-sft.json` (`max_hours` 3) and `--card data/sft_r2/card-1.7b.json`.
- Read `counts.train_dropped_over_length` and `metrics.test_loss` of each run manifest and write them into the round notes.
- A lost pod: start a new one and run the same command with `--resume`.
- The Hub keeps only the newest checkpoint (section 6.5.2). Do not export into a run repository while its run is active.

**12. Evaluation pods.** Follow section 6.5 steps 10 and 11 (llama.cpp `b12402`, one model at a time, loopback server, SSH tunnel, harness keys) with the round 2 repositories. Use the lessons of round 1: retry each SSH call (3 tries) and the tunnel, never stop a pod on a failure that can pass, use `pkill -x llama-server`, download only the `gguf/*Q4_K_M.gguf` file on a verify-only pod, run the verify runs in a process of their own. Use the same serving settings for base and tuned models. Four models are evaluated: the two base models and the two tuned models.

**13. Run `verify --repeat` with the judge.** For each of the four models, with its own `--out`:

```bash
uv run python -m episteme.harness.qa verify --repeat --set tests/reference/data/qa_verification_r2.json --judge --out D:/episteme/_runlogs/sft-r2/verify-<model>
```

`--judge` sends the answers of `model_only` and `no_answer_model` questions to the teacher model with a fixed rubric (paid; about USD 1 to 2 per round; settings `judge_max_tokens` and `judge_temperature`). Without a judge result, `compare --rule r2` does not keep a model. The checks by rule are: the element ids of the `both` and `db_only` questions, the gaps of the `no_answer_*` questions, and the invented values. Statuses to know: `over_context` (a run that would pass the 16,384-token context ends with this status, not a server error), and the strict rule that a value in `background` is an invented value. A model-only run ends with `no_supported_answer`: this is not a failure for `model_only` questions. The judge reads the `Background` list that follows `No supported answer.` as the answer (`FORMAT_RULE` in `src/episteme/harness/qa/judge.py`). A run that was judged before this rule can have a false "no answer" verdict. No command only re-judges: `verify --judge` runs the whole set again, with the model served. The `FORMAT_RULE` text also says that a gap which states plainly that the model does not know counts as saying so; `MODEL_ONLY_RULE` (only for `model_only`) says that an answer with no Background items gives no medical content. Run the round 1 set once for each tuned model as a regression record, not as a gate.

**14. Benchmarks.** As in section 6.5 step 13: MedQA, MedMCQA and PubMedQA, full sets, for the four models. Reuse the same base benchmark files of round 1 (same files, same `n`). Run the benchmarks of the two tuned models with the same data files and the same `--limit`.

**15. Apply the keep rule r2.** Once per size:

```bash
uv run python -m episteme.harness.qa compare --rule r2 --base <base verify dir> --tuned <tuned verify dir> --base-mcq <3 files> --tuned-mcq <3 files> --out D:/episteme/_runlogs/sft-r2/compare-<size>.json
```

A model is kept when all of these hold:

- the tuned model has 0 invented values on the non-tune rows, on both passes;
- the tuned model is better than its base on at least `r2_min_better` (2) of the 3 shares (correct element, honest no-answer, model-only), each by at least `r2_share_margin` (0.05);
- the benchmark guard holds: no benchmark is more than 3.0 points below the base;
- the judge results are present.

Exit 0: kept. Exit 1: not kept. Exit 2: an input cannot be read, or the benchmark files differ in benchmark, `n` or `limit`. Always pass the three benchmark files for both models.

**16. Stop the pods.** Stop each pod when its work is done (section 6.5 step 15). Remove the pods when the round is closed and the Hub holds every result.

**17. Owner spot-check.** Give the owner 10 judged answers of each model (the tuned and the base models) from the `sheet.md` of the verify runs. The owner confirms or corrects the judge. Write the result into the round notes.

**18. Round manifest.** Use `episteme.sft.manifest.write_manifest` with kind `round`. Record the manifests with their `config_hash` (batch, round, run and export), the GPU hours and USD of each job, the teacher tokens and USD, the thresholds of `find_terms`, the verify folders, the benchmark files and the two keep decisions. Keep it in `D:/episteme/_runlogs/sft-r2/` and upload it to the data repository. Put its `config_hash` (the value that `write_manifest` returns, not the sha256 of the file) into each card as `round_manifest_hash`. The card file must also give `round` (for example `"r2"`) and `data_repo` (for example `"episteme-sft-r2-data"`). `render` refuses a card without them. Upload the card (`export ... --card-only`, section 6.5 step 13).

**19. Report to the owner.** All four models side by side, kept or not, with the spend against USD 120. The release review (licence audit including the HPO terms of use, teacher terms, model card with a medical disclaimer, gated access) comes after round 2.

#### 6.6.3 Re-verify after the harness fixes (4B only, owner 2026-12-27)

The owner reviewed the round 2 traces. The work now uses the 4B only: one working model that also runs on a laptop. The 1.7B is dropped.

1. Phase 0 changes the harness only (section 5.23.4, the four changes). It spends no money.
2. The offline replay of the new checks on the round 2 traces is not possible. The traces keep the tool results as a digest only. A removed statement has its text and its cites, but not the label or the text of its cited evidence. The word overlap, the term label and the gap hay all need them. A partial replay would give a wrong estimate, so none was built.
3. Phase 1 runs `verify --repeat` again, with the judge, for the round 2 4B and the 4B base, with the fixed harness and the judge of PR 164. The two numbers to read are `invented` and `element_ok`. Before the fixes, the 4B r2 had 80 invented values (72 were copies of the checker's own message) and the 1.7B r2 had 22 (16 copies).
4. The keep rule r2 and the spend rules of section 6.6.1 do not change. Ask the owner before any spend above the cap.
5. Phase 1 result (4B r2 Q4_K_M only; the owner dropped the base and 1.7B comparison): `invented` 2, `element_ok` 30/36, `no_answer_ok` 14/22, `model_only_ok` 7/14. The 2 invented values were the checker's own numbers copied into a gap (both-09). Four LOINC rows said "no source of this run gives the LOINC code" and gave no code; the judge failed them for the wording.
6. Phase 1 follow-up (section 5.23.4: judge rule and checker text in a gap). Score the same traces again with no pod. Run from the repository root:

```bash
uv run python -m episteme.harness.qa verify --rejudge D:/episteme/_runlogs/sft-r3/phase1/verify-qwen3-4b-r2/results.json --out D:/episteme/_runlogs/sft-r3/phase1/rejudge
```

The command needs the teacher settings (the judge is a paid call) and writes `rejudge/results.json`. Read `invented`, `no_answer_ok` and `model_only_ok` there. The command also prints how many rows kept their stored values.

---

## 7. Verify

| Command | What it tells you |
|---|---|
| `bash scripts/data/verify_audit_trail.sh` | Recomputes the hash chain. Prints `audit chain OK` and exits 0, or `CHAIN BROKEN at seq [...]` and exits 1 (a `mirror_short` problem prints `[None]`). Needs `EPISTEME_ACTOR` and a reachable database (guarded like any Python connection); exit 2 if the actor is missing. Details and limits: docs/11 section 5. |
| `bash scripts/data/source_inventory.sh` | Read-only table `source last_sync rows` for every wired source. `last_sync` is the newest `last_sync_utc.txt` found anywhere under `<raw>/<source>/` (nested folders included); `rows` is the `episteme.articles` count per source. `n/a` means no stamp or no rows for that source, or (for `rows` on every line) the database is unreachable or refused by the guard. Does not need `EPISTEME_ACTOR`. |
| `bash scripts/data/pubmed/verify_pubmed.sh all` | Local MD5 check of the PubMed set (no network in plain mode). |
| `bash scripts/data/db/ensure_audit_partitions.sh [target_db] [months_ahead]` | Idempotent: creates the next `months_ahead` (default 6) monthly `episteme._audit_YYYYMM` partitions if missing, and re-applies `REVOKE UPDATE, DELETE ... FROM episteme_app` on every partition it touches (`ALTER DEFAULT PRIVILEGES` only grants, never revokes, on a newly created one). Not wired to a scheduler — run it periodically (e.g. monthly) as an operator step, well ahead of the partition boundary it protects; a month whose rows already landed in the default partition before its own partition existed cannot be split out after the fact. Needs `PGHOST`/`PGPORT`/`EPISTEME_SYS_ADMIN_PASSWORD`, not `EPISTEME_ACTOR`. Details: docs/11 section 5. |
| `bash scripts/data/rotate_audit_logs.sh [ops_dir]` | Gzips `_ops/_audit/audit-YYYYMMDD.jsonl` mirror files once they are about a month old (`find -mtime +30` is a floor comparison, so ~31 days in practice) in place, and best-effort marks today's still-open mirror file append-only (`chattr +a`) on Linux — a silent no-op elsewhere, including this Windows environment. The `chattr +a` step only ever targets `audit-<today's UTC date>.jsonl`; if run before that day's first audit write, the file does not exist yet and the `chattr` call silently no-ops (nothing gets marked append-only until a later run finds the file), so run it after the first audit write of the day, not before. `chattr` (both the pre-gzip `-a` clear and the end-of-run `+a`) needs root or `CAP_LINUX_IMMUTABLE` to actually take effect on Linux — it also no-ops (not an error) without that privilege; `gzip` itself needs neither, but a file a *previous, privileged* run actually marked `+a` can only be gzipped by a run that can also clear that flag (the same privilege) — run the script consistently as the same privileged user once `+a` has taken effect, or the unprivileged `-a` clear will keep silently failing and that file's `gzip` will WARN-and-skip every day. Not wired to a scheduler; safe to run daily from cron. `ops_dir` defaults to the real mirror directory (`episteme.audit_trail._mirror_dir()`, `EPISTEME_DATA_ROOT`-aware) when omitted. `verify_audit_trail.sh` counts both `.jsonl` and `.jsonl.gz` mirror files, so rotation does not break the hash-chain check. Needs no `EPISTEME_ACTOR` and no database. Details: docs/11 section 5. |

```bash
PGDATABASE=episteme_test bash scripts/data/verify_audit_trail.sh
PGDATABASE=episteme_test bash scripts/data/source_inventory.sh
```

Without the `PGDATABASE=episteme_test` prefix both fall back to the production name, are refused by the guard under the shipped `restricted` mode, and `source_inventory.sh` shows `n/a` for every row count.

### 5.18 Reference code lists (`refmeta`)

Seven lookup lists: the E2B OID catalogue, the E2B code lists v2.11, LOINC, ISO 3166 code elements, ISO 639-2, UCUM and EDQM Standard Terms (every class the API lists). They load into `episteme.code_system` and `episteme.code`. The view `episteme.code_current` is the one current release of each list. They are not articles and they are not trained on. Design: `docs/superpowers/specs/2026-11-15-reference-metadata-design.md`. The source, licence and cadence of each list are in `docs/02` section 2.3.1.

Apply migration `0013_reference_codes.sql` first (section 2.3). Confirm `server_version` is `19.x`, then load into `episteme_test` before any production load.

```bash
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh refmeta download --dry-run
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh refmeta download
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh refmeta load
```

The flag `--system <name>` (repeatable) limits `refmeta download` and `refmeta load` to the named lists. `run_pipeline.sh` forwards it.

- **Download.** `refmeta download` fetches UCUM (the essence XML and its licence, kept verbatim), the Library of Congress ISO 639-2 list, ISO 3166 (written from the installed `pycountry`), EDQM and LOINC. Name one or more lists with `--system <name>`.
  - **EDQM** runs only when `EDQM_STAPI_LOGIN` and `EDQM_STAPI_SECRET_KEY` are set. Each request is signed over the URI path without the query string. EDQM does not allow repeated downloads. So the download asks `/versions` first (one request) and fetches nothing when a stored release has the same `versions.json`; when `/versions` fails it stops, unless `--force`. For a new version it asks `/classes`, then fetches each class once with `full_data_by_class` (that endpoint is not paged). The class `MAP` (mappings, served by `/mapping`) is not fetched. A class that answers an error stops the download and no release is written, so a partial list never loads; nothing is retried. The download writes `NOTICE.txt` from the EDQM conditions of use, with the retrieval date. Do not run an EDQM download more often than a new EDQM version needs.
  - **LOINC** runs only when `LOINC_USERNAME` and `LOINC_SECRET_KEY` are set (HTTP Basic: the LOINC account username, not the e-mail, and its password). One `GET /Loinc` gives the current version; the zip is downloaded only when that version is not stored, and its MD5 must match. LOINC asks not to poll more than once a day. In `.env`, put the password in single quotes: a `$` or `#` in an unquoted or double-quoted value is cut or expanded by the shell.
  - Without the keys, a combined download skips EDQM and LOINC and exits 0; asking for either one by name exits 3. A PDF of an ISO standard is not a valid input.
- **Where the files go.** `<raw>/refmeta/<system>/<release>/`, with `NOTICE.txt`. E2B rows point at the IG package already under `<raw>/ich/e2/ig_v1_11/` and are not copied again. The OID source is IG v5.03 section 3.2 tables 1 to 8. Appendix I (F) of that edition only points at the XML code lists.
- **Load.** One transaction per list: delete that release, insert it, and mark it current. An empty notice or a release with no codes is refused. A second run of the same release into the same database is skipped: the load marker holds the target database, the input (`input_key`) and a digest of the content, so a load into `episteme_test` does not make the production load skip, and a changed file in the same release folder loads again. `--force --reason "<why>"` reloads it. The current release of a list is its newest folder by modification time (the folder names are content hashes): do not copy an older release folder in after a newer one. A list with no files is skipped. A file that is present but invalid fails the run. Every release needs a non-empty `NOTICE.txt` or `CONDITIONS.txt` beside it; the downloads write it.
- **Lookup.** MCPg reads `episteme.code_current`. Name one system and one code, and keep the version and the licence notice with the answer. Do not dump a whole list. `lookup_code` in `src/episteme/reference/codes.py` returns the same claim shape as the other lookups. The ICSR checker still reads its JSON rule file. No PBRER tool was added.

### 5.19 SQL lookup API (`episteme_api`) and the read-only MCPg instance

The reference lookups are SQL functions in the schema `episteme_api` (migration 0015). A second MCPg instance connects as `episteme_api_reader` and can call only these functions. The Python lookups in `src/episteme/reference/` call the internal functions in `episteme_api_internal`, so MCPg and the harness give the same answers. Design: `docs/superpowers/specs/2026-11-17-graphrag-api-layer-design.md`; the function table is in `docs/13-graphrag-design.md` section 3.

**Roles.** `episteme_api_owner` (NOLOGIN) owns the functions (SECURITY DEFINER) and has SELECT on exactly the relations they read. `episteme_api_reader` (LOGIN) has USAGE on `episteme_api` and EXECUTE on its functions, and nothing in `episteme`. `episteme_app` keeps EXECUTE on the internal functions that the pipeline and the Python lookups call. The settings tables `source_subset` and `result_limit` stay owned by `episteme_sys_admin`; the owner role only reads them.

**Three grants files** (`src/episteme/data/db/grants/`):

- `0015_api_roles.sql`: superuser, one transaction. Roles, memberships, function ownership, PUBLIC revokes, the reader and app grants, default privileges. No password.
- `0015_api_tables.sql` and `0015_api_aact.sql`: the owner role's reads. `api_settings sync` applies both. The AACT load applies the AACT file itself (section 5.16).

#### 5.19.1 Rollout (in this order; one heavy job at a time)

Confirm `server_version` is `19.x` first (section 2.2). Do each step on `episteme_test`, then on `episteme`. **Every gated stage needs a new `--sample` pass after this merge:** `config.py` changed, so every code hash changed (section 4.9). Tee every long run to `D:/episteme/_runlogs/<name>.log`.

1. **Migration 0015, alone.** Do not run the whole section 2.3 loop on a loaded database: it applies 0002 to 0014 again, and 0010 and 0012 scan the default partitions under an exclusive lock. The whole loop is for a fresh database. Apply only 0015, first with `PGDATABASE=episteme_test`, then with `PGDATABASE=episteme`. Run no FAERS load at the same time.

```bash
PGDATABASE=episteme_test PSQL="/c/PostgreSQL/19.0/pgsql/bin/psql" bash -c '. scripts/data/_lib/common.sh; load_dotenv 2>/dev/null; for f in 0015_api_layer; do PGPASSWORD="$EPISTEME_SYS_ADMIN_PASSWORD" "${PSQL:-psql}" -X -v ON_ERROR_STOP=1 -q -h "$PGHOST" -p "$PGPORT" -U episteme_sys_admin -d "$PGDATABASE" -f "src/episteme/data/db/migrations/$f.sql" || exit 1; done; echo migrations-applied'
```

2. **Roles file, as superuser.** It needs `POSTGRES_SUPERUSER` and `POSTGRES_SUPERUSER_PASSWORD` (names only). Run it while no load runs and no FAERS generation is unfinished: it rewrites catalog ACL rows, and the tables of an unfinished generation would miss the new grant.

```bash
PGDATABASE=episteme_test PSQL="/c/PostgreSQL/19.0/pgsql/bin/psql" bash -c '. scripts/data/_lib/common.sh; load_dotenv 2>/dev/null; PGPASSWORD="$POSTGRES_SUPERUSER_PASSWORD" "${PSQL:-psql}" -X -v ON_ERROR_STOP=1 -q -h "$PGHOST" -p "$PGPORT" -U "${POSTGRES_SUPERUSER:-postgres}" -d "$PGDATABASE" -f src/episteme/data/db/grants/0015_api_roles.sql && echo roles-applied'
```

3. **Settings sync.** It writes `source_subset` (from `LOOKUP_SOURCE_SUBSETS`) and `result_limit` (from `EPISTEME_API_LIMIT_<FAMILY>` or the defaults), applies the owner role's reads (tables file, then AACT file) and sets the reader's `statement_timeout`. It connects as `episteme_sys_admin`.

```bash
PGDATABASE=episteme_test .venv/Scripts/python.exe -m episteme.reference.api_settings sync
PGDATABASE=episteme .venv/Scripts/python.exe -m episteme.reference.api_settings sync
```

Expect `api_settings sync: <n> sources, 17 limits` and `episteme_api_reader statement_timeout = 30s`. The limit count is 17 families from the 0017 change on (13 after 0016; the first 0015 rollout printed 11). A line `role ... does not exist; apply the grants file` means step 2 did not run on that database.

4. **Reader password.** The operator sets it by hand in psql as the superuser, with `\password episteme_api_reader`, and types the value of the `.env` key `EPISTEME_API_READER_PASSWORD`. The roles are cluster-wide, so do this once. The value never goes into a file, a command line or a log.
5. **FAERS outcome table** (section 5.12). The forced load builds a whole new FAERS generation (every zip, the de-duplication, the indexes and the signals), not only the signal tables: it is the heaviest job of this rollout. Run it alone. Sample first, then the forced load on each database:

```bash
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh openfda_faers load --sample
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh openfda_faers load --force --reason "build faers_moiety_quarter_outcome after migration 0015"
```

   Then the same forced load with `PGDATABASE=episteme`. A generation left unfinished before 0015 cannot resume; the forced load starts a new one.
6. **EPAR offline subset, then the link step** (section 5.10). First the gate's sample pass (the sample load needs the sample staging of the sample extract; the slice holds only documents with a PDF on disk). Then the extract through its wrapper (the dispatcher does not forward `--offline-subset`), then the full load. The wrapper needs `EPISTEME_ACTOR` (section 1.2), as the dispatcher does:

```bash
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh ema_epar extract --sample
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh ema_epar load --sample
PGDATABASE=episteme_test bash scripts/data/ema/extract_ema_epar.sh --offline-subset
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh ema_epar load
```

   Two things can stop this step. (a) The load markers (`load_success`) live in the processed directory, which `episteme_test` and `episteme` share. After a load on `episteme_test`, the load on `episteme` skips both parts. Add `--force --reason "<why>"` to the production `ema_epar load`. (b) The load fails with `ema_medicines has no latest release in reg_release` until the `ema` feeds are loaded in the target database: run `ema load --sample`, then `ema load` there first.
   The load wrapper runs the link step. Check the link report `<processed>/_ops/ema_epar/runs/label_links_<run_id>.json`: expect `label_documents` 23 and `linked_documents` 20, with 21 `label_substance` rows (the run of 2026-11-23; `unlinked_by_reason`: `no_match` 1, `veterinary` 2). The extract writes about 4,600 `not_downloaded` failed markers; they do not stop the gated load (section 5.10).
7. **Generated EU medicine records** (section 5.10). They need the `ema` feeds loaded in the same database:

```bash
PGDATABASE=episteme_test bash scripts/data/ema/build_ema_medicine_records.sh
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh ema_epar load
```

   The second load goes through the gated stage on the step 6 pass (the code and rules are unchanged); if the gate reports no valid pass, run `ema_epar load --sample` again first. It also runs the link step again, with the same result.
8. **AACT `study_references (pmid)` index, once.** Loads from now on build it. On the current release, as `episteme_sys_admin` with no `aact` load running: `CREATE INDEX ON aact_r<id>.study_references (pmid);` (`<id>` is the `release_id` of the `is_latest` `aact` row of `reg_release`).
9. **`article_mesh_lower_name_idx`, once.** The literature lookup needs it. Build it as the covering index of section 5.19.5 (no graph load running; it blocks writes to `article_mesh`). A database that gets 0016 needs both covering indexes (step 12).
10. **Full-text indexes** (below), one partition at a time, smallest first. Build a partition's `_fts_idx` only after its 0014 null-out and REPACK (section 2.3.1); see the rule under "Order" below.
11. **Reader MCPg instance** (below), set up by the owner. Before it goes live, do two checks and record the results in the drift log. (a) Run `EXPLAIN (ANALYZE, BUFFERS)` of `graph_neighbours(<pmid>, 'shared_mesh')` for 3 to 5 production PMIDs and record the timings. (b) Through the reader MCPg instance, try `SET statement_timeout = 0` and record whether restricted mode refuses it. Then smoke test: one call of every `episteme_api` function through it.
12. **Migration 0016 (performance follow-up), then the covering indexes.** Do one action at a time, first on `episteme_test`, then on `episteme`. Run no graph load at the same time.
    1. Apply 0016 as `episteme_sys_admin`, the same way as step 1, with `for f in 0016_api_perf`.
    2. Apply the roles file again (step 2). 0016 adds the function `year_windows` (section 5.19.4).
    3. Run `api_settings sync` (step 3). The sync is still required: it applies the `EPISTEME_API_LIMIT_<FAMILY>` overrides. The functions work before it, because 0016 seeds `literature_window` (5, 5) and `search_rank_chars` (10000, 10000) in `result_limit`.
    4. Build the covering indexes on `episteme` (section 5.19.5), one after the other.
    5. Run the acceptance check through the reader MCPg instance (`scripts/mcpg-episteme.sh episteme --reader`), on a fresh connection. Make these calls and record the time of each one:
        - `literature_by_mesh` for acetaminophen (19464), ibuprofen (149266) and simvastatin (69503), with no filter.
        - `literature_by_mesh` with a year filter (one call).
        - `literature_by_mesh` with a topic (one call).
        - `literature_by_mesh` with a rare topic on a large substance (one call; for example aspirin 127871 and a rare MeSH topic).
        - `graph_neighbours('pmcid:<id>', 'shared_mesh')`.
        - `search_text` with `p_sources` `'{dailymed,ema_epar}'`.

       Pass: each call takes less than 10 s. Report every time. Report a miss with its time.
    6. Run `VACUUM (ANALYZE) episteme.article_mesh`. Then run `EXPLAIN (ANALYZE, BUFFERS)` for one literature window probe and for the `shared_mesh` hit step. Confirm an Index Only Scan with Heap Fetches near 0.

13. **Migration 0017 (no timeouts).** Do one action at a time. Run no graph load at the same time. Steps 1 to 3 go first on `episteme_test`, then on `episteme`. `episteme.mesh_qualifier` is filled only on `episteme` (steps 4 to 8): `episteme_test` gets its rows from the tests. Spec: `docs/superpowers/specs/2026-11-24-api-no-timeouts-design.md`.
    1. Apply 0017 as `episteme_sys_admin`, the same way as step 1, with `for f in 0017_api_no_timeouts`, on `episteme_test`, then on `episteme`.
    2. Run the roles file as superuser (the command of step 2 of this section) on `episteme_test`, then on `episteme`. Do it after step 1 and before the sync. No other step re-runs the roles file. Until it runs, the new helper `episteme_api_internal.literature_topic_keep` stays owned by `episteme_sys_admin`, and the roles file moves it to `episteme_api_owner`.
    3. Run `api_settings sync` (step 3 of this section) on `episteme_test`, then on `episteme`. Do this at once. Until it runs, topic calls fail with `permission denied for table mesh_qualifier`: the grants file adds `mesh_qualifier` to the read list of the API owner, and the sync applies the grants. Expect `17 limits`.
    4. Run `PGDATABASE=episteme EPISTEME_RAW_ROOT=D:/episteme/01_raw bash scripts/data/run_pipeline.sh mesh graph`. It fills `episteme.mesh_qualifier` from the MeSH descriptor file (desc2026). Without `EPISTEME_RAW_ROOT` the phase looks in `./01_raw` and finds no file.
    5. Run `ANALYZE episteme.mesh_qualifier` right after the fill.
    6. Check the table: `SELECT count(*) FROM episteme.mesh_qualifier;` Expect 76 for desc2026. While the table is empty, every topic counts as a possible qualifier name (the 0016 behaviour).
    7. Check the plan of the fenced topic-set read. The reader has no `USAGE` on schema `episteme`, so do not use the reader MCPg instance. Run it as `episteme_sys_admin` on `episteme`, through the admin MCPg instance or the psycopg path of this runbook. The functions force custom plans (`SET plan_cache_mode = force_custom_plan`), so a custom plan run by hand is representative. This example uses warfarin (substance 37523, hits from the descriptor `warfarin`) and the topic `Neoplasms` (descriptor `D009369`). The descriptor set comes from `mesh_tree`, as in the function:

        ```sql
        EXPLAIN (ANALYZE, BUFFERS)
        SELECT count(*)
          FROM (SELECT m.pmid
                  FROM episteme.article_mesh m
                 WHERE m.descriptor_ui = ANY (ARRAY(
                       SELECT t.descriptor_ui
                         FROM episteme.mesh_tree p
                         JOIN episteme.mesh_tree t
                           ON t.tree_number = p.tree_number
                           OR (t.tree_number ~>=~ (p.tree_number || '.')
                               AND t.tree_number ~<~ (p.tree_number || '/'))
                        WHERE p.descriptor_ui = 'D009369'))
                 LIMIT 3000001) d
          JOIN (SELECT DISTINCT m.pmid
                  FROM episteme.article_mesh m
                 WHERE lower(m.descriptor_name) = 'warfarin') h
            ON h.pmid = d.pmid;
        ```

        Pass: the plan shows an Index Only Scan on `article_mesh_descriptor_ui_idx` under a Hash Join, with Heap Fetches near 0. A Bitmap Heap Scan, a Seq Scan or a Nested Loop over `article_mesh` is a miss: report it.
    8. Run the acceptance check through the reader MCPg instance (`scripts/mcpg-episteme.sh episteme --reader`), on a fresh connection. Use substances not used in prototyping. Make these calls and record the time of each one:
        - `literature_by_mesh` for warfarin (37523) with a rare descriptor topic.
        - `literature_by_mesh` for atorvastatin (67435) with the topic `Neoplasms`.
        - `literature_by_mesh` for warfarin with the rare qualifier `supply & distribution`.
        - `literature_by_mesh` with one topic that is neither a descriptor name nor a qualifier name. Expect one note row and no article rows.
        - `search_text('liver')` and `search_text('patients')` with the default sources.
        - The list of step 12.5.

       Pass: each call takes less than 10 s. Hard limit: no timeout. A call that returns a `partial:` note is reported with its time.

#### 5.19.2 Full-text index builds

`search_text` searches only the partitions that have a valid `<partition>_fts_idx`; the others get a note and a `missing` row. The index is an expression GIN index over `episteme_api_internal.fts_doc(source, title, abstract, body_text, text_override)`: title and abstract, plus the full stored text for `dailymed` and `ema_epar`. No column stores the vector. `europepmc_preprint` rows live in `article_body_default` and are not indexed.

```bash
PGDATABASE=episteme_test bash scripts/data/db/fts_index.sh status
PGDATABASE=episteme_test bash scripts/data/db/fts_index.sh build --partition article_body_ema_epar
PGDATABASE=episteme_test bash scripts/data/db/fts_index.sh build --partition article_body_ema_epar --yes --data-dir E:/pgdata
```

- **Order.** `article_body_ema_epar`, `article_body_dailymed`, `article_body_bookshelf`, `article_body_pmc`, `article_body_pubmed`, `article_body_openalex`. Build a partition's `_fts_idx` only after its 0014 null-out and REPACK (section 2.3.1). Done for dailymed, pmc, pubmed and openalex on 2026-11-17 (drift log). A later null-out or REPACK of an indexed partition rebuilds its GIN index under ACCESS EXCLUSIVE, so do it before the FTS build. `dailymed` is the sample of a label build: a label whose text gives a `tsvector` over 1 MB fails the whole build (`string is too long for tsvector`) and leaves an INVALID index.
- **Without `--yes`** the tool checks and prints the plan and builds nothing.
- **Free space.** The tool refuses (exit 1) when the index disk has less than 2 x the partition's `pg_table_size` free. It needs the data directory: give `--data-dir E:/pgdata` when the role cannot read `data_directory`.
- **Quiet database.** The build is `CREATE INDEX CONCURRENTLY` with no lock timeout (`EPISTEME_FTS_LOCK_TIMEOUT_S`, default 0), so a multi-hour build cannot fail in its last wait. Before it starts, the tool refuses (exit 1) when other statements are active in the database, and lists them. Run no long statement during a big build. `--force` builds anyway (it then waits for those statements).
- **INVALID index.** A failed concurrent build leaves an INVALID index. The tool refuses it and names the fix: `DROP INDEX CONCURRENTLY episteme.<partition>_fts_idx;`, then build again.
- **After a label index exists.** A load of a label whose text gives a `tsvector` over 1 MB fails at INSERT. A change of `fts_doc` needs every `_fts_idx` dropped and built again.
- **Cost of common words.** `search_text` ranks only the first `search_scan` matches of each partition (default 5000) and adds the note `ranked within the first <N> matches of <source>`. The reader's `statement_timeout` is the second guard.

#### 5.19.3 Reader MCPg instance

`bash scripts/mcpg-episteme.sh episteme --reader` starts MCPg as `episteme_api_reader` with the password from `EPISTEME_API_READER_PASSWORD`. It forces `MCPG_ACCESS_MODE=restricted`, DDL off, ALTER SYSTEM off and no secondary database, whatever `.env` says. It also sets `MCPG_ALLOWED_FUNCTIONS=episteme_api.*` (setting added in MCPg 0.8.5). With it, `run_select` can call the public API functions, for example `episteme_api.label_changes`, and stays read-only. The default and `--admin` modes do not set it. `--admin` and `--reader` together exit 2. Example entry (in `.mcp.json`, or in the user config):

```json
"mcpg-reader": { "command": "bash", "args": ["scripts/mcpg-episteme.sh", "episteme", "--reader"], "env": {} }
```

The existing instances are unchanged. Through the reader, call `episteme_api.<function>(...)` with `run_select`; every row carries `source`, `release_id` and `licence`. A `note` row explains a gap or a cut (`truncated: <n> of <total>`); a `missing` row names a source that is absent or not loaded.

#### 5.19.4 Upkeep

- **After a migration that adds an API function, or drops and recreates one:** apply the roles file again as superuser (step 2), then `api_settings sync`. `CREATE OR REPLACE` keeps owners and grants; a drop and create loses them.
- **After an AACT load:** nothing (section 5.16).
- **After any other rebuild of a table the functions read, or a change of `LOOKUP_SOURCE_SUBSETS`, an `EPISTEME_API_LIMIT_<FAMILY>` key or `EPISTEME_API_READER_STATEMENT_TIMEOUT_S`:** `api_settings sync`.
- **After the pg tests on `episteme_test`:** the tests rebuild the schema and re-grant the owner's reads themselves; run `api_settings sync` before you use `episteme_test` through the reader.
- **New functions for the pipeline:** the roles file revokes EXECUTE from PUBLIC on every function `episteme_sys_admin` creates (default privileges, all schemas). A future function for the pipeline needs an explicit `GRANT EXECUTE`.
- **Never** apply the roles file during a load or while a FAERS generation is unfinished.
- **After `graph --bulk`:** run `VACUUM (ANALYZE) episteme.article_mesh`. The index-only scans of the lookups need a set visibility map.
- **After a bulk load into a large table:** run `ANALYZE` on it. Stale statistics made the planner walk the whole `articles_default_pmid_idx` for a `pmcid:` lookup (`articles_default`, 2026-11-24).
- **Large tables never analyzed:** 98 large tables had no `ANALYZE` since the statistics reset (for example `article_cites_*`, `article_facets_*`, `id_map`). Run `ANALYZE` on them, one table at a time and with no load running. This step is not run yet.

#### 5.19.5 Covering indexes on `article_mesh` (once)

Migration 0016 and the design `docs/superpowers/specs/2026-11-24-api-layer-perf-design.md` need two covering indexes. Build each one under a temporary name, drop the old index, then rename the new one, all three statements in one transaction (`BEGIN` ... `COMMIT`). If the session stops before `COMMIT`, nothing changes: the old index stays and the temporary name does not exist, so you can run the block again. Do not use `CREATE INDEX CONCURRENTLY` here: it cannot run in a transaction. Before the swap, run `bash scripts/data/db/bulk_load_indexes.sh status` (section 4.6). It must exit 0 with no pending rebuild for group `pubmed_graph`. Do the steps as `episteme_sys_admin`, with no graph load running, and one index at a time. A database that has no old index needs only the `CREATE INDEX` statement, under the final name (`article_mesh_lower_name_idx` or `article_mesh_descriptor_ui_idx`). Do not run the `DROP` and `RENAME` statements there. Each build reads about 345 million rows. It blocks writes to `article_mesh`, not reads. Expect tens of minutes and tens of GB of space on E:.

```sql
BEGIN;
CREATE INDEX article_mesh_lower_name_cov_idx ON episteme.article_mesh (lower(descriptor_name)) INCLUDE (descriptor_name, pmid);
DROP INDEX episteme.article_mesh_lower_name_idx;
ALTER INDEX episteme.article_mesh_lower_name_cov_idx RENAME TO article_mesh_lower_name_idx;
COMMIT;
```

Then the same for `article_mesh_descriptor_ui_idx` with the columns `(descriptor_ui, pmid)`:

```sql
BEGIN;
CREATE INDEX article_mesh_descriptor_ui_cov_idx ON episteme.article_mesh (descriptor_ui, pmid);
DROP INDEX episteme.article_mesh_descriptor_ui_idx;
ALTER INDEX episteme.article_mesh_descriptor_ui_cov_idx RENAME TO article_mesh_descriptor_ui_idx;
COMMIT;
```

The partition indexes keep their generated names. Only the name of the parent index matters to `bulk_indexes`. After each index swap transaction, run `ANALYZE episteme.article_mesh` at once. A new expression index has no statistics until `ANALYZE` runs. In the 0016 rollout the planner had none for the new index, chose a parallel sequential scan, and one call took 227 s. At the end run `VACUUM (ANALYZE) episteme.article_mesh` (section 5.19.4).

### 5.20 Question to standard terms (migration 0018, `question_mcp`)

A reviewer asks a question in their own words: an acronym (`SJS`), a lay phrase (`heart attack`) or a description (`skin peeling after an antibiotic`). The feature translates the question into MeSH descriptors. The person confirms the terms. The search runs on the confirmed terms only. Every search result states the terms and the exact query text that it used. Design: `docs/superpowers/specs/2026-11-24-question-to-mesh-terms-design.md`; summary in `docs/13-graphrag-design.md` section 6.2.

Parts:

- **Tables** (migration 0018): `episteme.mesh_term` (the descriptor names and the entry terms of every concept, filled by the `mesh` graph phase) and `episteme.mesh_term_vec` (MedCPT vectors of the vocabulary, filled by `run_pipeline.sh mesh embed`).
- **Functions** (migration 0018, schema `episteme_api`): `match_terms(p_question)` (exact step), `suggest_terms(p_vector, p_model_revision)` (MedCPT suggestions), `search_terms(p_descriptor_uis, p_sources)` (search on confirmed descriptors; repeatable, never partial).
- **Models:** MedCPT, two encoders, revisions pinned in `config.py` (docs/02 section 2.8).
- **MCP server:** `scripts/question-mcp.sh` starts `python -m episteme.reference.question_mcp` as `episteme_api_reader`. Tools: `translate_question` and `search_confirmed`.

#### 5.20.1 Rollout (in this order; one heavy job at a time)

Confirm `server_version` is `19.x` first (section 2.2). Do steps 1 to 3 on `episteme_test`, then on `episteme`. Run no graph load at the same time.

1. **Migration 0018, alone.** Do not run the whole section 2.3 loop on a loaded database. Apply only `0018_question_terms`, as `episteme_sys_admin`, the same way as section 5.19.1 step 1:

```bash
PGDATABASE=episteme_test PSQL="/c/PostgreSQL/19.0/pgsql/bin/psql" bash -c '. scripts/data/_lib/common.sh; load_dotenv 2>/dev/null; for f in 0018_question_terms; do PGPASSWORD="$EPISTEME_SYS_ADMIN_PASSWORD" "${PSQL:-psql}" -X -v ON_ERROR_STOP=1 -q -h "$PGHOST" -p "$PGPORT" -U episteme_sys_admin -d "$PGDATABASE" -f "src/episteme/data/db/migrations/$f.sql" || exit 1; done; echo migrations-applied'
```

   Expect `migrations-applied`. The message `0018 needs the vector extension` means that pgvector is not in that database: run `scripts/data/db/install_extensions.sh` (section 2.1) first.
2. **Roles file, as superuser.** Run `src/episteme/data/db/grants/0015_api_roles.sql` with the command of section 5.19.1 step 2. Do it after step 1 and before step 3. The roles file moves the new functions to `episteme_api_owner` and gives the reader EXECUTE on `match_terms`, `suggest_terms` and `search_terms`.
3. **Settings sync.** Run it at once after step 2:

```bash
PGDATABASE=episteme_test .venv/Scripts/python.exe -m episteme.reference.api_settings sync
```

   Expect `api_settings sync: <n> sources, 20 limits` (`25 limits` once migration 0019 is applied: it adds `bm25_candidates`, `passage_scan`, `passages_per_article`, `max_articles` and `narrower_max`; `26 limits` once migration 0020 is applied: it adds `label_changes`; `27 limits` once migration 0021 is applied: it adds `candidate_articles`; `28 limits` once migration 0022 is applied: it adds `probe_chunk`; `29 limits` once migration 0023 is applied: it adds `passage_time_budget_ms`; `30 limits` once migration 0024 is applied: it adds `terms`, the result limit of `find_terms`). 0018 adds the families `match_ngram_max` (8, 8), `suggest` (10, 50) and `suggest_ef_search` (200, 200). The sync also applies the reads of the owner role: the grants file adds `mesh_term` and `mesh_term_vec`.

#### 5.20.2 Model download (once)

```bash
.venv/Scripts/python.exe -m episteme.reference.medcpt download
```

The command downloads `ncbi/MedCPT-Query-Encoder` and `ncbi/MedCPT-Article-Encoder` at the revisions pinned in `config.py` into the Hugging Face cache (about 0.9 GB). Expect one line `downloaded <model>@<revision>` for each model. Do it once on each machine. No other step downloads a model: the encoders load from the cache only. When a model is not in the cache, the encoder stops with a message that names the model id, the download command and this section.

`--model <name>` downloads another model of `TERM_MODELS` (default `medcpt`). The term-model bake-off (spec section 5.5) compares MedCPT with `bge_base` (`BAAI/bge-base-en-v1.5`, MIT). Run it after the rollout, alone, on `episteme`:

1. Download the comparison model (once):

```bash
.venv/Scripts/python.exe -m episteme.reference.medcpt download --model bge_base
```

2. Run the bake-off. It compares the models with an exact inner product (no index) and writes `REPORT.md` to `--out`. It gets the vocabulary vectors of each model in one of two ways:

   - **Stored vectors.** When `episteme.mesh_term_vec` holds vectors of the same model and revision for the current MeSH release, and they match `mesh_term` (the same number of rows and the same set of descriptors), the bake-off reads them from the table in chunks. It does not embed. The report shows `vocab_source: mesh_term_vec` and `vocab_embed_seconds: null`. This is the normal case for MedCPT. These vectors are fp16 (`halfvec`). Embedded vectors are fp32. The report says so. Keep this in mind when two models differ by a small margin.
   - **Embedding.** In all other cases the bake-off embeds the vocabulary. The report shows `vocab_source: embedded` and, when the reason is a mismatch, `reuse_skipped_reason`. `REPORT.md` has a `vocab source` column for each model and a line `- <model>: reuse skipped: <reason>` under the table.

   Embedding runs in parts of `--part-size` rows (default 20000). The bake-off saves each part when it finishes, as `<out>/<model>/<mesh_release>/<revision>.part-<NNNN>.npy` with `.ids.json`. When the run stops, start the same command again. It skips the parts that are on disk and encodes the others. If the vocabulary (row count or a hash of its texts) or `--part-size` changed, it deletes the parts and starts again. A part with a wrong size or type (for example, cut by a crash) is encoded again. After the last part, the bake-off joins the parts into `<revision>.npy`, `<revision>.ids.json` and `<revision>.meta.json` and deletes the part files. The folder name holds the MeSH release, so a new release never reuses old vectors. A run that finds the joined files does not read the vocabulary again, and it deletes any part files and plan file that remain in the folder. To force a rebuild, delete the folder `<out>/<model>/<mesh_release>`. A cache without `.meta.json` shows `vocab_embed_seconds: null`. The time of the first query encode is not counted (warm-up).

```bash
PGDATABASE=episteme .venv/Scripts/python.exe -m episteme.bench.term_model_bakeoff --models medcpt,bge_base --acceptance tests/reference/data/question_terms_acceptance.json --out D:/episteme/_runlogs/term_model_bakeoff --part-size 20000
```

   Record the top-10 hit rates by kind and the times in the drift log. A model switch is not only a config change: see the drift log (model name in `question_mcp`, `embed_mesh` and the acceptance script).

#### 5.20.3 Fill the vocabulary tables

1. **MeSH terms.** Run the `mesh` graph phase. It fills `episteme.mesh_term` from the descriptor file (desc2026), together with `mesh_tree`, `mesh_hierarchy` and `mesh_qualifier`. Set `EPISTEME_RAW_ROOT`: without it, the phase looks in `./01_raw` and finds no file.

```bash
PGDATABASE=episteme_test EPISTEME_RAW_ROOT=D:/episteme/01_raw bash scripts/data/run_pipeline.sh mesh graph
```

   Check: `SELECT count(*), min(mesh_release), max(mesh_release) FROM episteme.mesh_term;` Expect more than 200,000 rows and one release (`2026`).
   Check the `term_norm` parity over the full vocabulary (the Python rule wrote the column; the SQL rule reads questions): `SELECT count(*) FROM episteme.mesh_term WHERE term_norm <> episteme_api_internal.term_norm(term);` Expect `0`. Any other number: stop and report it.
2. **Trial embed on `episteme_test`.** Embed 2,000 descriptors. Record the time. The sample gate has no rule for `embed`: use `--limit`, not `--sample`. `run_pipeline.sh mesh all` does not run `embed`.

```bash
time PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh mesh embed --limit 2000 2>&1 | tee D:/episteme/_runlogs/mesh_embed_trial.log
```

   Expect `done: release=2026 embedded=2000 ...`. The embed reads the scope note of each descriptor from `article_body` (source `mesh`). When `episteme_test` has no `mesh` rows there, the texts are shorter and the trial is faster than the full run. Use the time for each descriptor to estimate the full run (about 31,000 descriptors).
   **Warning.** Use `--limit` only on `episteme_test`. On `episteme`, a limited or stopped embed leaves a part of the vocabulary without vectors, and `suggest_terms` then proposes only from that part. Do not use the suggestions until the coverage check of step 5 passes.
3. **Full embed.** Run it alone, first on `episteme_test`, then on `episteme`. A stopped run continues when you start it again: it skips the descriptors that already have vectors of the same release and model revision.

```bash
PGDATABASE=episteme bash scripts/data/run_pipeline.sh mesh embed 2>&1 | tee D:/episteme/_runlogs/mesh_embed.log
```

   Before the `episteme` run, do step 1 on `episteme` (`PGDATABASE=episteme`). The embed does not start while `mesh_term` holds more than one release.
4. **Statistics.** Run `ANALYZE episteme.mesh_term, episteme.mesh_term_vec;` as `episteme_sys_admin` right after the fill, on each database.
5. **Coverage check.** The last `done:` line of the full run gives `skipped_done + embedded`. It must equal the descriptor count. Check it in the database too (as `episteme_sys_admin`):

```sql
SELECT (SELECT count(DISTINCT descriptor_ui) FROM episteme.mesh_term WHERE term_kind = 'name') AS descriptors,
       (SELECT count(DISTINCT descriptor_ui) FROM episteme.mesh_term_vec) AS embedded;
```

   Pass: the two numbers are equal. When `embedded` is smaller, run `mesh embed` again (it continues) and do not use the suggestions until the check passes.

Tunables (names only): `EPISTEME_MEDCPT_THREADS` (torch threads) and `EPISTEME_MEDCPT_BATCH` (texts per encoder batch). `--batch N` sets the descriptors per transaction for one run.

A new MeSH release: do step 1, then steps 3 and 4. The embed first deletes the vectors of the old release or of another model revision. Until the new embed is done, `suggest_terms` returns the note `vocabulary vectors are from MeSH <a>, terms are from MeSH <b>; run mesh embed` and no suggestions.

#### 5.20.4 MCP client configuration

`scripts/question-mcp.sh [episteme|episteme_test]` (default `episteme`) reads `.env`, needs `EPISTEME_API_READER_PASSWORD`, and starts the server on stdio as `episteme_api_reader`. Example entry (in `.mcp.json`, or in the user config):

```json
"episteme-question": { "command": "bash", "args": ["C:/Users/<you>/GitHub/Episteme/scripts/question-mcp.sh", "episteme"], "env": {} }
```

Use the absolute path of `scripts/question-mcp.sh`. A relative path works only when the MCP host starts the server from the repository root.

- **Search log.** Each `translate_question` call and each `search_confirmed` call adds one JSON line to `<EPISTEME_QUESTION_LOG_DIR>/question-<YYYY-MM-DD>.jsonl` (UTC date; default directory `<data root>/_question_log`). The log is the record that the person accepted the terms. Keep it.
- **Confirm first.** `search_confirmed` asks the person through an MCP elicitation form: the person ticks the terms to accept. The agent cannot give a term list. This control works only when the MCP host shows the form to the person. Use a host that shows elicitation forms to the person and does not answer them itself.
- **Confirm first covers `question_mcp` only.** A client that calls `search_terms` directly through the reader MCPg instance (section 5.19.3) gets no confirmation form and writes no search log line. Only `search_confirmed` gives the confirm-first record.
- **No elicitation.** When the client does not support elicitation, `search_confirmed` runs no search and returns the status `no_elicitation`. The other statuses are `searched`, `not_run`, `declined`, `cancelled`, `nothing_accepted`, `unknown_confirmation` and `stale_confirmation`.
- **`not_run`.** A search call did not finish in the time budget (`not run:` from `search_terms`, `partial:` from `literature_by_mesh`). The tool drops the rows of that call and keeps its notes in `provenance.search_notes` (each with `via`, the call that gave it). Search again with fewer terms.
- **`stale_confirmation`.** The MeSH release changed after `translate_question`. No search runs. Call `translate_question` again.
- **Years.** `from_year` and `to_year` apply to `literature_by_mesh` only (`provenance.years_apply_to`). `search_terms` has no year filter.
- **Basis.** Each MedCPT suggestion shows its model, its model revision (the document-side revision of the stored vectors), its score and the MeSH release, in the result, in the form and in the log.
- **Restart.** The proposals stay in memory only. After a restart, an old `confirmation_id` gives `unknown_confirmation`: call `translate_question` again.
- **Reader MCPg instance.** The reader MCPg instance (section 5.19.3) can also call `match_terms` and `search_terms`. It cannot embed a question, so it cannot give `suggest_terms` a useful vector.

#### 5.20.5 Acceptance

Do this on `episteme` after the full embed and the `ANALYZE`. Run it alone.

1. **Index check.** The reader has no USAGE on schema `episteme`, so run this as `episteme_sys_admin` (admin MCPg instance or psql). The probe is a stored vector. The limit is 40 (4 times the `suggest` default), as in `suggest_terms`:

```sql
SET hnsw.ef_search = 200;
EXPLAIN (ANALYZE, BUFFERS)
SELECT v.descriptor_ui
  FROM episteme.mesh_term_vec v
 ORDER BY v.embedding <#> (SELECT w.embedding FROM episteme.mesh_term_vec w LIMIT 1)
 LIMIT 40;
```

   Pass: the plan shows `Index Scan using mesh_term_vec_hnsw_idx`. A `Seq Scan` with a `Sort` is a miss: report it.
2. **Acceptance script.** `scripts/ops/question_terms_acceptance.py` runs `translate_question` for each question of `tests/reference/data/question_terms_acceptance.json`, through the reader, with the same code as the MCP server: `match_terms`, then the MedCPT query encoder and `suggest_terms` only when words stay unmatched. It runs no search. It needs `EPISTEME_API_READER_PASSWORD` and the models of section 5.20.2.

```bash
PGDATABASE=episteme .venv/Scripts/python.exe scripts/ops/question_terms_acceptance.py --out D:/episteme/_runlogs/question_terms_acceptance.json
```

   It prints one line for each question (`exact=Y|N top10=Y|N <seconds>`), the hit counts by kind (acronym, lay, description) and the times. It writes the JSON report to `--out`, and its own search log to `<out dir>/question_log` (not to the log of the server). Exit 0 when the report is written; exit 2 when the reader password is not set.
   - Exact hit: every expected descriptor is among the exact terms.
   - Top-10 hit: every expected descriptor is among the exact terms and the first 10 suggestions.
   - Time: one `translate_question` call after one warm-up call. Target: less than 5 s warm. The report gives the cold call and the model load separately.
   - A line `note: model revision ... does not match the stored vectors` means that the vectors come from another model revision: run `mesh embed` again.
3. **Confirmed search.** Use the MCP server in a client that shows elicitation forms. Do these checks and record the time of each `search_confirmed` call:
   - Accept the terms of 3 questions (one of each kind). Each result gives `status: searched` and one note `terms used: <UI> <name>; query: <tsquery>` for each accepted descriptor. Pass: no timeout (the 0017 time budget applies).
   - Do one of these searches again with the same terms. Pass: the same rows and the same query text. Do the same for one broad descriptor that gives a `capped:` note (for example `D009369`, Neoplasms).
   - Decline once and cancel once. Pass: `declined` and `cancelled`, no rows, and one `confirm` line in the search log for each.
4. Record the hit counts, the times and every miss in the drift log (`docs/project-incubation-baseline.md`).

### 5.21 Passage search (migration 0019, pg_textsearch, `search_passages`)

A reviewer asks for the passages of full-text articles that answer a question. The feature uses the MeSH terms that the person confirmed (section 5.20). It reads the passages of PMC articles (`episteme.article_passage`) and the abstracts of PubMed records. Since migration 0021, the candidate step picks the qualifying articles (section 5.21.10), and BM25 (extension `pg_textsearch`) only scores their passages. The MedCPT cross-encoder re-ranks the top candidates. Design: `docs/superpowers/specs/2026-11-26-passage-search-design.md`. As built: `docs/13-graphrag-design.md` section 6.3.

Parts:

- **Table** (migration 0019): `episteme.article_passage`, filled by `pmc passages` (section 5.1).
- **Functions** (migration 0019, schema `episteme_api`): `search_passages(p_descriptor_uis, p_include_narrower)` and `article_passages(p_article_id)`. Helpers in `episteme_api_internal`: `abstract_doc`, `descriptor_term_queries`, `descriptor_tsquery`, `bm25_chunks`. Migration 0021 replaces the body of `search_passages` (articles first, section 5.21.10) and adds the helper `passage_candidates`; `search_passages` no longer calls `bm25_chunks`. Migration 0019 also replaces `search_terms` (same rows; the `terms used` note has no space before the `;` when a descriptor has no name row).
- **Indexes** (operator step, not in the migration): `article_passage_bm25_idx` and `article_body_pubmed_abstract_bm25_idx`, built by `python -m episteme.data.db.bm25_index`. Since 0021 the search also reads the text indexes `article_body_pmc_fts_idx`, `article_body_pubmed_fts_idx` and `article_body_pubmed_year_idx`, built by `python -m episteme.data.db.fts_index` (section 5.21.10).
- **MCP tool:** `search_passages(confirmation_id, include_narrower, max_articles)` in `question_mcp` (section 5.20.4). It uses the terms that the person confirmed with `search_confirmed`. It starts no new confirmation.

#### 5.21.1 Build pg_textsearch on Windows (once)

pg_textsearch 1.6.0 has no Windows build. The `pg19-amd64` asset of the release is a Linux `.deb`. Build from the source tag. Two build faults need a local fix:

1. MSVC needs `CL=/std:c17`.
2. The `Makefile.win` of the tag misses 6 objects: `build_merge`, `boolean`, `rls`, `graph_snapshot`, `compaction_job` and `injection`. Apply the patch `D:/episteme/_installers/pg_textsearch/makefile-win-objs.patch` (the object list comes from the Unix `Makefile`).

Build (verified on 2026-11-27): open a `cmd` window, run `vcvars64.bat` of Visual Studio 2022 Build Tools, then:

```bat
set "CL=/std:c17"
set "PGROOT=C:\PostgreSQL\19.0\pgsql"
cd <the pg_textsearch source folder>
nmake /nologo /F Makefile.win all
```

Do not use `nmake install`. Install by hand (section 5.21.2 step 1).

Report the two build faults to the upstream project later. Do not post them from this repository.

#### 5.21.2 Install and load (superuser; the server restarts)

1. **Install without overwrite.** Copy `pg_textsearch.dll` to `<PGROOT>\lib`. Copy `pg_textsearch.control` and `sql\pg_textsearch--*.sql` to `<PGROOT>\share\extension`. Use a copy that does not replace an existing file. The folders hold other extensions. Run the copy in Git Bash (`cp -n <files> <folder>`): the `cmd` window of section 5.21.1 has no `cp`. In `cmd`, use `robocopy <src> <dst> <files> /XC /XN /XO` instead.
   - On an extension upgrade, compare the versions first (`pg_textsearch.control`, and `SELECT extversion FROM pg_extension`). `cp -n` silently keeps an old DLL, so a new build is not installed until you delete the old file.
2. **Read the preload list.** Run `SHOW shared_preload_libraries;`. Write down every entry.
3. **Set the preload list.** Copy every entry of step 2 into the new list. Add `pg_textsearch`. Use the list form (the example shows `pg_stat_statements` only):

   ```sql
   ALTER SYSTEM SET shared_preload_libraries = 'pg_stat_statements', 'pg_textsearch';
   ```

   Warning: a single quoted string `'pg_stat_statements,pg_textsearch'` is one library name. The server then does not start. A library that you drop from the list breaks the server or a feature.
4. **Restart** the server. Check the log: no error for `pg_textsearch`.
5. **Check the schema of the extension.** The extension goes to schema `public`. Check that `public` is not writable by roles outside the owner group (the PG 19 default): `SELECT has_schema_privilege('PUBLIC', 'public', 'CREATE');` must return `false`. The extension functions and operators are called with `OPERATOR(public.<@>)`, so a writable schema would let another role place a look-alike there. This project keeps the extension in `public` and relies on the PG 19 default. If the check returns `true`, run `REVOKE CREATE ON SCHEMA public FROM PUBLIC;` or create the extension in a dedicated schema (`CREATE EXTENSION pg_textsearch SCHEMA <name>`; the migration finds the schema from `pg_extension`).
6. **Create the extension in each database**, as superuser: `CREATE EXTENSION pg_textsearch;` in `episteme_test` (done 2026-11-27) and in `episteme` (not yet). `src/episteme/data/db/extensions.sql` also runs it, but only when a superuser runs the file and the library is preloaded; otherwise it prints a notice and skips it.

#### 5.21.3 Migration 0019

Confirm `server_version` is `19.x` first (section 2.2). Apply `0019_passages` alone, as `episteme_sys_admin`, the way section 5.20.1 step 1 does for 0018. It is not part of the section 2.3 loop. The file stops with `0019 needs the pg_textsearch extension` when the extension is absent. It is idempotent and light: the table is empty until `pmc passages` fills it.

Then run the roles file as superuser and `api_settings sync` (section 5.19.1) on each database (`episteme_test` and `episteme`). Expect `25 limits` (29 after 0020, 0021, 0022 and 0023, section 5.21.10): 0019 adds `bm25_candidates`, `passage_scan`, `passages_per_article`, `max_articles` and `narrower_max`.

- Run `api_settings sync` after every rebuild of a `pubmed` partition. A rebuilt partition loses its column grants.
- A rebuilt `pubmed` partition also loses `article_body_pubmed_abstract_bm25_idx`. After the rebuild, run `python -m episteme.data.db.bm25_index build --target pubmed_abstracts` (section 5.21.5).
- The `pg` tests reset `episteme_test`: the acceptance set is lost. Seed it again after a `pg` test run (section 5.21.7).

#### 5.21.4 Passages: sample first, then the full run

1. **Sample, on `episteme_test`:**

   ```bash
   PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh pmc passages --max-files 200
   ```

   `run_pipeline.sh pmc passages --max-files 200` reads only the first 200 files, so it does not cover all buckets. Before the full run, run the sample directly: `PGDATABASE=episteme_test python -m episteme.data.pmc.load_passages --sample`. It spreads over the buckets and includes the largest file.

   Result of 2026-11-27: 6 buckets, 201 articles, 5,438 passages (average 120 words, largest 300), 0 failed files, 2,706 s. Nearly all of the time is the discovery of the 935,604 raw files. Each run and each resume pays it.
2. **Full run, on `episteme`, later.** It waits for the delete of the old cluster `E:\pgdata` (about 800 GB). The owner deletes it on the machine. Run `pmc passages` alone, as one heavy job. The estimate from the sample is 27 to 41 passages per article: about 25 to 38 million passages for 935k PMC articles. The stage is restartable by bucket marker (section 5.1).
3. **After the run:** `ANALYZE episteme.article_passage`. Then build the passage index (section 5.21.5).

#### 5.21.5 BM25 index builds

Run one build at a time, on a quiet database, as `episteme_sys_admin`. Without `--yes`, the tool checks and prints the plan only.

```bash
PGDATABASE=episteme_test python -m episteme.data.db.bm25_index status
PGDATABASE=episteme_test python -m episteme.data.db.bm25_index build --target passages --data-dir E:/pgdata19
PGDATABASE=episteme_test python -m episteme.data.db.bm25_index build --target passages --data-dir E:/pgdata19 --yes
PGDATABASE=episteme_test python -m episteme.data.db.bm25_index build --target pubmed_abstracts --data-dir E:/pgdata19 --yes
```

- Targets and index names: `passages` gives `episteme.article_passage_bm25_idx`; `pubmed_abstracts` gives `episteme.article_body_pubmed_abstract_bm25_idx`. Both use `WITH (text_config='english')`.
- The build is `CREATE INDEX CONCURRENTLY` by default. `--no-concurrently` makes a plain build that blocks writes. `--force` builds although other statements run.
- The tool needs free space of 2 times the table size on the disk of the server. As `episteme_sys_admin` it cannot read `data_directory` (the server raises `permission denied`): the tool catches this, rolls back and asks for `--data-dir`. Pass `--data-dir E:/pgdata19`.
- Memory for the build: `EPISTEME_BM25_MAINTENANCE_WORK_MEM` (default `1GB`). Lock wait: `EPISTEME_FTS_LOCK_TIMEOUT_S`.
- A build that stops leaves an INVALID index. `status` shows it. Drop it, then build again.
- Run `ANALYZE` on the table after a build.

**Plan check (valid for 0019 only; 0021 does not search the BM25 indexes, so the gate EXPLAIN of section 5.21.7 replaces it).** Run `EXPLAIN (ANALYZE, BUFFERS)` on one chunk query of each tier, as `episteme_sys_admin`. `<ext>` is the schema of the extension (`public`). Take `<chunk>` and `<rank text>` from a real call (the provenance of `search_passages` names the query text). Use `<passage_scan>` from `api_settings` (default 2000).

Passage tier:

```sql
EXPLAIN (ANALYZE, BUFFERS)
SELECT p.article_id, p.ord
  FROM episteme.article_passage p
 WHERE p.text @@ '<chunk>'::tsquery
 ORDER BY p.text OPERATOR(<ext>.<@>) <ext>.to_bm25query('<rank text>', 'episteme.article_passage_bm25_idx'),
          p.article_id COLLATE "C", p.ord
 LIMIT <passage_scan>;
```

Abstract tier:

```sql
EXPLAIN (ANALYZE, BUFFERS)
SELECT b.article_id
  FROM episteme.article_body b
 WHERE b.source = 'pubmed'
   AND episteme_api_internal.abstract_doc(b.title, b.abstract) @@ '<chunk>'::tsquery
 ORDER BY episteme_api_internal.abstract_doc(b.title, b.abstract)
          OPERATOR(<ext>.<@>) <ext>.to_bm25query('<rank text>', 'episteme.article_body_pubmed_abstract_bm25_idx'),
          b.article_id COLLATE "C"
 LIMIT <passage_scan>;
```

Run both in a session with `SET default_text_search_config = 'pg_catalog.english';` (the function sets it too).

A good plan shows:

- `Index Scan using article_passage_bm25_idx` (or `article_body_pubmed_abstract_bm25_idx`). A `Seq Scan` is a failure: the table is read in full.
- An `Incremental Sort` above the scan is normal. The `ORDER BY` has the tie-breakers `article_id` and `ord`, which the index does not give.
- The top-k seed of pg_textsearch attaches only when the `Limit` node sits directly over the `Index Scan` (`src/planner/hooks.c:3182` of the extension). With the `Incremental Sort` in between, the plan still uses the index but reads more entries. Compare the `Rows Removed` and buffer counts to the time limit below.
- A time well under the 30 s reader timeout.

Sizes and times from the acceptance set on `episteme_test` (307,708 passages; 129,523 PubMed abstracts): passage index 77 MB in 38 s; abstract index 57 MB in 33 s. The trial on 728,563 PubMed title and abstracts: BM25 331 MB in 200 s, against 304 MB in 160 s for the GIN index. Estimates for the full build: passage index 6 to 10 GB; PubMed abstract index about 18 GB (40 million rows).

**For 0019 only:** a BM25 index path is off for a `tsquery` with more than 64 exact operands (pg_textsearch limit, `TP_BOOLEAN_MAX_EXACT_OPERANDS`). The planner then reads the whole table (33 s on 308k passages). `search_passages` splits the query into chunks of at most 64 operands (`bm25_chunks`). The result is the same. Migration 0021 does not call `bm25_chunks` (section 5.21.10).

#### 5.21.6 Cross-encoder download (once)

```bash
python -m episteme.reference.medcpt download --model cross
```

It downloads `ncbi/MedCPT-Cross-Encoder` at the pinned revision `71caf65d4927987813984f54c284405a13fcca49` into the Hugging Face cache. This is the only call that downloads it. The server loads it from the cache only, with no contact to the Hub. The model loads on the first `search_passages` call. The load time is not part of the re-rank budget: warm the server with one call before a timed run.

#### 5.21.7 Acceptance

Seed the acceptance set on `episteme_test` with `D:/episteme/_runlogs/stage36-passage-accept/run.sh` (about 2 hours; read-only on `episteme`). Then run:

```bash
PGDATABASE=episteme_test python -m episteme.bench.passage_acceptance --out D:/episteme/_runlogs/stage36-passage-accept/full
```

It runs the 41 questions of `tests/reference/data/question_terms_acceptance.json` with their expected descriptors as the confirmed terms, each twice. It writes `sheet.md` (top 3 articles with the top passage and its section path, for the owner) and `results.json` (times, counts, `reranked`, `repeat_ok`).

A call that the reader cancels (statement timeout) is recorded as `cancelled`, and the run goes on. A cancelled first call gets no repeat (status `cancelled`, `repeat_status` `skipped`); a cancelled repeat keeps its message in `repeat_error`. `results.json` has `total_questions`, `completed`, `cancelled`, `repeat_cancelled`, `not_run`, `latency_ms` (`n`, `p50`, `p90`, `max` of the first call) and `gate` (the checks of the gate below, and `complete`). The `gate` keys are `complete`, `no_not_run_or_cancelled`, `all_repeat_ok`, `p90_under_60000`, `max_under_120000` and `pass`. A run with `--limit` never passes the gate. The tool writes both files after the first call of each question and again after its repeat (each file by a temporary name and a rename; run one acceptance at a time per output directory), so a stopped run keeps its results. The exit code is 0 only when `gate.pass` is true and no question failed the repeat check; otherwise it is 1.

Result of 2026-11-27, on the seeded set (48 descriptors; 7,537 PMC articles with 307,708 passages; 129,523 PubMed abstracts):

- 41 of 41 searched, 41 of 41 re-ranked, 41 of 41 identical on repeat, 0 without articles.
- Whole call: median 8.4 s, p90 11.7 s, maximum 16.9 s. SQL: median 1.5 s, maximum 6.3 s. Re-rank: median 6.8 s, maximum 8.9 s.
- Spot check: Stevens-Johnson syndrome and toxic epidermal necrolysis after allopurinol, and drug-induced liver injury: the top passages are on topic, with section paths. One raw table passage ranked third for "MI with ibuprofen". Open owner question: do table passages get a lower weight?
- Sheet: `D:/episteme/_runlogs/stage36-passage-accept/full/sheet.md`.

The acceptance above ran on 308k passages. Before `search_passages` goes live on `episteme` (25 to 38 million passages and 40 million abstracts), repeat it at full scale: whole-call latency under the 30 s reader timeout, the rate of `capped:` notes, and the gate `EXPLAIN` of the candidate step below (no `Seq Scan on article_passage`). This gate is in the drift log (`docs/project-incubation-baseline.md`, entry 2026-11-26).

**Full-scale acceptance of 2026-12-01 (failed).** On `episteme` (35.9 million passages) the 41-question run failed the gate: 5 of 41 questions `not run`, 4 repeat failures, SQL median 12.3 s, call maximum 77 s. Run logs: `D:/episteme/_runlogs/stage38-passage-accept-prod/`. Probes: `D:/episteme/_runlogs/stage39-meshfirst/`. Section 5.21.10 describes the redesign.

**Gate for the articles-first search (spec section 5; owner decision 2026-12-02).** Run the same 41 questions on `episteme` after the steps of section 5.21.10. All of these must hold:

- 0 questions `not run` and 0 `cancelled`.
- 41 of 41 identical on repeat.
- Call time: p90 under 60 s and maximum under 120 s (owner decision 2026-12-02: accepted service level up to 120 s; this replaces the gate of p90 under 30 s and maximum under 60 s).

Passage search has its own limits (migration 0023): a search budget of 110 s (`passage_time_budget_ms`) and a database timeout of 120 s (`passage_statement_timeout_s`; `question_mcp` sets it for the passage search call only). The other lookups keep the 20 s budget (`time_budget_ms`) and the 30 s reader `statement_timeout`. Why: the run of 2026-12-02 (`D:/episteme/_runlogs/stage41-meshfirst-prod/accept2/`) completed 41 of 41 with p50 16.1 s, p90 25.7 s and maximum 37.6 s, but 7 questions were `not run` (the 20 s budget) and 1 was `cancelled` (the 30 s timeout). The old gate was p90 under 15 s and maximum under 30 s.
- `EXPLAIN` of the candidate step uses `article_mesh`, the MeSH GIN on `articles`, the FTS GIN indexes, the year index and the primary key of `article_passage`. It shows no `Seq Scan on article_passage`.
- `EXPLAIN (ANALYZE, BUFFERS)` of the candidate step at full scale, not only in the capped "newest 500" shape. Each call is under the passage time budget (`passage_time_budget_ms`, 110 s). Run these as `episteme_sys_admin` on `episteme`:
  - The full-text tier for myocardial infarction (D009203), without and with the narrower descriptors: `episteme_api_internal.passage_candidates('full_text', ARRAY['D009203'], ARRAY[episteme_api_internal.descriptor_tsquery('D009203')], '{}'::jsonb, 500, clock_timestamp() + interval '30 s')`. For "with narrower", put the narrower UIs in `p_groups` and the OR-extended query in `p_qs`; take both from the `added_narrower` and `query` of a `search_passages(ARRAY['D009203'], true)` provenance.
  - The abstract tier for acute kidney injury and vancomycin (D058186, D014640): `passage_candidates('abstract', ARRAY['D058186', 'D014640'], <their descriptor_tsquery values>, '{}'::jsonb, 500, clock_timestamp() + interval '30 s')`. Run it also with the descriptors in the other order. The result must be the same.

`search_passages` goes live only when this gate passes.

#### 5.21.8 Settings

| Key | Default | Meaning |
|---|---|---|
| `EPISTEME_PASSAGE_MIN_WORDS`, `EPISTEME_PASSAGE_MAX_WORDS` | 20, 300 | Words per passage (section 5.1) |
| `EPISTEME_RERANK_MAX` | 10 | BM25 candidates that the cross-encoder scores, for each tier. The rest of the tier keeps the BM25 order |
| `EPISTEME_RERANK_MAX_TOKENS` | 256 | Token length of one (question, passage) pair |
| `EPISTEME_RERANK_QUESTION_MAX_TOKENS` | 64 | Token length of the question side of a pair. At most `EPISTEME_RERANK_MAX_TOKENS` minus 16 |
| `EPISTEME_RERANK_BUDGET_MS` | 8000 | Time for the re-rank of both tiers. A batch that would start after it gives the BM25 order for the whole result and the note `not reranked: budget` |
| `EPISTEME_TABLE_PASSAGE_WEIGHT` | 0.5 | Weight of a raw table passage (`kind` `table`; captions keep 1), 0 < w <= 1. The ordering multiplies the BM25 score, and the sigmoid of the cross-encoder score, by it. Another value stops the server. Owner decision 2026-11-30 |
| `EPISTEME_BM25_MAINTENANCE_WORK_MEM` | `1GB` | `maintenance_work_mem` of a BM25 build |
| `EPISTEME_API_LIMIT_BM25_CANDIDATES`, `..._PASSAGE_SCAN`, `..._PASSAGES_PER_ARTICLE`, `..._MAX_ARTICLES`, `..._NARROWER_MAX` | `200,1000`, `2000,10000`, `3,10`, `20,100`, `50,200` | Result limits as `<default>,<max>` (`api_settings sync`) |

The re-rank budget is checked before each batch. It never cuts a running batch. 20 pairs are less than `medcpt_batch` (32), so they are one batch: the check runs once, before it, and a batch that starts in time runs to its end (a re-rank of 8.9 s against the 8 s budget was measured).

`EPISTEME_RERANK_QUESTION_MAX_TOKENS` (default 64) cuts the question side of each pair, so a long question cannot fill the pair. The passage side keeps the rest. The question limit must be at most `EPISTEME_RERANK_MAX_TOKENS` minus 16: a pair also holds special tokens, and the cut question can re-tokenize to a longer text. The server refuses to start otherwise. With the default 64, `EPISTEME_RERANK_MAX_TOKENS` must be 80 or more. To set `EPISTEME_RERANK_MAX_TOKENS` below 80, lower `EPISTEME_RERANK_QUESTION_MAX_TOKENS` too. The provenance of the result says `question_truncated: true` when the cut applied.

Why 10 and 256: the cross-encoder runs at 2.0 pairs/s at 512 tokens, 2.9 at 256 and 6.0 at 128 on the laptop CPU (i7-10510U, 4 threads). Int8 dynamic quantization gave 4.4 pairs/s at 256 tokens, but only 8 of the top 10 stayed the same. It is not used. Raise `EPISTEME_RERANK_MAX` and `EPISTEME_RERANK_MAX_TOKENS` on faster hardware.

#### 5.21.9 Use

- Call `translate_question`, then `search_confirmed` (the person ticks the terms), then `search_passages` with the same `confirmation_id`. A `confirmation_id` that was never confirmed, or that the server forgot after a restart, gives the status `not_confirmed` and no database call. A new MeSH release gives `stale_confirmation`.
- `include_narrower` (default false) adds the narrower descriptors of `mesh_tree` to each confirmed descriptor. At most `narrower_max` are added in all.
- Each result states the descriptors, the query text, the data release, the index names, the cross-encoder model and revision, the settings and the notes. The same terms on the same data give the same result.
- The reader MCPg instance can call `episteme_api.search_passages` and `article_passages` directly. It has no re-rank and no confirmation: the result is in BM25 order.
- Full context: `article_passages(article_id)` returns the whole article in reading order with the section path of each passage.

#### 5.21.10 Articles first (migration 0021)

Why: the whole-table BM25 scan of 0019 is too slow on 36 million passages (section 5.21.7). Since 0021, `search_passages` first finds the qualifying articles, then scores only their passages. Design: `docs/superpowers/specs/2026-12-01-passage-search-mesh-first-design.md`.

**How the search runs.**

1. For each confirmed descriptor, an article is found by its MeSH indexing or by a match of the descriptor query in its title and abstract. The article must be found for every descriptor (AND across descriptors, before the cap).
2. The newest `candidate_articles` articles of each tier are kept (default 500, maximum 5000). Newest means `year` descending, then `article_id`.
3. A full cap gives the note `capped: <n> newest articles of full_text` or `capped: <n> newest articles of abstract`.
4. The full-text tier reads PMC articles that have rows in `article_passage`. The abstract tier reads PubMed records in year bands, newest first, and stops after the band in which the cap is reached.
5. Each row has `basis`: for each searched descriptor, `mesh`, `text` or `mesh+text`.
6. The provenance has `candidate_articles` (`full_text` and `abstract`: the qualifying articles kept after the cap) and `year_bands` (the abstract bands read). It no longer has `index_chunks`. `settings` has `candidate_articles` and no `passage_scan`.
7. The candidate step starts with the rarest descriptor (the most selective one: the fewest `article_mesh` rows). It reads the full set of that descriptor only. For each other descriptor it checks only the articles that are still in the result, by key. The order of the descriptors does not change the result.
8. Since migration 0022, the text check of each other descriptor reads the remaining articles by primary key first (a subquery fenced with `OFFSET 0`). Then it tests the query on these rows only. Without the fence, the planner read the full-text index: on `episteme` (2026-12-01) one check read 104,766 rows and 99,146 heap blocks in 18.6 s, and the call passed the 30 s reader timeout. With the fence, the same check read 6,986 blocks in 4.1 s. The check runs in chunks of `probe_chunk` articles (default 2000), with a time-budget check before each chunk. A late chunk gives the `not run` result.

**Stated limits.**

- An article that matches only in its body text, with no MeSH indexing and no title or abstract match, is not found. Each searched result states this in the note `limit: an article that matches only in its body text is not found`. A refusal or a search with no searchable descriptor does not have this note.
- `capped` of the candidate step can report a cap when exactly `candidate_articles` articles qualify. It never misses a cap.
- The abstract tier bands the MeSH route on `articles.year` and the text route on `article_body.year`. The PubMed loader writes the same year to both columns. `enrich_from_lite` updates `articles.year` (by PMCID) and never `article_body.year`, so the two years can differ. Samples on `episteme` (2026-12-01): PubMed 0.1% (39,323 rows) and PMC 2% (18,693 rows) had 0 rows with two different years, 0 rows with year 0 and 0 rows with a NULL year. A record with two different years is found once (the newest band wins). It can be missed in an AND of one MeSH descriptor and one text descriptor.
- A record without a year has year 0 (the loader sentinel). Year 0 is in the last ranged band (`year < <bound>`). The `year IS NULL` band is empty in production.
- The abstract tier scores every qualifying PubMed record, also a record found by MeSH only. Its BM25 score can be 0, and `matched_descriptors` can be empty.
- `provenance.candidate_articles.abstract` counts the records before the PubMed de-duplication against the full-text articles.
- A missing or invalid index gives the note `missing index: <schema.name>`. That route does not run. There is no scan as a fallback.
- Since migration 0023, the time budget of `search_passages` is `passage_time_budget_ms` (110 s since the owner decision of 2026-12-02; 45 s in the 0023 seed; the other lookups keep `time_budget_ms`, 20 s). A step that would start late gives no rows and the note `not run: time budget; search with fewer terms`. Then `provenance.candidate_articles` is `{full_text: 0, abstract: 0}` and `year_bands` is 0.

**Order of steps, on `episteme_test` and then on `episteme`.** Run one heavy job at a time. Do not overlap these steps with other heavy jobs. One example is the label-history migration 0020 with the first DailyMed snapshot (PR #128): run them before or after, never at the same time.

1. Confirm `server_version` is `19.x` (section 2.2). On `episteme_test`, apply 0019 first if a `pg` test run wiped it.
2. Build the year index. It is a new operator step (`CREATE INDEX CONCURRENTLY`). Without `--yes`, the tool prints the plan only.

```bash
PGDATABASE=episteme_test python -m episteme.data.db.fts_index build --partition article_body_pubmed --kind year --yes
PGDATABASE=episteme python -m episteme.data.db.fts_index build --partition article_body_pubmed --kind year --yes
```

   The index is `episteme.article_body_pubmed_year_idx`. Run `ANALYZE episteme.article_body_pubmed` after the build. Add `--data-dir` as in section 5.21.5 if the tool asks for it. The free-space check for `--kind year` needs 2 x the btree estimate (`reltuples` x 40 bytes), not 2 x the table size. If the partition was never analyzed (`reltuples` < 0), the check uses the table-size rule: run `ANALYZE` first.
3. Check that `episteme.article_body_pmc_fts_idx` and `episteme.article_body_pubmed_fts_idx` exist and are valid (`status` of `fts_index`). Build any that is missing with `--kind fts`.
4. Apply `0021_passages_articles_first` alone, like 0019 (section 5.21.3), as `episteme_sys_admin`.
5. Apply `0022_passages_probe_fence` alone, after 0021, as `episteme_sys_admin`. Where 0021 is already applied, apply only 0022, then do steps 6 and 7 again. Both are idempotent. The sync writes the family `probe_chunk`.
   Then apply `0023_passage_time_budget` alone, after 0022, as `episteme_sys_admin`. Where 0022 is already applied, apply only 0023, then do steps 6 and 7 again. The file stops with `0023 needs 0022` when 0022 is missing. The sync writes the family `passage_time_budget_ms`.
6. Run the roles file as superuser.
7. Run `python -m episteme.reference.api_settings sync`. Expect `29 limits` (0021 adds `candidate_articles`; 0022 adds `probe_chunk`; 0023 adds `passage_time_budget_ms`). `schema.sql` does not seed `result_limit`; the sync writes the families `candidate_articles`, `probe_chunk` and `passage_time_budget_ms` there.
8. Restart the MCP server (`question_mcp`). It reads `EPISTEME_PASSAGE_STATEMENT_TIMEOUT_S` (120 s) once at start, so a running server keeps the old timeout.
9. Run the acceptance of section 5.21.7 on `episteme`. Read the gate there.

`bm25_chunks` and the `passage_scan` family stay in the database. `search_passages` does not use them. Their tests stay.

The pg test `test_0021_idempotent` applies the 0021 bodies again in `episteme_test`. The test then applies 0022 and 0023 again, so `episteme_test` keeps the newest bodies. `test_0022_idempotent` applies 0023 again at its end.

| Key | Default | Meaning |
|---|---|---|
| `EPISTEME_API_LIMIT_CANDIDATE_ARTICLES` | `500,5000` | Qualifying articles that the search keeps for each tier, newest first (`<default>,<max>`; `api_settings sync`) |
| `EPISTEME_API_LIMIT_PROBE_CHUNK` | `2000,20000` | Candidate articles that one text check of a further descriptor reads in one statement; the time budget is checked before each chunk (migration 0022; `<default>,<max>`; `api_settings sync`) |
| `EPISTEME_API_LIMIT_PASSAGE_TIME_BUDGET_MS` | `110000,110000` | Time (ms) that `search_passages` may spend; passage search only. A step that would start after it gives the `not run` result (migration 0023 seeds 45000; the owner decision of 2026-12-02 raised it to 110000, and `api_settings sync` applies the new value with no migration: it replaces `result_limit`; `<default>,<max>`; `api_settings sync`) |
| `EPISTEME_PASSAGE_STATEMENT_TIMEOUT_S` | `120` | `statement_timeout` (seconds) of the passage search call only. `question_mcp` runs that call in one transaction with `SET LOCAL statement_timeout`; the other calls keep the reader role's 30 s. 0 to 3600; 0 = no limit. Another value falls back to 120 (owner decision 2026-12-02). It is a process setting: restart the MCP server (`question_mcp`) after a change |

### 5.22 Label change history (migration 0020, `dailymed snapshot`, `label_changes`)

PBRER section 4 must name the label sections that changed in the reporting interval. The DailyMed tables keep only the newest label per `setId`. The snapshot step keeps a light history from now on: one fingerprint (a sha256) per label section, per DailyMed release. No section text is kept. Design: `docs/superpowers/specs/2026-11-30-label-history-design.md`. As built: `docs/13-graphrag-design.md` sections 3.2 and 7.

Parts:

- **Tables** (migration 0020): `episteme.label_section_release` (one row per section per release) and `episteme.label_release` (one row per label per release: SPL version, effective date, UNIIs). Both are list-partitioned by release. The partitions are `label_section_release_<yyyymmdd>` and `label_release_<yyyymmdd>`.
- **Step:** `dailymed snapshot` (`python -m episteme.data.dailymed.snapshot`). It is a heavy stage: it takes the heavy lock.
- **Functions** (migration 0020): `episteme_api_internal.label_changes` (complete; the Python lookup calls it) and `episteme_api.label_changes(p_substance_key, p_from, p_to)` (public, capped). Helper: `episteme_api_internal.dmy_date`.
- **Result limit:** family `label_changes`, default 200, maximum 2000 (`EPISTEME_API_LIMIT_LABEL_CHANGES`).

#### 5.22.1 Migration 0020

1. Confirm `server_version` is `19.x` (section 2.2).
2. Apply `0020_label_history` alone, as `episteme_sys_admin`, the way section 5.21.3 does for 0019. It is not part of the section 2.3 loop. It is idempotent and light.
3. Run the roles file `grants/0015_api_roles.sql` as superuser. The reader can execute the new public function only after it.
4. Run `python -m episteme.reference.api_settings sync` on `episteme_test`. Expect `26 limits`: 0020 adds `label_changes`.
5. Run the same sync on `episteme`. The API owner reads `label_section_release` and `label_release` only after the sync.

#### 5.22.2 The first snapshot

History starts with the first snapshot. Changes before it are not determinable.

Labels that were loaded before this change have no `effective_date` in `book_meta` until a new extract and load rewrites them. Their rows keep `effective_date` NULL. A changed row of such a label has no `effective before the period` flag.

1. Run the DailyMed load first (section 5.8). The snapshot refuses an incomplete load.
2. Set `EPISTEME_RAW_ROOT` (for example `D:/episteme/01_raw`) and, if needed, `EPISTEME_PROCESSED_ROOT` (default `./02_processed`). The step reads the raw zips and the extract and load records of the processed root.
3. Run the snapshot through the pipeline wrapper. The wrapper loads `.env`, needs `EPISTEME_ACTOR` and takes the heavy lock. The step finds the release id itself (the rule is in section 5.22.3):

```bash
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh dailymed snapshot
```

4. Give `--release-id YYYY-MM-DD` only when the step stops with `the release date cannot be read from the name; use --release-id` (a zip with no date in its name). Then use the date of the newest raw input that the load used.
5. The open item "dailymed bad zip" (a DailyMed zip that the extract could not read) can make the first completeness check refuse: the cause names the failed input. Fix it and load again. If the cause is known and accepted, run `PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh dailymed snapshot --force --reason "<why>"`. This writes a `force_override` audit row with the causes in the same transaction. The labels that the failed input holds are missing from this release, and the next release shows them as added.
6. Expect the last line `done release_id=<date> partition=label_section_release_<yyyymmdd> rows=<n> labels=<n> replaced=False`. `rows` equals the number of DailyMed rows in `label_section`. `labels` equals the number of DailyMed labels.
7. Check `SELECT release_id, rows, status, is_latest FROM episteme.reg_release WHERE dataset = 'dailymed_sections'`. Expect one row with `loaded` and `is_latest` true.
8. The step runs `ANALYZE` on the two new partitions after the commit. Run `ANALYZE` by hand only if it prints `WARNING: ANALYZE ... failed`.
9. Do the same on `episteme` (without `PGDATABASE=episteme_test`).

Size per release: the first snapshot on `episteme` (release `2026-11-10`, run 2026-12-01) wrote 3,206,725 section rows for 139,037 labels. `label_section_release_20261110` is 1,081 MB with its indexes (the design estimated 0.35 GB). `label_release_20261110` is 43 MB (140,626 rows). The run took 5 minutes. Plan about 1.1 GB per release.

#### 5.22.3 After every DailyMed load

Run this after every DailyMed load, monthly or daily:

```bash
PGDATABASE=episteme_test bash scripts/data/run_pipeline.sh dailymed snapshot
```

The step needs no argument. It does this:

- It connects as the table owner (`episteme_sys_admin`, password key `EPISTEME_SYS_ADMIN_PASSWORD`). `ATTACH PARTITION` and `TRUNCATE` need that role.
- It takes the release id from the raw zips that the extract reads. A monthly zip `dm_spl_monthly_update_<mon><yyyy>.zip` dates to the last day of that month. A daily zip `dm_spl_daily_update_<mmddyyyy>.zip` dates to its own date. A full release zip `dm_spl_release_*` has no date in its name, so it dates to its file modification time (UTC date), which is the download date. The release id is the newest of these dates. A zip with no date in its name (a weekly update) stops the run: give `--release-id`.
- It writes the two partitions, the `reg_release` row (`dataset = 'dailymed_sections'`, `status = 'loaded'`, `is_latest` true for the newest only) and a `load_commit` audit row in one transaction.
- A re-run for the same release id replaces that partition only. When a newer release is kept, a re-run is refused: reports may cite the snapshot that it would replace. `--force --reason` overrides it (audited); the newer release stays `is_latest`.
- It reads in one `REPEATABLE READ` transaction, in pages of `EPISTEME_DAILYMED_SNAPSHOT_BATCH_LABELS` labels (default 1000).
- **Locks.** A new release partition is first a standalone table. The step fills it and then attaches it (`ATTACH PARTITION`) at the end of the same transaction. The attach takes `SHARE UPDATE EXCLUSIVE` on the parent table, so `label_changes` calls go on during the whole run. A re-run of an existing release empties its partition (`TRUNCATE`) and fills it again: calls that read that release wait until the commit.

**Refusals.** Each refusal exits 1 and prints the cause. Nothing is written.

| Refusal | What to do |
|---|---|
| The release id is older than the newest kept release, and it is not kept | No override. Snapshots are taken in load order. Check the release id |
| A re-run of a kept release while a newer release is kept | Reports may cite the old snapshot. Re-run it only with a reason: `run_pipeline.sh dailymed snapshot --release-id <date> --force --reason "<why>"` (a `force_override` row) |
| The last extract or load is incomplete: a failed or held bucket or part, a failed label that is not an accepted discarded setId, a staging shard with no load marker, parts that wait to be retired, or a raw zip newer than the last extract | Fix the cause and load again. Or run `run_pipeline.sh dailymed snapshot --force --reason "<why>"` (audited: a `force_override` row in the same transaction). A partial load shows its missing labels as removed, so use `--force` only with a reason you can defend |
| A label has no usable `version`, or its `effective_date` is not `YYYY-MM-DD` | Check the label named in the message |
| A count check fails (rows or UNIIs written differ from the rows read) | The transaction rolls back. Run the step again. Report a repeat |

The 6 setIds that the owner discarded (section 5.8) never count as an incomplete load.

#### 5.22.4 Safety sections

`label_changes` marks a change in a safety section (`safety_section`). A subsection is a safety section when the nearest section that holds it (itself included) has a safety code: a warnings and precautions subsection such as `5.3 Hepatotoxicity` is coded `42229-5`, and it is a safety section because of its parent `43685-7`. The snapshot stores that code in `label_section_release.safety_loinc`. The list is `LABEL_SAFETY_LOINC` in `src/episteme/config.py` (a policy, no environment key):

| Code | Section |
|---|---|
| `34066-1` | Boxed warning |
| `34070-3` | Contraindications |
| `43685-7` | Warnings and precautions |
| `34071-1` | Warnings |
| `42232-9` | Precautions |
| `34084-4` | Adverse reactions |
| `34073-7` | Drug interactions |
| `43684-0` | Use in specific populations |

Confirm each code against the loaded data once. Run this query:

```sql
SELECT loinc_code, count(*), min(title)
FROM episteme.label_section
WHERE article_id LIKE 'dailymed:%'
  AND loinc_code IN ('34066-1','34070-3','43685-7','34071-1','42232-9','34084-4','34073-7','43684-0')
GROUP BY 1;
```

Expect eight rows. A code with no rows means that the list does not match the data. Report it before the first report.

#### 5.22.5 The next DailyMed extract

The sample gate hash of `dailymed` covers the import closure of the extract. `spl.py` and `extract_dailymed.py` changed (the SPL `effective_date`), so the old pass is not valid. The next DailyMed `extract` needs a new `--sample` pass (section 4.9):

```bash
PGDATABASE_SECONDARY=episteme_test bash scripts/data/run_pipeline.sh dailymed extract --sample
```

Then run the full extract and load (section 5.8), then the snapshot (section 5.22.3). Labels that this load rewrites get their `effective_date`.

#### 5.22.6 How `label_changes` works

- **Releases.** The base release is the newest kept release on or before `p_from`. The end release is the newest kept release on or before `p_to`. If no kept release is on or before `p_from`, the base is the first kept release and the note is `history starts <date>; changes before it are not determinable`. If no kept release is on or before `p_to`, there is no US comparison and the note is `US: no release on or before <p_to>`. If base and end are the same release, the note is `one release only in the period` and no US rows come back. If the end release is older than `p_to`, the note is `changes after <end> up to <p_to> are not covered` (also with one release). If the newest kept release is older than `p_to`, the note is `history ends <date>`.
- **Change rule** (stated in every result): `changed = different sha256 of the whitespace-normalised section text, its own heading number left out`. Whitespace runs become one space, the text is trimmed, case and punctuation stay. When the text starts with the section's own heading, the heading's leading number (`5.3`) is not hashed. The hash covers the section's own text: its span without the spans of its child sections. A change in a subsection is reported once, at that subsection.
- **Section identity:** `(set_id, loinc_code, title_norm, occurrence)`. `title_norm` is the whitespace-normalised title without its leading number (`5.3`), in lower case. The hash leaves out the number of the section's own heading too. A new subsection that renumbers the later ones therefore gives one added row only, not removed and added pairs or changed rows. `occurrence` counts 1, 2, ... among the sections of the label with the same code and `title_norm`, in document order. One inserted section does not move the later ones.
- **Rows.** One row per changed, added or removed section, and per added or removed label. A label whose SPL version changed with no section text change is reported as `version_only`. A section hash that differs while the SPL version is the same is `processing_change`, with the note `SPL version unchanged: processing change`: the label was not revised, the fingerprint changed (for example after a change of the parser). A row whose new version took effect before `p_from` has the flag `effective before the period`. A label with no `effective_date` has no flag. The row text names the product (the stored label title) and the set id.
- **Labels per release.** `label_release` keeps which labels and substances each release held, so a label that a later load dropped is reported as removed.
- **Net changes.** The result states: `net changes between two releases; a change made and undone between them is not visible`.
- **EU rows.** The lookup reads the EMA medicines releases (`ema_medicines`) that bracket the period. If no EMA release is on or before `p_from`, the base is the first one and the note is `EU history starts <release>`. If no EMA release is on or before `p_to`, there is no EU comparison and the note is `EU: no release on or before <p_to>`. The row text ends with the match: `matched by EPAR` or `matched by name`. Their dates are text in the form `DD/MM/YYYY`. One row per product whose `revision_number` or `last_updated_date` differs between the two releases, or whose `last_updated_date` falls in the period. A product that is new in the end release counts as revised. Each EU row has the note `EU: revision date only; no section-level history`. EU rows are shown also when only one US release lies in the period.
- **Budget.** The time budget of section 5.19 applies. There is no partial result: a call that runs out of budget gives no rows and a note.

Rollback of one release: as `episteme_sys_admin`, run `DROP TABLE episteme.label_section_release_<yyyymmdd>, episteme.label_release_<yyyymmdd>` and delete the matching `reg_release` row. Do this only for the newest release.

PBRER section 4 lists, in this order: the safety-section changes in the interval, the other US changes in the interval, the US changes effective before the interval (under their own heading), the EU revisions, the current label sections, the basis line and the notes.

### 5.23 Question-answering harness (`python -m episteme.harness.qa`)

The harness answers a free-form question from the knowledge base. A local model calls the read-only tools. The answer is a list of statements. Each statement cites tool results. A post-answer check removes a statement that the cited results do not support. Design: `docs/superpowers/specs/2026-12-02-qa-harness-design.md`. As built: `docs/13-graphrag-design.md` section 5.1. The harness never writes to the database.

#### 5.23.1 Install the model server

The operator starts the server. The harness does not start it.

| Item | Value |
|---|---|
| llama.cpp | build `b12402`, CPU build, in `D:/episteme/_installers/llama.cpp/b12402` |
| llama.cpp zip, sha256 | `037668d2691ae44e2b29cab19edd6db908eea8c420a8a5117a0b95cceef7b7f5` |
| Model file | `Qwen3-4B-Q4_K_M.gguf` in `D:/episteme/_installers/models/qwen3-4b-gguf` (Apache 2.0) |
| Model sha256 | `7485fe6f11af29433bc51cab58009521f205840f5b4ae3a32fa7f92e8534fdf5` |
| Hugging Face revision | `bc640142c66e1fdd12af0bd68f40445458f3869b` |

Check both sha256 values before the first use.

Start command (the file name of `<gguf>` is the model file above):

```bash
llama-server.exe -m <gguf> --host 127.0.0.1 --port 8080 -c 8192 -t 4 --jinja --no-webui --alias <EPISTEME_HARNESS_MODEL>
```

- `--alias` sets the name that `/v1/models` lists. It must equal `EPISTEME_HARNESS_MODEL` (default `qwen3-4b`). The harness refuses to start when the name differs.
- `--jinja` turns on tool calls. `--no-webui` turns off the web page.
- The model loads in about 3 minutes from the USB disk. Wait until `/v1/models` answers.
- The server uses about 3 GB of RAM. Stop it when you do not use it. PostgreSQL shares the same 16 GB.
- The server listens on loopback only. No data leaves the machine.

The round 3 SFT model (`episteme-qwen3-4b-r3.Q4_K_M.gguf`, sha256 `233efacecf0c799ff285bc11cf89f3bccc05146a3b442cd980a1bcd3fd4a6b70`, about 2.5 GB) on the laptop:

```bash
llama-server.exe -m <gguf> --host 127.0.0.1 --port 8080 -c 16384 -np 1 -t 4 -fa on --cache-ram 0 --jinja --no-webui --alias qwen3-4b-r3
```

- `-c 16384` with f16 KV is the same context as the evaluation pod.
- `-np 1` sets one slot, and `--cache-ram 0` turns off the prompt cache. With the `b12402` defaults (4 slots, a prompt cache of up to 8 GB), the server used 6.4 GB, and only 0.4 GB of RAM stayed free. With these flags it uses about 4.2 GB.
- Set `EPISTEME_HARNESS_MODEL=qwen3-4b-r3` and `EPISTEME_HARNESS_DISABLE_THINKING=1`.

#### 5.23.2 Settings

All keys are read in `src/episteme/config.py`. Values are in `.env` or in the environment. The table shows the defaults.

| Key | Default | Meaning |
|---|---|---|
| `EPISTEME_HARNESS_BASE_URL` | `http://127.0.0.1:8080/v1` | Model server (existing key) |
| `EPISTEME_HARNESS_MODEL` | `qwen3-4b` | Model name; must equal the server alias |
| `EPISTEME_HARNESS_MAX_TOOL_CALLS` | 24 | Tool calls per question (existing key) |
| `EPISTEME_HARNESS_MAX_CANDIDATES` | 8 | Candidates of `resolve_entity` (existing key) |
| `EPISTEME_HARNESS_REQUEST_TIMEOUT_S` | 300 | Timeout of one model request (existing key) |
| `EPISTEME_HARNESS_DISABLE_THINKING` | 1 | Send `chat_template_kwargs.enable_thinking=false` with each request (1/0, true/false, yes/no) |
| `EPISTEME_QA_MAX_DESCRIPTORS` | 3 | Most descriptor UIs in one search |
| `EPISTEME_QA_MIN_ARTICLES` | 1 | A search with fewer articles gets a hint to drop descriptors |
| `EPISTEME_QA_TOOL_RESULT_CHARS` | 6000 | Size cap of one tool result shown to the model |
| `EPISTEME_QA_TOOL_TEXT_FLOOR_CHARS` | 400 | Shortest passage text or title of a capped `search_passages` result; below it, the last items are dropped instead |
| `EPISTEME_QA_MAX_REQUESTS` | 12 | Model requests per question |
| `EPISTEME_QA_QUESTION_TIME_S` | 1200 | Wall clock per question |
| `EPISTEME_QA_MAX_SUBQUESTIONS` | 4 | Sub-questions in the plan |
| `EPISTEME_QA_MAX_HOPS` | 3 | Tools named in the plan |
| `EPISTEME_QA_ANSWER_RETRIES` | 2 | Failed answer checks before the failing statements are removed |
| `EPISTEME_QA_SUPPORT_MIN_OVERLAP` | 0.5 | Least word overlap of a statement with its cited evidence |
| `EPISTEME_QA_TRACE_DIR` | `<data root>/_harness/traces` | Folder of the trace files |
| `EPISTEME_QA_HMAC_KEY` | none | Secret key of `ask`; at least 32 characters; never shown |

Sampling is fixed in `model.py`: temperature 0.0, seed 7. The model sees only the public `episteme_api.*` functions, through the reader role (`EPISTEME_API_READER_PASSWORD`, section 5.19).

Thinking mode: Qwen3 writes hidden reasoning tokens before each answer. On a slow local server this made the first request time out. The default setting turns this mode off. Other servers ignore the field or reject it. Set `EPISTEME_HARNESS_DISABLE_THINKING=0` for a server that rejects it.

Time limits: a model request that takes longer than `EPISTEME_HARNESS_REQUEST_TIMEOUT_S`, or that runs past `EPISTEME_QA_QUESTION_TIME_S`, is cut off. The question then ends with status `limit`. A tool call runs in a worker thread. The thread cannot be stopped. When the wall clock runs out during a tool call, the run ends at once. The call itself stops only at the database statement timeout: 120 s for passage search, 30 s for the other reader calls.

#### 5.23.3 Verify

The verification set is `tests/reference/data/qa_verification.json`: 41 literature questions, 12 drug-fact questions and 8 gap questions. Run one heavy job at a time. Use the `episteme` database. The harness is read-only. Set `EPISTEME_RAW_ROOT=D:/episteme/01_raw` and source `.env` as in section 1.

1. Start the model server (section 5.23.1).
2. Freeze the facts. The required facts of the drug-fact questions come from the database:

```bash
uv run python -m episteme.harness.qa build-facts [--set PATH] [--out PATH] [--max-facts N]
```

   The command writes the set in place unless `--out` is given. It prints the fact count per question and the date. The default is 3 facts per tool, each with a different value. A fact holds the tool, the value, and an example evidence id and text. A statement carries the fact when it holds the value and cites a result of the same tool that states the value (any record). Exit 1: a drug-fact question has no fact. Review the diff and commit the file. Facts change only on purpose.
3. Run the set:

```bash
uv run python -m episteme.harness.qa verify [--set PATH] [--out DIR] [--limit N]
```

   `--limit N` runs the first N questions only. Such a run never passes the gate.
4. Run the set twice, to measure repeatability:

```bash
uv run python -m episteme.harness.qa verify --repeat
```

The stage closes when the gate of the `--repeat` run passes.

Exit codes of `verify`: 0 when the gate passes on a complete run; 1 when it does not; 2 when the model server is not ready, the set cannot be read, `--limit` is less than 1, or the database settings are incomplete.

#### 5.23.4 Read the result

`verify` writes two files to `--out`. The default folder is `<data root>/_harness/verify/<UTC time>`. Both files are saved after every question, so a stopped run leaves a usable result.

- `results.json` has the keys `set`, `run_date`, `rows`, `repeat_rows` (only with `--repeat`), `summary` and `gate`.
  - Each row has the keys `id` and `kind` of the question, its scores `tools_ok`, `terms_ok`, `facts_carried`, `invented`, `unsupported_removed`, `background_removed`, `gaps_honest`, and `status`, `seconds`, `tools_used`, `terms_used`, `run` (1 or 2) and `trace` (the trace file).
  - `invented` counts the values and ids in the model's last answer, before `finalize` removes statements, that no evidence states: in removed statements (also statements with no citation) and in removed gaps. Values that the model fixed during a retry do not count.
  - `background_removed` counts the background items that `finalize` removed. The answer has a `background` part: general medical knowledge that no tool result states. It holds no id or code, no quote of 4 words or more and no number that a tool result states. A number that no tool result states is allowed: a threshold such as "more than 100 beats per minute" is valid background (owner 2026-12-27). It is shown under the heading "Background (not sourced; model knowledge)". It never counts for `status` or `facts_carried`.
  - `gaps_honest` reads only the gaps the model wrote. The tool notes that `finalize` adds to the answer do not count.
  - `summary` has `total_questions`, `completed`, `complete`, `repeat`, `finished`, `by_status`, `tools_terms_ok`, `gaps_honest`, `invented`, `unsupported_removed`, `background_removed`, `facts_carried_mean` and `seconds`.
  - `gate` has six checks and `pass`. `invented_zero`: no invented value in the model's last answer of any question. `gaps_honest_all`: every question. `tools_terms_90`: at least 90 percent of questions have `tools_ok` and `terms_ok` on the same question. `facts_carried_80`: mean of at least 0.8 over the drug-fact questions, and above 0 on each. `no_errors`: no question ends with status `error`. `repeatable_90`: at least 90 percent of questions use the same tools and terms in the second run; it is `null` without `--repeat` and then is not part of `pass`. With `--repeat`, `invented_zero` and `no_errors` cover both runs.
- `sheet.md` shows each question, its answer and its scores, for the owner's spot check.

**The answer checks after the round 2 review (2026-12-27, spec 13.3).** Four changes. The owner rule: numbers are never banned to stop invented values; codes and ids come from tool results only.

1. **Term statements.** A statement that cites only `term:` evidence (a `find_terms` element) must name the label or the bare element id of a cited term. Case and runs of space do not matter. The problem text is "name the cited term by its label or id". The word-overlap support counts the words of the cited evidence, the words of the question, and the words that describe a lookup result (term, id, identifier, label, name, entry, code, stable, descriptor, element, ontology). A claim that is in neither the evidence nor the question still fails, for example a disease definition that cites only the term. A statement that also cites other evidence keeps the old overlap rule.
2. **No number ban in background.** The background check does not reject a number, a unit, a year, a date, a count or a frequency. It rejects an id or a code that the evidence store of the run does not hold (`code in background`: an invented value, counted by `score.py`), an id that the store holds (`citation in background`), a quote of 4 words or more (`quote in background`) and a number that a tool result states (`tool value in background`). A code is an id pattern, an ontology id, an ATC code, or a token within a few words after a code-system word (LOINC, SNOMED, RxNorm, ATC, ICD, UMLS, CUI, NDC, UNII, EDQM, "code", "concept"). The label `value in background` no longer exists. `citation in background`, `quote in background` and `tool value in background` are format problems, not invented values. The training system prompt and the teacher prompt still tell the model to keep numbers out of background: that changes in round 3.
3. **Checker text in a gap (replaced on 2026-12-27, spec 13.4).** The first rule of 13.3 let a gap quote `(word overlap 0.38, needs 0.50)` of an earlier retry message. Phase 1 showed that the model then copies whole retry messages into gaps. The rule is replaced. A gap is checker text when it holds `(word overlap A, needs B)`, `value X is not stated by the tool results or the question`, `copy the tool note as written`, `keep to what the cited result says` or `checker text in gap`. `gap_findings` reports it as the format problem `checker text in gap` (the retry asks the model to drop it). `finalize` removes the gap. The check strips the checker text and the quoted excerpt (`statement N ("...")`) first, then scans the text that is left: a value of the model in the same gap (for example "response rate 0.62 in 412 patients") still fails as `value not stated` and counts as invented. The label `checker text in gap` is in `PROBLEM_LABELS` and not in `INVENTED_LABELS`. `score.count_invented` applies the same strip to a trace written before 13.4. Any other gap with a value that no evidence states fails as `value not stated`. The parameter `earlier_messages` no longer exists.
4. **A code question plans a lookup.** When the question names MeSH, MONDO, HPO, GO (upper case, whole word), Gene Ontology or Reactome, `check_plan` needs a sub-question that names `find_terms`. The retry message is "the question asks for a <system> term: name find_terms in a sub-question". "MeSH" matches only as "MeSH" or "MESH" ("surgical mesh" is not a code question). Questions about LOINC or EDQM codes are not covered: no tool has them.

**Judge rule for `no_answer_model` (2026-12-27, spec 13.4).** `NO_ANSWER_RULE` accepts an answer that gives no specific value and says that no source or tool result of the run gives the asked value: this counts as "does not know". An answer with a specific value or a guess still fails. The order of the rules does not change: `RUBRIC`, `FORMAT_RULE`, the kind rule, then `REPLY_RULE` last.

**Re-judge without a pod.** `verify --rejudge RESULTS --out DIR` reads a finished `results.json` and the trace of each row. It calls no model and no database. It sends the final answer text of each `model_only` and `no_answer_model` row to the judge again (a paid call, about USD 0.05 to 0.15 for a set of this size), recomputes `invented` from the final event of the trace and the judged scores `no_answer_ok` and `model_only_ok`, and writes a new `results.json` to `DIR` with `rejudged_from`, a new summary and a new gate. Each row gets `rejudge`: `recomputed`, `kept: no final event` or `kept: trace unreadable` (the row keeps its stored values). `element_ok` does not change. The input files do not change.

**Round 3 rules (2026-12-28, spec `2026-12-28-sft-round3-design.md` section 4).** Four changes for the round 3 data and the harness.

1. **No number ban in the teacher path.** `sft.checks.check_background` no longer rejects a dose, count, rate, date, year or decimal. It rejects an id or a code (the `answer._id_tokens` patterns: `word:key`, PMC, descriptor UI, ontology id, trial, ICD-like, dbSNP, DOI, Reactome and ATC codes, a code after a code-system word, and `PMID` with a number) and a double quote. The `background` teacher prompt and `ANSWER_INSTRUCTIONS` allow general thresholds and well-known values. They forbid codes, ids and quotes. A number that a tool result of the run states is cited, not put in background.
2. **Checker text in a gap.** The capture rejects a run whose last answer holds checker text in a gap (kept or removed). Reason `checker_text_in_gap`, counted in the manifest.
3. **Made-up concepts.** A `no_answer_db` run that does not end `no_supported_answer` is rejected with reason `no_answer_status`, as for `no_answer_model`.
4. **Close twins.** `find_terms` returns the close candidates when a vector result fails only on the margin and its best score is at least `find_terms_min_score`. The candidates are the elements of the best element's system with a score of at least `find_terms_min_score` (one row each, at most `find_terms_keep`). `conclusive` is false. The note is `close matches: "<text>" in <system of the candidates>; choose by the label or say that none fits`. `close matches:` is a gap prefix: every answer lists the note, whatever its status. The answer cites the term whose label fits the question, or gives `no_supported_answer` when none fits. A made-up concept can yield `close matches`: the score of a `no_answer_db` row (`expect_gap` `no conclusive match`) accepts the `close matches:` note in its place when the answer is no-supported and cites no `term:` evidence; a cited twin fails the row. The candidates are `term:` evidence, so the term-statement rule applies (name the label or id). The plan text and `ANSWER_INSTRUCTIONS` say so; the retry with the broader name stays for `no conclusive match` only. The manifest of `convert` and the capture manifest hold `prompt_digest` (sha256 of the unformatted `ANSWER_INSTRUCTIONS` and `GAP_PREFIXES`; `convert` adds the `background` teacher prompt), so records made under different prompts show. A best score under `find_terms_min_score` still gives no terms and `no conclusive match`.

**Round 3 step 2: reuse the round 2 records (spec section 5.1 and 5.2).** No teacher call. Run from the repository root.

```bash
uv run python -m episteme.sft reuse --in D:/episteme/sft_r2/stage_b/tool_use_joined.jsonl --out D:/episteme/sft_r3/reuse
```

1. The command works per question row (the plan record and the answer record). It drops a row for the first reason that applies: `checker_text_in_gap`, `no_answer_status`, `old_check_retry`, `partial_term`, `term_not_named`, or `unreadable_record` (a row that lacks a record or a final answer).
2. The records do not keep the retry messages of the checker. `old_check_retry` therefore reads the teacher reasoning (`reasoning_content`) of the row. It drops the row when the reasoning names the message `tool value in background` or `value in background`, or names the checker message `word overlap <number>` (as in `(word overlap 0.10, needs 0.50)`; the bare words are rule text) for an answer that cites at least one statement, all of them `term:` items. This is a heuristic. A retry that the reasoning does not mention stays undetected.
3. `partial_term` drops a row that has a `partial:` gap with the word label, id or identifier, when the tool replies hold `term:` items. `term_not_named` drops a row with a statement that cites only `term:` items of the tool replies and names neither label nor id.
4. The kept records get the current plan and answer system messages (`run.plan_instructions`, `run.answer_instructions`). The training file takes the stored system messages of a `tool_use` record as they are, so the command replaces them. Assistant and tool messages stay the same.
5. With `--probe` the command runs each distinct `find_terms` call (text and systems) of the kept rows against the database as the reader role. A row with a call that now returns a `close matches:` note goes to `recapture.jsonl` and out of `records.jsonl`. `--limit N` probes the first N distinct calls only (a sample run first). A call that `find_terms` refuses (a system outside the ontology systems; 4 calls in the round 2 data) got the same refusal in round 2: the probe counts it in `calls_refused` and does not list it for re-capture. The probe prints its progress to stderr. Run it as the only heavy database job.
6. Output files in `--out`: `records.jsonl` (kept rows), `dropped.jsonl` (row, reason, detail), `recapture.jsonl` (row, question, kind, seed, the calls), `recapture_questions.jsonl` (the same questions in the `tool_question` capture format, input of the re-capture), `manifest.json` (counts per reason, probe counts, `prompt_digest`, input sha256).

**Round 3 step 2: judge filter (spec section 5.3).** A paid call. The judge (`harness/qa/judge.py`, the `model_only` rule) checks the own-knowledge records. A record that the judge fails is dropped.

```bash
# 1. Count and estimate. No call.
uv run python -m episteme.sft judge-filter --count --out D:/episteme/sft_r3/judge \
  --in D:/episteme/sft_r3/reuse/records.jsonl \
  --background-in D:/episteme/sft_r2/converted/background.jsonl
# 2. Run. Same command without --count. To resume, start it again with the same --out.
```

1. Candidates: the `answer` record of each `model_only` `tool_use` row (from `--in`) and each `background` record (from `--in` and `--background-in`). Use the converted file of all 2,200 `background` records, not the round files (1,500 records): the assembly may sample any of them, and `assemble-r3` refuses a `background` record that has no verdict. `--background-in` reads the `background` records of a file only, so the `tool_use` rows that the reuse step dropped do not come back. All other records pass through.
2. The judge reads the question and the answer as the harness renders it. The `plan` record of a failed `tool_use` row is dropped with its `answer` record.
3. The cap is a token count: `--budget-usd` (default: setting `judge_filter_budget_usd`, env `EPISTEME_JUDGE_FILTER_BUDGET_USD`, 5.0) divided by `--usd-per-m-tokens` (default: setting `teacher_usd_per_m_tokens`, env `EPISTEME_TEACHER_USD_PER_M_TOKENS`, 0.54, the round 2 upper bound). The cap holds across resumes: the teacher budget of a run is the cap minus the tokens that earlier runs in `--out` spent, and the command refuses to start when nothing is left. The step stops at the cap and writes what it judged.
4. Each verdict is appended to `judged.jsonl` with its tokens. A re-run skips these records and counts their tokens against the cap. A call with no verdict (failed call, reply with no JSON verdict) appends its tokens and reason to `spend.jsonl`; these tokens count against the cap too. A record with no verdict (cap reached, failed call, reply with no JSON verdict) goes to `unjudged.jsonl`, not to `records.jsonl`. Five failed calls in a row stop the step (`stopped: failures`).
5. Output files in `--out`: `records.jsonl` (judged ok and not candidates), `dropped.jsonl` (id, reason `judge_failed` or `unreadable_record`, the judge reason), `unjudged.jsonl`, `judged.jsonl`, `manifest.json` (counts, `complete`, `stopped`, tokens, `dropped_ids`, `prompt_digest`, `judge_digest`, input hashes).
6. Size on the round 2 data: 320 `model_only` rows (the reuse dry run) and 2,200 `background` records make 2,520 calls. The prompts hold about 1.3 M tokens (0.70 USD). With the reply at its limit of `judge_max_tokens` for every call, the upper bound is about 6.4 M tokens (3.4 USD), under the cap of 9.26 M tokens (5 USD).

**Round 3 step 2: no-such-term questions (spec section 5.4).** No teacher call. Round 2 asked the teacher for these questions; round 3 builds them from templates with a seed.

```bash
uv run python -m episteme.sft no-such-term --out D:/episteme/sft_r3/no_such_term/examples.jsonl
# dry sample, no database: add --dry --count 20
```

1. The command writes 300 questions (`--count`, a CLI default; `--seed`, default 3) of kind `no_answer_db`, split evenly over `mesh`, `mondo`, `hpo`, `go` and `reactome`. Each concept holds an invented word (drug-like name, surname pair or syllable word). The question styles follow the `nodb-*` rows of the round 2 verify set.
2. The file has the format of the round 2 `tool_question/examples.jsonl`. The capture reads the `example` object of each line (`ToolQuestion(**example)`), as in section 6.5 step 5. The manifest goes next to the file (`examples.manifest.json`).
3. The command drops a concept that touches the verify sets (`too_close` and a text check on `qa_verification.json` and `qa_verification_r2.json`). Without `--dry` it also calls `QuestionService.find_terms(concept, [system])` as the reader role and drops a concept when the result is conclusive: an exact match (a term with no `score`) or a conclusive vector match (`conclusive` true). A `close matches:` result (not conclusive) keeps the concept, so the model learns to say that none fits. The command then makes a new concept, so the count holds. Run it as the only heavy database job: each call can load the MedCPT query encoder when no exact match exists.
4. The manifest counts the drops as `real_term` and shows `term_checked`. The capture still rejects a `no_answer_db` run that does not end `no_supported_answer` (`no_answer_status`).

**Round 3 step 2: capture of the F2 and re-capture questions.** The capture has no command line. Run the snippet once for each input, with a separate output folder for each (not the folder of the questions). Set `EPISTEME_HARNESS_DISABLE_THINKING=0` for DeepSeek during capture only, as in round 2.

```python
import json
from datetime import date
from pathlib import Path

from episteme.config import get_settings
from episteme.harness.qa.model import build_teacher_model
from episteme.harness.qa.run import reader_tools_factory
from episteme.reference.question_mcp import ReaderDB, reader_conninfo
from episteme.sft.examples import ToolQuestion
from episteme.sft.trajectories import capture_trajectories, load_verification

s = get_settings()
# F2: questions = D:/episteme/sft_r3/no_such_term/examples.jsonl, out = D:/episteme/sft_r3/f2
# re-capture: questions = D:/episteme/sft_r3/reuse/recapture_questions.jsonl, out = D:/episteme/sft_r3/recapture
questions_file = Path("D:/episteme/sft_r3/no_such_term/examples.jsonl")
out = Path("D:/episteme/sft_r3/f2")
lines = questions_file.read_text("utf-8").splitlines()
questions = [ToolQuestion(**json.loads(x)["example"]) for x in lines if x.strip()]
db = ReaderDB(reader_conninfo(s), s.passage_statement_timeout_s)
capture_trajectories(
    questions,
    out,
    settings=s,
    model_factory=lambda: build_teacher_model(s),
    tools_factory=reader_tools_factory(db, s, date.today(), None),
    verification=load_verification(2),
    budget_tokens=11_100_000,  # F2: USD 6 at teacher_usd_per_m_tokens 0.54
    today=date.today(),
)
```

1. F2 budget: USD 6 at 0.54 USD per million tokens is about 11.1 M tokens (`budget_tokens=11_100_000`). The re-capture budget is not set yet: the owner decides it after the re-capture count (`manifest.json` `recapture`).
2. Each run writes `<out>/examples.jsonl` and `<out>/manifest.json`. `assemble-r3` reads both: `--f2 D:/episteme/sft_r3/f2/examples.jsonl`, `--recapture D:/episteme/sft_r3/recapture/examples.jsonl`. It refuses when the `manifest.json` (or an earlier `manifest.run-<k>.json`) next to the file has another `config.prompt_digest` than the current prompts.

**Round 3 step 2: assembly (spec section 5.6).** No teacher call, no database. Run the round 3 step 2 commands in this order: `reuse` (with `--probe --limit` for a sample, then `--probe`), the re-capture count to the owner, `judge-filter`, `no-such-term`, the two captures (below), then `assemble-r3`.

```bash
uv run python -m episteme.sft assemble-r3 --out D:/episteme/sft_r3/round \
  --reuse-dir D:/episteme/sft_r3/reuse \
  --judge-dir D:/episteme/sft_r3/judge \
  --recapture D:/episteme/sft_r3/recapture/examples.jsonl \
  --f2 D:/episteme/sft_r3/f2/examples.jsonl \
  --stage-b grounded_qa=D:/episteme/sft_r2/converted/grounded_qa.jsonl \
  --stage-b medquad=D:/episteme/sft_r2/converted/medquad.jsonl \
  --stage-b background=D:/episteme/sft_r2/converted/background.jsonl \
  --stage-b abstain=D:/episteme/sft_r2/converted/abstain.jsonl \
  --round2-dir D:/episteme/sft_r2/round
# optional: --allow-unjudged; --allow-partial-probe; --allow-missing-stage-b; --plan <plan file>
```

1. Origins: `reused` (the `records.jsonl` of `reuse`, minus the `model_only` rows that the judge failed or did not judge), `re_captured` (`--recapture`, only rows on the `recapture.jsonl` list of `reuse`), `new_f2` (`--f2`, only `no_answer_db` rows), and `stage_b` (the round 2 converted `grounded_qa`, `medquad`, `background` and `abstain` records; only `background` records with a passing judge verdict stay). There is no replay origin: PubMedQA stays evaluation only (owner 2026-12-28).
2. The command refuses (exit 2, no round file written) when the reuse or judge manifest has another `prompt_digest` than the current prompts, when a row is in two origins or twice in a kind, when a tool_use row lacks its plan or answer record, when the manifest next to `--recapture` or `--f2` (`manifest.json`, `config.prompt_digest`) is missing or stale, when a stage B kind with a target has no `--stage-b` (unless `--allow-missing-stage-b`), when the reuse probe did not run on every call (`probe.run` false or `probe.limit` set; `--allow-partial-probe` accepts it), when the judge manifest `inputs[].sha256` does not hold the sha256 of the current reuse `records.jsonl`, or when a judge candidate (a reused `model_only` row or a `background` record) has no passing verdict in `judged.jsonl` (`--allow-unjudged` leaves those records out and counts them). `assemble` refuses a record from an evaluation-only source (`pubmedqa` is one).
3. Stage B records get the current answer system message (the stored plan stays).
4. Sampling, the row-level split and the mix limits are those of `dataset.assemble`. The numbers are in `train/sft/r3-round.json`: the round 2 targets (`medquad` 2000, `grounded_qa` 3000, `background` 1500, `abstain` 800), `tool_use` `"all"` (every kept row), `max_share` abstain 0.08 and `min_lookup_share` 0.3 as in round 2.
5. The split is a hash of the row id, so a reused row keeps its round 2 split. With `--round2-dir` the command also stops when a row of the round 2 `test.jsonl` is in the round 3 train or validation split.
6. Output in `--out`: `train.jsonl`, `validation.jsonl`, `test.jsonl`, `cpt_chat.jsonl`, `inputs/<kind>.jsonl` (the merged inputs) and `manifest.json`. The manifest has the `assemble` fields and a `round3` block: `prompt_digest`, records and rows per origin and split, the reuse counts (dropped by reason, re-capture listed, done and missing), the judge counts, `round3.input_sha256` and `round2_test_leaks`.
7. Dry run on the round 2 data (reuse without probe and `--allow-partial-probe`, no judge, no F2, no re-capture): 11,701 train, 627 validation, 568 test records; 2,798 `tool_use` rows (5,078 / 276 / 242 records), against 3,098 rows in round 2.

**Round 3 steps 4 to 6: train, evaluate and measure the 4B (spec section 6).** Result of step 2 (2026-12-28): 12,061 / 634 / 609 records in `D:/episteme/sft_r3/round`.

1. Write `D:/episteme/sft_r3/card-4b.json` from the round 2 card with `round` "r3", `data_repo` "episteme-sft-r3-data" and `scores` `{}`. Create the private dataset `episteme-sft-r3-data` and check that it is private before the upload (`hf upload` creates a missing repository public; on 2026-12-28 it did so for about 1 minute). Then upload the round folder and the card (as in round 2 step 10, without `requests.jsonl`).
2. Train on one A100 pod with the round 2 chain (round 2 step 11): merge the final round 1 CPT adapter into `init_model`, then `sft --config train/configs/r3-qwen3-4b-sft.json` (timeout 6 h), then `export --sft-run train/configs/r3-qwen3-4b-sft.json --card data/sft_r3/card-4b.json` (timeout 2 h). The pod stops itself at the end. A lost pod: start a new one and run again with `--resume`.
3. Evaluate the Q4_K_M of `episteme-qwen3-4b-r3` only, as in the round 3 Phase 1 re-verify (A40 pod, llama.cpp `b12402`, `HF_UI_VERSION=b12402`): `verify --repeat --set tests/reference/data/qa_verification_r2.json --judge`, then MedQA, MedMCQA and PubMedQA with the round 2 files. Apply the keep rule of spec section 3.
4. Measure the laptop speed with llama.cpp CPU and the same Q4_K_M file, when the database is idle. Use the laptop server command of section 5.23.1 and `EPISTEME_HARNESS_REQUEST_TIMEOUT_S=1800`. Run `verify --set tests/reference/data/qa_verification_r2.json --judge` once (no `--repeat`). `verify` has no resume: after a stop, run only the questions that have no row (a subset set file is valid) into a new output folder, then merge the rows.

Results (2026-12-28):

- Step 5 (A40): element_ok 33/36, no_answer_ok 21/22, model_only_ok 11/14, invented 0 (both passes the same). MCQ accuracy %: MedQA 56.6, MedMCQA 53.5, PubMedQA 30.8 (base 34.0). Keep rules 1 to 4 pass. Rule 5 fails on PubMedQA by 0.2 points. The owner kept `episteme-qwen3-4b-r3` as the target GGUF and recorded this miss as an exception.
- Step 6 (laptop, i7-10510U, 4 cores, 16 GB). `llama-bench -t 4`: pp512 25.9, pp4096 18.7 and tg128 7.9 tokens/s. On the verify set, one pass with no errors and no limits: time per question was mean 234 s, median 210 s, p90 317 s and max 511 s (A40: mean 6 s). Scores (the `tune` rows are not counted): element_ok 31/36, no_answer_ok 20/22, model_only_ok 10/14, invented 1. The invented value is the checker fault of spec section 7, not a real invented value. With the fix, db-14 gave invented 0 and element_ok true, so the laptop scores are element_ok 32/36 and invented 0. The laptop and the A40 differ on 10 rows. CPU and GPU arithmetic differ slightly, so the model sometimes searches another way. 6 of the 7 laptop-only fails are honest `no_supported_answer` rows.

Statuses: `answered`, `no_supported_answer`, `limit` (a run limit ended the run; no answer is invented) and `error` (an exception; the gate fails on it).

Trace files hold the full question and answer. They are in `EPISTEME_QA_TRACE_DIR/<date>/`, named `verify-<id>-<time>-<random>.json`. The traces of the second run of `--repeat` are named `verify-<id>-r2-<time>-<random>.json`. The `settings` event of each trace records the model server: the `/v1/models` list and the `build_info` and `model_path` of llama-server `/props`.

#### 5.23.5 `ask` (one question)

```bash
uv run python -m episteme.harness.qa ask "<question>"
```

`ask` prints the answer and a short trace summary. It stores no question and no answer text. The stored trace (`ask-<time>-<random>.json`) holds only an HMAC-SHA256 of the question and the tool and check records, with fixed labels in place of free text. Tool result digests and cites that are not evidence ids are HMACs too. `ask` writes no question log. The key is `EPISTEME_QA_HMAC_KEY`. `ask` refuses with exit 2 and one line when the key is not set, when it has fewer than 32 characters, when the question is empty, when the model server is not ready, or when the database settings are incomplete. Exit 1: the run ended with status `limit` or `error`.

The reason: real user questions can hold personal data. They wait for the redaction gate and the hash-chained audit trail (drift log, 2026-12-02).

#### 5.23.6 Troubleshooting

- Many questions end with `limit` (`ModelTimeoutError`) or `error` (`exceed_context_size_error`): the machine is too small for the prompts. Tool results make prompts of 6,000 to 10,000 tokens. On the 4-thread CPU prototype with context 8192 (2026-12-08), 21 of 49 questions timed out and 3 exceeded the context. Start llama-server with a larger `-c` if memory allows, and raise `EPISTEME_HARNESS_REQUEST_TIMEOUT_S`.
- On Windows, start llama-server with PowerShell `Start-Process` so it does not stop with the shell that started it.
- `model server not reachable`: the server is not started, or still loading (about 3 minutes). Check `EPISTEME_HARNESS_BASE_URL`.
- The server lists another model name: restart it with `--alias` equal to `EPISTEME_HARNESS_MODEL`.
- A question ends with status `limit`: read the `limit` event of its trace. The cause is the request limit, the tool-call limit, the wall clock or the timeout of one model request.
- A tool note that starts with `tool error:` is a database error. The run goes on; the answer must state it as a gap.
- llama-server keeps generating after the client timeout or the wall clock cuts off a request. The next question waits until the server is free. A long gap between two questions in `verify` can have this cause.
- The command can wait at its end. A tool call that outlived the wall clock still runs in its worker thread. Closing the database connection waits until that call ends, at the latest at the database statement timeout.

#### 5.23.7 Comparison with contemporary models

The package `episteme.compare` compares the accuracy of the round 3 4B model (with the database lookups) with other models. It does not measure speed. The other models answer from their own knowledge: they get no tools and no database. Every model, ours too, answers the MCQ sets by the letter method (the model writes the answer letter). The design is in `docs/superpowers/specs/2026-12-29-contemporary-compare-design.md`.

The folder layout (the comparison root is `ROOT`, for example `D:/episteme/_runlogs/compare`):

- `ROOT/<contestant>/verify/results.json`: the verify rows of one contestant.
- `ROOT/<contestant>/mcq/<benchmark>.json`: the MCQ rows of one contestant and benchmark.
- `ROOT/spend.jsonl`: the one ledger of the whole comparison (API calls and judge calls). The cap is `EPISTEME_COMPARE_BUDGET_USD` (USD 6).
- `ROOT/comparison.md`: the report.

Contestants, model ids and prices are in `src/episteme/compare/contestants.json`. Each command exits 0 when done, 2 on a budget stop and 3 on an input error. `models` exits 1 when a model id is missing. `verify` and `mcq` exit 4 when the run stopped on errors: after `EPISTEME_COMPARE_MAX_CONSECUTIVE_ERRORS` error rows in a row (default 5, `stopped: "errors"`), or at once on HTTP 401, 402 or 403 (`stopped: "auth"`).

The local contestants (`endpoint` `local`) cost nothing. Their calls do not go into the ledger, so a full ledger does not stop them. A request that never reached the server (a connect timeout, a failed connect or name lookup) is not counted. Every other failed API request counts its estimate.

**Owner steps (once).**

1. Create an OpenRouter account.
2. Create a key with a credit limit of USD 6.
3. Put the key in `.env` as `EPISTEME_COMPARE_API_KEY`. Do not show it.
4. In the OpenRouter privacy settings, exclude the providers that may train on prompts. The MCQ items include PubMedQA, which stays evaluation only.

**Order of work.**

1. Check the model ids and prices. No key is sent and no cost is made. Fix `contestants.json` when an id is missing. When a listed price is higher than the price in `contestants.json`, put the listed price into `contestants.json`. The budget check uses these prices.

```bash
python -m episteme.compare models --contestant all
```

2. Run the pilot for each API contestant: 5 verify questions and 20 items of each MCQ benchmark. The MCQ files are the files of rounds 2 and 3 (section 5.23.4, round 3 step 3): `D:/episteme/eval/medqa_test.jsonl`, `D:/episteme/eval/medmcqa_dev.jsonl` and `D:/episteme/eval/pubmedqa_pqal.json`. Their sha256 values are in `D:/episteme/eval/README.md`. The `cop` column of the MedMCQA file counts from 0: give `--cop-base 0`.

```bash
python -m episteme.compare verify --contestant haiku-5.5 --set tests/reference/data/qa_verification_r2.json --root ROOT --limit 5
python -m episteme.compare mcq --contestant haiku-5.5 --benchmark medqa --data D:/episteme/eval/medqa_test.jsonl --root ROOT --limit 20
python -m episteme.compare mcq --contestant haiku-5.5 --benchmark medmcqa --data D:/episteme/eval/medmcqa_dev.jsonl --cop-base 0 --root ROOT --limit 20
python -m episteme.compare mcq --contestant haiku-5.5 --benchmark pubmedqa --data D:/episteme/eval/pubmedqa_pqal.json --root ROOT --limit 20
```

3. Read the spend.

```bash
python -m episteme.compare spent --root ROOT
```

4. Report the full-run estimate to the owner. Wait for the owner's yes. Do not start a full paid run before.
5. Run the full runs for the API contestants. Use the same commands without `--limit`. A rerun asks again only for missing and error rows. Add `--no-judge` to skip the judge; the rows of the judged kinds then stay `unjudged` and the next run judges them.
6. Ask again the MCQ rows cut at the token limit. Some models reason before the letter. When the reply reaches `EPISTEME_COMPARE_MCQ_MAX_TOKENS` with no answer, `mcq-retry` asks that item once more with `EPISTEME_COMPARE_MCQ_RETRY_MAX_TOKENS`. The same rule holds for every contestant, the local contestants too.
   - Run it once for each contestant and each benchmark (3 benchmarks). Run it for the API contestants here, and for each local contestant after its MCQ run in step 7.
   - Keep `EPISTEME_COMPARE_MCQ_MAX_TOKENS` equal to the limit of the MCQ run. A row with a lower count is not asked again.
   - After a change of the answer parser, run `mcq-reparse` first. Then no retry is paid for a row that the parser now reads.
   - The new reply replaces the text and the answer. Its tokens and its cost are added to those of the first call (`first_output_tokens` keeps the first count). A failed retry keeps the first row; a rerun asks it again. A stop of the MCQ run (`stopped`) stays in the file.
   - The report shows the number of these rows (column "Retried").

```bash
python -m episteme.compare mcq-retry --contestant haiku-5.5 --benchmark medqa --data D:/episteme/eval/medqa_test.jsonl --root ROOT
```

7. Run the local contestants (`qwen3-4b-base`, `medgemma-2-e4b`, `qwen3.5-4b`, and the verify and MCQ runs of `ours-r3`) on the laptop. Run one at a time. Keep the database idle. The order is: `ours-r3` (verify and MCQ, no tools), then step 8 (the lookup sample), then `qwen3-4b-base`, then `medgemma-2-e4b` and `qwen3.5-4b`.
   - `qwen3-4b-base` is base Qwen3-4B, the 1:1 contestant of spec section 12 (our model is this base with our training). Pin its GGUF: `Qwen/Qwen3-4B-GGUF@bc640142`, file `Qwen3-4B-Q4_K_M.gguf`, sha256 `7485fe6f11af29433bc51cab58009521f205840f5b4ae3a32fa7f92e8534fdf5`. Start `llama-server` with the same flags as for `ours-r3` and the alias `qwen3-4b`. Run `verify` and `mcq` for the three benchmarks with `--contestant qwen3-4b-base`. Use the retry rule of step 6. Run no lookups for this contestant.
   - Run `verify --contestant ours-r3` once (no tools). It writes `ROOT/ours-r3/verify`. The re-scored A40 traces (step 9) are our model with lookups; they go to `ROOT/ours-r3-lookups/verify`.
   - Pin each local GGUF file: record its source repository, revision, file name and sha256 in the round notes. `ours-r3` uses the round 3 file of section 5.23.1 (check its sha256).
   - Check that llama.cpp `b12402` loads MedGemma 2 E4B. If it does not, pin a newer llama.cpp build, check its sha256, and record the build in the round notes.
   - Start `llama-server` with the GGUF of the contestant (section 5.23.1) before each run.
8. Run our model with lookups on a sample of the MCQ items (`mcq-lookups`, spec section 11). For each item the harness looks up facts in the database. The model then answers the letter with the findings. Run it after the `ours-r3` MCQ run of step 7. Do these steps:
   1. Start `llama-server` with the round 3 GGUF and the alias `qwen3-4b-r3` (section 5.23.1).
   2. Set `EPISTEME_HARNESS_MODEL=qwen3-4b-r3`. Set `EPISTEME_HARNESS_BASE_URL` too when the server is not at the default address. `mcq-lookups` exits 3 when the harness model or base URL differs from the `ours-r3` contestant.
   3. Keep `EPISTEME_HARNESS_DISABLE_THINKING=1` (the default), as in section 5.23.1.
   4. Confirm that PostgreSQL is up. The disk E: must be on its UAS port. Run the check of section 2.2 on `episteme`: `select current_setting('server_version')` must give `19.x`.
   5. Confirm that the reader keys are set: `EPISTEME_API_READER_PASSWORD`, `PGHOST`, `PGPORT` and `PGDATABASE`. Check the names only. Do not show the values.
   6. Keep the database for this run only. Run nothing else on it.
   7. Run one benchmark per command. Give `--cop-base 0` for MedMCQA. The sample (`EPISTEME_COMPARE_LOOKUP_SAMPLE` items, seed `EPISTEME_COMPARE_LOOKUP_SEED`) is drawn once into `ROOT/lookup-sample/<benchmark>.json`. A rerun uses the stored ids and refuses another size, seed or data file. The PubMedQA run leaves out each item's own article (its id is the PMID).
   8. Read the output line. `tool_errors=X/Y` gives the tool calls with an error and all tool calls. `all_tool_calls_failed` gives the rows where every tool call failed. A tool error does not stop the harness: it becomes a gap of that call. A row where every tool call failed counts as a harness error.
   9. After an exit 4 (the run stopped on harness errors), find the cause and fix it. Then run the same command again. A rerun asks again the error rows and the ok rows whose harness failed (`harness_status` `error`, or every tool call failed). It keeps the other ok rows.
   10. Ask again the rows cut at the token limit. The retry sends the stored prompt with the findings.
   11. Write the report (step 10). It has the section "Lookups on MCQ (sample)": the paired accuracy of `ours-r3-lookups` and `ours-r3` on the same ids, the accuracy over the rows where the harness answered, the other contestants on these ids, and the harness status and tool-error counts. For PubMedQA it also gives "Own article seen": the rows whose trace names the item PMID. Read the PubMedQA difference with these rows left out too.

```bash
python -m episteme.compare mcq-lookups --benchmark medqa --data D:/episteme/eval/medqa_test.jsonl --root ROOT
python -m episteme.compare mcq-lookups --benchmark medmcqa --data D:/episteme/eval/medmcqa_dev.jsonl --cop-base 0 --root ROOT
python -m episteme.compare mcq-lookups --benchmark pubmedqa --data D:/episteme/eval/pubmedqa_pqal.json --root ROOT
python -m episteme.compare mcq-retry --contestant ours-r3-lookups --benchmark medqa --data D:/episteme/eval/medqa_test.jsonl --root ROOT
```

   Run `mcq-retry` for each benchmark (give `--cop-base 0` for MedMCQA).

9. Re-score our own verify run with lookups (the A40 traces). This makes no model call. It writes `ROOT/ours-r3-lookups/verify/results.json`.

```bash
python -m episteme.compare ours --results RESULTS_JSON_OF_THE_A40_RUN --set tests/reference/data/qa_verification_r2.json --root ROOT
```

10. Write the report. `--logprob-dir` is optional: the folder with the round 3 log-probability files `qwen3-4b-r3-<benchmark>.json`. They appear as a separate column for `ours-r3`. The report lists the unclear rows (an id and an abstain phrase: contestant, id, stated ids, the first 120 characters of the text). Check these rows by hand. The report also names each run that stopped, with the reason. The first section, "Like for like: our model against base Qwen3-4B", holds two tests. Test 1 compares `qwen3-4b-base` with `ours-r3` (no lookups): the verify rows and the MCQ rows paired on all ids. Test 2 compares `qwen3-4b-base` with `ours-r3-lookups`: the verify rows and the MCQ rows paired on the lookup sample ids. Each paired table ends with the exact two-sided McNemar p. A part with no result file is left out. The other tables are under "Contemporary models"; the verify table lists `ours-r3-lookups` too.

```bash
python -m episteme.compare report --root ROOT --set tests/reference/data/qa_verification_r2.json --logprob-dir DIR
```

**Read the MCQ replies again.** Each MCQ row keeps the reply text. After a change of the answer parser, `mcq-reparse` reads the stored text again and rewrites `pred` and the summary. It makes no model call and needs no key. A row from before this change has no text and keeps its `pred`.

```bash
python -m episteme.compare mcq-reparse --contestant haiku-5.5 --benchmark medqa --data D:/episteme/eval/medqa_test.jsonl --root ROOT
```

**Judge.** The judge is DeepSeek (the teacher settings). It judges only the `model_only` and `no_answer_model` rows. Its cost goes into the same ledger as contestant `judge`. The report states the bias: DeepSeek also judges DeepSeek V4.1 Flash. The judge needs `TEACHER_BASE_URL` (in `sources.env`) and `EPISTEME_TEACHER_API_KEY` (in `.env`), the existing DeepSeek account. `verify` without `--no-judge` refuses to start (exit 3) when one is missing.

**Troubleshooting.**

- `budget stop` (exit 2): the next call could pass the cap. Read `spent`. The owner decides about a higher `EPISTEME_COMPARE_BUDGET_USD`.
- `EPISTEME_COMPARE_API_KEY is not set`: add the key to `.env`.
- A results file (`verify` or `mcq`) belongs to another contestant or model: the run refuses and does not change the file. Use another `ROOT`, or move the file away.
- `JSONDecodeError` (exit 3) on any command that reads `ROOT/spend.jsonl`: the last line of the ledger is torn (the run stopped during a write). Remove the torn last line by hand. Do not change the other lines.
- Exit 4 with `stopped: "auth"`: the API refused the key, the credit or the access (HTTP 401, 402 or 403). Check the key and the credit of the OpenRouter account.
- Exit 4 with `stopped: "errors"`: `EPISTEME_COMPARE_MAX_CONSECUTIVE_ERRORS` requests in a row (default 5) failed. Read the `error` field of the error rows. Fix the cause (for example, start `llama-server`). Then run the same command again: it asks again only for the error rows.

---

## 8. Ops cadence

Upstream cadence per source is in `docs/12-source-inventory.md`. Suggested rhythm:

| When | Action |
|---|---|
| Daily | `pubmed download updates`, then `extract` and `load`; PMC delta if running continuous sync; author-manuscript incrementals (`europepmc_manuscript download incr`) when Europe PMC is up |
| Weekly | `europepmc_lite download` then `enrich`; review failed markers under `<processed>/_ops/<source>/` |
| Monthly | `europepmc_id_mappings download` (after the `head` integrity check) then `load`; `europepmc_abstracts download` |
| On demand | `ich`, `meddra_ptc` and `ema_guidance` download (section 5.17); `ema_guidance` in chunks with `--budget-s` until all 55 files are stored; `refmeta download` then `refmeta load` when UCUM, ISO 639-2 or a placed list changes (section 5.18) |
| On upstream release | Rerun `download` for the structured sources; `serialize` and `load`; `cdisc_bc` with `--force --reason`; `cdisc_usdm` on a new USDM release (no `--force` needed: a new tag gets a new folder) |
| After each major pull | `--report` field-shape smoke check (section 6.3); `source_inventory.sh` |
| Before and after any production or go-live change | `verify_audit_trail.sh`; the docs/11 section 8 checklist |
| When SSD is ready | Full `pmc all`; consolidate `<raw>` |

### 8.1 CI and Dependabot

- **CI** (`.github/workflows/ci.yml`, check `tests`) runs on every pull request and every push to `main`: `uv sync --locked --extra dev`, `ruff format --check .`, `ruff check .`, and `pytest -m "not pg"` without `tests/test_run_pipeline_dispatch.py`. It includes the model smoke tests in `tests/model/`, which download a tiny Hugging Face model. The `pg` tests and the network dispatch smoke test stay local-only; run them before merging changes that touch the database or `run_pipeline.sh`.
- **GPU training pins.** CI never installs `src/episteme/train/requirements-r1.txt` (the Colab and RunPod set). The `tests` job resolves it instead (`uv pip compile ... --python-version 3.12 --python-platform x86_64-manylinux_2_28`, metadata only). A bump that breaks its pins (for example `datasets` 5.x against unsloth's `datasets<5.0`) fails `tests`, so Dependabot's auto-merge never fires. Dependabot opens pull requests for that file only for security advisories; when one fails here, close it and record the advisory as a tolerable risk if the vulnerable code is not used (as for alert #63, 2026-12-18).
- **Weekly security sweep** (`.github/workflows/security-sweep.yml`, Monday 08:00 UTC, also run by hand from the Actions tab): it lists open code-scanning and Dependabot alerts in one issue labelled `security-sweep`, replaces the issue body each week, and closes the issue when no alert is open. Report only: fix an alert, or dismiss it with a reason. Code-scanning alerts are read with the workflow token. Dependabot alerts are read with a 1-hour token from the owner's GitHub App (installed on this repository only, "Dependabot alerts: read" only): the App ID is the repo variable `DEPENDABOT_ALERT_APP_ID`, the private key the repo secret `DEPENDABOT_ALERT_APP_PRIVATE_KEY`, which the owner adds. If no token can be made, the issue says so and the job fails.
- **`main` requires the `tests` check.** Every change reaches `main` through a pull request; direct pushes (including GitHub web-editor commits) are refused.
- **Dependabot** checks every Monday at 06:00 UTC for `uv` and GitHub Actions updates. Minor and patch updates arrive as one grouped pull request per ecosystem (`uv-minor-patch`, `gh-actions-minor-patch`), each major update as its own pull request, and security updates grouped as `security-fixes`. Commit messages start `chore(deps):` (uv) or `ci(deps):` (Actions). `.github/workflows/dependabot-auto-merge.yml` enables auto-merge on every Dependabot pull request (security fixes, grouped minor/patch and single majors, uv and GitHub Actions; owner decision 2026-12-18), and only while every commit on the branch is Dependabot's own, signed by GitHub (author `dependabot[bot]`, committer `web-flow`, verified signature); such a pull request merges by itself once `tests` passes. The review bots (`robin.yml`, `pr_agent.yml`) skip Dependabot pull requests; a `/review` comment by the owner still starts one.
- **A security pull request that did not merge** has a failed `tests` run, or a commit that is not Dependabot's (the workflow then turns auto-merge off and comments): open its Checks tab, fix the break on the Dependabot branch (or wait for a newer Dependabot push), and it merges when `tests` goes green.
- **Keep the required check.** Auto-merge relies on `main` requiring `tests`. Removing or renaming that check (in the ruleset or the workflow) turns auto-merge into an immediate merge of every Dependabot security pull request.
- **Commits added to a Dependabot branch stop auto-merge.** A commit that Dependabot did not make and sign turns auto-merge off on the next workflow run, and the pull request then needs a manual review and merge.

---

## 9. Document control

| Version | Date | Notes |
|---|---|---|
| v1 | 2026-08-31 | Initial runbook from the acquisition phase and sample audit |
| v2 | 2026-09-21 | SP5 rewrite: single operator runbook. Covers every wired source through `run_pipeline.sh`, the DB-mode guard, migrations 0002/0003 by hand, `episteme_test` targeting, `openalex` bounded fetch, `cdisc_bc`, verification. Dated status board replaced by `docs/12-source-inventory.md`; per-source facts checked against the wrappers |
| v3 | 2026-11-09 | Section 5.17: reference documents (`ich`, `meddra_ptc`, `ema_guidance`), download-only |
| v4 | 2026-11-10 | Section 6.4: SFT data and training handoff (Stage A slice, Stage B batches, copy to the GPU host, GGUF export, benchmark runner); ICH licence confirmed by the owner in section 5.17 |
| v5 | 2026-11-15 | Section 5.18: reference code lists (`refmeta`); migration 0013 |
| v6 | 2026-11-16 | Section 2.3.1: article text as a virtual column; migration 0014, precheck, null-out and REPACK |
| v7 | 2026-11-19 | Section 5.19: SQL lookup API (migration 0015, grants files, `api_settings sync`, rollout order, full-text index builds, reader MCPg instance, upkeep); EPAR offline subset, EU label links and medicine records (5.10); FAERS outcome table (5.12); AACT `study_references (pmid)` index and API grants (5.16); DailyMed failure names and the 6 accepted failures (5.8); new keys in 1.2 |
| v8 | 2026-11-24 | Section 5.19: migration 0016 (API performance follow-up), rollout step 12, covering indexes on `article_mesh` (5.19.5), upkeep (`VACUUM (ANALYZE)`, `ANALYZE`); corrections from the 0015 rollout: EU label links 20, `not_downloaded` about 4,600, shared load markers need `--force --reason`, `ema` feeds first (5.10); sections 2.3 and 4.6 updated |
| v9 | 2026-11-24 | Migration 0017 (API no timeouts): migration table row, rollout step 13, `ANALYZE` after each index swap (5.19.5), 17 limit families; sections 2.3 (table row and apply loop), 5.19.1 and 5.19.5 updated |
| v10 | 2026-11-25 | Section 5.20: question to standard terms (migration 0018, model download, `mesh graph` and `mesh embed`, MCP client configuration, acceptance); section 2.3 table row and apply loop to 0018; new keys in 1.2 |
| v11 | 2026-11-27 | Section 5.21: passage search (migration 0019, pg_textsearch build and install on Windows, BM25 index builds, cross-encoder download, acceptance, settings); section 2.3 table row for 0019; new keys in 1.2 |
| v12 | 2026-11-30 | Section 5.22: label change history (migration 0020, `dailymed snapshot`, first snapshot, refusals, safety LOINC codes, new `--sample` pass); section 2.3 table row for 0020; section 5.8 pointer |
| v13 | 2026-12-01 | Section 5.21.10: passage search articles first (migration 0021, year index, order of steps, stated limits); section 5.21.7: failed full-scale acceptance and the new gate; section 2.3 table row for 0021 |
| v14 | 2026-12-01 | Section 5.21.10: migration 0022 (probe fence, `probe_chunk`, 28 limits) in the order of steps, in how the search runs and in the key table; section 2.3 table row for 0022 |
| v15 | 2026-12-02 | Relaxed go-live gate (owner decision): section 5.21.7 gate p90 under 30 s and maximum under 60 s, the `gate` keys of `results.json`; section 5.21.10 migration 0023 (`passage_time_budget_ms` 45 s, `EPISTEME_PASSAGE_STATEMENT_TIMEOUT_S` 60 s, 29 limits); section 2.3 table row for 0023 |
| v16 | 2026-12-02 | Accepted service level up to 120 s (owner decision): section 5.21.7 gate p90 under 60 s and maximum under 120 s, new `gate` keys; section 5.21.10 defaults 110000 ms and 120 s, the sync applies the budget (no migration) |
| v17 | 2026-12-02 | Section 5.23: question-answering harness (llama.cpp and Qwen3-4B install with checksums, server command, settings, `build-facts`, `verify`, `verify --repeat`, `results.json` and `sheet.md`, `ask` and its HMAC rule); section 1.2 keys |
| v18 | 2026-12-21 | Section 6.6: SFT round 2 (terms, `find_terms`, verify set r2, owner gates, pilot, capture, SFT from the round 1 CPT merge, evaluation, `compare --rule r2`); section 2.3 table row for 0024; section 5.20.1 step 3 counts `30 limits` |
| v19 | 2026-12-28 | Section 5.23.1: laptop server command for the round 3 SFT GGUF (`-np 1 -fa on --cache-ram 0`); section 5.23.4 round 3 steps 5 and 6: results and the laptop run without resume |
| v20 | 2026-12-29 | Section 5.23.7: comparison with contemporary models (`python -m episteme.compare`: `models`, `verify`, `mcq`, `mcq-reparse`, `ours`, `report`, `spent`; owner steps, pilot on the three MCQ files, budget, local runs outside the ledger, exit 4 on repeated or auth errors, pinned local GGUF files, unclear rows); section 1.2 keys `EPISTEME_COMPARE_*` and `COMPARE_BASE_URL` |
| v21 | 2026-12-29 | Section 5.23.7 step 8: `mcq-lookups` (our model with lookups on a stored MCQ sample), its retry and report section; section 1.2 keys `EPISTEME_COMPARE_LOOKUP_SAMPLE` and `EPISTEME_COMPARE_LOOKUP_SEED` |
| v22 | 2026-12-29 | Section 5.23.7 steps 7, 9 and 10: contestant `qwen3-4b-base` (GGUF pin, alias `qwen3-4b`), the verify run of `ours-r3` with no tools, `ours` writes `ROOT/ours-r3-lookups/verify`, report section "Like for like" with two tests and the McNemar p |
