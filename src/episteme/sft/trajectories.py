"""Trajectory capture (``tool_use``): teacher runs through the QA harness, kept as records.

Each ``ToolQuestion`` runs through ``run_question`` in ``verify`` mode with ``capture``
on, the teacher as the agent model. A run that passes every rule gives two training
records (``to_training_record`` shape): the ``plan`` step and the ``answer`` step, with
the same ``lineage.row``. Their ``tools`` lists are rendered with ``RENDER_MODEL``, the
profile of every other training record.

The question id is ``tq-`` and the first 16 hex digits of the sha256 of the question's
kind, seed and text: ``ToolQuestion`` holds no id, and assembly splits by this id.

Rejection reasons, in the order they are checked:

- ``too_close``: the question names a verification-set substance, or a descriptor UI of
  a verification entry of its kind (``too_close``). No request is sent.
- ``status_limit``, ``over_context``, ``status_error``: the run ended at a limit, with a
  model request over the context size, or with an error.
- ``plan_too_big``: the plan names more than ``max_plan_tools`` tools in all (round 2:
  3; the tuned models of round 1 named too many).
- ``tool_use_mismatch`` (round 2 question kinds): a ``model_only``
  run planned or called a tool (a ``no_answer_model`` run may look up); a ``both``,
  ``db_only`` or ``no_answer_db`` run called none.
- ``no_answer_status``: a ``no_answer_model`` or ``no_answer_db`` run did not give
  ``no_supported_answer``.
  Background is allowed there (``finalize`` removes an id, a code, a quote of 4 words or more
  or a tool value from it, not a plain number); the run still needs
  a model gap (``no_supported_answer_without_gap``).
- ``checker_text_in_gap`` (round 3): a gap of the last answer, kept or removed, holds
  checker text (``answer.has_checker_text``); the record would teach the model to copy
  the checker.
- ``statements_removed``: ``finalize`` removed statements and none is left.
- ``gaps_missing``: ``finalize`` added a tool gap note the model left out (``gaps_added``
  without ``REMOVED_GAP``). The captured answer holds the model's answer without it, so it
  would teach the omission.
- ``licence``: checked on the kept statements and on every evidence item the tools
  returned (the tool replies are in the training messages). An article or passage item
  (from a literature tool, or with an article source such as ``pmc`` or ``pubmed``) is
  licensed per row: its provenance ``license`` must map to ``commercial`` by
  ``subset_from_license``, or mark no rights (missing, empty or ``unknown``: owner
  decision 2026-12-18; ``lineage.licenses`` keeps ``None`` and ``unknown`` so these runs
  can be found). Any other marked licence fails. Any other item keeps the
  lookup rule: its source must be ``commercial`` in ``config.LOOKUP_SOURCE_SUBSETS``
  (``pending`` included in the refusal), and a missing source fails. MeSH term items
  of ``translate_question`` carry no source and are not checked. A ``find_terms`` item
  (evidence id ``term:<element_id>``) is licensed per system: its provenance ``system``
  must be in ``config.TERM_LICENCE_SUBSETS`` and the subset in the parentheses of its
  ``licence`` (``CC BY (commercial)``) must be one of the system's accepted subsets (HPO
  accepts ``open_metadata`` too: owner 2026-12-21). A missing licence fails.
- ``no_supported_answer_without_gap``: status ``no_supported_answer`` and no gap of the
  model's own (``FinalAnswer.model_gaps``). Exception: a ``model_only`` run that called no
  tool and kept background items (a model-only answer; ``finalize`` already removed any
  background item with an id or code it could not check).
- ``answer_mismatch``: the last assistant turn of the ``answer`` step does not hold
  exactly one ``final_result`` call, or its items are not the items ``finalize`` checked
  (see Checked answer). A capture bug or an odd teacher turn, not answer quality.

Checked answer: when ``finalize`` removed statements, gaps or background items (this
includes a run whose last allowed attempt still failed the checks), the arguments of the
``final_result`` call of the last assistant turn of the ``answer`` step are rewritten to
the checked answer: the removed items go, ``status`` is the status of ``finalize``, and
the other items keep the model's own text and cites (compact JSON, as the teacher writes
it). The status is also rewritten when only it differs. ``finalize`` does not add its
``REMOVED_GAP`` note here: the record teaches the answer without the failing statements,
not the note about them (a note the model wrote itself stays). Every kept run is
checked: the kept items must be exactly the items of ``finalize``, else
``answer_mismatch``. ``lineage.trimmed`` counts the removed items (absent when nothing
was removed); the manifest counts ``kept_trimmed``.

Ledger and restart (as ``generate_batch``): ``requests.jsonl`` and ``examples.jsonl``
are append-only. After each run a ``paid`` line with the question id and its input and
output tokens is written and forced to disk; then both records of a kept run in one
write; then the ``outcome`` line. A re-run skips every question id with a ``paid`` line;
the tokens and runs in the ledger count against the budget of the re-run.

Model: ``model_factory`` builds the teacher model; it is called once per run. The
harness drives each run in its own event loop (``asyncio.run``), and the HTTP client of
a model is bound to the loop of its first request, so a model used for a second run
fails with "Event loop is closed" (as ``verify``, one model per question).

Budget: before a run, the capture stops (``stopped = "budget"``) when the tokens used
(earlier runs included) plus the mean tokens of the runs so far would pass
``budget_tokens``. The first run of an empty ledger always goes.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from episteme.config import (
    DEFAULT_CAPTURE_MAX_PLAN_TOOLS,
    LOOKUP_SOURCE_SUBSETS,
    TERM_LICENCE_SUBSETS,
)
from episteme.data.article_schema import subset_from_license
from episteme.harness.qa.answer import _DESCRIPTOR_UI, REMOVED_GAP, FinalAnswer, has_checker_text
from episteme.harness.qa.capture import OUTPUT_TOOL, harness_tool_schemas
from episteme.harness.qa.evidence import EvidenceStore
from episteme.harness.qa.run import RunResult, ToolsFactory, run_question
from episteme.reference.lookups import APPROVAL_DATASETS
from episteme.sft.batch import (
    LEDGER_NAME,
    _append,
    _check_kind,
    _jsonl_records,
    _keep_old_manifest,
    _lookup_reason,
    lookup_sources,
)
from episteme.sft.examples import ToolQuestion
from episteme.sft.manifest import write_manifest
from episteme.sft.render import RENDER_MODEL, prompt_digest

log = logging.getLogger(__name__)

KIND = "tool_use"
STEPS: tuple[str, ...] = ("plan", "answer")
# Order of the reasons in the manifest (the order they are checked).
REJECT_REASONS: tuple[str, ...] = (
    "too_close",
    "status_limit",
    "over_context",
    "status_error",
    "plan_too_big",
    "tool_use_mismatch",
    "no_answer_status",
    "checker_text_in_gap",
    "statements_removed",
    "gaps_missing",
    "licence",
    "no_supported_answer_without_gap",
    "answer_mismatch",
)


# -- seeds ---------------------------------------------------------------------------------
def verification_substances(verification: list[dict]) -> set[str]:
    """The ``substance`` names of the verification set, lower case."""
    return {
        e["substance"].strip().lower()
        for e in verification
        if isinstance(e.get("substance"), str) and e["substance"].strip()
    }


_SEED_SQL = """
SELECT s.preferred_name
  FROM (SELECT %s::text AS seed) p, episteme.substance s
 WHERE s.preferred_name IS NOT NULL
   AND btrim(s.preferred_name) <> ''
   AND EXISTS (SELECT 1 FROM episteme.label_substance l WHERE l.unii = s.unii)
   AND EXISTS (
         SELECT 1
           FROM episteme_api_internal.substance_family(s.substance_key) f
           JOIN episteme.reg_record rr
             ON rr.substance_names && ARRAY(
                  SELECT btrim(regexp_replace(episteme_api_internal.norm_name(f.preferred_name),
                                              '\\s+', ' ', 'g'))
                  UNION ALL
                  SELECT x.id_value
                    FROM episteme.substance_xref x
                   WHERE x.substance_key = f.substance_key AND x.id_type = 'name')
           JOIN episteme.reg_release rl
             ON rl.dataset = rr.dataset AND rl.release_id = rr.release_id
          WHERE rl.is_latest
            AND rr.dataset = ANY(%s))
 GROUP BY s.preferred_name, p.seed
 ORDER BY md5(s.preferred_name || p.seed), s.preferred_name
