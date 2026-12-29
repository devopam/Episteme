"""Single source of environment-varying configuration.

This is the ONLY module in the codebase that reads os.environ / os.getenv.
Everything that varies between machines or deployments — filesystem roots,
Postgres DSN parts, upstream endpoints, thread counts, the audit actor —
comes from here. Invariant constants (schema columns, MinHash params,
license rules) live next to the code that uses them, not here.
"""

from __future__ import annotations

import logging
import math
import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv

_LOG = logging.getLogger(__name__)


class ConfigError(RuntimeError):
    """Raised when a required configuration value is missing."""


# Committed endpoint defaults (scripts/data/_lib/sources.env), populated once by
# _load_sources_env(). These rank BELOW the real environment and the project
# .env: _get() consults this dict only when neither supplies a value. Nothing is
# written to os.environ, so config.py stays the sole os.environ *reader*.
_SOURCES: dict[str, str] = {}

DB_MODES = ("read-only", "restricted", "unrestricted")


def _get(name: str, default: str | None = None) -> str | None:
    val = os.environ.get(name)
    if val not in (None, ""):
        return val
    val = _SOURCES.get(name)
    return val if val not in (None, "") else default


def _load_sources_env() -> None:
    """Populate ``_SOURCES`` from the nearest ``scripts/data/_lib/sources.env``.

    Load order everywhere (last wins): sources.env -> .env -> real environment.
    This is the lowest tier; ``.env`` (loaded into ``os.environ`` by
    ``load_dotenv``) and the real environment both override it, and neither is
    ever clobbered because nothing here touches ``os.environ``.
    """
    _SOURCES.clear()
    here = Path(__file__).resolve()
    for directory in (here.parent, *here.parents):
        cand = directory / "scripts" / "data" / "_lib" / "sources.env"
        if cand.is_file():
            for raw in cand.read_text(encoding="utf-8").splitlines():
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, val = line.partition("=")
                val = val.strip()
                if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                    val = val[1:-1]
                _SOURCES.setdefault(key.strip(), val)
            return
    raise ConfigError(
        "scripts/data/_lib/sources.env not found relative to episteme.config "
        "(endpoint defaults unavailable — non-editable install?)"
    )


