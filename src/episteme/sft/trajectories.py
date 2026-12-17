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
- ``status_limit``, ``status_error``: the run ended at a limit or with an error.
- ``statements_removed``: ``finalize`` removed a statement, a gap or a background item.
  This also drops a run whose last allowed attempt still failed the checks: its
  captured ``final_result`` holds the answer before ``finalize``.
- ``gaps_missing``: ``finalize`` added a gap (``gaps_added``): the model left out a tool
  gap note. The captured answer holds the model's answer without it, so it would teach
  the omission.
- ``licence``: checked on the kept statements and on every evidence item the tools
  returned (the tool replies are in the training messages). An article or passage item
  (from a literature tool, or with an article source such as ``pmc`` or ``pubmed``) is
  licensed per row: its provenance ``license`` must map to ``commercial`` by
  ``subset_from_license``; a missing or empty licence fails. Any other item keeps the
  lookup rule: its source must be ``commercial`` in ``config.LOOKUP_SOURCE_SUBSETS``
  (``pending`` included in the refusal), and a missing source fails. MeSH term items
  carry no source and are not checked.
- ``no_supported_answer_without_gap``: status ``no_supported_answer`` and no gap of the
  model's own (``FinalAnswer.model_gaps``).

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
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from episteme.config import LOOKUP_SOURCE_SUBSETS
from episteme.data.article_schema import subset_from_license
from episteme.harness.qa.answer import _DESCRIPTOR_UI
from episteme.harness.qa.capture import harness_tool_schemas
from episteme.harness.qa.evidence import EvidenceStore
from episteme.harness.qa.run import RunResult, ToolsFactory, run_question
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
from episteme.sft.render import RENDER_MODEL

log = logging.getLogger(__name__)