"""
# Rows fetched per round trip while the seed names are filtered.
_SEED_FETCH = 1000


def names_substance(name: str, excluded: set[str]) -> bool:
    """True when ``name`` holds one of ``excluded`` as a whole word or phrase,
    case-insensitive ("Metformin Hydrochloride" holds "metformin")."""
    return any(
        re.search(rf"(?<!\w){re.escape(x)}(?!\w)", name, re.IGNORECASE) for x in excluded if x
    )


def _seed_id(prefix: str, topic: str) -> str:
    return f"{prefix}-" + hashlib.sha256(topic.encode("utf-8")).hexdigest()[:16]


def tool_question_seeds(
    db: Any, n_drug: int, n_lit_topics: list[str], exclude_substances: set[str], seed: int
) -> list[dict]:
    """Seed rows ``{id, kind, topic}`` for the ``tool_question`` batch.

    Drug rows: ``n_drug`` distinct ``episteme.substance.preferred_name`` of substances with
    a row in ``episteme.label_substance`` (joined on ``unii``) and at least one record in
    the latest release of an approval dataset (``APPROVAL_DATASETS``; ``episteme.reg_record``
    whose ``substance_names`` hold one of the names as ``reg_lookup`` matches them: the
    normalised preferred names of the substance family and its xref names), so that most
    drug_fact questions have a findable answer. Ordered by
    ``md5(preferred_name || seed)``. A name that holds a name of ``exclude_substances`` as
    a whole word (case-insensitive, ``names_substance``) is skipped; the filter runs in
    Python on the ordered rows, so the ``n_drug`` rows are the first that pass.
    Literature rows: the caller's topics (titles of the Stage A slice), in order, each
    once. ``db`` is a psycopg connection."""
    rows: list[dict] = []
    if n_drug > 0:
        excluded = {s.strip().lower() for s in exclude_substances if s and s.strip()}
        names: list[str] = []
        with db.cursor() as cur:
            cur.execute(_SEED_SQL, (str(seed), list(APPROVAL_DATASETS)))
            while len(names) < n_drug and (batch := cur.fetchmany(_SEED_FETCH)):
                for (name,) in batch:
                    if not names_substance(name, excluded):
                        names.append(name)
                        if len(names) == n_drug:
                            break
        if len(names) < n_drug:
            raise ValueError(f"{len(names)} drug seeds, {n_drug} needed")
        rows += [{"id": _seed_id("drug", n), "kind": "drug_fact", "topic": n} for n in names]
    seen: set[str] = set()
    for topic in n_lit_topics:
        t = (topic or "").strip()
        if t and t not in seen:
            seen.add(t)
            rows.append({"id": _seed_id("lit", t), "kind": "literature", "topic": t})
    return rows


# Round 2 ontology questions: terms of ``onto_term`` (hpo, mondo, go, reactome) and
# ``mesh_term``. Both tables hold one release per system (the loaders replace a system),
# so every row is current; ``onto_term`` rows flagged obsolete are skipped.
_ONTO_SEED_SQL = """
SELECT t.element_id, t.label
  FROM episteme.onto_term t
 WHERE t.system = %s
   AND NOT t.is_obsolete
   AND t.label IS NOT NULL
   AND btrim(t.label) <> ''
 GROUP BY t.element_id, t.label
 ORDER BY md5(t.element_id || %s::text), t.element_id