def _get_int(name: str, default: int) -> int:
    raw = _get(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from exc


def _get_positive_int(name: str, default: int) -> int:
    """A positive integer setting: a non-integer or a value below 1 raises ``ConfigError``."""
    value = _get_int(name, default)
    if value < 1:
        raise ConfigError(f"{name} must be an integer >= 1, got {value}")
    return value


def _get_non_negative_int_or_default(name: str, default: int, maximum: int | None = None) -> int:
    """Like ``_get_positive_int_or_default`` but 0 is allowed (for example "no
    timeout"): a non-integer or a negative value logs a warning and returns ``default``.
    With ``maximum``, a value above it also logs a warning and returns ``default``."""
    raw = _get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        value = -1
    if value < 0 or (maximum is not None and value > maximum):
        upper = "" if maximum is None else f" and <= {maximum}"
        _LOG.warning("%s must be an integer >= 0%s, got %r; using %d", name, upper, raw, default)
        return default
    return value


def _get_find_terms_candidates() -> int:
    """``EPISTEME_FIND_TERMS_CANDIDATES``: 1 to 50, else ``ConfigError``."""
    value = _get_int("EPISTEME_FIND_TERMS_CANDIDATES", DEFAULT_FIND_TERMS_CANDIDATES)
    if not 1 <= value <= FIND_TERMS_CANDIDATES_MAX:
        raise ConfigError(
            f"EPISTEME_FIND_TERMS_CANDIDATES must be 1 to {FIND_TERMS_CANDIDATES_MAX}, got {value}"
        )
    return value


def _get_find_terms_keep() -> int:
    """``EPISTEME_FIND_TERMS_KEEP``: 1 to the candidate count, else ``ConfigError``."""
    candidates = _get_find_terms_candidates()
    value = _get_int("EPISTEME_FIND_TERMS_KEEP", DEFAULT_FIND_TERMS_KEEP)
    if not 1 <= value <= candidates:
        raise ConfigError(
            f"EPISTEME_FIND_TERMS_KEEP must be 1 to EPISTEME_FIND_TERMS_CANDIDATES "
            f"({candidates}), got {value}"
        )
    return value


def _get_bool_or_default(name: str, default: bool) -> bool:
    """A boolean setting: 1/0, true/false, yes/no (any case). Any other value logs a
    warning and returns ``default``."""
    raw = _get(name)
    if raw is None:
        return default
    value = raw.strip().lower()
    if value in ("1", "true", "yes"):
        return True
    if value in ("0", "false", "no"):
        return False
    _LOG.warning("%s must be 1/0, true/false or yes/no, got %r; using %s", name, raw, default)
    return default


def _get_positive_int_or_default(name: str, default: int) -> int:
    """Like ``_get_int`` but never raises: a non-integer or a value below 1
    logs a warning and returns ``default`` (a bad worker count must not stop
    a run)."""
    raw = _get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value < 1:
        _LOG.warning("%s must be an integer >= 1, got %r; using %d", name, raw, default)
        return default
    return value


# Today's values of the tunables that used to be source constants. The old
# module names (postgres_loader.LOAD_BATCH_BYTES, staging_writer.WRITE_BATCH_BYTES,
# pmc.buckets.BUCKET_IDS) hold these same values; the code reads the setting at
# the point of use, and a test may still patch the module name.
DEFAULT_LOAD_BATCH_BYTES = 64 * 1024 * 1024
DEFAULT_WRITE_BATCH_BYTES = 64 * 1024 * 1024
DEFAULT_PMC_BUCKET_IDS = 50_000
# Seconds to wait between two requests to EMA's site (feed and document downloads).
DEFAULT_EMA_DELAY_SECONDS = 5.0
# A 429 or 503 from EMA pauses the whole run. Without a Retry-After header the wait starts
# at the backoff, doubles per consecutive throttle, and stops at the cap (seconds). After
# this many throttles in a row the stage stops (exit 3); a success resets the count.
DEFAULT_EMA_BACKOFF_SECONDS = 60.0
DEFAULT_EMA_MAX_BACKOFF_SECONDS = 600.0
DEFAULT_EMA_MAX_THROTTLES = 5
# Seconds a read from EMA may stall before the request fails (a stop waits at most this long).
DEFAULT_EMA_READ_TIMEOUT_SECONDS = 60.0
# Seconds the reg_record loader waits for the lock of its partition DDL (a reader that
# holds a long transaction on reg_record blocks it); then the feed fails.
DEFAULT_REG_LOCK_TIMEOUT_S = 300
# Reference documents (ICH, MedDRA PtC, EMA guidance; episteme.data.reference_docs). EMA
# answers a client that is not a browser with HTTP 429 at low rates, so the pause between two
# document requests is long (EPISTEME_EMA_DOC_MIN_INTERVAL_S). ICH and MedDRA files are static
# and take a short pause (EPISTEME_REFERENCE_DOCS_MIN_INTERVAL_S). The ICH pages listed here
# (EPISTEME_REFERENCE_DOCS_ICH_PAGES, comma separated) are read through the ICH node API.
DEFAULT_EMA_DOC_MIN_INTERVAL_S = 60
DEFAULT_REFERENCE_DOCS_MIN_INTERVAL_S = 2.0
# Seconds between two node API calls of the ICH plan (EPISTEME_REFERENCE_DOCS_API_PAUSE_S).
DEFAULT_REFERENCE_DOCS_API_PAUSE_S = 1.0
DEFAULT_REFERENCE_DOCS_ICH_PAGES = (
    "e2br3-individual-case-safety-report-icsr-specification-and-related-files",
    "efficacy-guidelines",
    "quality-guidelines",
)
# A fixed project string, with no e-mail address (EPISTEME_REFERENCE_DOCS_USER_AGENT).
DEFAULT_REFERENCE_DOCS_USER_AGENT = "Episteme-reference-docs/1.0 (open biomedical data pipeline)"
DEFAULT_TEACHER_MODEL = "deepseek-flash"
DEFAULT_TEACHER_BUDGET_TOKENS = 2_000_000
# Seconds one teacher request may take (EPISTEME_TEACHER_REQUEST_TIMEOUT_S); no retry in v1.
DEFAULT_TEACHER_REQUEST_TIMEOUT_S = 120
# Completion tokens asked of the teacher per example (EPISTEME_TEACHER_MAX_TOKENS).
DEFAULT_TEACHER_MAX_TOKENS = 2048
# Model comparison (src/episteme/compare): USD cap for all paid API calls, completion tokens
# per reply and seconds per request (EPISTEME_COMPARE_BUDGET_USD, _MAX_TOKENS,
# _REQUEST_TIMEOUT_S).
DEFAULT_COMPARE_BUDGET_USD = 6.0
DEFAULT_COMPARE_MAX_TOKENS = 1024
DEFAULT_COMPARE_REQUEST_TIMEOUT_S = 600
# Completion tokens of one MCQ reply of the comparison (EPISTEME_COMPARE_MCQ_MAX_TOKENS): the
# answer is one letter or word, but some models reason first (256 after the 2026-12-29 pilot).
DEFAULT_COMPARE_MCQ_MAX_TOKENS = 256
# Completion tokens of the one retry of an MCQ reply cut at the limit above with no answer
# (EPISTEME_COMPARE_MCQ_RETRY_MAX_TOKENS).
DEFAULT_COMPARE_MCQ_RETRY_MAX_TOKENS = 1024
# Error rows in a row after which a comparison run stops with ``stopped: "errors"``
# (EPISTEME_COMPARE_MAX_CONSECUTIVE_ERRORS).
DEFAULT_COMPARE_MAX_CONSECUTIVE_ERRORS = 5
# Lookups on an MCQ sample (spec section 11): items drawn per benchmark and the seed of the
# draw (EPISTEME_COMPARE_LOOKUP_SAMPLE, EPISTEME_COMPARE_LOOKUP_SEED).
DEFAULT_COMPARE_LOOKUP_SAMPLE = 100
DEFAULT_COMPARE_LOOKUP_SEED = 20261229
DEFAULT_HARNESS_BASE_URL = "http://127.0.0.1:8080/v1"
DEFAULT_HARNESS_MAX_TOOL_CALLS = 24
# Question-answering harness (src/episteme/harness/qa).
DEFAULT_HARNESS_MODEL = "qwen3-4b"
DEFAULT_QA_MAX_DESCRIPTORS = 3
DEFAULT_QA_MIN_ARTICLES = 1
DEFAULT_QA_TOOL_RESULT_CHARS = 6000
# Shortest text or title a capped tool result keeps before it drops items (tools.compact).
DEFAULT_QA_TOOL_TEXT_FLOOR_CHARS = 400
DEFAULT_QA_MAX_REQUESTS = 12
DEFAULT_QA_QUESTION_TIME_S = 1200
DEFAULT_QA_MAX_SUBQUESTIONS = 4
DEFAULT_QA_MAX_HOPS = 3
DEFAULT_QA_ANSWER_RETRIES = 2
DEFAULT_QA_SUPPORT_MIN_OVERLAP = 0.5
# MedCPT encoders (question-to-MeSH-terms). Pinned model revisions: a change here
# needs a re-embed of the MeSH vocabulary vectors.
MEDCPT_QUERY_MODEL = "ncbi/MedCPT-Query-Encoder"
MEDCPT_QUERY_REVISION = "d83a36cc6b8e3a5c5e9d9d6ba156808c1643dcbc"
MEDCPT_ARTICLE_MODEL = "ncbi/MedCPT-Article-Encoder"
MEDCPT_ARTICLE_REVISION = "d05a736da4bb84ee4057b7f7999485be6ed85465"
# MedCPT cross-encoder (passage re-rank). Pinned revision; loaded from the local cache only.
MEDCPT_CROSS_MODEL = "ncbi/MedCPT-Cross-Encoder"
MEDCPT_CROSS_REVISION = "71caf65d4927987813984f54c284405a13fcca49"
# Passage search: words per passage (EPISTEME_PASSAGE_MIN_WORDS / _MAX_WORDS), the top
# BM25 candidates per tier that the cross-encoder re-ranks (EPISTEME_RERANK_MAX), the token
# length of one (question, passage) pair (EPISTEME_RERANK_MAX_TOKENS) and the re-rank time
# budget (EPISTEME_RERANK_BUDGET_MS). Owner decision 2026-11-27: top 10 at 256 tokens fits
# the budget on the laptop CPU (about 3 pairs/s); raise them on faster hardware.
DEFAULT_PASSAGE_MIN_WORDS = 20
DEFAULT_PASSAGE_MAX_WORDS = 300
DEFAULT_RERANK_MAX = 10
DEFAULT_RERANK_MAX_TOKENS = 256
# The question side of a pair is cut to this many tokens (EPISTEME_RERANK_QUESTION_MAX_TOKENS;
# at most the pair length minus 16), so a long question cannot fill the whole pair.
DEFAULT_RERANK_QUESTION_MAX_TOKENS = 64
# Tokens kept free in a pair for special tokens and re-tokenizing the cut question.
RERANK_PAIR_RESERVE_TOKENS = 16
DEFAULT_RERANK_BUDGET_MS = 8000
# Raw table passages (kind 'table') rank below paragraphs: their BM25 score, and the
# sigmoid of their cross-encoder score, are multiplied by this weight in the Python
# ordering (EPISTEME_TABLE_PASSAGE_WEIGHT, 0 < w <= 1; owner decision 2026-11-30).
DEFAULT_TABLE_PASSAGE_WEIGHT = 0.5
# Environment of a Hugging Face model load from the local cache: no safetensors
# auto-conversion (transformers otherwise starts a thread that contacts the Hub for a
# .bin-only snapshot, even with local_files_only). HF_HUB_OFFLINE is not set here:
# huggingface_hub reads it once at import, so setting it at call time has no effect;
# the loads pass local_files_only=True instead.
HF_OFFLINE_LOAD_ENV = {"DISABLE_SAFETENSORS_CONVERSION": "1"}
# Bake-off candidate (MIT licence). Symmetric model: one id and revision for both sides.
BGE_BASE_MODEL = "BAAI/bge-base-en-v1.5"
BGE_BASE_REVISION = "a5beb1e3e68b9ab74eb54cfd186867f64f240e1a"
# Torch threads (EPISTEME_MEDCPT_THREADS) and texts per batch (EPISTEME_MEDCPT_BATCH).
DEFAULT_MEDCPT_THREADS = 4
DEFAULT_MEDCPT_BATCH = 32
# Ontology term vectors: elements per transaction of ``embed_terms``
# (EPISTEME_ONTO_EMBED_BATCH; the CLI ``--batch`` overrides it).
DEFAULT_ONTO_EMBED_BATCH = 32
# find_terms conclusive rule (EPISTEME_FIND_TERMS_MIN_SCORE / _MIN_MARGIN), on the cosine
# re-score. Tuned 2026-12-22 on episteme with the verify set r2 (rulings R15, R16): 0 wrong
# cited answers on the 19 tune entries (17 on the vector path; 14 right) and on the 24
# held-out vector rows; no no_answer_db entry above 0.877.
DEFAULT_FIND_TERMS_MIN_SCORE = 0.95
DEFAULT_FIND_TERMS_MIN_MARGIN = 0.03
# find_terms re-score (EPISTEME_FIND_TERMS_CANDIDATES / _KEEP): vector candidates asked of the
# database (1..50; the maximum of the limit family ``terms``, ``FIND_TERMS_CANDIDATES_MAX``
# below) and terms kept after the cosine re-score (1..candidates).
DEFAULT_FIND_TERMS_CANDIDATES = 50
DEFAULT_FIND_TERMS_KEEP = 10
DEFAULT_HARNESS_MAX_CANDIDATES = 8
DEFAULT_HARNESS_REQUEST_TIMEOUT_S = 300
# Round 2 keep rule (``compare --rule r2``) and its judge (``verify --judge``). The judge
# limit leaves room for a reasoning model to think and still write the JSON verdict.
DEFAULT_R2_SHARE_MARGIN = 0.05
DEFAULT_R2_MIN_BETTER = 2
DEFAULT_JUDGE_MAX_TOKENS = 2000
DEFAULT_JUDGE_TEMPERATURE = 0.0
# Teacher price in USD per million tokens (EPISTEME_TEACHER_USD_PER_M_TOKENS): the round 2
# upper bound (drift log 2026-12-21). The judge filter turns its USD budget into a token cap.
DEFAULT_TEACHER_USD_PER_M_TOKENS = 0.54
# USD cap of the round 3 judge filter (EPISTEME_JUDGE_FILTER_BUDGET_USD).
DEFAULT_JUDGE_FILTER_BUDGET_USD = 5.0
DEFAULT_HARNESS_DISABLE_THINKING = True
DEFAULT_BENCH_TENANT = "bench"
DEFAULT_BENCH_CALLER = "bench-runner"
# Seconds the FAERS loader waits for the lock of its generation swap, and of the drops
# after it. New readers queue behind the waiting lock, so the wait is short; a failed run
# keeps the built generation, and a re-run goes straight to the swap.
DEFAULT_FAERS_LOCK_TIMEOUT_S = 60
# The FAERS loader refuses a new generation below this share of the live report count.
DEFAULT_FAERS_MIN_LIVE_SHARE = 0.9
# A report with more distinct moieties than this is left out of the FAERS pair counts, and
# counted: pairs grow with the square of the count.
DEFAULT_FAERS_PAIR_DRUG_CAP = 30
# Dictionary entries that the FAERS bridge resolves in one transaction.
DEFAULT_FAERS_BRIDGE_BATCH_ROWS = 50_000
# Rows per read batch when the DailyMed loader copies a sidecar.
DEFAULT_DAILYMED_COPY_BATCH_ROWS = 20_000
# Rows per transaction of the article_body text_override null-out and precheck.
DEFAULT_TEXT_NULLOUT_BATCH_ROWS = 50_000
# Heap blocks per transaction of the physical-order null-out (8 KiB each; 4096 = 32 MB).
DEFAULT_TEXT_NULLOUT_BATCH_BLOCKS = 4096
# Seconds REPACK waits for its table lock before it gives up.
DEFAULT_REPACK_LOCK_TIMEOUT_S = 60
# Seconds a full-text index build (fts_index) waits for a lock before it gives up; 0 = no
# timeout. CREATE INDEX CONCURRENTLY waits for older transactions in its last phase; a
# timeout there throws away the whole build (and leaves an INVALID index).
DEFAULT_FTS_LOCK_TIMEOUT_S = 0
DEFAULT_BM25_MAINTENANCE_WORK_MEM = "1GB"
# statement_timeout of the SQL lookup API reader role (episteme_api_reader), in seconds;
# `api_settings sync` sets it on the role. 0 = no timeout. A second guard after the row caps.
DEFAULT_API_READER_STATEMENT_TIMEOUT_S = 30
# statement_timeout (seconds) of the passage search call only: question_mcp sets it with
# SET LOCAL for that call (owner 2026-12-02: accepted service level up to 120 s). 0 = no
# timeout. The other calls keep the reader role's timeout.
DEFAULT_PASSAGE_STATEMENT_TIMEOUT_S = 120
# Largest passage statement_timeout (seconds). A larger value falls back to the default:
# PostgreSQL rejects a statement_timeout above INT_MAX ms, and SET LOCAL would fail.
MAX_PASSAGE_STATEMENT_TIMEOUT_S = 3600
# Ids in flight per submit batch of the PMC download.
DEFAULT_PMC_SUBMIT_BATCH = 2_000
# SFT slice: rows per read batch, and rows per output part.
DEFAULT_SFT_SLICE_BATCH_ROWS = 2_048
DEFAULT_SFT_SLICE_ROWS_PER_PART = 50_000
# Bounded corpus materialize: word-budget overshoot, rows per Parquet part, pilot sample
# percent, and rows per server-side cursor fetch.
DEFAULT_CORPUS_OVERSHOOT = 1.5
DEFAULT_CORPUS_PART_ROWS = 50_000
DEFAULT_CORPUS_PILOT_PERCENT = 0.05
DEFAULT_CORPUS_CURSOR_ROWS = 1_000
# The pilot sample grows x10 from the pilot percent until it has this many rows (or 100 %).
DEFAULT_CORPUS_PILOT_MIN_ROWS = 200
# Cap on the text bytes held in all part buffers; over it, the largest buffer is written.
DEFAULT_CORPUS_PART_BYTES = 256 * 1024 * 1024
# Rows per Parquet row group in a corpus part.
DEFAULT_CORPUS_ROW_GROUP_ROWS = 2_048
# Reference-docs acquire: request timeouts, unpack cap, wait caps (seconds, bytes).
DEFAULT_REFERENCE_DOCS_CONNECT_TIMEOUT_S = 30.0
DEFAULT_REFERENCE_DOCS_READ_TIMEOUT_S = 120.0
DEFAULT_REFERENCE_DOCS_MAX_UNPACKED_BYTES = 2 * 1024**3
DEFAULT_REFERENCE_DOCS_MAX_WAIT_S = 900.0
DEFAULT_REFERENCE_DOCS_FALLBACK_THROTTLE_WAIT_S = 30.0
# Connect timeout of an EMA request.
DEFAULT_EMA_CONNECT_TIMEOUT_S = 30.0
# Gate slice: largest Bookshelf package, and smallest Apollo file, that the slice takes.
DEFAULT_BOOKSHELF_MAX_PACKAGE_BYTES = 1024**3
DEFAULT_APOLLO_MIN_BYTES = 10 * 1024**2
# A wider "X through Y" in recall text is more likely a typing error than a real list, so
# only its two ends are kept.
DEFAULT_RECALL_MAX_RANGE_LOTS = 1000
# DailyMed label kinds the extract reads (EPISTEME_DAILYMED_KINDS, comma separated):
# "prescription" (human Rx) and "otc" (human OTC). Animal, homeopathic and remainder
# releases are not read.
DAILYMED_KINDS = ("prescription", "otc")
DEFAULT_DAILYMED_KINDS = DAILYMED_KINDS
# The DailyMed extract refuses a run that would withdraw more than this share of the labels
# it knew (a missing release part would otherwise retire them); --force --reason overrides.
DEFAULT_DAILYMED_MAX_WITHDRAWN_SHARE = 0.1
# Labels per read page of the `dailymed snapshot` stage (label_section_release): the
# bodies and sections of one page are in memory at a time.
DEFAULT_DAILYMED_SNAPSHOT_BATCH_LABELS = 1_000
# DailyMed labels whose setId is not a UUID, rejected by the extract of 2026-11-10 and
# discarded by owner decision (2026-11-17; runbook section 5.8). They are never loaded, so
# they are in no release: the `dailymed snapshot` completeness check accepts their failed
# markers (message "setId is missing or not a UUID: '<value>'"), and no other failure.
# A policy, not a tunable: no environment key.
DAILYMED_DISCARDED_SET_IDS: tuple[str, ...] = (
    "adb54fe50fcc4a01afc64aa3d3db45bb",
    "le72300d9-89b4-48c7-98a5-ea5d7772305e",
    "l51b031a0-bc40-4159-a434-d48c3eadd2ca",
    "l32a4888a-b07d-4dcc-9c41-1fde50c50419",
    "lf69f100f-c766-490f-9143-5e8e0c8cb7c9",
    "bed3c03f4-2829-423f-a595-dc09c9cc0e40",
)
# Safety sections of a US label (LOINC section codes): label_changes flags a change in one
# of them (safety_section). Boxed warning, contraindications, warnings and precautions,
# warnings, precautions, adverse reactions, drug interactions, use in specific populations.
# A policy, not a tunable: no environment key.
LABEL_SAFETY_LOINC: tuple[str, ...] = (
    "34066-1",
    "34070-3",
    "43685-7",
    "34071-1",
    "42232-9",
    "34084-4",
    "34073-7",
    "43684-0",
)
# EPAR PDFs. A document with more pages, or more bytes, than these is failed and counted,
# not read: pypdf holds a large file's objects in memory (target: under 2 GB with one worker).
DEFAULT_EPAR_MAX_PAGES = 2000
DEFAULT_EPAR_MAX_BYTES = 200 * 1024 * 1024
# The EPAR extract refuses a run that would withdraw more than this share of the documents
# it knew (a truncated feed would otherwise retire them); --force --reason overrides.
DEFAULT_EPAR_MAX_WITHDRAWN_SHARE = 0.1
# Document ids per EPAR extract bucket. A bucket is the ids from n*width up to (n+1)*width, so
# a document stays in its bucket whatever else the feed holds. The three document types
# of the first cut are about 23% of the ids, so 8,000 ids hold about 500 documents.
# Changing it moves documents between buckets: the extract records the width under
# _ops/ema_epar/ and refuses a run at another width.
DEFAULT_EPAR_BUCKET_IDS = 8000
# A sample load of ema, openfda or openfda_faers needs real substance data in the target
# database: the coverage figures mean nothing against a few fixture rows.
DEFAULT_SAMPLE_MIN_SUBSTANCES = 1000
# The AACT loader refuses a release in which more than this share of a table's rows have an
# nct_id that is not in studies (AACT has known orphans). Provisional: the first sample sets it.
DEFAULT_AACT_MAX_ORPHAN_SHARE = 0.05
# AACT tables that may be header-only in the export (the 2026-11-03 file ships
# `search_results.txt` so). Any other header-only table counts against the AACT gate
# (EPISTEME_AACT_MAY_BE_EMPTY_TABLES, comma separated; unset or empty: this default).
DEFAULT_AACT_MAY_BE_EMPTY_TABLES: tuple[str, ...] = ("search_results",)
# Europe PMC lite enrichment: rows per UPDATE batch (EPISTEME_LITE_BATCH_SIZE) and batches
# per commit inside a tar member (EPISTEME_LITE_COMMIT_BATCHES).
DEFAULT_LITE_BATCH_SIZE = 2000
DEFAULT_LITE_COMMIT_BATCHES = 50
# OpenAlex serialize: a progress line every N files (EPISTEME_OPENALEX_PROGRESS_EVERY).
DEFAULT_OPENALEX_PROGRESS_EVERY = 25
# Sources that never enter the training corpus, whatever their licence subset. The owner's
# design splits the data: publications train the model; regulatory reference data (labels,
# EPARs) is looked up, not trained on (docs/superpowers/specs/2026-10-28-end-consumer-
# programme-design.md). A policy, not a tunable: no environment key.
CORPUS_EXCLUDED_SOURCES: tuple[str, ...] = ("dailymed", "ema_epar")
# Licence class (subset) of each lookup source whose facts may ground a Stage B tool
# or rule-check example, keyed by ``Provenance.source``. ``commercial`` = "use freely";
# ``pending`` = an open owner question (FAERS: rights to the MedDRA reaction terms;
# EPAR: whether its looked-up facts may appear in examples). DailyMed: owner decision
# 2026-12-17, its facts may appear in tool examples (US government work); its text stays
# out of the training corpus (CORPUS_EXCLUDED_SOURCES). A source not
# listed is refused. TODO: keep in step with docs/02-data-sources.md sections 2.2.1 and 2.7; there
# is no licence registry for lookup sources in code yet.
LOOKUP_SOURCE_SUBSETS: dict[str, str] = {
    "substance": "commercial",
    "dailymed": "commercial",
    "ema_epar": "pending",
    "aact": "commercial",
    "fda_drugsfda": "commercial",
    "fda_enforcement": "commercial",
    "ema_medicines": "commercial",
    "ema_article57": "commercial",
    "ema_outside_eu": "commercial",
    "ema_referrals": "commercial",
    "ema_dhpc": "commercial",
    "ema_psusa": "commercial",
    "pubmed": "open_metadata",
    "openfda_faers": "pending",
}
# Ontology term lookups (``find_terms``): the licence subsets a trajectory capture accepts
# per system. The licence of a term is ``<licence> (<subset>)`` (migration 0024). HPO is
# ``open_metadata`` (owner 2026-12-21: capture accepts commercial and unknown licences);
# every other system must be ``commercial``.
TERM_LICENCE_SUBSETS: dict[str, tuple[str, ...]] = {
    "mesh": ("commercial",),
    "mondo": ("commercial",),
    "hpo": ("commercial", "open_metadata"),
    "go": ("commercial",),
    "reactome": ("commercial",),
}
# A trajectory is kept only when its plan names at most this many tools (SFT round 2:
# round 1 plans named 5 and the tuned models named too many).
DEFAULT_CAPTURE_MAX_PLAN_TOOLS = 3
_SLICE_CAP_PREFIX = "EPISTEME_SLICE_MAX_BYTES_"
# SQL lookup API (schema episteme_api): rows a public function returns, per family, as
# (default, max). Env override per family: EPISTEME_API_LIMIT_<FAMILY>=<default>,<max>.
# `python -m episteme.reference.api_settings sync` copies the effective values to the
# table episteme_api_internal.result_limit.
API_RESULT_LIMITS: dict[str, tuple[int, int]] = {
    "regulatory": (200, 1000),
    "label": (200, 2000),
    "trials": (200, 1000),
    "faers": (500, 5000),
    "literature": (50, 500),
    "graph": (50, 500),
    "search": (20, 200),
    "code": (1, 1),
    "resolve": (10, 50),
    # Not a row cap: graph_neighbours 'shared_mesh' uses a major-topic descriptor only when
    # at most this many article_mesh rows carry it (bounds the rows one call reads).
    "graph_scan": (20000, 20000),
    # Not a row cap: search_text ranks only the first this-many index matches per
    # partition (a common word must not rank millions of rows).
    "search_scan": (5000, 5000),
    # Not a row cap: literature_by_mesh reads the years of its hits in descending year
    # windows; the first window is this many years wide, each next window twice as wide.
    "literature_window": (5, 5),
    # Not a row cap: search_text ranks a label (dailymed, ema_epar) on the title, the
    # abstract and the first this-many characters of the label text (the match is the
    # whole text).
    "search_rank_chars": (2000, 2000),
    # Not a row cap: literature_by_mesh reads the article_mesh rows of a topic's
    # descriptor set exactly only when at most this many rows carry them; a larger set
    # is probed per year window instead.
    "literature_topic_scan": (3000000, 3000000),
    # Not a row cap: the qualifier check of literature_by_mesh handles this many
    # candidate PMIDs per chunk and tests the deadline between chunks.
    "literature_topic_chunk": (500, 500),
    # Not a row cap: the time (milliseconds) a lookup function may spend before it
    # returns the rows found so far with a "partial:" note.
    "time_budget_ms": (20000, 20000),
    # Not a row cap: work_mem (megabytes) that search_text sets for its own call.
    "search_work_mem_mb": (256, 256),
    # Not a row cap: the longest word run (n-gram) of a question that is matched to MeSH terms.
    "match_ngram_max": (8, 8),
    # Matches returned by suggest (default, cap).
    "suggest": (10, 50),
    # Not a row cap: hnsw.ef_search that the vector arm of suggest sets for its own call.
    "suggest_ef_search": (200, 200),
    # Elements returned by find_terms (default, cap): the ontology term search (migration 0024).
    "terms": (10, 50),
    # Not a row cap: search_passages keeps this many BM25 candidates per tier (passages
    # of full-text articles; PubMed abstracts) for the re-rank.
    "bm25_candidates": (200, 1000),
    # Not a row cap: search_passages (0019 body) read at most this many passages (or
    # abstracts) per tier by BM25 score. Unused by search_passages since 0021 (it scores
    # the candidate articles only); the family stays in the database.
    "passage_scan": (2000, 10000),
    # Passages shown per article by the search_passages tool (question_mcp).
    "passages_per_article": (3, 10),
    # Articles returned by the search_passages tool (question_mcp).
    "max_articles": (20, 100),
    # Not a row cap: narrower MeSH descriptors that search_passages adds in all when
    # include_narrower is set.
    "narrower_max": (50, 200),
    # Rows returned by label_changes (default, cap): the label change history (migration 0020).
    "label_changes": (200, 2000),
    # Not a row cap: search_passages scores the passages (or abstracts) of at most this
    # many qualifying articles per tier, the newest first.
    "candidate_articles": (500, 5000),
    # Not a row cap: passage_candidates tests the text of a further descriptor on at most
    # this many candidate ids per statement, with a deadline check between the chunks
    # (migration 0022).
    "probe_chunk": (2000, 20000),
    # Not a row cap: the time (ms) search_passages may spend; passage search only, owner
    # 2026-12-02 (migration 0023 seeds 45000; `api_settings sync` applies this value).
    # Owner 2026-12-02: accepted service level up to 120 s. The other lookups keep
    # time_budget_ms.
    "passage_time_budget_ms": (110000, 110000),
}
# The most vector candidates ``find_terms`` asks of the database: the cap of the limit
# family ``terms`` (read at call time by ``_get_find_terms_candidates``).
FIND_TERMS_CANDIDATES_MAX = API_RESULT_LIMITS["terms"][1]
_API_LIMIT_PREFIX = "EPISTEME_API_LIMIT_"


def api_result_limits() -> dict[str, tuple[int, int]]:
    """``API_RESULT_LIMITS`` with the ``EPISTEME_API_LIMIT_<FAMILY>`` overrides applied.
    The value is ``<default>,<max>``, integers with 0 < default <= max. A bad value
    raises ``ValueError`` (a typo must not widen or close a cap)."""
    out = dict(API_RESULT_LIMITS)
    for family in out:
        key = _API_LIMIT_PREFIX + family.upper()
        raw = _get(key)
        if raw is None:
            continue
        parts = [x.strip() for x in raw.split(",")]
        try:
            if len(parts) != 2:
                raise ValueError
            default, maximum = int(parts[0]), int(parts[1])
        except ValueError:
            raise ValueError(
                f"{key} must be '<default>,<max>' (two integers), got {raw!r}"
            ) from None
        if not 0 < default <= maximum:
            raise ValueError(f"{key} needs 0 < default <= max, got {raw!r}")
        out[family] = (default, maximum)
    return out


def _aact_may_be_empty_tables() -> tuple[str, ...]:
    """``EPISTEME_AACT_MAY_BE_EMPTY_TABLES``: comma separated table names, lower case,
    without repeats. Unset or empty: ``DEFAULT_AACT_MAY_BE_EMPTY_TABLES``."""
    raw = _get("EPISTEME_AACT_MAY_BE_EMPTY_TABLES")
    if raw is None or not raw.strip():
        return DEFAULT_AACT_MAY_BE_EMPTY_TABLES
    return tuple(dict.fromkeys(n.strip().lower() for n in raw.split(",") if n.strip()))


def _dailymed_kinds() -> tuple[str, ...]:
    """``EPISTEME_DAILYMED_KINDS``: a comma separated list of ``DAILYMED_KINDS``
    names, without repeats, in the order of ``DAILYMED_KINDS``. Unset or empty:
    the default. An unknown name raises ``ConfigError`` (a typo must not drop a kind)."""
    raw = _get("EPISTEME_DAILYMED_KINDS")
    if raw is None or not raw.strip():
        return DEFAULT_DAILYMED_KINDS
    names = {n.strip().lower() for n in raw.split(",") if n.strip()}
    unknown = sorted(names - set(DAILYMED_KINDS))
    if unknown:
        raise ConfigError(
            f"EPISTEME_DAILYMED_KINDS names {unknown}; allowed: {', '.join(DAILYMED_KINDS)}"
        )
    return tuple(k for k in DAILYMED_KINDS if k in names)


def _slice_max_bytes() -> dict[str, int]:
    """Slice size caps set by ``EPISTEME_SLICE_MAX_BYTES_<SOURCE>`` (the source
    name upper-cased) -> ``{source: bytes}``. A source with no key, or with an
    invalid value (logged), is absent: the sample gate then uses its own cap."""
    names = {k for k in (*_SOURCES, *os.environ) if k.startswith(_SLICE_CAP_PREFIX)}
    out: dict[str, int] = {}
    for name in sorted(names):
        source = name[len(_SLICE_CAP_PREFIX) :].lower()
        value = _get_positive_int_or_default(name, 0)
        if source and value:
            out[source] = value
    return out


def _reference_docs_ich_pages() -> tuple[str, ...]:
    """``EPISTEME_REFERENCE_DOCS_ICH_PAGES``: comma separated ICH page slugs. Unset or empty:
    the default pages."""
    raw = _get("EPISTEME_REFERENCE_DOCS_ICH_PAGES")
    if not raw:
        return DEFAULT_REFERENCE_DOCS_ICH_PAGES
    pages = tuple(dict.fromkeys(p.strip().strip("/") for p in raw.split(",") if p.strip()))
    return pages or DEFAULT_REFERENCE_DOCS_ICH_PAGES


def _get_non_negative_float_or_default(name: str, default: float) -> float:
    """A float >= 0; unset, invalid or negative logs a warning (when set) and gives ``default``."""
    raw = _get(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError:
        value = -1.0
    if not (value >= 0 and math.isfinite(value)):  # also rejects nan and inf
        _LOG.warning("%s must be a finite number >= 0, got %r; using %s", name, raw, default)
        return default
    return value


def _get_unit_weight(name: str, default: float) -> float:
    """A weight 0 < w <= 1; unset gives ``default``. Anything else raises ``ConfigError``
    (a typo must not change a ranking silently)."""
    raw = _get(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not (math.isfinite(value) and 0 < value <= 1):
        raise ConfigError(f"{name} must be a number with 0 < w <= 1, got {raw!r}")
    return value


def _get_positive_float_or_default(name: str, default: float) -> float:
    """A finite float > 0; unset, invalid or not above 0 logs a warning (when set) and gives
    ``default``."""
    value = _get_non_negative_float_or_default(name, default)
    if value <= 0:
        _LOG.warning("%s must be a number > 0, got %r; using %s", name, _get(name), default)
        return default
    return value


def _get_overlap_or_default(name: str, default: float) -> float:
    """A fraction 0 < x <= 1; unset, invalid or out of range logs a warning (when set)
    and gives ``default``."""
    raw = _get(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not (math.isfinite(value) and 0 < value <= 1):
        _LOG.warning("%s must be a number with 0 < x <= 1, got %r; using %s", name, raw, default)
        return default
    return value


def _get_positive_int_or_none(name: str) -> int | None:
    """Like ``_get_positive_int_or_default`` but unset (or invalid) gives ``None``:
    the runtime profile (``episteme.ops.profile``) then supplies the rule's value."""
    raw = _get(name)
    if raw is None:
        return None
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value < 1:
        _LOG.warning("%s must be an integer >= 1, got %r; using the rule's value", name, raw)
        return None
    return value


def _get_pid_or_none(name: str) -> int | None:
    """A process id, or ``None`` when unset. A non-integer logs a warning and
    gives ``None`` (the watchdog then watches the parent process)."""
    raw = (_get(name) or "").strip()
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value < 1:
        _LOG.warning("%s must be a process id, got %r; ignoring it", name, raw)
        return None
    return value


def _get_size_or_none(name: str) -> str | None:
    return (_get(name) or "").strip() or None


def _parse_mix_weights(raw: str | None) -> dict[str, float]:
    """Parse ``source=weight,...``. A malformed or negative weight raises ``ConfigError``."""
    weights: dict[str, float] = {}
    for item in (raw or "").split(","):
        item = item.strip()
        if not item:
            continue
        name, sep, text = item.partition("=")
        name = name.strip()
        if not sep or not name:
            raise ConfigError(f"EPISTEME_SFT_MIX_WEIGHTS entry {item!r} must be source=weight")
        try:
            weight = float(text)
        except ValueError as exc:
            raise ConfigError(f"EPISTEME_SFT_MIX_WEIGHTS weight {text!r} is not a number") from exc
        if not math.isfinite(weight) or weight < 0:
            raise ConfigError(f"EPISTEME_SFT_MIX_WEIGHTS weight for {name!r} must be >= 0")
        weights[name] = weight
    return weights


def _find_project_dotenv() -> str | None:
    """Path to the project-root .env, or None.

    The project root is the nearest ancestor of the current working
    directory that contains ``pyproject.toml``. The search is bounded:
    it never looks above the project root, so a ``.env`` planted in an
    unrelated ancestor directory cannot inject configuration into an
    Episteme run.
    """
    here = Path.cwd()
    for directory in (here, *here.parents):
        if (directory / "pyproject.toml").is_file():
            env_path = directory / ".env"
            return str(env_path) if env_path.is_file() else None
    return None


@dataclass(frozen=True)
class Settings:
    data_root: Path
    raw_root: Path
    processed_root: Path
    corpus_root: Path
    lock_dir: Path
    pg_host: str
    pg_port: int
    pg_database: str
    pg_user: str
    pg_password: str
    db_password: str
    om_host: str | None
    om_jwt: str | None
    ncbi_api_key: str | None
    sample_limit: int
    actor: str | None
    run_id: str | None
    ncbi_ftp_host: str
    pmc_s3_bucket: str
    ebi_ftp_host: str
    europepmc_base_url: str
    apollo_hf_repo: str
    # SP3 acquisition endpoints — defaults live in scripts/data/_lib/sources.env
    chembl_base: str
    uniprot_base: str
    pubchem_base: str
    clinvar_base: str
    reactome_base: str
    mesh_base: str
    pubmed_ftp_base: str
    europepmc_base: str
    europepmc_preprint_base: str
    bookshelf_base: str
    openalex_s3: str
    dailymed_base: str
    openfda_catalog: str
    aact_downloads: str
    db_mode: str = "restricted"
    db_target: str = "primary"
    production_database: str = "episteme"
    pg_database_secondary: str | None = None
    download_threads: int | None = None
    duckdb_memory_limit: str | None = None
    duckdb_temp_dir: Path | None = None
    extract_workers: int | None = None
    io_concurrency: int | None = None
    pmc_threads: int | None = None
    batch_rows: int | None = None
    part_rows: int | None = None
    part_bytes: str | None = None
    pg_shared_buffers: str | None = None
    pg_maintenance_work_mem: str | None = None
    pg_work_mem: str | None = None
    sys_admin_password: str = ""
    runner_pid: int | None = None
    # Folder of the current run's status file (the wrapper exports it).
    run_dir: Path | None = None
    # The stop-request file of the current run (run_pipeline.sh writes it on
    # INT/TERM; the parent watchdog in episteme.ops.stop polls it).
    stop_file: Path | None = None
    # run_pipeline.sh --no-wait: a busy stage or advisory lock refuses (exit 75).
    no_wait: bool = False
    # Memory bounds of the load and the staging write, in bytes of row data.
    load_batch_bytes: int = DEFAULT_LOAD_BATCH_BYTES
    write_batch_bytes: int = DEFAULT_WRITE_BATCH_BYTES
    # PMC ids per extract bucket. Changing it moves articles between buckets, and
    # the old parts, markers and loaded rows stay under their old keys. The extract
    # records the width under _ops/pmc/ and refuses a run at another width until the
    # old parts are retired (episteme.data.pmc.buckets.check_bucket_width).
    pmc_bucket_ids: int = DEFAULT_PMC_BUCKET_IDS
    # Seconds between two requests to EMA (EPISTEME_EMA_DELAY_SECONDS).
    ema_delay_seconds: float = DEFAULT_EMA_DELAY_SECONDS
    # First wait after a 429/503 without Retry-After (EPISTEME_EMA_BACKOFF_SECONDS), the cap
    # of every throttle wait (EPISTEME_EMA_MAX_BACKOFF_SECONDS), and the count of throttles in
    # a row that stops the stage (EPISTEME_EMA_MAX_THROTTLES).
    ema_backoff_seconds: float = DEFAULT_EMA_BACKOFF_SECONDS
    ema_max_backoff_seconds: float = DEFAULT_EMA_MAX_BACKOFF_SECONDS
    ema_max_throttles: int = DEFAULT_EMA_MAX_THROTTLES
    # Read timeout of an EMA request (EPISTEME_EMA_READ_TIMEOUT_SECONDS).
    ema_read_timeout_seconds: float = DEFAULT_EMA_READ_TIMEOUT_SECONDS
    # Seconds to wait for the reg_record partition DDL lock (EPISTEME_REG_LOCK_TIMEOUT_S).
    reg_lock_timeout_s: int = DEFAULT_REG_LOCK_TIMEOUT_S
    # Seconds to wait for the FAERS generation swap's lock (EPISTEME_FAERS_LOCK_TIMEOUT_S).
    faers_lock_timeout_s: int = DEFAULT_FAERS_LOCK_TIMEOUT_S
    # Lowest share of the live report count a new generation may have
    # (EPISTEME_FAERS_MIN_LIVE_SHARE).
    faers_min_live_share: float = DEFAULT_FAERS_MIN_LIVE_SHARE
    # Most distinct moieties of a report in the pair counts (EPISTEME_FAERS_PAIR_DRUG_CAP).
    faers_pair_drug_cap: int = DEFAULT_FAERS_PAIR_DRUG_CAP
    # Entries per transaction of the FAERS bridge (EPISTEME_FAERS_BRIDGE_BATCH_ROWS).
    faers_bridge_batch_rows: int = DEFAULT_FAERS_BRIDGE_BATCH_ROWS
    # Tuning values below: each has an env key of the same name in capitals, EPISTEME_ first.
    dailymed_copy_batch_rows: int = DEFAULT_DAILYMED_COPY_BATCH_ROWS
    # Rows per batch of the text_override tool (EPISTEME_TEXT_NULLOUT_BATCH_ROWS).
    text_nullout_batch_rows: int = DEFAULT_TEXT_NULLOUT_BATCH_ROWS
    # Blocks per step of nullout --order physical (EPISTEME_TEXT_NULLOUT_BATCH_BLOCKS).
    text_nullout_batch_blocks: int = DEFAULT_TEXT_NULLOUT_BATCH_BLOCKS
    repack_lock_timeout_s: int = DEFAULT_REPACK_LOCK_TIMEOUT_S
    # Lock wait of CREATE INDEX CONCURRENTLY in fts_index (EPISTEME_FTS_LOCK_TIMEOUT_S).
    fts_lock_timeout_s: int = DEFAULT_FTS_LOCK_TIMEOUT_S
    # maintenance_work_mem of a BM25 index build in bm25_index (EPISTEME_BM25_MAINTENANCE_WORK_MEM).
    bm25_maintenance_work_mem: str = DEFAULT_BM25_MAINTENANCE_WORK_MEM
    # statement_timeout of episteme_api_reader (EPISTEME_API_READER_STATEMENT_TIMEOUT_S).
    api_reader_statement_timeout_s: int = DEFAULT_API_READER_STATEMENT_TIMEOUT_S
    # statement_timeout of the passage search call (EPISTEME_PASSAGE_STATEMENT_TIMEOUT_S).
    passage_statement_timeout_s: int = DEFAULT_PASSAGE_STATEMENT_TIMEOUT_S
    # episteme_api_reader's password (EPISTEME_API_READER_PASSWORD); the operator sets the
    # role's password to it, and the --reader MCPg profile connects with it.
    api_reader_password: str = field(default="", repr=False)
    # Directory of the question_mcp search log (EPISTEME_QUESTION_LOG_DIR); default
    # <data root>/_question_log. None only when Settings is built by hand.
    question_log_dir: Path | None = None
    pmc_submit_batch: int = DEFAULT_PMC_SUBMIT_BATCH
    sft_slice_batch_rows: int = DEFAULT_SFT_SLICE_BATCH_ROWS
    sft_slice_rows_per_part: int = DEFAULT_SFT_SLICE_ROWS_PER_PART
    corpus_overshoot: float = DEFAULT_CORPUS_OVERSHOOT
    corpus_part_rows: int = DEFAULT_CORPUS_PART_ROWS
    corpus_pilot_percent: float = DEFAULT_CORPUS_PILOT_PERCENT
    corpus_cursor_rows: int = DEFAULT_CORPUS_CURSOR_ROWS
    corpus_pilot_min_rows: int = DEFAULT_CORPUS_PILOT_MIN_ROWS
    corpus_part_bytes: int = DEFAULT_CORPUS_PART_BYTES
    corpus_row_group_rows: int = DEFAULT_CORPUS_ROW_GROUP_ROWS
    reference_docs_connect_timeout_s: float = DEFAULT_REFERENCE_DOCS_CONNECT_TIMEOUT_S
    reference_docs_read_timeout_s: float = DEFAULT_REFERENCE_DOCS_READ_TIMEOUT_S
    reference_docs_max_unpacked_bytes: int = DEFAULT_REFERENCE_DOCS_MAX_UNPACKED_BYTES
    reference_docs_max_wait_s: float = DEFAULT_REFERENCE_DOCS_MAX_WAIT_S
    reference_docs_fallback_throttle_wait_s: float = DEFAULT_REFERENCE_DOCS_FALLBACK_THROTTLE_WAIT_S
    ema_connect_timeout_s: float = DEFAULT_EMA_CONNECT_TIMEOUT_S
    bookshelf_max_package_bytes: int = DEFAULT_BOOKSHELF_MAX_PACKAGE_BYTES
    apollo_min_bytes: int = DEFAULT_APOLLO_MIN_BYTES
    # Most lots that one written range in recall text may expand to
    # (EPISTEME_RECALL_MAX_RANGE_LOTS).
    recall_max_range_lots: int = DEFAULT_RECALL_MAX_RANGE_LOTS
    # DailyMed label kinds the extract reads (EPISTEME_DAILYMED_KINDS).
    dailymed_kinds: tuple[str, ...] = DEFAULT_DAILYMED_KINDS
    # Largest share of known labels one DailyMed extract may withdraw
    # (EPISTEME_DAILYMED_MAX_WITHDRAWN_SHARE).
    dailymed_max_withdrawn_share: float = DEFAULT_DAILYMED_MAX_WITHDRAWN_SHARE
    # Labels per read page of the dailymed snapshot (EPISTEME_DAILYMED_SNAPSHOT_BATCH_LABELS).
    dailymed_snapshot_batch_labels: int = DEFAULT_DAILYMED_SNAPSHOT_BATCH_LABELS
    # EPAR PDF caps and extract limits (EPISTEME_EPAR_MAX_PAGES, EPISTEME_EPAR_MAX_BYTES,
    # EPISTEME_EPAR_MAX_WITHDRAWN_SHARE, EPISTEME_EPAR_BUCKET_IDS).
    epar_max_pages: int = DEFAULT_EPAR_MAX_PAGES
    epar_max_bytes: int = DEFAULT_EPAR_MAX_BYTES
    epar_max_withdrawn_share: float = DEFAULT_EPAR_MAX_WITHDRAWN_SHARE
    epar_bucket_ids: int = DEFAULT_EPAR_BUCKET_IDS
    # Reference document downloads (EPISTEME_EMA_DOC_MIN_INTERVAL_S,
    # EPISTEME_REFERENCE_DOCS_MIN_INTERVAL_S, EPISTEME_REFERENCE_DOCS_ICH_PAGES,
    # EPISTEME_REFERENCE_DOCS_USER_AGENT).
    ema_doc_min_interval_s: int = DEFAULT_EMA_DOC_MIN_INTERVAL_S
    reference_docs_min_interval_s: float = DEFAULT_REFERENCE_DOCS_MIN_INTERVAL_S
    reference_docs_ich_pages: tuple[str, ...] = DEFAULT_REFERENCE_DOCS_ICH_PAGES
    reference_docs_api_pause_s: float = DEFAULT_REFERENCE_DOCS_API_PAUSE_S
    reference_docs_user_agent: str = DEFAULT_REFERENCE_DOCS_USER_AGENT
    # Largest share of orphan rows (nct_id not in studies) per AACT table
    # (EPISTEME_AACT_MAX_ORPHAN_SHARE).
    aact_max_orphan_share: float = DEFAULT_AACT_MAX_ORPHAN_SHARE
    # AACT tables that may be empty upstream (EPISTEME_AACT_MAY_BE_EMPTY_TABLES).
    aact_may_be_empty_tables: tuple[str, ...] = DEFAULT_AACT_MAY_BE_EMPTY_TABLES
    lite_batch_size: int = DEFAULT_LITE_BATCH_SIZE
    lite_commit_batches: int = DEFAULT_LITE_COMMIT_BATCHES
    openalex_progress_every: int = DEFAULT_OPENALEX_PROGRESS_EVERY
    sample_min_substances: int = DEFAULT_SAMPLE_MIN_SUBSTANCES
    # Sources left out of corpus materialisation (CORPUS_EXCLUDED_SOURCES).
    corpus_excluded_sources: tuple[str, ...] = CORPUS_EXCLUDED_SOURCES
    # Per-source sample slice caps, lower-case source name -> bytes.
    slice_max_bytes: dict[str, int] = field(default_factory=dict)
    # Model comparison. The API key is a secret: it stays out of repr and logs.
    compare_base_url: str = ""
    compare_api_key: str | None = field(default=None, repr=False)
    compare_budget_usd: float = DEFAULT_COMPARE_BUDGET_USD
    compare_max_tokens: int = DEFAULT_COMPARE_MAX_TOKENS
    compare_request_timeout_s: int = DEFAULT_COMPARE_REQUEST_TIMEOUT_S
    compare_mcq_max_tokens: int = DEFAULT_COMPARE_MCQ_MAX_TOKENS
    compare_mcq_retry_max_tokens: int = DEFAULT_COMPARE_MCQ_RETRY_MAX_TOKENS
    compare_max_consecutive_errors: int = DEFAULT_COMPARE_MAX_CONSECUTIVE_ERRORS
    compare_lookup_sample: int = DEFAULT_COMPARE_LOOKUP_SAMPLE
    compare_lookup_seed: int = DEFAULT_COMPARE_LOOKUP_SEED
    # SFT teacher and tool harness (spec sections 9.3 and 10). The API key is a secret:
    # it stays out of repr and logs.
    teacher_base_url: str | None = None
    teacher_api_key: str | None = field(default=None, repr=False)
    teacher_model: str = DEFAULT_TEACHER_MODEL
    teacher_budget_tokens: int = DEFAULT_TEACHER_BUDGET_TOKENS
    teacher_request_timeout_s: int = DEFAULT_TEACHER_REQUEST_TIMEOUT_S
    teacher_max_tokens: int = DEFAULT_TEACHER_MAX_TOKENS
    # Source name -> mix weight (EPISTEME_SFT_MIX_WEIGHTS=source=weight,...); empty = proportional.
    sft_mix_weights: dict[str, float] = field(default_factory=dict)
    harness_base_url: str = DEFAULT_HARNESS_BASE_URL
    harness_max_tool_calls: int = DEFAULT_HARNESS_MAX_TOOL_CALLS
    # Question-answering harness. The HMAC key is a secret: it stays out of repr.
    harness_model: str = DEFAULT_HARNESS_MODEL
    qa_max_descriptors: int = DEFAULT_QA_MAX_DESCRIPTORS
    qa_min_articles: int = DEFAULT_QA_MIN_ARTICLES
    qa_tool_result_chars: int = DEFAULT_QA_TOOL_RESULT_CHARS
    qa_tool_text_floor_chars: int = DEFAULT_QA_TOOL_TEXT_FLOOR_CHARS
    qa_max_requests: int = DEFAULT_QA_MAX_REQUESTS
    qa_question_time_s: int = DEFAULT_QA_QUESTION_TIME_S
    qa_max_subquestions: int = DEFAULT_QA_MAX_SUBQUESTIONS
    qa_max_hops: int = DEFAULT_QA_MAX_HOPS
    qa_answer_retries: int = DEFAULT_QA_ANSWER_RETRIES
    qa_support_min_overlap: float = DEFAULT_QA_SUPPORT_MIN_OVERLAP
    qa_trace_dir: Path = Path("_harness/traces")
    qa_hmac_key: str | None = field(default=None, repr=False)
    medcpt_threads: int = DEFAULT_MEDCPT_THREADS
    medcpt_batch: int = DEFAULT_MEDCPT_BATCH
    onto_embed_batch: int = DEFAULT_ONTO_EMBED_BATCH
    passage_min_words: int = DEFAULT_PASSAGE_MIN_WORDS
    passage_max_words: int = DEFAULT_PASSAGE_MAX_WORDS
    rerank_max: int = DEFAULT_RERANK_MAX
    rerank_max_tokens: int = DEFAULT_RERANK_MAX_TOKENS
    rerank_question_max_tokens: int = DEFAULT_RERANK_QUESTION_MAX_TOKENS
    rerank_budget_ms: int = DEFAULT_RERANK_BUDGET_MS
    table_passage_weight: float = DEFAULT_TABLE_PASSAGE_WEIGHT
    harness_max_candidates: int = DEFAULT_HARNESS_MAX_CANDIDATES
    # find_terms: a vector match is conclusive at this score or higher, and when the best
    # element leads the best other element of its own system by this margin or more
    # (``question_mcp.vector_lead``; tune-terms sets both).
    find_terms_min_score: float = DEFAULT_FIND_TERMS_MIN_SCORE
    find_terms_min_margin: float = DEFAULT_FIND_TERMS_MIN_MARGIN
    # The scores are cosines of the query encoder on both sides (``find_terms_raw`` re-scores
    # ``find_terms_candidates`` vector candidates and keeps ``find_terms_keep``).
    find_terms_candidates: int = DEFAULT_FIND_TERMS_CANDIDATES
    find_terms_keep: int = DEFAULT_FIND_TERMS_KEEP
    harness_request_timeout_s: int = DEFAULT_HARNESS_REQUEST_TIMEOUT_S
    r2_share_margin: float = DEFAULT_R2_SHARE_MARGIN
    r2_min_better: int = DEFAULT_R2_MIN_BETTER
    judge_max_tokens: int = DEFAULT_JUDGE_MAX_TOKENS
    judge_temperature: float = DEFAULT_JUDGE_TEMPERATURE
    teacher_usd_per_m_tokens: float = DEFAULT_TEACHER_USD_PER_M_TOKENS
    judge_filter_budget_usd: float = DEFAULT_JUDGE_FILTER_BUDGET_USD
    harness_disable_thinking: bool = DEFAULT_HARNESS_DISABLE_THINKING
    bench_tenant: str = DEFAULT_BENCH_TENANT
    bench_caller: str = DEFAULT_BENCH_CALLER
    # Reference code lists. URLs default in scripts/data/_lib/sources.env.
    # The EDQM key and secret are never logged.
    ucum_essence_url: str = ""
    ucum_license_url: str = ""
    iso639_2_url: str = ""
    # MedQuAD (SFT source), pinned commit. Both default in sources.env.
    medquad_repo_url: str = ""
    medquad_commit: str = ""
    edqm_stapi_base: str = ""
    edqm_stapi_login: str | None = field(default=None, repr=False)
    edqm_stapi_secret_key: str | None = field(default=None, repr=False)
    # LOINC Download API (HTTP Basic: LOINC username and password). Never logged.
    loinc_api_base: str = ""
    loinc_username: str | None = field(default=None, repr=False)
    loinc_secret_key: str | None = field(default=None, repr=False)

    def pg_dsn(self) -> str:
        return (
            f"host={self.pg_host} port={self.pg_port} dbname={self.pg_database} "
            f"user={self.pg_user} password={self.pg_password}"
        )


@contextmanager
def hf_offline_load() -> Iterator[None]:
    """Set ``HF_OFFLINE_LOAD_ENV`` for the duration of a model load from the local
    cache, then restore the previous values. ``DISABLE_SAFETENSORS_CONVERSION`` stops the
    transformers auto-conversion thread (transformers reads it at call time). The change
    is process-wide, not per thread: the cross-encoder load runs under the scorer lock,
    so no other scorer load overlaps it."""
    saved = {k: os.environ.get(k) for k in HF_OFFLINE_LOAD_ENV}
    os.environ.update(HF_OFFLINE_LOAD_ENV)
    try:
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    _load_sources_env()  # committed endpoint defaults; ranked below .env and real env
    dotenv_path = _find_project_dotenv()
    if dotenv_path:
        load_dotenv(dotenv_path)  # loads the project-root .env if present; real env vars still win
    data_root = Path(_get("EPISTEME_DATA_ROOT", "."))
    raw_root = Path(_get("EPISTEME_RAW_ROOT") or (data_root / "01_raw"))
    processed_root = Path(_get("EPISTEME_PROCESSED_ROOT") or (data_root / "02_processed"))
    corpus_root = Path(_get("EPISTEME_CORPUS_ROOT") or (data_root / "03_corpus"))
    lock_dir = Path(_get("EPISTEME_LOCK_DIR") or (data_root / "_ops" / "locks"))
    db_mode = (_get("EPISTEME_DB_MODE") or "restricted").strip().lower()
    if db_mode not in DB_MODES:
        raise ConfigError(f"EPISTEME_DB_MODE must be one of {DB_MODES}, got {db_mode!r}")
    db_target = (_get("EPISTEME_DB_TARGET") or "primary").strip().lower()
    if db_target not in ("primary", "secondary"):
        raise ConfigError(f"EPISTEME_DB_TARGET must be primary|secondary, got {db_target!r}")
    secondary = _get("PGDATABASE_SECONDARY") or None
    if db_target == "secondary" and not secondary:
        raise ConfigError("EPISTEME_DB_TARGET=secondary but PGDATABASE_SECONDARY is not set")
    pg_database = secondary if db_target == "secondary" else _get("PGDATABASE", "episteme")
    rerank_max_tokens = _get_positive_int("EPISTEME_RERANK_MAX_TOKENS", DEFAULT_RERANK_MAX_TOKENS)
    rerank_question_max_tokens = _get_positive_int(
        "EPISTEME_RERANK_QUESTION_MAX_TOKENS", DEFAULT_RERANK_QUESTION_MAX_TOKENS
    )
    if rerank_question_max_tokens > rerank_max_tokens - RERANK_PAIR_RESERVE_TOKENS:
        raise ConfigError(
            f"EPISTEME_RERANK_QUESTION_MAX_TOKENS ({rerank_question_max_tokens}) must be at "
            f"most EPISTEME_RERANK_MAX_TOKENS ({rerank_max_tokens}) minus "
            f"{RERANK_PAIR_RESERVE_TOKENS}: the pair also holds special tokens, and the cut "
            "question can re-tokenize to a longer text, so the passage needs room"
        )
    return Settings(
        data_root=data_root,
        raw_root=raw_root,
        processed_root=processed_root,
        corpus_root=corpus_root,
        lock_dir=lock_dir,
        pg_host=_get("PGHOST", "localhost"),
        pg_port=_get_int("PGPORT", 5432),
        pg_database=pg_database,
        pg_user=_get("PGUSER", "episteme"),
        pg_password=_get("PGPASSWORD", ""),
        db_password=_get("EPISTEME_DB_PASSWORD", "") or "",
        om_host=_get("OM_HOST"),
        om_jwt=_get("OM_JWT"),
        ncbi_api_key=_get("NCBI_API_KEY"),
        download_threads=_get_positive_int_or_none("EPISTEME_DOWNLOAD_THREADS"),
        sample_limit=_get_int("EPISTEME_SAMPLE_LIMIT", 0),
        actor=_get("EPISTEME_ACTOR"),
        # Set by scripts/data/run_pipeline.sh (export EPISTEME_RUN_ID) so every
        # stage it execs shares one audit run_id; None for a standalone CLI
        # invocation, where each module falls back to generating its own.
        run_id=_get("EPISTEME_RUN_ID"),
        ncbi_ftp_host=_get("NCBI_FTP_HOST", "ftp.ncbi.nlm.nih.gov"),
        pmc_s3_bucket=_get("PMC_S3_BUCKET", "pmc-oa-opendata"),
        ebi_ftp_host=_get("EBI_FTP_HOST", "ftp.ebi.ac.uk"),
        europepmc_base_url=_get(
            "EUROPEPMC_BASE_URL", "https://www.ebi.ac.uk/europepmc/webservices/rest"
        ),
        apollo_hf_repo=_get("APOLLO_HF_REPO", "FreedomIntelligence/ApolloCorpus"),
        chembl_base=_get("CHEMBL_BASE"),
        uniprot_base=_get("UNIPROT_BASE"),
        pubchem_base=_get("PUBCHEM_BASE"),
        clinvar_base=_get("CLINVAR_BASE"),
        reactome_base=_get("REACTOME_BASE"),
        mesh_base=_get("MESH_BASE"),
        pubmed_ftp_base=_get("PUBMED_FTP_BASE"),
        # C-1: EUROPEPMC_BASE, else the legacy EUROPEPMC_BASE_URL, else the literal.
        europepmc_base=_get("EUROPEPMC_BASE")
        or _get("EUROPEPMC_BASE_URL", "https://www.ebi.ac.uk/europepmc/webservices/rest"),
        # No literal default: _load_sources_env() supplies EUROPEPMC_PREPRINT_BASE
        # from scripts/data/_lib/sources.env (and raises ConfigError if that file
        # is missing). Mirrors chembl_base / uniprot_base / pubmed_ftp_base.
        europepmc_preprint_base=_get("EUROPEPMC_PREPRINT_BASE"),
        bookshelf_base=_get("BOOKSHELF_BASE"),
        openalex_s3=_get("OPENALEX_S3"),
        dailymed_base=_get("DAILYMED_BASE"),
        openfda_catalog=_get("OPENFDA_CATALOG"),
        aact_downloads=_get("AACT_DOWNLOADS"),
        db_mode=db_mode,
        db_target=db_target,
        production_database=_get("EPISTEME_PRODUCTION_DATABASE", "episteme"),
        pg_database_secondary=secondary,
        duckdb_memory_limit=_get_size_or_none("EPISTEME_DUCKDB_MEMORY_LIMIT"),
        # Spill root for the serializers' DuckDB connections; unset = under the
        # processed root. Point it at a fast local disk when the data disk is slow.
        duckdb_temp_dir=Path(_get("EPISTEME_DUCKDB_TEMP_DIR")).expanduser()
        if (_get("EPISTEME_DUCKDB_TEMP_DIR") or "").strip()
        else None,
        # Overrides of the runtime profile (episteme.ops.profile); None = the rule's value.
        extract_workers=_get_positive_int_or_none("EPISTEME_EXTRACT_WORKERS"),
        io_concurrency=_get_positive_int_or_none("EPISTEME_IO_CONCURRENCY"),
        pmc_threads=_get_positive_int_or_none("EPISTEME_PMC_THREADS"),
        batch_rows=_get_positive_int_or_none("EPISTEME_BATCH_ROWS"),
        part_rows=_get_positive_int_or_none("EPISTEME_PART_ROWS"),
        part_bytes=_get_size_or_none("EPISTEME_PART_BYTES"),
        pg_shared_buffers=_get_size_or_none("EPISTEME_PG_SHARED_BUFFERS"),
        pg_maintenance_work_mem=_get_size_or_none("EPISTEME_PG_MAINTENANCE_WORK_MEM"),
        pg_work_mem=_get_size_or_none("EPISTEME_PG_WORK_MEM"),
        # episteme_sys_admin's password: bulk-load index work runs as the table owner.
        sys_admin_password=_get("EPISTEME_SYS_ADMIN_PASSWORD", "") or "",
        # Windows PID of the outermost pipeline script (scripts/data/_lib/common.sh
        # exports it); the parent watchdog (episteme.ops.stop) watches it.
        runner_pid=_get_pid_or_none("EPISTEME_RUNNER_PID"),
        run_dir=Path(_get("EPISTEME_RUN_DIR")).expanduser()
        if (_get("EPISTEME_RUN_DIR") or "").strip()
        else None,
        stop_file=Path(_get("EPISTEME_STOP_FILE")).expanduser()
        if (_get("EPISTEME_STOP_FILE") or "").strip()
        else None,
        # run_pipeline.sh --no-wait exports EPISTEME_NO_WAIT=1.
        no_wait=(_get("EPISTEME_NO_WAIT") or "").strip() == "1",
        load_batch_bytes=_get_positive_int_or_default(
            "EPISTEME_LOAD_BATCH_BYTES", DEFAULT_LOAD_BATCH_BYTES
        ),
        write_batch_bytes=_get_positive_int_or_default(
            "EPISTEME_WRITE_BATCH_BYTES", DEFAULT_WRITE_BATCH_BYTES
        ),
        pmc_bucket_ids=_get_positive_int_or_default(
            "EPISTEME_PMC_BUCKET_IDS", DEFAULT_PMC_BUCKET_IDS
        ),
        ema_delay_seconds=_get_non_negative_float_or_default(
            "EPISTEME_EMA_DELAY_SECONDS", DEFAULT_EMA_DELAY_SECONDS
        ),
        ema_backoff_seconds=_get_non_negative_float_or_default(
            "EPISTEME_EMA_BACKOFF_SECONDS", DEFAULT_EMA_BACKOFF_SECONDS
        ),
        ema_max_backoff_seconds=_get_non_negative_float_or_default(
            "EPISTEME_EMA_MAX_BACKOFF_SECONDS", DEFAULT_EMA_MAX_BACKOFF_SECONDS
        ),
        ema_max_throttles=_get_positive_int_or_default(
            "EPISTEME_EMA_MAX_THROTTLES", DEFAULT_EMA_MAX_THROTTLES
        ),
        ema_read_timeout_seconds=_get_positive_float_or_default(
            "EPISTEME_EMA_READ_TIMEOUT_SECONDS", DEFAULT_EMA_READ_TIMEOUT_SECONDS
        ),
        reg_lock_timeout_s=_get_positive_int_or_default(
            "EPISTEME_REG_LOCK_TIMEOUT_S", DEFAULT_REG_LOCK_TIMEOUT_S
        ),
        faers_lock_timeout_s=_get_positive_int_or_default(
            "EPISTEME_FAERS_LOCK_TIMEOUT_S", DEFAULT_FAERS_LOCK_TIMEOUT_S
        ),
        faers_min_live_share=_get_non_negative_float_or_default(
            "EPISTEME_FAERS_MIN_LIVE_SHARE", DEFAULT_FAERS_MIN_LIVE_SHARE
        ),
        faers_pair_drug_cap=_get_positive_int_or_default(
            "EPISTEME_FAERS_PAIR_DRUG_CAP", DEFAULT_FAERS_PAIR_DRUG_CAP
        ),
        faers_bridge_batch_rows=_get_positive_int_or_default(
            "EPISTEME_FAERS_BRIDGE_BATCH_ROWS", DEFAULT_FAERS_BRIDGE_BATCH_ROWS
        ),
        dailymed_copy_batch_rows=_get_positive_int_or_default(
            "EPISTEME_DAILYMED_COPY_BATCH_ROWS", DEFAULT_DAILYMED_COPY_BATCH_ROWS
        ),
        repack_lock_timeout_s=_get_positive_int_or_default(
            "EPISTEME_REPACK_LOCK_TIMEOUT_S", DEFAULT_REPACK_LOCK_TIMEOUT_S
        ),
        fts_lock_timeout_s=_get_non_negative_int_or_default(
            "EPISTEME_FTS_LOCK_TIMEOUT_S", DEFAULT_FTS_LOCK_TIMEOUT_S
        ),
        bm25_maintenance_work_mem=_get_size_or_none("EPISTEME_BM25_MAINTENANCE_WORK_MEM")
        or DEFAULT_BM25_MAINTENANCE_WORK_MEM,
        api_reader_statement_timeout_s=_get_non_negative_int_or_default(
            "EPISTEME_API_READER_STATEMENT_TIMEOUT_S", DEFAULT_API_READER_STATEMENT_TIMEOUT_S
        ),
        passage_statement_timeout_s=_get_non_negative_int_or_default(
            "EPISTEME_PASSAGE_STATEMENT_TIMEOUT_S",
            DEFAULT_PASSAGE_STATEMENT_TIMEOUT_S,
            maximum=MAX_PASSAGE_STATEMENT_TIMEOUT_S,
        ),
        api_reader_password=_get("EPISTEME_API_READER_PASSWORD", "") or "",
        question_log_dir=Path(
            _get("EPISTEME_QUESTION_LOG_DIR") or (data_root / "_question_log")
        ).expanduser(),
        text_nullout_batch_rows=_get_positive_int_or_default(
            "EPISTEME_TEXT_NULLOUT_BATCH_ROWS", DEFAULT_TEXT_NULLOUT_BATCH_ROWS
        ),
        text_nullout_batch_blocks=_get_positive_int_or_default(
            "EPISTEME_TEXT_NULLOUT_BATCH_BLOCKS", DEFAULT_TEXT_NULLOUT_BATCH_BLOCKS
        ),
        pmc_submit_batch=_get_positive_int_or_default(
            "EPISTEME_PMC_SUBMIT_BATCH", DEFAULT_PMC_SUBMIT_BATCH
        ),
        sft_slice_batch_rows=_get_positive_int_or_default(
            "EPISTEME_SFT_SLICE_BATCH_ROWS", DEFAULT_SFT_SLICE_BATCH_ROWS
        ),
        sft_slice_rows_per_part=_get_positive_int_or_default(
            "EPISTEME_SFT_SLICE_ROWS_PER_PART", DEFAULT_SFT_SLICE_ROWS_PER_PART
        ),
        corpus_overshoot=_get_positive_float_or_default(
            "EPISTEME_CORPUS_OVERSHOOT", DEFAULT_CORPUS_OVERSHOOT
        ),
        corpus_part_rows=_get_positive_int_or_default(
            "EPISTEME_CORPUS_PART_ROWS", DEFAULT_CORPUS_PART_ROWS
        ),
        corpus_pilot_percent=_get_positive_float_or_default(
            "EPISTEME_CORPUS_PILOT_PERCENT", DEFAULT_CORPUS_PILOT_PERCENT
        ),
        corpus_cursor_rows=_get_positive_int_or_default(
            "EPISTEME_CORPUS_CURSOR_ROWS", DEFAULT_CORPUS_CURSOR_ROWS
        ),
        corpus_pilot_min_rows=_get_positive_int_or_default(
            "EPISTEME_CORPUS_PILOT_MIN_ROWS", DEFAULT_CORPUS_PILOT_MIN_ROWS
        ),
        corpus_part_bytes=_get_positive_int_or_default(
            "EPISTEME_CORPUS_PART_BYTES", DEFAULT_CORPUS_PART_BYTES
        ),
        corpus_row_group_rows=_get_positive_int_or_default(
            "EPISTEME_CORPUS_ROW_GROUP_ROWS", DEFAULT_CORPUS_ROW_GROUP_ROWS
        ),
        reference_docs_connect_timeout_s=_get_positive_float_or_default(
            "EPISTEME_REFERENCE_DOCS_CONNECT_TIMEOUT_S", DEFAULT_REFERENCE_DOCS_CONNECT_TIMEOUT_S
        ),
        reference_docs_read_timeout_s=_get_positive_float_or_default(
            "EPISTEME_REFERENCE_DOCS_READ_TIMEOUT_S", DEFAULT_REFERENCE_DOCS_READ_TIMEOUT_S
        ),
        reference_docs_max_unpacked_bytes=_get_positive_int_or_default(
            "EPISTEME_REFERENCE_DOCS_MAX_UNPACKED_BYTES", DEFAULT_REFERENCE_DOCS_MAX_UNPACKED_BYTES
        ),
        reference_docs_max_wait_s=_get_positive_float_or_default(
            "EPISTEME_REFERENCE_DOCS_MAX_WAIT_S", DEFAULT_REFERENCE_DOCS_MAX_WAIT_S
        ),
        reference_docs_fallback_throttle_wait_s=_get_positive_float_or_default(
            "EPISTEME_REFERENCE_DOCS_FALLBACK_THROTTLE_WAIT_S",
            DEFAULT_REFERENCE_DOCS_FALLBACK_THROTTLE_WAIT_S,
        ),
        ema_connect_timeout_s=_get_positive_float_or_default(
            "EPISTEME_EMA_CONNECT_TIMEOUT_S", DEFAULT_EMA_CONNECT_TIMEOUT_S
        ),
        bookshelf_max_package_bytes=_get_positive_int_or_default(
            "EPISTEME_BOOKSHELF_MAX_PACKAGE_BYTES", DEFAULT_BOOKSHELF_MAX_PACKAGE_BYTES
        ),
        apollo_min_bytes=_get_positive_int_or_default(
            "EPISTEME_APOLLO_MIN_BYTES", DEFAULT_APOLLO_MIN_BYTES
        ),
        recall_max_range_lots=_get_positive_int_or_default(
            "EPISTEME_RECALL_MAX_RANGE_LOTS", DEFAULT_RECALL_MAX_RANGE_LOTS
        ),
        dailymed_kinds=_dailymed_kinds(),
        dailymed_max_withdrawn_share=_get_non_negative_float_or_default(
            "EPISTEME_DAILYMED_MAX_WITHDRAWN_SHARE", DEFAULT_DAILYMED_MAX_WITHDRAWN_SHARE
        ),
        dailymed_snapshot_batch_labels=_get_positive_int_or_default(
            "EPISTEME_DAILYMED_SNAPSHOT_BATCH_LABELS", DEFAULT_DAILYMED_SNAPSHOT_BATCH_LABELS
        ),
        epar_max_pages=_get_positive_int_or_default(
            "EPISTEME_EPAR_MAX_PAGES", DEFAULT_EPAR_MAX_PAGES
        ),
        epar_max_bytes=_get_positive_int_or_default(
            "EPISTEME_EPAR_MAX_BYTES", DEFAULT_EPAR_MAX_BYTES
        ),
        epar_max_withdrawn_share=_get_non_negative_float_or_default(
            "EPISTEME_EPAR_MAX_WITHDRAWN_SHARE", DEFAULT_EPAR_MAX_WITHDRAWN_SHARE
        ),
        epar_bucket_ids=_get_positive_int_or_default(
            "EPISTEME_EPAR_BUCKET_IDS", DEFAULT_EPAR_BUCKET_IDS
        ),
        sample_min_substances=_get_positive_int_or_default(
            "EPISTEME_SAMPLE_MIN_SUBSTANCES", DEFAULT_SAMPLE_MIN_SUBSTANCES
        ),
        aact_max_orphan_share=_get_non_negative_float_or_default(
            "EPISTEME_AACT_MAX_ORPHAN_SHARE", DEFAULT_AACT_MAX_ORPHAN_SHARE
        ),
        aact_may_be_empty_tables=_aact_may_be_empty_tables(),
        lite_batch_size=_get_positive_int_or_default(
            "EPISTEME_LITE_BATCH_SIZE", DEFAULT_LITE_BATCH_SIZE
        ),
        openalex_progress_every=_get_positive_int_or_default(
            "EPISTEME_OPENALEX_PROGRESS_EVERY", DEFAULT_OPENALEX_PROGRESS_EVERY
        ),
        lite_commit_batches=_get_positive_int_or_default(
            "EPISTEME_LITE_COMMIT_BATCHES", DEFAULT_LITE_COMMIT_BATCHES
        ),
        ema_doc_min_interval_s=_get_positive_int_or_default(
            "EPISTEME_EMA_DOC_MIN_INTERVAL_S", DEFAULT_EMA_DOC_MIN_INTERVAL_S
        ),
        reference_docs_min_interval_s=_get_non_negative_float_or_default(
            "EPISTEME_REFERENCE_DOCS_MIN_INTERVAL_S", DEFAULT_REFERENCE_DOCS_MIN_INTERVAL_S
        ),
        reference_docs_ich_pages=_reference_docs_ich_pages(),
        reference_docs_api_pause_s=_get_non_negative_float_or_default(
            "EPISTEME_REFERENCE_DOCS_API_PAUSE_S", DEFAULT_REFERENCE_DOCS_API_PAUSE_S
        ),
        reference_docs_user_agent=_get("EPISTEME_REFERENCE_DOCS_USER_AGENT")
        or DEFAULT_REFERENCE_DOCS_USER_AGENT,
        slice_max_bytes=_slice_max_bytes(),
        compare_base_url=_get("COMPARE_BASE_URL") or "",
        compare_api_key=_get("EPISTEME_COMPARE_API_KEY"),
        compare_budget_usd=_get_positive_float_or_default(
            "EPISTEME_COMPARE_BUDGET_USD", DEFAULT_COMPARE_BUDGET_USD
        ),
        compare_max_tokens=_get_positive_int_or_default(
            "EPISTEME_COMPARE_MAX_TOKENS", DEFAULT_COMPARE_MAX_TOKENS
        ),
        compare_request_timeout_s=_get_positive_int_or_default(
            "EPISTEME_COMPARE_REQUEST_TIMEOUT_S", DEFAULT_COMPARE_REQUEST_TIMEOUT_S
        ),
        compare_mcq_max_tokens=_get_positive_int_or_default(
            "EPISTEME_COMPARE_MCQ_MAX_TOKENS", DEFAULT_COMPARE_MCQ_MAX_TOKENS
        ),
        compare_mcq_retry_max_tokens=_get_positive_int_or_default(
            "EPISTEME_COMPARE_MCQ_RETRY_MAX_TOKENS", DEFAULT_COMPARE_MCQ_RETRY_MAX_TOKENS
        ),
        compare_max_consecutive_errors=_get_positive_int_or_default(
            "EPISTEME_COMPARE_MAX_CONSECUTIVE_ERRORS", DEFAULT_COMPARE_MAX_CONSECUTIVE_ERRORS
        ),
        compare_lookup_sample=_get_positive_int_or_default(
            "EPISTEME_COMPARE_LOOKUP_SAMPLE", DEFAULT_COMPARE_LOOKUP_SAMPLE
        ),
        compare_lookup_seed=_get_positive_int_or_default(
            "EPISTEME_COMPARE_LOOKUP_SEED", DEFAULT_COMPARE_LOOKUP_SEED
        ),
        teacher_base_url=_get("TEACHER_BASE_URL"),
        teacher_api_key=_get("EPISTEME_TEACHER_API_KEY"),
        teacher_model=_get("EPISTEME_TEACHER_MODEL") or DEFAULT_TEACHER_MODEL,
        teacher_budget_tokens=_get_positive_int_or_default(
            "EPISTEME_TEACHER_BUDGET_TOKENS", DEFAULT_TEACHER_BUDGET_TOKENS
        ),
        teacher_request_timeout_s=_get_positive_int_or_default(
            "EPISTEME_TEACHER_REQUEST_TIMEOUT_S", DEFAULT_TEACHER_REQUEST_TIMEOUT_S
        ),
        teacher_max_tokens=_get_positive_int_or_default(
            "EPISTEME_TEACHER_MAX_TOKENS", DEFAULT_TEACHER_MAX_TOKENS
        ),
        sft_mix_weights=_parse_mix_weights(_get("EPISTEME_SFT_MIX_WEIGHTS")),
        harness_base_url=_get("EPISTEME_HARNESS_BASE_URL") or DEFAULT_HARNESS_BASE_URL,
        medcpt_threads=_get_positive_int_or_default(
            "EPISTEME_MEDCPT_THREADS", DEFAULT_MEDCPT_THREADS
        ),
        medcpt_batch=_get_positive_int_or_default("EPISTEME_MEDCPT_BATCH", DEFAULT_MEDCPT_BATCH),
        onto_embed_batch=_get_positive_int_or_default(
            "EPISTEME_ONTO_EMBED_BATCH", DEFAULT_ONTO_EMBED_BATCH
        ),
        passage_min_words=_get_positive_int(
            "EPISTEME_PASSAGE_MIN_WORDS", DEFAULT_PASSAGE_MIN_WORDS
        ),
        passage_max_words=_get_positive_int(
            "EPISTEME_PASSAGE_MAX_WORDS", DEFAULT_PASSAGE_MAX_WORDS
        ),
        rerank_max=_get_positive_int("EPISTEME_RERANK_MAX", DEFAULT_RERANK_MAX),
        rerank_max_tokens=rerank_max_tokens,
        rerank_question_max_tokens=rerank_question_max_tokens,
        rerank_budget_ms=_get_positive_int("EPISTEME_RERANK_BUDGET_MS", DEFAULT_RERANK_BUDGET_MS),
        table_passage_weight=_get_unit_weight(
            "EPISTEME_TABLE_PASSAGE_WEIGHT", DEFAULT_TABLE_PASSAGE_WEIGHT
        ),
        harness_max_tool_calls=_get_positive_int_or_default(
            "EPISTEME_HARNESS_MAX_TOOL_CALLS", DEFAULT_HARNESS_MAX_TOOL_CALLS
        ),
        harness_model=_get("EPISTEME_HARNESS_MODEL") or DEFAULT_HARNESS_MODEL,
        qa_max_descriptors=_get_positive_int_or_default(
            "EPISTEME_QA_MAX_DESCRIPTORS", DEFAULT_QA_MAX_DESCRIPTORS
        ),
        qa_min_articles=_get_positive_int_or_default(
            "EPISTEME_QA_MIN_ARTICLES", DEFAULT_QA_MIN_ARTICLES
        ),
        qa_tool_result_chars=_get_positive_int_or_default(
            "EPISTEME_QA_TOOL_RESULT_CHARS", DEFAULT_QA_TOOL_RESULT_CHARS
        ),
        qa_tool_text_floor_chars=_get_positive_int_or_default(
            "EPISTEME_QA_TOOL_TEXT_FLOOR_CHARS", DEFAULT_QA_TOOL_TEXT_FLOOR_CHARS
        ),
        qa_max_requests=_get_positive_int_or_default(
            "EPISTEME_QA_MAX_REQUESTS", DEFAULT_QA_MAX_REQUESTS
        ),
        qa_question_time_s=_get_positive_int_or_default(
            "EPISTEME_QA_QUESTION_TIME_S", DEFAULT_QA_QUESTION_TIME_S
        ),
        qa_max_subquestions=_get_positive_int_or_default(
            "EPISTEME_QA_MAX_SUBQUESTIONS", DEFAULT_QA_MAX_SUBQUESTIONS
        ),
        qa_max_hops=_get_positive_int_or_default("EPISTEME_QA_MAX_HOPS", DEFAULT_QA_MAX_HOPS),
        qa_answer_retries=_get_non_negative_int_or_default(
            "EPISTEME_QA_ANSWER_RETRIES", DEFAULT_QA_ANSWER_RETRIES
        ),
        qa_support_min_overlap=_get_overlap_or_default(
            "EPISTEME_QA_SUPPORT_MIN_OVERLAP", DEFAULT_QA_SUPPORT_MIN_OVERLAP
        ),
        qa_trace_dir=Path(
            _get("EPISTEME_QA_TRACE_DIR") or (data_root / "_harness" / "traces")
        ).expanduser(),
        qa_hmac_key=_get("EPISTEME_QA_HMAC_KEY") or None,
        harness_max_candidates=_get_positive_int_or_default(
            "EPISTEME_HARNESS_MAX_CANDIDATES", DEFAULT_HARNESS_MAX_CANDIDATES
        ),
        find_terms_min_score=_get_non_negative_float_or_default(
            "EPISTEME_FIND_TERMS_MIN_SCORE", DEFAULT_FIND_TERMS_MIN_SCORE
        ),
        find_terms_min_margin=_get_non_negative_float_or_default(
            "EPISTEME_FIND_TERMS_MIN_MARGIN", DEFAULT_FIND_TERMS_MIN_MARGIN
        ),
        find_terms_candidates=_get_find_terms_candidates(),
        find_terms_keep=_get_find_terms_keep(),
        r2_share_margin=_get_positive_float_or_default(
            "EPISTEME_R2_SHARE_MARGIN", DEFAULT_R2_SHARE_MARGIN
        ),
        r2_min_better=_get_positive_int_or_default("EPISTEME_R2_MIN_BETTER", DEFAULT_R2_MIN_BETTER),
        judge_max_tokens=_get_positive_int_or_default(
            "EPISTEME_JUDGE_MAX_TOKENS", DEFAULT_JUDGE_MAX_TOKENS
        ),
        judge_temperature=_get_non_negative_float_or_default(
            "EPISTEME_JUDGE_TEMPERATURE", DEFAULT_JUDGE_TEMPERATURE
        ),
        teacher_usd_per_m_tokens=_get_positive_float_or_default(
            "EPISTEME_TEACHER_USD_PER_M_TOKENS", DEFAULT_TEACHER_USD_PER_M_TOKENS
        ),
        judge_filter_budget_usd=_get_positive_float_or_default(
            "EPISTEME_JUDGE_FILTER_BUDGET_USD", DEFAULT_JUDGE_FILTER_BUDGET_USD
        ),
        harness_request_timeout_s=_get_positive_int_or_default(
            "EPISTEME_HARNESS_REQUEST_TIMEOUT_S", DEFAULT_HARNESS_REQUEST_TIMEOUT_S
        ),
        harness_disable_thinking=_get_bool_or_default(
            "EPISTEME_HARNESS_DISABLE_THINKING", DEFAULT_HARNESS_DISABLE_THINKING
        ),
        bench_tenant=_get("EPISTEME_BENCH_TENANT") or DEFAULT_BENCH_TENANT,
        bench_caller=_get("EPISTEME_BENCH_CALLER") or DEFAULT_BENCH_CALLER,
        ucum_essence_url=_get("UCUM_ESSENCE_URL") or "",
        ucum_license_url=_get("UCUM_LICENSE_URL") or "",
        iso639_2_url=_get("ISO639_2_URL") or "",
        medquad_repo_url=_get("MEDQUAD_REPO_URL") or "",
        medquad_commit=_get("MEDQUAD_COMMIT") or "",
        edqm_stapi_base=_get("EDQM_STAPI_BASE") or "",
        edqm_stapi_login=_get("EDQM_STAPI_LOGIN"),
        edqm_stapi_secret_key=_get("EDQM_STAPI_SECRET_KEY"),
        loinc_api_base=_get("LOINC_API_BASE") or "",
        loinc_username=_get("LOINC_USERNAME"),
        loinc_secret_key=_get("LOINC_SECRET_KEY"),
    )


def source_url(name: str) -> str:
    """Endpoint URL for a ``scripts/data/_lib/sources.env`` key (the real
    environment and ``.env`` may override it). Raises ``ConfigError`` when the key
    has no value. Feed config holds key names only; this is where a name becomes a URL."""
    get_settings()  # loads sources.env once
    value = _get(name)
    if not value:
        raise ConfigError(f"{name} is not set (add it to scripts/data/_lib/sources.env)")
    return value


def require_actor() -> str:
    """Return the configured audit actor or fail loudly.

    Audit records must be attributable to a real operator or a named
    service account — never a placeholder. Any pipeline stage that writes
    an audit record calls this first.
    """
    actor = get_settings().actor
    if not actor:
        raise ConfigError(
            "EPISTEME_ACTOR is not set. Set it to an operator identity or a "
            "named CI/service account before running a stage that writes audit records."
        )
    return actor
