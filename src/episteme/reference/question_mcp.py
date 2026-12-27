"""Episteme MCP server ``question_mcp``: a question to MeSH terms, confirmed by the person.

Tools (stdio):

* ``translate_question(question)`` calls ``episteme_api.match_terms``. When a note reports
  unmatched words, it embeds the question with the MedCPT query encoder (loaded once, on
  the first suggestion) and calls ``episteme_api.suggest_terms``. It returns the exact terms
  first, then the suggestions, and a ``confirmation_id``.
* ``search_confirmed(confirmation_id, ...)`` asks the PERSON through MCP elicitation which
  proposed terms to accept (owner decision 1a, spec 5.4). The agent cannot pass a term
  list: the tool has no such parameter. Only accepted terms go to ``search_terms`` (and to
  ``literature_by_mesh`` when a substance key is given).
* ``search_passages(confirmation_id, include_narrower, max_articles)`` uses the terms the
  person accepted for that id (kept in memory by ``search_confirmed``; a restart forgets
  them: ``not_confirmed``). It calls ``episteme_api.search_passages`` (BM25 candidates,
  two strict tiers). In each tier the top ``rerank_max`` candidates by BM25 are re-ranked
  against the question with the MedCPT cross-encoder (loaded on first use, outside the
  budget; pairs cut to ``rerank_max_tokens``); the rest of the tier follows in BM25 order.
  One ``rerank_budget_ms`` covers both tiers; a late batch gives the BM25 order for the
  whole result and the note ``not reranked: budget``.

* ``find_terms(text, systems)`` calls ``episteme_api.find_terms`` for ontology elements (MeSH,
  MONDO, HPO, GO, Reactome): exact first, then (only when no term matched exactly) the same
  call with the MedCPT query vector. A vector result is exposed only when conclusive (score
  and margin settings); it keeps no question log line.

Every MedCPT suggestion carries its basis: ``model`` and ``model_revision`` (the
document-side revision stored with the vectors), ``score`` and ``mesh_release``. Exact terms
have ``model`` and ``model_revision`` null.

Never partial (owner decision 2a): a search call whose notes say ``not run:``
(``search_terms``) or ``partial:`` (``literature_by_mesh``) gives no article rows; its notes
stay in the result and the status is ``not_run``.

The server connects as ``episteme_api_reader``, so it can do nothing the reader cannot do.
It does not apply the production-database guard: the reader role is read-only by its
grants, and its target is the production database (as ``mcpg-episteme.sh --reader``).

Every ``translate_question``, ``search_confirmed`` and ``search_passages`` call appends one
JSON line to ``<EPISTEME_QUESTION_LOG_DIR>/question-<YYYY-MM-DD>.jsonl`` (UTC date). The server
never reads the log back.

The elicitation runs through the SDK's ``Resolve`` mechanism, so it works on both protocol
generations: a mid-call ``elicitation/create`` request (protocol 2025-11-25 and older) and
``InputRequiredResult`` rounds (2026-07-28 and later).

One model thread (round 2, spec 13.2): the harness runs each question in its own event
loop, so tool calls arrive on new worker threads. A torch call from a new thread leaves 3
native threads and about 50 MB behind, which ended a full capture by memory. A
``QuestionService`` runs every encoder and cross-encoder call (the model loads too) on one
long-lived worker thread; ``close()`` stops it. The model, the inputs and the intra-op
thread count do not change, so the scores do not change. The service keeps at most
``MAX_PROPOSALS`` proposals; the oldest goes first.

No ``from __future__ import annotations`` here: the ``Resolve`` marker in a tool
annotation refers to a closure, and the SDK evaluates the annotations.
"""

import hashlib
import json
import logging
import math
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Protocol

import anyio.to_thread
from mcp.server.mcpserver import Context, ElicitationResult, MCPServer, Resolve
from mcp.server.mcpserver.resolve import Elicit
from pydantic import BaseModel, Field, create_model

from episteme import config
from episteme.reference.passage_results import TIERS, bm25_key, order_results

_LOG = logging.getLogger(__name__)

MAX_PROPOSALS = 1000  # proposals one service keeps; the oldest goes first
READER_ROLE = "episteme_api_reader"
CONFIRMED_BY = "user via MCP elicitation"
UNMATCHED_PREFIX = "unmatched:"
QUERY_NOTE_PREFIX = "terms used:"
# Notes that mean "this call did not finish": its rows are not used (decision 2a).
NOT_RUN_PREFIXES = ("not run:", "partial:")
YEARS_APPLY_TO = "literature_by_mesh"

TERM_FIELDS = (
    "kind",
    "descriptor_ui",
    "descriptor_name",
    "matched_text",
    "matched_term",
    "term_kind",
    "concept_relation",
    "basis",
    "score",
    "mesh_release",
    "note",
)
ARTICLE_FIELDS = (
    "kind",
    "article_id",
    "source",
    "title",
    "year",
    "score",
    "relation",
    "release_id",
    "licence",
    "note",
    "source_file",
)

# The ontology systems of find_terms, in the order its notes list them.
ONTOLOGY_SYSTEMS = ("mesh", "mondo", "hpo", "go", "reactome")
SYSTEMS_REFUSAL = "systems must be some of " + ", ".join(ONTOLOGY_SYSTEMS)
# The fields of a find_terms term for the caller (``n`` is added: the 1-based rank).
ONTO_TERM_FIELDS = (
    "element_id",
    "system",
    "label",
    "matched_text",
    "match",
    "score",
    "release",
    "source_file",
    "licence",
)
# ``match`` is a reserved word in SQL: quoted in the column list.
_ONTO_COLS = ", ".join(
    '"match"' if c == "match" else c for c in ("kind", *ONTO_TERM_FIELDS, "note")
)

_TERM_COLS = ", ".join(TERM_FIELDS)
_ARTICLE_COLS = ", ".join(ARTICLE_FIELDS)


def vector_lead(terms: list[dict[str, Any]]) -> tuple[float, float | None] | None:
    """The best vector score and its lead: the score minus the best score of another
    element in the same system as the top element (controller ruling R12: the same concept
    in two vocabularies is a normal mapping, not a near tie). The lead is None when the
    system has no other element; the result is None when no term has a score. Used by
    ``terms_conclusive`` and by tune-terms, so the two never drift apart."""
    scored = [t for t in terms if t.get("score") is not None]
    if not scored:
        return None
    top = max(scored, key=lambda t: t["score"])
    others = [
        t["score"]
        for t in scored
        if t["element_id"] != top["element_id"] and t.get("system") == top.get("system")
    ]
    return top["score"], (top["score"] - max(others) if others else None)