"""
_MESH_SEED_SQL = """
SELECT m.descriptor_ui, m.term
  FROM episteme.mesh_term m
 WHERE m.is_preferred
   AND m.term_kind = 'name'
   AND btrim(m.term) <> ''
   AND m.mesh_release = (SELECT max(mesh_release) FROM episteme.mesh_term)
 GROUP BY m.descriptor_ui, m.term
 ORDER BY md5(m.descriptor_ui || %s::text), m.descriptor_ui
"""
# The question kinds of round 2 that call tools; the seed kinds are cycled over these.
ONTO_TOOL_KINDS: tuple[str, ...] = ("both", "db_only", "no_answer_db")
# Kinds whose run must call no tool, and kinds whose run must call one.
NO_TOOL_KINDS = frozenset({"model_only"})
TOOL_KINDS = frozenset(ONTO_TOOL_KINDS)
# Kinds whose run must end ``no_supported_answer`` (round 3: a made-up concept too).
NO_ANSWER_KINDS = frozenset({"no_answer_model", "no_answer_db"})


def verification_elements(verification: list[dict]) -> set[str]:
    """The ``expected_elements`` and ``fallback_elements`` ids of the verification set
    (round 2 entries), upper case: training must hold none of them."""
    return {
        str(x).strip().upper()
        for e in verification
        for key in ("expected_elements", "fallback_elements")
        for x in (e.get(key) or [])
        if str(x).strip()
    }


def verification_find_texts(verification: list[dict]) -> set[str]:
    """The ``find_text`` phrases of the verification set (round 2 entries), lower case."""
    return {
        e["find_text"].strip().lower()
        for e in verification
        if isinstance(e.get("find_text"), str) and e["find_text"].strip()
    }


def onto_question_seeds(
    db: Any,
    per_system: dict[str, int],
    verification: list[dict],
    seed: int | str,
    kinds: tuple[str, ...] = ONTO_TOOL_KINDS,
) -> list[dict]:
    """Seed rows ``{id, kind, topic, system, element_id}`` for the ontology
    ``tool_question`` batch (round 2).

    For each system of ``per_system`` (``hpo``, ``mondo``, ``go``, ``reactome`` from
    ``episteme.onto_term``; ``mesh`` from ``episteme.mesh_term``, preferred names of the
    current release) the first ``per_system[system]`` current, non-obsolete terms by
    ``md5(element_id || seed)`` that pass the closeness filter: the element id is not an
    ``expected_elements`` id of ``verification`` and the label holds no ``find_text`` of
    it as a whole word. The filter runs in Python on the ordered rows; the count of seeds
    it dropped, per system and reason, is logged (warning level, so it reaches stderr).
    ``kinds`` are
    cycled over the rows of a system in order, so each kind gets a near equal share.
    ``db`` is a psycopg connection."""
    elements = verification_elements(verification)
    texts = verification_find_texts(verification)
    unknown = sorted(set(per_system) - set(TERM_LICENCE_SUBSETS))
    if unknown:
        raise ValueError(f"unknown ontology systems {unknown}")
    if not kinds:
        raise ValueError("kinds is empty")
    rows: list[dict] = []
    for system in sorted(per_system):
        want = int(per_system[system])
        if want <= 0:
            continue
        sql, params = (
            (_MESH_SEED_SQL, (str(seed),))
            if system == "mesh"
            else (_ONTO_SEED_SQL, (system, str(seed)))
        )
        picked: list[tuple[str, str]] = []
        by_element = by_text = 0
        with db.cursor() as cur:
            cur.execute(sql, params)
            while len(picked) < want and (batch := cur.fetchmany(_SEED_FETCH)):
                for element_id, label in batch:
                    if str(element_id).upper() in elements:
                        by_element += 1
                        continue
                    if names_substance(label, texts):
                        by_text += 1
                        continue
                    picked.append((element_id, label))
                    if len(picked) == want:
                        break
        log.warning(
            "onto seeds %s: %d by find_text and %d by expected element filtered (%d kept)",
            system,
            by_text,
            by_element,
            len(picked),
        )
        for i, (element_id, label) in enumerate(picked):
            kind = kinds[i % len(kinds)]
            rows.append(
                {
                    "id": _seed_id("onto", f"{system}|{element_id}|{kind}"),
                    "kind": kind,
                    "topic": label,
                    "system": system,
                    "element_id": element_id,
                }
            )
    return rows


def split_counts(total: int, weights: dict[str, int]) -> dict[str, int]:
    """``total`` split over the keys of ``weights`` in proportion to them (largest
    remainder; the parts sum to ``total``). A zero weight gets 0."""
    if (
        total < 0
        or not weights
        or any(w < 0 for w in weights.values())
        or not any(weights.values())
    ):
        raise ValueError("split_counts needs a total of 0 or more and positive weights")
    whole = sum(weights.values())
    exact = {k: total * w / whole for k, w in weights.items()}
    out = {k: int(v) for k, v in exact.items()}
    for k in sorted(exact, key=lambda k: (exact[k] - out[k], k), reverse=True)[
        : total - sum(out.values())
    ]:
        out[k] += 1
    return out


def onto_seed_rows_for_counts(
    db: Any,
    kind_counts: dict[str, int],
    system_weights: dict[str, int],
    verification: list[dict],
    seed: int,
) -> list[dict]:
    """Ontology seed rows with ``kind_counts[kind]`` rows of each kind (``both``,
    ``db_only``, ``no_answer_db``, ``model_only``), each count split over the systems by
    ``system_weights`` and drawn with its own seed salt (``<seed>:<kind>``)."""
    rows: list[dict] = []
    for kind in sorted(kind_counts):
        count = int(kind_counts[kind])
        if count <= 0:
            continue
        per_system = split_counts(count, system_weights)
        rows += onto_question_seeds(db, per_system, verification, f"{seed}:{kind}", kinds=(kind,))
    return rows


# -- closeness to the verification set -----------------------------------------------------
DEFAULT_VERIFICATION_R1 = (
    Path(__file__).resolve().parents[3] / "tests/reference/data/qa_verification.json"
)
DEFAULT_VERIFICATION_R2 = (
    Path(__file__).resolve().parents[3] / "tests/reference/data/qa_verification_r2.json"
)


def load_verification(round_: str | int = 2, path: Path | str | None = None) -> list[dict]:
    """The verification entries the closeness check compares against: ``path`` when
    given, else the set of the round (``2``: ``qa_verification_r2.json``; ``1``:
    ``qa_verification.json``). The file is a JSON list of entries."""
    if path is None:
        which = str(round_)
        if which not in ("1", "2"):
            raise ValueError(f"round must be 1 or 2, not {round_!r}")
        path = DEFAULT_VERIFICATION_R2 if which == "2" else DEFAULT_VERIFICATION_R1
    data = json.loads(Path(path).read_text("utf-8"))
    if not isinstance(data, list) or not all(isinstance(e, dict) for e in data):
        raise ValueError(f"{path}: expected a JSON list of entries")
    return data


def _squash(text: str) -> str:
    return " ".join(re.sub(r"[^\w]+", " ", text.lower()).split())


def too_close(question: ToolQuestion, verification: list[dict]) -> bool:
    """True when the question names a verification-set ``substance`` (case-insensitive
    word match, any kind), or holds a descriptor UI (``_DESCRIPTOR_UI``) that is in the
    ``expected_terms`` of a verification entry of the same kind. Round 2 entries add:
    the question holds an ``expected_elements`` id or a ``find_text`` phrase of an entry
    (whole word, case-insensitive), or equals the entry's question (punctuation and case
    ignored)."""
    text = question.question
    if names_substance(text, verification_substances(verification)):
        return True
    if names_substance(text, verification_elements(verification)):
        return True
    if names_substance(text, verification_find_texts(verification)):
        return True
    squashed = _squash(text)
    if squashed and any(
        isinstance(e.get("question"), str) and _squash(e["question"]) == squashed
        for e in verification
    ):
        return True
    uis = set(_DESCRIPTOR_UI.findall(text))
    if not uis:
        return False
    return any(
        e.get("kind") == question.kind and uis & set(e.get("expected_terms") or [])
        for e in verification
    )


def question_id(question: ToolQuestion) -> str:
    """The stable id of ``question``: ``tq-`` and 16 hex digits of a sha256."""
    key = "\x1f".join((question.kind, question.seed, question.question))
    return "tq-" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


# -- one run -------------------------------------------------------------------------------
# Tools whose evidence is articles or passages, and the article sources: licensed per
# row by the provenance ``license``, not per source.
LITERATURE_TOOLS = frozenset({"search_passages", "literature_by_terms", "literature_by_substance"})
ARTICLE_SOURCES = frozenset({"pmc", "pubmed", "openalex", "bookshelf"})


# Article licences that mark no rights: accepted with ``commercial`` (owner 2026-12-18).
UNKNOWN_LICENCES = frozenset({"unknown"})


def _licence_allowed(lic: Any) -> bool:
    """True for an article licence that maps to ``commercial``, and for one that marks no
    rights: missing, empty or ``unknown`` (owner 2026-12-18). Every other marked licence
    (``CC BY-NC``, ``text_mining``, ``NLM`` and so on) is refused."""
    if lic is None:
        return True
    if not isinstance(lic, str):
        return False
    text = lic.strip()
    if not text or text.lower() in UNKNOWN_LICENCES:
        return True
    return subset_from_license(text) == "commercial"


_TERM_SUBSET = re.compile(r"\(([A-Za-z_]+)\)\s*$")


def _term_allowed(system: Any, lic: Any) -> bool:
    """True when ``system`` is an ontology system of ``TERM_LICENCE_SUBSETS`` and the
    subset in the parentheses of ``lic`` is one of its accepted subsets. A missing or
    unreadable licence fails."""
    accepted = TERM_LICENCE_SUBSETS.get(system) if isinstance(system, str) else None
    if accepted is None or not isinstance(lic, str):
        return False
    m = _TERM_SUBSET.search(lic)
    return m is not None and m.group(1) in accepted


def _is_term_item(tool: str | None, prov: dict) -> bool:
    """A ``find_terms`` item: its tool, or a provenance with ``system`` and ``licence``
    and no ``source`` (MeSH items of ``translate_question`` have none of these)."""
    return tool == "find_terms" or (
        "system" in prov and "licence" in prov and not prov.get("source")
    )


@dataclass
class _Licence:
    """The provenance of a run, split by licence rule."""

    lookup_row: dict  # reference lookups, as a ``tool_results`` row for ``lookup_sources``
    article_licenses: list[Any]  # the ``license`` of each article or passage item
    article_sources: set[str]  # the sources of the article and passage items
    # ``(system, licence)`` of each ``find_terms`` item
    term_items: list[tuple[Any, Any]] = field(default_factory=list)

    def sources(self) -> list[str]:
        """Every provenance source: the lookups' and the articles', and the ontology
        systems of the term items."""
        found = {str(s) for s in lookup_sources(self.lookup_row)} | self.article_sources
        found |= {str(system) for system, _ in self.term_items if system}
        return sorted(found)

    def refusal(self, lookup_subsets: dict[str, str]) -> str | None:
        bad = sorted({str(lic) for lic in self.article_licenses if not _licence_allowed(lic)})
        if bad:
            return f"article licences not commercial: {bad}"
        bad_terms = sorted(
            {
                f"{system}: {lic}"
                for system, lic in self.term_items
                if not _term_allowed(system, lic)
            }
        )
        if bad_terms:
            return f"term licences not accepted: {bad_terms}"
        if lookup_sources(self.lookup_row):
            refusal = _lookup_reason(self.lookup_row, lookup_subsets)
            if refusal is not None:
                return refusal[1]
        return None


def _licence_of(result: RunResult, store: EvidenceStore | None) -> _Licence:
    """The provenance of the kept statements and of every evidence item the tools
    returned. Article and passage items (a literature tool, or an article source) go by
    their ``license``; other items by their source. MeSH term items carry neither."""
    items: list[tuple[str | None, Any]] = []
    if result.final is not None:
        for statement in result.final.statements:
            tools = [e.get("tool") for e in statement.get("evidence") or []]
            for i, prov in enumerate(statement.get("provenance") or []):
                items.append((tools[i] if i < len(tools) else None, prov))
    if store is not None:
        for eid in sorted(store.ids()):
            e = store.get(eid)
            if e is None or (e.kind == "term" and e.source_tool != "find_terms"):
                continue  # MeSH terms of translate_question carry no source
            items.append((e.source_tool, e.provenance))
    claims: list[dict] = []
    licenses: list[Any] = []
    article_sources: set[str] = set()
    terms: list[tuple[Any, Any]] = []
    for tool, prov in items:
        prov = prov if isinstance(prov, dict) else {}
        if _is_term_item(tool, prov):
            terms.append((prov.get("system"), prov.get("licence")))
        elif tool in LITERATURE_TOOLS or prov.get("source") in ARTICLE_SOURCES:
            licenses.append(prov.get("license"))
            if prov.get("source"):
                article_sources.add(str(prov["source"]))
        else:
            # No source key gives None, which no subset holds: the check fails closed.
            claims.append({"provenance": {"source": prov.get("source")}})
    return _Licence({"tool_results": [{"claims": claims}]}, licenses, article_sources, terms)


def plan_tools(result: RunResult) -> list[str] | None:
    """The tools the plan of the run names, in all sub-questions; None when the trace has
    no plan."""
    events = result.trace.events("plan")
    if not events:
        return None
    subs = (events[-1].get("plan") or {}).get("subquestions") or []
    return [str(t) for sub in subs for t in sub.get("tools") or []]


def called_tools(messages: list[dict]) -> list[str]:
    """The names of the tools the ``answer`` step called (``final_result`` excluded)."""
    return [
        c["function"]["name"]
        for m in messages
        if m.get("role") == "assistant"
        for c in m.get("tool_calls") or []
        if c["function"]["name"] != OUTPUT_TOOL
    ]


def _reject_reason(
    result: RunResult,
    licence: _Licence,
    lookup_subsets: dict[str, str],
    *,
    question_kind: str = "",
    max_plan_tools: int | None = None,
) -> tuple[str, str] | None:
    if result.status == "limit":
        return "status_limit", "the run ended at a limit"
    if result.status == "over_context":
        return "over_context", "a model request was over the context size"
    final = result.final
    if result.status == "error" or final is None:
        return "status_error", "the run ended with an error"
    if not result.messages or any(step not in result.messages for step in STEPS):
        return "status_error", "the run captured no messages of both steps"
    planned = plan_tools(result)
    if planned is None:
        return "status_error", "the run has no plan in its trace"
    if max_plan_tools is not None and len(planned) > max_plan_tools:
        return "plan_too_big", f"the plan names {len(planned)} tools; at most {max_plan_tools}"
    called = called_tools((result.messages or {}).get("answer") or [])
    if question_kind in NO_TOOL_KINDS and (planned or called):
        return "tool_use_mismatch", f"a {question_kind} run planned or called a tool"
    if question_kind in TOOL_KINDS and not called:
        return "tool_use_mismatch", f"a {question_kind} run called no tool"
    if question_kind in NO_ANSWER_KINDS and final.status != "no_supported_answer":
        return "no_answer_status", f"a {question_kind} run did not give no_supported_answer"
    gaps = [*final.gaps, *(str(g.get("text", "")) for g in final.gaps_removed)]
    if any(has_checker_text(g) for g in gaps):
        return "checker_text_in_gap", "a gap holds checker text"
    if final.removed and not final.statements:
        return "statements_removed", "finalize removed every statement"
    missing = [g for g in final.gaps_added if g != REMOVED_GAP]
    if missing:
        return "gaps_missing", f"finalize added {len(missing)} gap(s) the model left out"
    if (detail := licence.refusal(lookup_subsets)) is not None:
        return "licence", detail
    if final.status == "no_supported_answer" and not final.model_gaps():
        if question_kind == "model_only" and final.background:
            return None  # a model-only answer: background only, no tool, no gap needed
        return "no_supported_answer_without_gap", "no supported answer and no gap"
    return None


def _trimmed(final: FinalAnswer) -> dict[str, int]:
    """The counts of the items ``finalize`` removed; empty when it removed none."""
    counts = {
        "statements": len(final.removed),
        "gaps": len(final.gaps_removed),
        "background": len(final.background_removed),
    }
    return counts if any(counts.values()) else {}


def checked_answer_messages(
    messages: list[dict], final: FinalAnswer
) -> tuple[list[dict], bool] | None:
    """``messages`` (the ``answer`` step) with the arguments of the ``final_result`` call
    rewritten to the checked answer (module docstring), and whether they changed. The
    input is not changed. None when the last assistant turn does not hold exactly one
    ``final_result`` call (pydantic-ai takes the first valid call; ``finalize`` saw only
    that one), when its arguments do not parse, or when the kept items are not exactly
    the items of ``final`` (statement texts, the model's own gaps, background)."""
    out = json.loads(json.dumps(messages))
    turns = [m for m in out if m.get("role") == "assistant"]
    if not turns:
        return None
    calls = [c for c in turns[-1].get("tool_calls") or [] if c["function"]["name"] == OUTPUT_TOOL]
    if len(calls) != 1:
        return None
    call = calls[0]
    try:
        args = json.loads(call["function"]["arguments"])
    except (TypeError, ValueError):
        return None
    if not isinstance(args, dict):
        return None
    drop_s = {r["index"] for r in final.removed}
    drop_g = {r["index"] for r in final.gaps_removed}
    drop_b = {r["index"] for r in final.background_removed}
    raw = {k: args.get(k) or [] for k in ("statements", "gaps", "background")}
    if not all(isinstance(v, list) for v in raw.values()):
        return None
    for key, drop in (("statements", drop_s), ("gaps", drop_g), ("background", drop_b)):
        if any(not 1 <= i <= len(raw[key]) for i in drop):
            return None  # an index of finalize that is not in this call
    statements = [x for i, x in enumerate(raw["statements"], 1) if i not in drop_s]
    gaps = [x for i, x in enumerate(raw["gaps"], 1) if i not in drop_g]
    background = [x for i, x in enumerate(raw["background"], 1) if i not in drop_b]
    try:
        texts = [x["text"] for x in statements]
    except (TypeError, KeyError):
        return None
    own = final.gaps[: len(final.gaps) - len(final.gaps_added)]
    if texts != [x["text"] for x in final.statements] or gaps != own:
        return None
    if background != final.background:
        return None
    changed = bool(drop_s or drop_g or drop_b) or args.get("status") != final.status
    if not changed:
        return out, False
    args["statements"] = statements
    args["gaps"] = gaps
    if "background" in args or background:
        args["background"] = background
    args["status"] = final.status
    # Compact, as the raw arguments of the teacher.
    call["function"]["arguments"] = json.dumps(args, ensure_ascii=False, separators=(",", ":"))
    return out, True


def _status_tokens(result: RunResult) -> tuple[int, int]:
    events = result.trace.events("status")
    last = events[-1] if events else {}
    return int(last.get("input_tokens") or 0), int(last.get("output_tokens") or 0)


def _keeping_store(tools_factory: ToolsFactory, stores: list[EvidenceStore]) -> ToolsFactory:
    """``tools_factory`` that also keeps the evidence store of the run in ``stores``."""

    def factory(store: EvidenceStore) -> Any:
        stores.append(store)
        return tools_factory(store)

    return factory


# -- capture -------------------------------------------------------------------------------
def _prior_state(examples_path: Path, ledger_path: Path) -> tuple[set[str], set[str], int, int]:
    """Kept ids, paid ids, tokens and runs of earlier captures in the out_dir."""
    examples = _jsonl_records(examples_path)
    ledger = _jsonl_records(ledger_path)
    _check_kind(examples_path, examples, KIND)
    _check_kind(ledger_path, ledger, KIND)
    try:
        kept = {str(r["lineage"]["row"]) for r in examples}
    except (KeyError, TypeError):
        raise ValueError(f"{examples_path}: a record has no lineage row") from None
    paid = [r for r in ledger if r.get("event") == "paid"]
    tokens = sum(int(r.get("tokens") or 0) for r in paid)
    return kept, {str(r.get("id")) for r in paid}, tokens, len(paid)


def capture_trajectories(
    questions: Iterable[ToolQuestion],
    out_dir: Path,
    *,
    settings: Any,
    model_factory: Callable[[], Any],
    tools_factory: ToolsFactory,
    verification: list[dict],
    budget_tokens: int,
    today: date,
    max_plan_tools: int | None = DEFAULT_CAPTURE_MAX_PLAN_TOOLS,
) -> dict:
    """Run each question through the harness with a teacher model from ``model_factory``
    (a new one per run) and keep the runs that pass the rules (module docstring).
    Appends records to ``out_dir/examples.jsonl``, every run to ``out_dir/requests.jsonl``
    and writes ``out_dir/manifest.json`` (kind ``batch``); the manifest of an earlier
    capture is kept as ``manifest.run-<k>.json``. ``stopped`` is None when the questions
    run out, ``budget`` at the budget rule, ``error`` when an exception ends the capture
    (the manifest is written, then the exception propagates). ``max_plan_tools`` is the
    most tools a kept plan may name (``None``: no limit)."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    examples_path = out_dir / "examples.jsonl"
    ledger_path = out_dir / LEDGER_NAME
    manifest_path = out_dir / "manifest.json"
    probe = model_factory()  # no request: only the name for the manifest and lineage
    teacher = getattr(probe, "model_name", None) or type(probe).__name__
    lookup_subsets = dict(LOOKUP_SOURCE_SUBSETS)

    kept_ids, paid_ids, tokens_before, runs_before = _prior_state(examples_path, ledger_path)
    kept_before = len(kept_ids)
    rejected = dict.fromkeys(REJECT_REASONS, 0)
    inputs: list[dict] = []
    state: dict = {"kept": 0, "kept_trimmed": 0, "skipped_done": 0, "runs": 0, "tokens": 0}
    state["stopped"] = None
    state["error"] = None
    schemas: dict[str, list[dict]] = {}

    def tools_of(step: str) -> list[dict]:
        if step not in schemas:
            # One PydanticAI profile for every training record: the student's.
            schemas[step] = harness_tool_schemas(step, model_name=RENDER_MODEL)  # type: ignore[arg-type]
        return json.loads(json.dumps(schemas[step]))

    def note(q: ToolQuestion, qid: str, outcome: str, ledger=None, detail: str = "") -> None:
        inputs.append({"id": qid, "kind": q.kind, "seed": q.seed, "outcome": outcome})
        if outcome != "kept":
            rejected[outcome] += 1
            log.info("tool_use: question %s rejected (%s): %s", qid, outcome, detail)
        if ledger is not None:
            line: dict = {"event": "outcome", "id": qid, "kind": KIND}
            line["outcome"] = "kept" if outcome == "kept" else "rejected"
            if outcome != "kept":
                line["reason"] = outcome
                if detail:
                    line["detail"] = detail
            _append(ledger, line)

    def over_budget() -> bool:
        runs = runs_before + state["runs"]
        if runs == 0:
            return False
        used = tokens_before + state["tokens"]
        return used + used / runs > budget_tokens

    def run(out, ledger) -> None:
        for q in questions:
            qid = question_id(q)
            if qid in paid_ids or qid in kept_ids:
                state["skipped_done"] += 1
                continue
            if too_close(q, verification):
                note(q, qid, "too_close", detail="near a verification-set question")
                continue
            if over_budget():
                log.info("tool_use: the budget leaves no room for one more run; stopping")
                state["stopped"] = "budget"
                return
            stores: list[EvidenceStore] = []
            result = run_question(
                q.question,
                settings=settings,
                model=model_factory(),
                tools_factory=_keeping_store(tools_factory, stores),
                today=today,
                mode="verify",
                capture=True,
            )
            tin, tout = _status_tokens(result)
            state["runs"] += 1
            state["tokens"] += tin + tout
            paid_line: dict = {
                "event": "paid",
                "id": qid,
                "kind": KIND,
                "question_kind": q.kind,
                "status": result.status,
                "input_tokens": tin,
                "output_tokens": tout,
                "tokens": tin + tout,
            }
            if result.status == "limit" and (limits := result.trace.events("limit")):
                paid_line["limit"] = {
                    "type": limits[-1].get("type"),
                    "reason": limits[-1].get("reason"),
                }
            _append(ledger, paid_line)
            paid_ids.add(qid)
            licence = _licence_of(result, stores[0] if stores else None)
            refusal = _reject_reason(
                result,
                licence,
                lookup_subsets,
                question_kind=q.kind,
                max_plan_tools=max_plan_tools,
            )
            if refusal is not None:
                note(q, qid, refusal[0], ledger, refusal[1])
                continue
            assert result.messages is not None and result.final is not None  # checked above
            messages = dict(result.messages)
            trimmed = _trimmed(result.final)
            checked = checked_answer_messages(messages["answer"], result.final)
            if checked is None:
                detail = "the final_result call does not match the checked answer"
                note(q, qid, "answer_mismatch", ledger, detail)
                continue
            messages["answer"] = checked[0]
            lineage_base = {
                "row": qid,
                "source": KIND,
                "question_kind": q.kind,
                "seed": q.seed,
                "teacher": teacher,
                "status": result.final.status,
                "sources": licence.sources(),
                "licenses": sorted({str(x) for x in licence.article_licenses}),
            }
            if trimmed:
                lineage_base["trimmed"] = trimmed
            records = [
                {
                    "kind": KIND,
                    "messages": messages[step],
                    "tools": tools_of(step),
                    "lineage": {**lineage_base, "step": step},
                }
                for step in STEPS
            ]
            # Both records in one write: a hard kill leaves no lone half of a pair.
            payload = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)
            out.write(payload)
            out.flush()
            os.fsync(out.fileno())
            note(q, qid, "kept", ledger)
            state["kept"] += 1
            state["kept_trimmed"] += 1 if trimmed else 0

    def finish() -> str:
        counts = {
            "kept": state["kept"],
            "kept_trimmed": state["kept_trimmed"],
            "kept_before": kept_before,
            "skipped_done": state["skipped_done"],
            "runs": state["runs"],
            "runs_before": runs_before,
            "tokens_before": tokens_before,
            **{f"rejected_{r}": c for r, c in rejected.items()},
        }
        config = {
            "kind": KIND,
            "budget_tokens": budget_tokens,
            "teacher_model": teacher,
            "harness_model": getattr(settings, "harness_model", None),
            "render_model": RENDER_MODEL,
            "lookup_subsets": dict(sorted(lookup_subsets.items())),
            "verification_ids": sorted(str(e.get("id")) for e in verification),
            "today": today.isoformat(),
            "answer_policy": "checked_answer",
            "prompt_digest": prompt_digest(),
            "max_plan_tools": max_plan_tools,
            "term_licence_subsets": {k: list(v) for k, v in sorted(TERM_LICENCE_SUBSETS.items())},
        }
        _keep_old_manifest(manifest_path)
        return write_manifest(
            manifest_path,
            "batch",
            inputs=inputs,
            counts=counts,
            config=config,
            teacher=teacher,
            budget_used=state["tokens"],
            extra={"stopped": state["stopped"], "error": state["error"]},
        )

    try:
        with (
            examples_path.open("a", encoding="utf-8") as out,
            ledger_path.open("a", encoding="utf-8") as ledger,
        ):
            run(out, ledger)
    except BaseException as exc:
        state["stopped"] = "error"
        state["error"] = type(exc).__name__
        log.error("tool_use: stopped by %s", state["error"])
        try:
            finish()
        except Exception:
            log.exception("tool_use: manifest not written after %s", state["error"])
        raise
    digest = finish()
    log.info(
        "tool_use: kept %d (%d trimmed, %d before), rejected %s, %d tokens, stopped %s",
        state["kept"],
        state["kept_trimmed"],
        kept_before,
        rejected,
        state["tokens"],
        state["stopped"],
    )
    return {
        "kept": state["kept"],
        "kept_trimmed": state["kept_trimmed"],
        "kept_before": kept_before,
        "skipped_done": state["skipped_done"],
        "runs": state["runs"],
        "tokens_before": tokens_before,
        "rejected": rejected,
        "budget_used": state["tokens"],
        "stopped": state["stopped"],
        "config_hash": digest,
        "examples": str(examples_path),
        "manifest": str(manifest_path),
    }
