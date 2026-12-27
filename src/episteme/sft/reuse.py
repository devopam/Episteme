"""Reuse of round 2 teacher records under the round 3 rules (spec 2026-12-28, section 5.1
and 5.2). No teacher call is made.

A ``tool_use`` row has two records in the joined file: the ``plan`` step and the
``answer`` step (``lineage.row`` joins them, ``lineage.question_kind`` is the question
kind, the last assistant turn of the answer record holds the ``final_result`` call). The
stored retry messages of the checker are not in the records (failed output attempts are
stripped at capture), so a retry of a changed check is found in the teacher's reasoning
text only (``old_check_retry``: a heuristic, see ``_retried_old_check``).

``reuse`` works per row: a row is kept or dropped as a whole.

1. ``filter_rows`` drops a row for the first reason that applies (``REUSE_REASONS``).
2. ``current_prompts`` puts the current plan and answer system messages into the kept
   records (``run.plan_instructions``, ``run.answer_instructions``). The training file
   takes the stored system messages of these records as they are (``sft/render.py`` formats
   the prompts of the stage B examples only), so the replacement is needed. Assistant and
   tool messages are not changed.
3. ``probe_close_twins`` (optional) runs the ``find_terms`` calls of the kept rows again
   against a service. A row where a call now has a ``close matches:`` note goes to the
   re-capture list and out of the reused rows.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections import Counter
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from episteme.harness.qa.answer import TERM_EVIDENCE_PREFIX, _names_term, has_checker_text
from episteme.harness.qa.evidence import Evidence
from episteme.harness.qa.plan import Plan
from episteme.harness.qa.run import answer_instructions, plan_instructions
from episteme.sft.render import prompt_digest
from episteme.sft.trajectories import NO_ANSWER_KINDS

# Reasons in the order they are checked.
REUSE_REASONS: tuple[str, ...] = (
    "unreadable_record",
    "checker_text_in_gap",
    "no_answer_status",
    "old_check_retry",
    "partial_term",
    "term_not_named",
)
RECAPTURE_REASON = "close_twin"
CLOSE_PREFIX = "close matches:"
FIND_TOOL = "find_terms"
_PLAN_START = "Follow this plan:\n"
_PLAN_END = "\n\nRules:"
_ORD = re.compile(r"#\d+$")
# A gap that says a term lookup gave only its label or id.
_PARTIAL_LABEL_ID = re.compile(r"\b(label|identifier|ids?)\b", re.IGNORECASE)
# The checker's message holds a number ("word overlap 0.10, needs 0.50"); the bare words
# are rule text that the teacher repeats.
_WORD_OVERLAP = re.compile(r"word overlap\s*\d", re.IGNORECASE)
_TOOL_VALUE_BG = re.compile(r"tool value in background", re.IGNORECASE)
# ``value in background`` as a check message: at the start of the text or after a quote,
# bracket or punctuation mark. The same words inside a sentence ("no exact value in
# background") are the rule text the teacher repeats, not a retry.
_VALUE_BG = re.compile(r"(?:^|[\"'\u201c\u2018(:;,])\s*value in background", re.IGNORECASE)


class ReuseError(ValueError):
    """The input does not hold the round 2 record format."""


# -- reading ----------------------------------------------------------------------------
def read_jsonl(path: Path | str) -> list[dict]:
    rows: list[dict] = []
    with Path(path).open(encoding="utf-8") as fh:
        for n, line in enumerate(fh, start=1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError as exc:
                raise ReuseError(f"{path}:{n}: not JSON: {exc}") from None
            if not isinstance(row, dict):
                raise ReuseError(f"{path}:{n}: not an object")
            rows.append(row)
    return rows


def file_sha256(path: Path | str) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def group_rows(records: Iterable[dict]) -> dict[str, dict[str, dict]]:
    """``{row id: {step: record}}`` in file order of the first record of each row."""
    rows: dict[str, dict[str, dict]] = {}
    for rec in records:
        lin = rec.get("lineage") or {}
        row, step = lin.get("row"), lin.get("step")
        if not isinstance(row, str) or step not in ("plan", "answer"):
            raise ReuseError(f"a record has no lineage.row and lineage.step: {lin!r}")
        if step in rows.setdefault(row, {}):
            raise ReuseError(f"row {row}: two {step} records")
        rows[row][step] = rec
    return rows


def question_text(rec: dict) -> str:
    for m in rec.get("messages") or []:
        if m.get("role") == "user":
            return str(m.get("content") or "")
    return ""


def final_answer(rec: dict) -> dict | None:
    """The arguments of the last ``final_result`` call of the answer record."""
    turns = [m for m in rec.get("messages") or [] if m.get("role") == "assistant"]
    for call in reversed((turns[-1].get("tool_calls") if turns else None) or []):
        fn = call.get("function") or {}
        if fn.get("name") == "final_result":
            try:
                args = json.loads(fn.get("arguments") or "")
            except ValueError:
                return None
            return args if isinstance(args, dict) else None
    return None


def _tool_replies(rec: dict) -> list[dict]:
    out = []
    for m in rec.get("messages") or []:
        if m.get("role") == "tool" and isinstance(m.get("content"), str):
            try:
                body = json.loads(m["content"])
            except ValueError:
                continue
            if isinstance(body, dict):
                out.append(body)
    return out


def term_items(rec: dict) -> dict[str, Evidence]:
    """The ``term:`` items of the tool replies, by lower-case id, as ``Evidence`` (the
    label is in the provenance, as ``_names_term`` reads it)."""
    items: dict[str, Evidence] = {}
    for body in _tool_replies(rec):
        for t in body.get("terms") or []:
            if not isinstance(t, dict):
                continue
            tid = str(t.get("id") or "")
            if tid.lower().startswith(TERM_EVIDENCE_PREFIX) and tid.lower() not in items:
                items[tid.lower()] = Evidence(
                    id=tid,
                    kind="term",
                    text=str(t.get("label") or ""),
                    provenance={"label": t.get("label")},
                    confidence_basis=None,
                    source_tool=FIND_TOOL,
                )
    return items


# -- the filter -------------------------------------------------------------------------
def _is_term_cite(cite: str) -> bool:
    return _ORD.sub("", cite).lower().startswith(TERM_EVIDENCE_PREFIX)


def _retried_old_check(
    rows: dict[str, dict], final: dict, terms: dict[str, Evidence]
) -> str | None:
    """A heuristic: the retry messages are not stored, but the teacher's reasoning repeats
    them. ``old_check_retry`` when the reasoning names

    - ``tool value in background`` or ``value in background`` written as a check message;
    - ``word overlap`` while the answer cites no evidence other than ``term:`` items and the
      tool replies hold ``term:`` items (the overlap message of a term statement)."""
    text = "\n".join(
        str(m.get("reasoning_content") or "")
        for rec in rows.values()
        for m in rec.get("messages") or []
        if m.get("role") == "assistant"
    )
    if _TOOL_VALUE_BG.search(text):
        return "the reasoning repeats the retry message 'tool value in background'"
    if _VALUE_BG.search(text):
        return "the reasoning repeats the retry message 'value in background'"
    if _WORD_OVERLAP.search(text) and terms:
        cites = [c for s in final.get("statements") or [] for c in s.get("cites") or []]
        if cites and all(_is_term_cite(c) for c in cites):
            return "the reasoning repeats the word-overlap retry of a term statement"
    return None


def _term_not_named(final: dict, terms: dict[str, Evidence]) -> str | None:
    for i, s in enumerate(final.get("statements") or [], start=1):
        cites = [c for c in s.get("cites") or [] if isinstance(c, str)]
        if not cites or not all(_is_term_cite(c) for c in cites):
            continue
        evidence = [terms[k] for c in cites if (k := _ORD.sub("", c).lower()) in terms]
        if len(evidence) != len(cites):
            continue  # a label that the tool messages do not hold cannot be checked
        if not _names_term(str(s.get("text") or ""), evidence):
            return f"statement {i} cites only term items and names neither label nor id"
    return None


def reuse_reason(rows: dict[str, dict]) -> tuple[str, str] | None:
    """``(reason, detail)`` for the first rule that drops the row, else None. ``rows`` is
    ``{step: record}`` of one row."""
    plan, answer = rows.get("plan"), rows.get("answer")
    if plan is None or answer is None:
        return "unreadable_record", "the row lacks its plan or answer record"
    final = final_answer(answer)
    if final is None:
        return "unreadable_record", "the answer record has no readable final_result call"
    gaps = [str(g) for g in final.get("gaps") or []]
    if any(has_checker_text(g) for g in gaps):
        return "checker_text_in_gap", "a gap holds checker text"
    kind = (answer.get("lineage") or {}).get("question_kind")
    if kind in NO_ANSWER_KINDS and final.get("status") != "no_supported_answer":
        return "no_answer_status", f"a {kind} row did not end no_supported_answer"
    terms = term_items(answer)
    if (detail := _retried_old_check(rows, final, terms)) is not None:
        return "old_check_retry", detail
    if terms and any(g.startswith("partial:") and _PARTIAL_LABEL_ID.search(g) for g in gaps):
        return "partial_term", "a partial: gap says the lookup gave only a label or id"
    if (detail := _term_not_named(final, terms)) is not None:
        return "term_not_named", detail
    return None


def filter_rows(
    records: list[dict],
) -> tuple[dict[str, dict[str, dict]], list[dict]]:
    """``(kept, dropped)``: ``kept`` is ``{row: {step: record}}``; each ``dropped`` entry is
    ``{"row", "reason", "detail", "question_kind", "question"}``."""
    kept: dict[str, dict[str, dict]] = {}
    dropped: list[dict] = []
    for row, steps in group_rows(records).items():
        verdict = reuse_reason(steps)
        if verdict is None:
            kept[row] = steps
            continue
        ref = steps.get("answer") or next(iter(steps.values()))
        dropped.append(
            {
                "row": row,
                "reason": verdict[0],
                "detail": verdict[1],
                "question_kind": (ref.get("lineage") or {}).get("question_kind"),
            }
        )
    return kept, dropped


# -- current prompts --------------------------------------------------------------------
def stored_plan_json(answer_rec: dict) -> str:
    """The plan JSON of the stored answer system message, normalised as
    ``Plan.model_dump_json(indent=1)`` (what ``run._answer_agent`` formats)."""
    msgs = answer_rec.get("messages") or []
    system = msgs[0].get("content") if msgs and msgs[0].get("role") == "system" else None
    if not isinstance(system, str) or _PLAN_START not in system or _PLAN_END not in system:
        raise ReuseError("the answer record has no stored plan in its system message")
    raw = system.split(_PLAN_START, 1)[1].split(_PLAN_END, 1)[0]
    try:
        return Plan.model_validate_json(raw).model_dump_json(indent=1)
    except ValueError as exc:
        raise ReuseError(f"the stored plan does not parse: {exc}") from None


def current_prompts(steps: dict[str, dict], settings: Any) -> dict[str, dict]:
    """Copies of the plan and answer records with the current system messages; every other
    message is the same."""
    plan_json = stored_plan_json(steps["answer"])
    system = {
        "plan": plan_instructions(settings),
        "answer": answer_instructions(plan_json, settings),
    }
    out: dict[str, dict] = {}
    for step, rec in steps.items():
        new = copy.deepcopy(rec)
        msgs = new.get("messages") or []
        if not msgs or msgs[0].get("role") != "system":
            raise ReuseError(f"the {step} record has no leading system message")
        msgs[0]["content"] = system[step]
        out[step] = new
    return out


# -- close twins ------------------------------------------------------------------------
def find_calls(rec: dict) -> list[tuple[str, tuple[str, ...] | None]]:
    """``(text, systems)`` of each ``find_terms`` call in the assistant turns."""
    out = []
    for m in rec.get("messages") or []:
        for call in m.get("tool_calls") or []:
            fn = call.get("function") or {}
            if fn.get("name") != FIND_TOOL:
                continue
            try:
                args = json.loads(fn.get("arguments") or "")
            except ValueError:
                continue
            text = args.get("text") if isinstance(args, dict) else None
            systems = args.get("systems") if isinstance(args, dict) else None
            if isinstance(text, str) and text.strip():
                key = tuple(systems) if isinstance(systems, list) else None
                out.append((text, key))
    return out


def probe_close_twins(
    kept: dict[str, dict[str, dict]],
    service: Any,
    *,
    limit: int | None = None,
    progress: Callable[[str], None] | None = None,
) -> tuple[list[dict], dict[str, int]]:
    """Re-run the ``find_terms`` calls of the kept rows with ``service.find_terms(text,
    systems)``. Distinct calls (by text and systems) run once, in first-seen order, at
    most ``limit`` of them. Returns the re-capture list (one entry per row with a call
    that now has a ``close matches:`` note) and the counts. A call that ``find_terms``
    refuses (``ValueError``, for example a system outside the ontology systems) got the
    same refusal in round 2: it is counted in ``calls_refused`` and is not a close match."""
    order: dict[tuple[str, tuple[str, ...] | None], None] = {}
    per_row: dict[str, list[tuple[str, tuple[str, ...] | None]]] = {}
    for row, steps in kept.items():
        calls = find_calls(steps["answer"])
        per_row[row] = calls
        for c in calls:
            order.setdefault(c, None)
    distinct = list(order)
    todo = distinct if limit is None else distinct[:limit]
    close: dict[tuple[str, tuple[str, ...] | None], bool] = {}
    refused = 0
    for n, (text, systems) in enumerate(todo, start=1):
        try:
            result = service.find_terms(text, list(systems) if systems is not None else None)
        except ValueError:
            refused += 1
            result = None
        notes = (result or {}).get("notes") or []
        close[(text, systems)] = any(str(x).startswith(CLOSE_PREFIX) for x in notes)
        if progress and (n % 50 == 0 or n == len(todo)):
            progress(f"probe: {n}/{len(todo)} calls, {sum(close.values())} with close matches")
    recapture = []
    for row, calls in per_row.items():
        hits = [c for c in calls if close.get(c)]
        if hits:
            ans = kept[row]["answer"]
            recapture.append(
                {
                    "row": row,
                    "question": question_text(ans),
                    "question_kind": (ans.get("lineage") or {}).get("question_kind"),
                    "seed": (ans.get("lineage") or {}).get("seed"),
                    "calls": [{"text": t, "systems": list(s) if s else None} for t, s in hits],
                }
            )
    counts = {
        "calls_total": sum(len(c) for c in per_row.values()),
        "calls_distinct": len(distinct),
        "calls_probed": len(todo),
        "calls_close": sum(close.values()),
        "calls_refused": refused,
        "rows_recapture": len(recapture),
    }
    return recapture, counts


# -- the step ---------------------------------------------------------------------------
def write_jsonl(path: Path, rows: Iterable[dict]) -> None:
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")


def run_reuse(
    in_path: Path | str,
    out_dir: Path | str,
    settings: Any,
    *,
    service: Any = None,
    limit: int | None = None,
    progress: Callable[[str], None] | None = None,
) -> dict:
    """Filter, put in the current prompts, probe when ``service`` is given, write
    ``records.jsonl``, ``dropped.jsonl``, ``recapture.jsonl`` and ``manifest.json`` to
    ``out_dir``; returns the manifest."""
    records = read_jsonl(in_path)
    kept, dropped = filter_rows(records)
    reused = {row: current_prompts(steps, settings) for row, steps in kept.items()}
    recapture: list[dict] = []
    probe: dict[str, Any] = {"run": False}
    if service is not None:
        recapture, counts = probe_close_twins(reused, service, limit=limit, progress=progress)
        probe = {"run": True, "limit": limit, **counts}
        for r in recapture:
            del reused[r["row"]]
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    write_jsonl(
        out / "records.jsonl",
        (rec for steps in reused.values() for rec in (steps["plan"], steps["answer"])),
    )
    dropped_all = [
        *dropped,
        *(
            {"row": r["row"], "reason": RECAPTURE_REASON, "detail": "close matches"}
            for r in recapture
        ),
    ]
    write_jsonl(out / "dropped.jsonl", dropped_all)
    write_jsonl(out / "recapture.jsonl", recapture)
    # The capture input: the format of the ``tool_question`` examples file.
    write_jsonl(
        out / "recapture_questions.jsonl",
        (
            {
                "kind": "tool_question",
                "example": {
                    "question": r["question"],
                    "kind": r["question_kind"],
                    "seed": r["seed"],
                },
            }
            for r in recapture
        ),
    )
    by_reason = Counter(d["reason"] for d in dropped)
    manifest = {
        "input": str(in_path),
        "input_sha256": file_sha256(in_path),
        "prompt_digest": prompt_digest(),
        "records_in": len(records),
        "rows_in": len(kept) + len(dropped),
        "rows_kept": len(reused),
        "records_kept": 2 * len(reused),
        "dropped": {r: by_reason.get(r, 0) for r in REUSE_REASONS},
        "recapture": len(recapture),
        "probe": probe,
        "kept_by_kind": dict(
            Counter(
                (s["answer"].get("lineage") or {}).get("question_kind") for s in reused.values()
            )
        ),
    }
    (out / "manifest.json").write_text(
        json.dumps(manifest, indent=1, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return manifest