def close_candidates(terms: list[dict[str, Any]], min_score: float) -> list[dict[str, Any]]:
    """The close twins of a result that is not conclusive: when the best vector score is at
    least ``min_score`` (the result fails only on the margin), the elements of the best
    element's system with a score of at least ``min_score``, best first, one row per
    element. Empty when the best score is under ``min_score`` (a weak match)."""
    scored = [t for t in terms if t.get("score") is not None]
    if not scored:
        return []
    top = max(scored, key=lambda t: t["score"])
    if top["score"] < min_score:
        return []
    out: list[dict[str, Any]] = []
    seen: set[Any] = set()
    for t in scored:  # ``terms`` is sorted best first
        if t.get("system") != top.get("system") or t["score"] < min_score:
            continue
        if t["element_id"] not in seen:
            seen.add(t["element_id"])
            out.append(t)
    return out


def _cosine(a: list[float], b: Any) -> float:
    """Cosine of two vectors (0.0 when one has no length)."""
    bf = [float(x) for x in b]
    dot = sum(x * y for x, y in zip(a, bf, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in bf))
    return dot / (na * nb) if na and nb else 0.0


def terms_conclusive(terms: list[dict[str, Any]], min_score: float, min_margin: float) -> bool:
    """The one conclusive rule of ``find_terms``: an exact match exists, or the best
    vector score is at least ``min_score`` and leads the best score of another element of
    its own system by at least ``min_margin`` (``vector_lead``; no other element in that
    system passes the margin)."""
    if any(t["match"] == "exact" for t in terms):
        return True
    lead = vector_lead(terms)
    if lead is None:
        return False
    score, margin = lead
    return score >= min_score and (margin is None or margin >= min_margin)


class QuestionDB(Protocol):
    """The episteme_api functions this server calls. Each returns dict rows, except
    ``search_passages``, which returns the function's jsonb object {rows, notes,
    provenance}."""

    def match_terms(self, question: str) -> list[dict[str, Any]]: ...

    def suggest_terms(self, vector: str, model_revision: str) -> list[dict[str, Any]]: ...

    def search_terms(
        self, descriptor_uis: list[str], sources: list[str] | None
    ) -> list[dict[str, Any]]: ...

    def literature_by_mesh(
        self, substance_key: int, topic: str, from_year: int | None, to_year: int | None
    ) -> list[dict[str, Any]]: ...

    def search_passages(
        self, descriptor_uis: list[str], include_narrower: bool
    ) -> dict[str, Any]: ...

    def find_terms(
        self,
        text: str,
        vector: str | None,
        model_revision: str,
        systems: list[str] | None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]: ...