KIND = "tool_use"
STEPS: tuple[str, ...] = ("plan", "answer")
# Order of the reasons in the manifest (the order they are checked).
REJECT_REASONS: tuple[str, ...] = (
    "too_close",
    "status_limit",
    "status_error",
    "statements_removed",
    "gaps_missing",
    "licence",
    "no_supported_answer_without_gap",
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
  FROM episteme.substance s
 WHERE s.preferred_name IS NOT NULL
   AND btrim(s.preferred_name) <> ''
   AND EXISTS (SELECT 1 FROM episteme.label_substance l WHERE l.unii = s.unii)
 GROUP BY s.preferred_name
 ORDER BY md5(s.preferred_name || %s::text), s.preferred_name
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
    a row in ``episteme.label_substance`` (joined on ``unii``), ordered by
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
            cur.execute(_SEED_SQL, (str(seed),))
            while len(names) < n_drug and (batch := cur.fetchmany(_SEED_FETCH)):
                for (name,) in batch:
                    if not names_substance(name, excluded):
                        names.append(name)
                        if len(names) == n_drug:
                            break
        rows += [{"id": _seed_id("drug", n), "kind": "drug_fact", "topic": n} for n in names]
    seen: set[str] = set()
    for topic in n_lit_topics:
        t = (topic or "").strip()
        if t and t not in seen:
            seen.add(t)
            rows.append({"id": _seed_id("lit", t), "kind": "literature", "topic": t})
    return rows


# -- closeness to the verification set -----------------------------------------------------
def too_close(question: ToolQuestion, verification: list[dict]) -> bool:
    """True when the question names a verification-set ``substance`` (case-insensitive
    word match, any kind), or holds a descriptor UI (``_DESCRIPTOR_UI``) that is in the
    ``expected_terms`` of a verification entry of the same kind."""
    text = question.question
    if names_substance(text, verification_substances(verification)):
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


@dataclass
class _Licence:
    """The provenance of a run, split by licence rule."""

    lookup_row: dict  # reference lookups, as a ``tool_results`` row for ``lookup_sources``
    article_licenses: list[Any]  # the ``license`` of each article or passage item
    article_sources: set[str]  # the sources of the article and passage items

    def sources(self) -> list[str]:
        """Every provenance source: the lookups' and the articles'."""
        found = {str(s) for s in lookup_sources(self.lookup_row)} | self.article_sources
        return sorted(found)

    def refusal(self, lookup_subsets: dict[str, str]) -> str | None:
        bad = sorted(
            {
                str(lic)
                for lic in self.article_licenses
                if not isinstance(lic, str)
                or not lic.strip()
                or subset_from_license(lic.strip()) != "commercial"
            }
        )
        if bad:
            return f"article licences not commercial: {bad}"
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
            if e is None or e.kind == "term":
                continue  # MeSH terms carry no source
            items.append((e.source_tool, e.provenance))
    claims: list[dict] = []
    licenses: list[Any] = []
    article_sources: set[str] = set()
    for tool, prov in items:
        prov = prov if isinstance(prov, dict) else {}
        if tool in LITERATURE_TOOLS or prov.get("source") in ARTICLE_SOURCES:
            licenses.append(prov.get("license"))
            if prov.get("source"):
                article_sources.add(str(prov["source"]))
        else:
            # No source key gives None, which no subset holds: the check fails closed.
            claims.append({"provenance": {"source": prov.get("source")}})
    return _Licence({"tool_results": [{"claims": claims}]}, licenses, article_sources)


def _reject_reason(
    result: RunResult, licence: _Licence, lookup_subsets: dict[str, str]
) -> tuple[str, str] | None:
    if result.status == "limit":
        return "status_limit", "the run ended at a limit"
    final = result.final
    if result.status == "error" or final is None:
        return "status_error", "the run ended with an error"
    if not result.messages or any(step not in result.messages for step in STEPS):
        return "status_error", "the run captured no messages of both steps"
    if final.removed or final.gaps_removed or final.background_removed:
        return "statements_removed", "finalize removed a statement, gap or background item"
    if final.gaps_added:
        return "gaps_missing", f"finalize added {len(final.gaps_added)} gap(s) the model left out"
    if (detail := licence.refusal(lookup_subsets)) is not None:
        return "licence", detail
    if final.status == "no_supported_answer" and not final.model_gaps():
        return "no_supported_answer_without_gap", "no supported answer and no gap"
    return None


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
) -> dict:
    """Run each question through the harness with a teacher model from ``model_factory``
    (a new one per run) and keep the runs that pass the rules (module docstring).
    Appends records to ``out_dir/examples.jsonl``, every run to ``out_dir/requests.jsonl``
    and writes ``out_dir/manifest.json`` (kind ``batch``); the manifest of an earlier
    capture is kept as ``manifest.run-<k>.json``. ``stopped`` is None when the questions
    run out, ``budget`` at the budget rule, ``error`` when an exception ends the capture
    (the manifest is written, then the exception propagates)."""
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
    state: dict = {"kept": 0, "skipped_done": 0, "runs": 0, "tokens": 0, "stopped": None}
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
            _append(
                ledger,
                {
                    "event": "paid",
                    "id": qid,
                    "kind": KIND,
                    "question_kind": q.kind,
                    "status": result.status,
                    "input_tokens": tin,
                    "output_tokens": tout,
                    "tokens": tin + tout,
                },
            )
            paid_ids.add(qid)
            licence = _licence_of(result, stores[0] if stores else None)
            refusal = _reject_reason(result, licence, lookup_subsets)
            if refusal is not None:
                note(q, qid, refusal[0], ledger, refusal[1])
                continue
            assert result.messages is not None and result.final is not None  # checked above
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
            records = [
                {
                    "kind": KIND,
                    "messages": result.messages[step],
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

    def finish() -> str:
        counts = {
            "kept": state["kept"],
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
        "tool_use: kept %d (%d before), rejected %s, %d tokens, stopped %s",
        state["kept"],
        kept_before,
        rejected,
        state["tokens"],
        state["stopped"],
    )
    return {
        "kept": state["kept"],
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