class ReaderDB:
    """``QuestionDB`` over psycopg, as ``episteme_api_reader``. One autocommit connection,
    opened on the first call and opened again after it breaks; no call leaves a
    transaction open.

    The passage search call runs in its own transaction with ``SET LOCAL
    statement_timeout`` = ``passage_statement_timeout_s`` (owner 2026-12-02; 0 = none).
    The setting ends with that transaction: the other calls keep the role's timeout.

    The MCP tools call it from worker threads. One lock serializes the calls on the shared
    connection (connect, statements, fetch and close on error), so no call runs inside the
    transaction of another and no call closes the connection under another."""

    def __init__(
        self,
        conninfo: str,
        passage_statement_timeout_s: int = config.DEFAULT_PASSAGE_STATEMENT_TIMEOUT_S,
    ) -> None:
        if not 0 <= passage_statement_timeout_s <= config.MAX_PASSAGE_STATEMENT_TIMEOUT_S:
            raise ValueError(
                "passage_statement_timeout_s must be 0 to "
                f"{config.MAX_PASSAGE_STATEMENT_TIMEOUT_S}, not {passage_statement_timeout_s}"
            )
        self._conninfo = conninfo
        self._passage_timeout_s = int(passage_statement_timeout_s)
        self._conn: Any = None
        self._lock = threading.Lock()

    def _rows(
        self, query: str, params: tuple, statement_timeout_s: int | None = None
    ) -> list[dict[str, Any]]:
        """The rows of ``query``. With ``statement_timeout_s``, the query runs in one
        transaction after ``SET LOCAL statement_timeout``."""
        import psycopg
        from psycopg import sql

        with self._lock:
            self._connect()
            try:
                if statement_timeout_s is None:
                    with self._conn.cursor() as cur:
                        cur.execute(query, params)
                        return list(cur.fetchall())
                timeout = sql.SQL("SET LOCAL statement_timeout = {}").format(
                    sql.Literal(f"{statement_timeout_s}s")
                )
                with self._conn.transaction(), self._conn.cursor() as cur:
                    cur.execute(timeout)
                    cur.execute(query, params)
                    return list(cur.fetchall())
            except psycopg.OperationalError:
                self._close_conn()
                raise

    def _connect(self) -> None:
        """Open the connection when there is none (the caller holds the lock)."""
        import psycopg
        from psycopg.rows import dict_row

        if self._conn is None or self._conn.closed:
            self._conn = psycopg.connect(self._conninfo, autocommit=True, row_factory=dict_row)

    def call_public(self, function: str, *args: object) -> list[tuple]:
        """The tuple rows of ``episteme_api.<function>(*args)`` (``_api.call_public``), under
        the same lock and on the same connection as the other calls."""
        import psycopg

        from episteme.reference import _api

        with self._lock:
            self._connect()
            try:
                return _api.call_public(self._conn, function, *args)
            except psycopg.OperationalError:
                self._close_conn()
                raise

    def _close_conn(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            finally:
                self._conn = None

    def close(self) -> None:
        with self._lock:
            self._close_conn()

    def match_terms(self, question: str) -> list[dict[str, Any]]:
        return self._rows(
            f"SELECT {_TERM_COLS} FROM episteme_api.match_terms(%s)",
            (question,),
        )

    def suggest_terms(self, vector: str, model_revision: str) -> list[dict[str, Any]]:
        return self._rows(
            f"SELECT {_TERM_COLS} FROM episteme_api.suggest_terms(%s::public.halfvec, %s)",
            (vector, model_revision),
        )

    def search_terms(
        self, descriptor_uis: list[str], sources: list[str] | None
    ) -> list[dict[str, Any]]:
        return self._rows(
            f"SELECT {_ARTICLE_COLS} FROM episteme_api.search_terms(%s::text[], %s::text[])",
            (list(descriptor_uis), None if sources is None else list(sources)),
        )

    def find_terms(
        self,
        text: str,
        vector: str | None,
        model_revision: str,
        systems: list[str] | None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """``episteme_api.find_terms``; a ``None`` vector asks for exact matches only.
        ``limit`` is ``p_limit`` (None: the SQL default)."""
        return self._rows(
            f"SELECT {_ONTO_COLS} FROM episteme_api.find_terms("
            "%s, %s::public.halfvec, %s, %s::text[], %s::int)",
            (
                text,
                vector,
                model_revision,
                None if systems is None else list(systems),
                limit,
            ),
        )

    def literature_by_mesh(
        self, substance_key: int, topic: str, from_year: int | None, to_year: int | None
    ) -> list[dict[str, Any]]:
        return self._rows(
            f"SELECT {_ARTICLE_COLS} FROM episteme_api.literature_by_mesh("
            "%s::bigint, %s, %s::int, %s::int)",
            (substance_key, topic, from_year, to_year),
        )

    def search_passages(self, descriptor_uis: list[str], include_narrower: bool) -> dict[str, Any]:
        rows = self._rows(
            "SELECT episteme_api.search_passages(%s::text[], %s::boolean) AS result",
            (list(descriptor_uis), include_narrower),
            statement_timeout_s=self._passage_timeout_s,
        )
        return rows[0]["result"]


def reader_conninfo(settings: Any) -> str:
    """Connection string of ``episteme_api_reader`` (host, port, database from config)."""
    from psycopg.conninfo import make_conninfo

    from episteme.data.db.connection import app_name

    if not settings.api_reader_password:
        raise config.ConfigError(
            "EPISTEME_API_READER_PASSWORD is not set (needed to connect as episteme_api_reader)"
        )
    return make_conninfo(
        host=settings.pg_host,
        port=settings.pg_port,
        dbname=settings.pg_database,
        user=READER_ROLE,
        password=settings.api_reader_password,
        application_name=app_name(settings, ":question"),
    )


def vector_literal(vector: Any) -> str:
    """``[v1,...]``, the text form ``public.halfvec`` reads."""
    return "[" + ",".join(repr(float(v)) for v in vector) + "]"


def _default_encoder() -> Any:
    from episteme.reference.medcpt import TERM_MODELS, MedCPTEncoder

    return MedCPTEncoder.query(TERM_MODELS["medcpt"])


def _default_doc_model() -> str:
    from episteme.reference.medcpt import TERM_MODELS

    return TERM_MODELS["medcpt"].doc_model


def _default_doc_revision() -> str:
    # suggest_terms compares this with the stored vectors, which the DOCUMENT-side encoder
    # made: the doc revision of the active spec, not the query encoder's own revision.
    from episteme.reference.medcpt import TERM_MODELS

    return TERM_MODELS["medcpt"].doc_revision


def _default_scorer() -> Any:
    # Imported here: torch loads only when the first passage search needs the model.
    from episteme.reference.medcpt_rerank import CrossEncoderScorer

    return CrossEncoderScorer.load()


@dataclass(frozen=True)
class Proposal:
    question: str
    mesh_release: str | None
    model: str | None
    model_revision: str | None
    terms: tuple[dict[str, Any], ...]
    notes: tuple[str, ...]


@dataclass(frozen=True)
class Confirmation:
    """What the person accepted for one confirmation_id (in memory, this process only).
    ``search_passages`` reads it; a restart forgets it (status ``not_confirmed``)."""

    question: str
    mesh_release: str | None
    accepted: tuple[dict[str, Any], ...]  # the ``_short`` form of each accepted term


@dataclass(frozen=True)
class _Skip:
    """A resolver outcome that is not an elicitation: no prompt was sent."""

    status: str


def confirmation_id(question: str, mesh_release: str | None, terms: list[dict[str, Any]]) -> str:
    payload = {
        "question": question,
        "mesh_release": mesh_release,
        "terms": [[t["descriptor_ui"], t["basis"], t["score"]] for t in terms],
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


def term_title(term: dict[str, Any]) -> str:
    """``<name> (<UI>) — <basis>[, score <s>][, <relation>]``."""
    title = f"{term['descriptor_name']} ({term['descriptor_ui']}) — {term['basis']}"
    if term.get("score") is not None:
        title += f", score {float(term['score']):.3f}"
    if term.get("concept_relation"):
        title += f", {term['concept_relation']}"
    if term.get("model"):
        title += f", {term['model']}@{str(term.get('model_revision') or '')[:12]}"
    return title


def confirm_schema(terms: tuple[dict[str, Any], ...] | list[dict[str, Any]]) -> type[BaseModel]:
    """A flat model: one ``bool`` field ``accept_<n>`` (default False) per proposed term."""
    fields: dict[str, Any] = {
        f"accept_{t['n']}": (bool, Field(default=False, title=term_title(t))) for t in terms
    }
    return create_model("ConfirmMeshTerms", **fields)


def _confirm_message(proposal: Proposal) -> str:
    message = (
        f"Question: {proposal.question}\n"
        f"Tick each MeSH term (MeSH {proposal.mesh_release or 'unknown'}) to search with. "
        "Terms you do not tick are not used."
    )
    if any(t.get("model") for t in proposal.terms):
        message += (
            f"\nSuggestions (with a score) are from the model {proposal.model}, "
            f"revision {proposal.model_revision}."
        )
    return message


def _short(term: dict[str, Any]) -> dict[str, Any]:
    return {
        "n": term["n"],
        "descriptor_ui": term["descriptor_ui"],
        "descriptor_name": term["descriptor_name"],
        "basis": term["basis"],
        "score": term["score"],
        "concept_relation": term["concept_relation"],
        "model": term.get("model"),
        "model_revision": term.get("model_revision"),
        "mesh_release": term.get("mesh_release"),
    }


def _plain(row: dict[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name in fields:
        value = row.get(name)
        if name == "score" and value is not None:
            value = float(value)
        out[name] = value
    return out


class QuestionService:
    """The tool logic, free of the MCP transport (tests drive it with fakes). ``log_dir``
    takes the question log; ``None`` keeps no log (the ``ask`` mode of the QA harness)."""

    def __init__(
        self,
        db: QuestionDB,
        log_dir: Path | None,
        *,
        encoder_factory: Callable[[], Any] = _default_encoder,
        model_revision: Callable[[], str] = _default_doc_revision,
        model_name: Callable[[], str] = _default_doc_model,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        scorer_factory: Callable[[], Any] = _default_scorer,
        clock: Callable[[], float] = time.monotonic,
        settings: Callable[[], Any] = config.get_settings,
        limits: Callable[[], dict[str, tuple[int, int]]] = config.api_result_limits,
    ) -> None:
        self._db = db
        self._log_dir = Path(log_dir) if log_dir is not None else None
        self._encoder_factory = encoder_factory
        self._model_revision = model_revision
        self._model_name = model_name
        self._encoder: Any = None
        self._now = now
        self._proposals: dict[str, Proposal] = {}
        self._confirmations: dict[str, Confirmation] = {}
        self._scorer_factory = scorer_factory
        self._scorer: Any = None
        self._scorer_lock = threading.Lock()
        self._score_lock = threading.Lock()  # one scoring call at a time
        self._clock = clock  # the re-rank deadline only (timings use perf_counter)
        self._settings = settings
        self._limits = limits
        # One worker thread for every encoder and scorer call (module docstring).
        self._model_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="qs-model")

    def close(self) -> None:
        """Stop the model thread. Later model calls raise ``RuntimeError``."""
        self._model_pool.shutdown(wait=True)

    # -- translate -------------------------------------------------------------------

    def _encode_queries(self, texts: list[str]) -> list[Any]:
        return self._model_pool.submit(self._encode_queries_here, texts).result()

    def _encode_queries_here(self, texts: list[str]) -> list[Any]:
        """The encoder load and call; runs on the model thread."""
        if self._encoder is None:
            self._encoder = self._encoder_factory()
        return list(self._encoder.encode_queries(texts))

    def _encode(self, question: str) -> str:
        return vector_literal(self._encode_queries([question])[0])

    def translate_question(self, question: str) -> dict[str, Any]:
        rows = self._db.match_terms(question)
        terms = [
            {**_plain(r, TERM_FIELDS), "model": None, "model_revision": None}
            for r in rows
            if r.get("kind") == "term"
        ]
        notes = [r["note"] for r in rows if r.get("kind") == "note" and r.get("note")]
        model: str | None = None
        revision: str | None = None
        if any(n.startswith(UNMATCHED_PREFIX) for n in notes):
            model, revision = self._model_name(), self._model_revision()
            srows = self._db.suggest_terms(self._encode(question), revision)
            exact = {t["descriptor_ui"] for t in terms}
            for r in srows:
                if r.get("kind") == "term":
                    if r["descriptor_ui"] not in exact:
                        exact.add(r["descriptor_ui"])
                        # The basis of a suggestion: model, document-side revision, score,
                        # MeSH release.
                        terms.append(
                            {**_plain(r, TERM_FIELDS), "model": model, "model_revision": revision}
                        )
                elif r.get("note"):
                    notes.append(r["note"])
        for i, t in enumerate(terms, start=1):
            t["n"] = i
        mesh_release = next((t["mesh_release"] for t in terms if t.get("mesh_release")), None)
        cid = confirmation_id(question, mesh_release, terms)
        self._proposals.pop(cid, None)  # a repeat goes to the newest place
        self._proposals[cid] = Proposal(
            question, mesh_release, model, revision, tuple(terms), tuple(notes)
        )
        while len(self._proposals) > MAX_PROPOSALS:
            del self._proposals[next(iter(self._proposals))]
        self._log(
            event="translate",
            question=question,
            confirmation_id=cid,
            terms=[_short(t) for t in terms],
            status="proposed",
            model=model,
            model_revision=revision,
        )
        return {
            "confirmation_id": cid,
            "mesh_release": mesh_release,
            "terms": [dict(t) for t in terms],
            "notes": list(notes),
        }

    # -- find terms ------------------------------------------------------------------

    def find_terms_raw(
        self, text: str, systems: list[str] | None = None
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """The term rows and SQL notes of ``find_terms`` before the conclusive rule: the
        same database calls, independent of the thresholds (used by tune-terms).

        ``systems`` None means all of ``ONTOLOGY_SYSTEMS``; an unknown key or an empty
        list raises ``ValueError`` before any database call, and so does an empty or
        whitespace-only ``text``. The MedCPT query encoder and the vector call run only
        when the exact call gives no term row.

        ``score`` of an exact term is None. ``score`` of a vector term is a cosine, in
        -1 to 1: the database returns ``find_terms_candidates`` candidates, each is
        re-scored as the cosine of the query vector and the better of the vectors of its
        ``label`` and ``matched_text`` (the query encoder on both sides). All candidates
        are returned, best first (ties by system, then element id); ``find_terms`` applies
        the conclusive rule to all of them, then keeps ``find_terms_keep``. The
        raw database score is an inner product of the query encoder and the article
        encoder; it is not returned."""
        if not isinstance(text, str) or not text.strip():
            raise ValueError("text must be a non-empty text")
        if systems is not None:
            if (
                not isinstance(systems, list | tuple)
                or not systems
                or any(s not in ONTOLOGY_SYSTEMS for s in systems)
            ):
                raise ValueError(SYSTEMS_REFUSAL)
            systems = list(systems)
        revision = self._model_revision()
        rows = self._db.find_terms(text, None, revision, systems)
        all_rows = list(rows)
        rescore: list[float] | None = None
        if not any(r.get("kind") == "term" for r in rows):
            settings = self._settings()
            query = self._encode_queries([text])[0]
            rows = self._db.find_terms(
                text, vector_literal(query), revision, systems, limit=settings.find_terms_candidates
            )
            all_rows += rows
            rescore = [float(x) for x in query]
        notes: list[str] = []
        for r in all_rows:
            if r.get("kind") == "note" and r.get("note") and r["note"] not in notes:
                notes.append(r["note"])
        terms = [
            {
                name: (
                    float(r[name]) if name == "score" and r.get(name) is not None else r.get(name)
                )
                for name in ONTO_TERM_FIELDS
            }
            for r in rows
            if r.get("kind") == "term"
        ]
        if rescore is not None and terms:
            terms = self._rescore_terms(rescore, terms)
        return terms, notes

    def _rescore_terms(
        self, query: list[float], terms: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Set each term's ``score`` to the cosine of ``query`` and the better of its label
        and matched text (the query encoder on both sides; a missing text is skipped), and
        sort: score descending, then system, then element id. One encoder call."""
        texts = sorted(
            {
                t[f]
                for t in terms
                for f in ("label", "matched_text")
                if isinstance(t.get(f), str) and t[f].strip()
            }
        )
        vectors = self._encode_queries(texts) if texts else []
        cos = {txt: _cosine(query, vec) for txt, vec in zip(texts, vectors, strict=True)}
        for t in terms:
            found = [cos[t[f]] for f in ("label", "matched_text") if t.get(f) in cos]
            t["score"] = max(found) if found else None
        terms.sort(
            key=lambda t: (
                -(t["score"] if t["score"] is not None else float("-inf")),
                str(t.get("system")),
                str(t.get("element_id")),
            )
        )
        return terms

    def find_terms(self, text: str, systems: list[str] | None = None) -> dict[str, Any]:
        """Ontology elements for ``text``: exact matches first, then the vector matches
        (see ``find_terms_raw``; the ``score`` of a vector term is the cosine of the query
        encoder on both sides, an exact term has none). Conclusive: an exact match exists,
        or the best vector score is at least ``find_terms_min_score`` and leads the best
        score of another element of its own system by at least ``find_terms_min_margin``
        (no other element in that system passes the margin; ``terms_conclusive``). A result
        that fails only on the margin, with a best vector score of at least
        ``find_terms_min_score``, returns the close candidates (the elements of the best
        element's system with a score of at least ``find_terms_min_score``, one row each, at
        most ``find_terms_keep``), ``conclusive`` false, and the note ``close matches:
        "<text>" in <system of the candidates>; choose by the label or say that none fits``. Any
        other result
        that is not conclusive has no terms and the note ``no conclusive match: "<text>" in
        <systems>``. ``n`` is the 1-based rank of a term in ``terms``. The SQL notes pass
        through. No question log line: the text of this call is a term, not a question."""
        terms, notes = self.find_terms_raw(text, systems)
        settings = self._settings()
        conclusive = terms_conclusive(
            terms, settings.find_terms_min_score, settings.find_terms_min_margin
        )
        if not conclusive:
            searched = [s for s in ONTOLOGY_SYSTEMS if systems is None or s in systems]
            close = close_candidates(terms, settings.find_terms_min_score)
            if close:
                notes.append(
                    f'close matches: "{text}" in {close[0]["system"]}; '
                    "choose by the label or say that none fits"
                )
                terms = close[: settings.find_terms_keep]
            else:
                notes.append(f'no conclusive match: "{text}" in {", ".join(searched)}')
                terms = []
        else:
            terms = terms[: settings.find_terms_keep]
        for i, t in enumerate(terms, start=1):
            t["n"] = i
        return {"terms": terms, "notes": notes, "conclusive": conclusive}

    # -- confirm ---------------------------------------------------------------------

    def elicit_request(self, cid: str, capabilities: Any = None, *, check: bool = True) -> Any:
        """The resolver body: an ``Elicit`` marker, or a ``_Skip`` when no prompt can be sent
        (unknown id, a proposal without terms, a client without form elicitation)."""
        proposal = self._proposals.get(cid)
        if proposal is None:
            return _Skip("unknown_confirmation")
        if not proposal.terms:
            return _Skip("nothing_accepted")
        if check:
            elicitation = getattr(capabilities, "elicitation", None)
            if elicitation is None or (elicitation.form is None and elicitation.url is not None):
                return _Skip("no_elicitation")
        return Elicit(_confirm_message(proposal), confirm_schema(proposal.terms))

    async def search_confirmed(
        self,
        confirmation_id: str,
        ctx: Any,
        sources: list[str] | None = None,
        substance_key: int | None = None,
        from_year: int | None = None,
        to_year: int | None = None,
    ) -> dict[str, Any]:
        """TEST SEAM only: the MCP server does not call this. It asks through
        ``ctx.elicit`` directly, then calls ``complete``, as the server's ``Resolve`` path
        does. An exception from the elicitation propagates, as on the server path: no
        confirmation took place, so no confirm line is written."""
        request = self.elicit_request(confirmation_id, check=False)
        if isinstance(request, Elicit):
            outcome: Any = await ctx.elicit(request.message, request.schema)
        else:
            outcome = request
        return self.complete(confirmation_id, outcome, sources, substance_key, from_year, to_year)

    def _current_release(self, accepted: list[dict[str, Any]]) -> str | None:
        """The MeSH release in ``mesh_term`` now. Rule: ``match_terms`` on the name of the
        first accepted descriptor; the ``mesh_release`` of its first term row. No term row
        (the descriptor is gone from the vocabulary) gives None, which counts as stale."""
        rows = self._db.match_terms(accepted[0]["descriptor_name"])
        return next((r.get("mesh_release") for r in rows if r.get("kind") == "term"), None)

    @staticmethod
    def _run_part(via: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
        """One search call. A ``not run:`` or ``partial:`` note drops the call's other rows
        (decision 2a: never partial) and marks the part ``not_run``."""
        plain = [{**_plain(r, ARTICLE_FIELDS), "via": via} for r in rows]
        notes = [r["note"] for r in plain if r.get("kind") == "note" and r.get("note")]
        not_run = any(n.startswith(NOT_RUN_PREFIXES) for n in notes)
        kept = [r for r in plain if r.get("kind") == "note"] if not_run else plain
        return {
            "via": via,
            "status": "not_run" if not_run else "searched",
            "notes": notes,
            "rows": kept,
        }

    def complete(
        self,
        cid: str,
        outcome: Any,
        sources: list[str] | None = None,
        substance_key: int | None = None,
        from_year: int | None = None,
        to_year: int | None = None,
    ) -> dict[str, Any]:
        """Act on the elicitation outcome. Only an ``accept`` with at least one ticked term
        runs a search, and only when the MeSH release of the proposal is still the current
        one (else ``stale_confirmation``); that case also stores the accepted terms for
        ``search_passages``. Every call writes one confirm log line."""
        proposal = self._proposals.get(cid)
        if proposal is None:
            self._log(
                event="confirm",
                question=None,
                confirmation_id=cid,
                terms=[],
                status="unknown_confirmation",
            )
            return {
                "status": "unknown_confirmation",
                "accepted": [],
                "rejected": [],
                "rows": [],
                "provenance": {
                    "confirmation_id": cid,
                    "note": "unknown confirmation_id; call translate_question first",
                },
            }
        data = getattr(outcome, "data", None)
        if isinstance(data, _Skip):  # a resolver's plain outcome arrives wrapped
            outcome = data
        action: str | None = None
        accepted: list[dict[str, Any]] = []
        if isinstance(outcome, _Skip):
            status = outcome.status
        else:
            action = getattr(outcome, "action", None)
            if action == "accept":
                accepted = [
                    t for t in proposal.terms if getattr(data, f"accept_{t['n']}", False) is True
                ]
                status = "searched" if accepted else "nothing_accepted"
            elif action == "decline":
                status = "declined"
            elif action == "cancel":
                status = "cancelled"
            else:
                status = "no_elicitation"
        accepted_n = {t["n"] for t in accepted}
        rejected = [t for t in proposal.terms if t["n"] not in accepted_n]

        confirmed_by = CONFIRMED_BY if action == "accept" else None
        accepted_short = [_short(t) for t in accepted]
        rejected_short = [_short(t) for t in rejected]
        current_release: str | None = None  # set only by the re-check before a search

        def log(
            queries: list[str],
            release_ids: list[str],
            search_notes: list[dict[str, str]],
            error: str | None = None,
        ) -> None:
            self._log(
                event="confirm",
                question=proposal.question,
                confirmation_id=cid,
                terms=[_short(t) for t in proposal.terms],
                status=status if error is None else "error",
                model=proposal.model,
                model_revision=proposal.model_revision,
                elicitation_action=action,
                confirmed_by=confirmed_by,
                accepted=accepted_short,
                rejected=rejected_short,
                queries=queries,
                release_ids=release_ids,
                search_notes=search_notes,
                current_mesh_release=current_release,
                error=error,
            )

        parts: list[dict[str, Any]] = []
        # A later confirmation call on the same id replaces the stored set: only an accept
        # on the current MeSH release stores one; any other outcome drops it.
        self._confirmations.pop(cid, None)
        if status == "searched":
            try:
                current_release = self._current_release(accepted)
                if current_release != proposal.mesh_release:
                    status = "stale_confirmation"
                else:
                    self._confirmations[cid] = Confirmation(
                        proposal.question, proposal.mesh_release, tuple(accepted_short)
                    )
                    uis = [t["descriptor_ui"] for t in accepted]
                    parts.append(
                        self._run_part("search_terms", self._db.search_terms(uis, sources))
                    )
                    if substance_key is not None:
                        for t in accepted:
                            name = t["descriptor_name"]
                            parts.append(
                                self._run_part(
                                    f"literature_by_mesh: {name}",
                                    self._db.literature_by_mesh(
                                        substance_key, name, from_year, to_year
                                    ),
                                )
                            )
            except Exception as exc:
                # The person's acceptance stays on record. Only the type name: the message
                # can hold SQL or parameters.
                log([], [], [], error=type(exc).__name__)
                raise
            if any(p["status"] == "not_run" for p in parts):
                status = "not_run"
        rows = [r for p in parts for r in p["rows"]]
        search_notes = [{"via": p["via"], "note": n} for p in parts for n in p["notes"]]
        queries = [n["note"] for n in search_notes if n["note"].startswith(QUERY_NOTE_PREFIX)]
        # After the drop: only the release ids of rows that are returned.
        release_ids = sorted({r["release_id"] for r in rows if r.get("release_id")})
        log(queries, release_ids, search_notes)
        provenance: dict[str, Any] = {
            "question": proposal.question,
            "confirmation_id": cid,
            "mesh_release": proposal.mesh_release,
            "model": proposal.model,
            "model_revision": proposal.model_revision,
            "proposed": [_short(t) for t in proposal.terms],
            "accepted": accepted_short,
            "rejected": rejected_short,
            "elicitation_action": action,
            "confirmed_by": confirmed_by,
            "queries": queries,
            "release_ids": release_ids,
            "notes": list(proposal.notes),
            "search_notes": search_notes,
            "parts": [{"via": p["via"], "status": p["status"]} for p in parts],
            "sources": sources,
            "substance_key": substance_key,
            "from_year": from_year,
            "to_year": to_year,
            "years_apply_to": YEARS_APPLY_TO,
        }
        if status == "stale_confirmation":
            provenance["current_mesh_release"] = current_release
            provenance["note"] = (
                f"the terms were proposed on MeSH {proposal.mesh_release}; the vocabulary is "
                f"now MeSH {current_release}; call translate_question again"
            )
        return {
            "status": status,
            "accepted": accepted_short,
            "rejected": rejected_short,
            "rows": rows,
            "provenance": provenance,
        }

    # -- passages --------------------------------------------------------------------

    def _get_scorer(self) -> Any:
        with self._scorer_lock:
            if self._scorer is None:
                self._scorer = self._model_pool.submit(self._scorer_factory).result()
            return self._scorer

    def _search_passages_for(
        self,
        descriptor_uis: list[str],
        question: str,
        include_narrower: bool,
        max_articles: int | None,
    ) -> dict[str, Any]:
        """BENCH/TEST SEAM: the passage search without a confirmation and without a log
        line (the bench calls it with its acceptance list). ``search_passages`` calls it
        after its confirmation checks.

        Calls ``episteme_api.search_passages``; a ``not run:`` note gives status
        ``not_run`` and no articles. Else, in each tier (full-text, abstract), the top
        ``rerank_max`` candidates by weighted BM25 (a raw table passage counts with
        ``table_passage_weight``) are scored against ``question`` by the
        cross-encoder (pairs cut to ``rerank_max_tokens`` tokens) and re-ordered by
        ``sigmoid(score) * weight``; the other candidates of the tier follow in weighted
        BM25 order (owner decisions 2026-11-27 and 2026-11-30; ``order_results``). Both
        tiers are scored in one call under one ``rerank_budget_ms``; when a batch would
        start after the deadline, the whole result (both tiers) is in weighted BM25 order
        with the note ``not reranked: budget``,
        never a partial re-rank. The deadline starts after the scorer is loaded and the
        scoring lock is held: the model load of the first call is outside the budget.
        Scoring calls are serialized (concurrent tool calls share the tokenizer, and
        ``torch.set_num_threads`` is process-wide). Returns ``{status, articles,
        provenance, stats}``; ``stats`` (counts and timings) is for the log only, so the
        result itself stays repeatable."""
        limits = self._limits()
        ppa_default, _ = limits["passages_per_article"]
        ma_default, ma_cap = limits["max_articles"]
        notes_extra: list[str] = []
        if max_articles is None:
            max_articles = ma_default
        elif max_articles < 1:
            raise ValueError(f"max_articles must be at least 1, got {max_articles}")
        elif max_articles > ma_cap:
            max_articles = ma_cap
            notes_extra.append(f"capped: max_articles {ma_cap}")
        settings = self._settings()
        rerank_max = settings.rerank_max
        max_tokens = settings.rerank_max_tokens
        budget_ms = settings.rerank_budget_ms
        table_weight = settings.table_passage_weight

        t0 = time.perf_counter()
        envelope = self._db.search_passages(list(descriptor_uis), include_narrower)
        sql_ms = round((time.perf_counter() - t0) * 1000, 1)
        rows = list(envelope.get("rows") or [])
        notes = [str(n) for n in envelope.get("notes") or []]
        sql_prov = dict(envelope.get("provenance") or {})

        not_run = any(n.startswith(NOT_RUN_PREFIXES) for n in notes)
        if not_run:
            rows = []
        unknown = [r for r in rows if r.get("tier") not in TIERS]
        if unknown:
            raise RuntimeError(f"search_passages returned an unknown tier: {unknown[0]['tier']}")
        # The top rerank_max of each tier by weighted BM25 are scored (a raw table
        # passage counts with table_passage_weight; owner decision 2026-11-30).
        top: list[int] = []
        for tier in TIERS:
            idx = sorted(
                (i for i, r in enumerate(rows) if r["tier"] == tier),
                key=lambda i: bm25_key(rows[i], table_weight),
            )
            top.extend(idx[:rerank_max])

        scores: list[float | None] | None = None
        question_truncated = False
        rerank_ms = 0.0
        if top:
            scorer = self._get_scorer()  # a first-call load is outside the budget
            with self._score_lock:
                t1 = time.perf_counter()
                deadline = self._clock() + budget_ms / 1000.0
                texts = [rows[i]["text"] for i in top]
                top_scores = self._model_pool.submit(
                    scorer.score_batches, question, texts, deadline, clock=self._clock
                ).result()
                rerank_ms = round((time.perf_counter() - t1) * 1000, 1)
            if top_scores is None:
                notes_extra.append("not reranked: budget")
            elif len(top_scores[0]) != len(top):
                raise RuntimeError(f"cross-encoder gave {len(top_scores[0])} scores for {len(top)}")
            else:
                scores = [None] * len(rows)
                question_truncated = top_scores[1]
                for i, sc in zip(top, top_scores[0], strict=True):
                    scores[i] = sc
        articles = order_results(
            rows,
            scores,
            passages_per_article=ppa_default,
            max_articles=max_articles,
            table_weight=table_weight,
        )
        if self._scorer is not None:
            rerank_model, rerank_revision = self._scorer.model, self._scorer.revision
        else:
            rerank_model, rerank_revision = config.MEDCPT_CROSS_MODEL, config.MEDCPT_CROSS_REVISION
        provenance: dict[str, Any] = {
            **sql_prov,
            "settings": {
                **dict(sql_prov.get("settings") or {}),
                "include_narrower": include_narrower,
                "rerank_max": rerank_max,
                "rerank_max_tokens": max_tokens,
                "rerank_question_max_tokens": settings.rerank_question_max_tokens,
                "rerank_budget_ms": budget_ms,
                "passages_per_article": ppa_default,
                "max_articles": max_articles,
                "table_passage_weight": table_weight,
            },
            "reranked": scores is not None,
            "reranked_top": rerank_max,
            "rerank_max_tokens": max_tokens,
            "question_truncated": question_truncated,
            "rerank_model": rerank_model,
            "rerank_revision": rerank_revision,
            "notes": notes + notes_extra,
        }
        return {
            "status": "not_run" if not_run else "searched",
            "articles": articles,
            "provenance": provenance,
            "stats": {
                "counts": {
                    "candidates": len(rows),
                    "scored": len(top) if scores is not None else 0,
                    "articles": len(articles),
                },
                "timings_ms": {"sql": sql_ms, "rerank": rerank_ms},
            },
        }

    def search_passages(
        self,
        confirmation_id: str,
        include_narrower: bool = False,
        max_articles: int | None = None,
    ) -> dict[str, Any]:
        """Passages for the terms the person accepted for ``confirmation_id`` (no new
        confirmation). Status ``not_confirmed`` (no accepted set in this process: never
        confirmed, or the server restarted; no database call), ``stale_confirmation`` (the
        MeSH release changed), ``not_run`` (the SQL time budget ran out) or ``searched``.
        Every call writes one log line (event ``search``, via ``search_passages``)."""
        cid = confirmation_id
        conf = self._confirmations.get(cid)

        def log(
            status: str,
            *,
            current_release: str | None = None,
            result: dict[str, Any] | None = None,
            error: str | None = None,
        ) -> None:
            prov = (result or {}).get("provenance") or {}
            stats = (result or {}).get("stats") or {}
            notes = prov.get("notes") or []
            extra: dict[str, Any] = {
                "via": "search_passages",
                "include_narrower": include_narrower,
                "max_articles": (prov.get("settings") or {}).get("max_articles", max_articles),
                "reranked": prov.get("reranked"),
                "counts": stats.get("counts"),
                "timings_ms": stats.get("timings_ms"),
            }
            self._log(
                event="search",
                question=conf.question if conf else None,
                confirmation_id=cid,
                terms=list(conf.accepted) if conf else [],
                status=status if error is None else "error",
                model=prov.get("rerank_model"),
                model_revision=prov.get("rerank_revision"),
                accepted=list(conf.accepted) if conf else [],
                queries=[n for n in notes if n.startswith(QUERY_NOTE_PREFIX)],
                release_ids=sorted({str(v) for v in (prov.get("releases") or {}).values() if v}),
                search_notes=[{"via": "search_passages", "note": n} for n in notes],
                current_mesh_release=current_release,
                error=error,
                extra=extra,
            )

        base: dict[str, Any] = {"confirmation_id": cid}
        if conf is None:
            log("not_confirmed")
            return {
                "status": "not_confirmed",
                "articles": [],
                "provenance": {
                    **base,
                    "note": "no accepted terms for this confirmation_id in this server "
                    "process; call search_confirmed first (again after a restart)",
                },
            }
        base.update(
            question=conf.question,
            mesh_release=conf.mesh_release,
            accepted=[dict(t) for t in conf.accepted],
        )
        current_release: str | None = None
        try:
            current_release = self._current_release(list(conf.accepted))
            if current_release != conf.mesh_release:
                log("stale_confirmation", current_release=current_release)
                return {
                    "status": "stale_confirmation",
                    "articles": [],
                    "provenance": {
                        **base,
                        "current_mesh_release": current_release,
                        "note": f"the terms were confirmed on MeSH {conf.mesh_release}; the "
                        f"vocabulary is now MeSH {current_release}; call translate_question "
                        "again",
                    },
                }
            result = self._search_passages_for(
                [t["descriptor_ui"] for t in conf.accepted],
                conf.question,
                include_narrower,
                max_articles,
            )
        except Exception as exc:
            # Only the type name: the message can hold SQL or parameters.
            log("error", current_release=current_release, error=type(exc).__name__)
            raise
        log(result["status"], current_release=current_release, result=result)
        return {
            "status": result["status"],
            "articles": result["articles"],
            "provenance": {**base, **result["provenance"]},
        }

    # -- log -------------------------------------------------------------------------

    def _log(
        self,
        *,
        event: str,
        question: str | None,
        confirmation_id: str,
        terms: list[dict[str, Any]],
        status: str | None = None,
        model: str | None = None,
        model_revision: str | None = None,
        elicitation_action: str | None = None,
        confirmed_by: str | None = None,
        accepted: list[dict[str, Any]] | None = None,
        rejected: list[dict[str, Any]] | None = None,
        queries: list[str] | None = None,
        release_ids: list[str] | None = None,
        search_notes: list[dict[str, str]] | None = None,
        current_mesh_release: str | None = None,
        error: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        if self._log_dir is None:
            return  # no question log
        ts = self._now().astimezone(UTC)
        record = {
            "event": event,
            "ts": ts.isoformat(),
            "question": question,
            "confirmation_id": confirmation_id,
            "status": status,
            "terms": terms,
            "model": model,
            "model_revision": model_revision,
            "elicitation_action": elicitation_action,
            "confirmed_by": confirmed_by,
            "accepted": accepted or [],
            "rejected": rejected or [],
            "queries": queries or [],
            "release_ids": release_ids or [],
            "search_notes": search_notes or [],
            "current_mesh_release": current_mesh_release,
        }
        if error is not None:
            record["error"] = error
        if extra:
            # Added only when given: translate and confirm lines keep their exact keys.
            record.update(extra)
        self._log_dir.mkdir(parents=True, exist_ok=True)
        path = self._log_dir / f"question-{ts:%Y-%m-%d}.jsonl"
        with path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")


def build_server(service: QuestionService) -> MCPServer:
    server = MCPServer(
        "episteme-question",
        instructions=(
            "Translate a reviewer's question to MeSH terms with translate_question, then call "
            "search_confirmed with the confirmation_id. The person, not the agent, accepts "
            "the terms in a form; only accepted terms are searched. After search_confirmed, "
            "call search_passages with the same confirmation_id for the passages that match "
            "the accepted terms, re-ranked against the question."
        ),
    )

    def ask_person(confirmation_id: str, ctx: Context) -> Any:
        return service.elicit_request(confirmation_id, ctx.client_capabilities)

    @server.tool()
    async def translate_question(question: str) -> dict[str, Any]:
        """Propose MeSH descriptors for a question: exact matches first, then MedCPT
        suggestions (only when words stay unmatched). Returns a confirmation_id."""
        return await anyio.to_thread.run_sync(service.translate_question, question)

    @server.tool()
    async def find_terms(text: str, systems: list[str] | None = None) -> dict[str, Any]:
        """Find ontology terms for a text. systems: some of mesh, mondo, hpo, go, reactome
        (default all). Exact matches first, then MedCPT matches; the score of a MedCPT match
        is a cosine (-1 to 1; an exact match has none). conclusive is false when no exact
        match exists and the best vector match is too weak (no terms; note "no conclusive
        match") or too close to another element (the close candidates are the terms; note
        "close matches": choose by the label, or say that none fits)."""
        try:
            return await anyio.to_thread.run_sync(service.find_terms, text, systems)
        except ValueError as exc:
            return {"terms": [], "notes": [str(exc)], "conclusive": False}

    @server.tool()
    async def search_confirmed(
        confirmation_id: str,
        confirmation: Annotated[ElicitationResult[BaseModel], Resolve(ask_person)],
        sources: list[str] | None = None,
        substance_key: int | None = None,
        from_year: int | None = None,
        to_year: int | None = None,
    ) -> dict[str, Any]:
        """Ask the person to accept proposed terms, then search with the accepted terms
        only. sources applies to search_terms. substance_key, from_year and to_year apply
        to literature_by_mesh only (one call per accepted descriptor); search_terms has no
        year filter. status: searched, not_run (a search call did not finish: its rows are
        dropped, its notes are in provenance.search_notes), declined, cancelled,
        no_elicitation, unknown_confirmation, nothing_accepted or stale_confirmation (the
        MeSH release changed since translate_question)."""
        return await anyio.to_thread.run_sync(
            lambda: service.complete(
                confirmation_id, confirmation, sources, substance_key, from_year, to_year
            )
        )

    @server.tool()
    async def search_passages(
        confirmation_id: str,
        include_narrower: bool = False,
        max_articles: int | None = None,
    ) -> dict[str, Any]:
        """Passages for the terms the person accepted in search_confirmed (same
        confirmation_id; no new confirmation). BM25 candidates, re-ranked against the
        question by the MedCPT cross-encoder; full-text articles first, then abstracts.
        include_narrower adds the narrower MeSH descriptors. status: searched,
        not_confirmed (call search_confirmed first), stale_confirmation (the MeSH release
        changed) or not_run (the time budget ran out; see provenance.notes). Each article
        has read_more: episteme_api.article_passages(article_id) gives the whole article
        in reading order."""
        return await anyio.to_thread.run_sync(
            lambda: service.search_passages(confirmation_id, include_narrower, max_articles)
        )

    return server


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args:
        print("usage: python -m episteme.reference.question_mcp", file=sys.stderr)
        return 2
    logging.basicConfig(stream=sys.stderr, level=logging.INFO)
    settings = config.get_settings()
    try:
        conninfo = reader_conninfo(settings)
    except config.ConfigError as exc:
        print(f"question_mcp: {exc}", file=sys.stderr)
        return 2
    db = ReaderDB(conninfo, settings.passage_statement_timeout_s)
    service = QuestionService(db, settings.question_log_dir or settings.data_root / "_question_log")
    try:
        build_server(service).run("stdio")
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
