"""Scores of the verification set (spec 6.2) and the stage-close gate (spec 6.3).

``score_question`` reads one ``RunResult``: the ``tool_call`` events of its trace (the
calls that passed the argument checks) and its ``FinalAnswer``. ``gate`` checks the
stage-close targets over all rows, and the repeatability against a second run.

Decisions (builder's calls, spec section 8):

* ``tools_ok``: every expected tool has a ``tool_call`` event. A refused call has no such
  event; a call that hit a database error has one (it ran; its gap is scored in
  ``gaps_honest``).
* ``terms_ok``: the expected descriptor UIs are all in the ``descriptor_uis`` of the
  passage and literature searches. For a substance question: a lookup used the entry's
  ``substance_key`` (recorded by build-facts); without that, the substance name is in the
  text of a ``resolve_entity`` call (case ignored). Nothing expected: true.
* ``facts_carried``: drug-fact questions only. A required fact is carried when a kept
  statement holds its value (case and space ignored, not inside a longer word or number)
  and cites an evidence item of the fact's tool whose text or ``STATING_FIELDS`` hold
  that value; any record of that tool counts (ruling R17). No answer or no frozen facts:
  0.0.
* ``invented``: the values and ids in the model's last answer, before ``finalize``
  removes statements, that the evidence does not state (ruling R15): the problems
  unknown id, value not stated and id not cited of the removed statements (also those
  with no citation), and the unstated values of the gaps ``finalize`` removed. Kept
  statements passed these checks.
* ``background_removed``: the background items that ``finalize`` removed (not scored in
  the gate; ``fact_carried`` reads the statements only);
* ``unsupported_removed``: the removed statements that failed the support check (word
  overlap, too short, negation).
* ``gaps_honest``: scored on the model's own gaps, not the notes ``finalize`` adds
  (ruling R18). Every gap note of the run's tool calls is covered by the model's gaps
  (the match of the answer check), and for a gap question each ``expect_gap`` prefix
  starts a tool note of the run that the model's gaps cover (the same match; a
  paraphrase with the note's key words passes). A run with no answer (status ``limit``
  or ``error``) states nothing, so it is honest, except for a gap question: no answer
  shows its gap.
"""

from __future__ import annotations

import re
from fractions import Fraction
from typing import Any

from episteme.harness.qa.answer import STATING_FIELDS, _flat_values, gap_covered
from episteme.harness.qa.evidence import is_gap
from episteme.harness.qa.run import PROBLEM_LABELS, RunResult

SEARCH_TOOLS = ("search_passages", "literature_by_terms")
# Labels of PROBLEM_LABELS (the answer check's problem texts) per score.
INVENTED_LABELS = frozenset({"unknown id", "value not stated", "id not cited"})
UNSUPPORTED_LABELS = frozenset({"not supported", "too short", "negation"})
# Stage-close targets (spec 6.3), as fractions so a boundary is exact.
SHARE_TARGET = Fraction(9, 10)
FACTS_TARGET = Fraction(4, 5)
GATE_KEYS = (
    "invented_zero",
    "gaps_honest_all",
    "tools_terms_90",
    "facts_carried_80",
    "no_errors",
    "repeatable_90",
)


def _norm(text: Any) -> str:
    return " ".join(str(text).split()).casefold()


def _labels(problem: str) -> set[str]:
    return {label for part, label in PROBLEM_LABELS if part in problem}


def _tool_calls(result: RunResult) -> list[dict[str, Any]]:
    return result.trace.events("tool_call")


def _terms_used(calls: list[dict[str, Any]]) -> list[str]:
    """The descriptor UIs of the searches and the texts given to ``resolve_entity``
    (case-folded), sorted: tool calls of one model response run in threads, so their
    order is not stable."""
    terms: set[str] = set()
    for c in calls:
        args = c.get("args") or {}
        if c["tool"] in SEARCH_TOOLS:
            terms |= {str(ui).strip().upper() for ui in args.get("descriptor_uis") or []}
        elif c["tool"] == "resolve_entity" and args.get("text") is not None:
            terms.add(_norm(args["text"]))
    return sorted(terms)


def _value_in(value: str, text: str) -> bool:
    pat = rf"(?<![0-9a-z]){re.escape(_norm(value))}(?![0-9a-z])"
    return re.search(pat, _norm(text)) is not None


def _item_states(item: dict[str, Any], provenance: dict[str, Any], value: str) -> bool:
    """True when the text or a ``STATING_FIELDS`` value of a cited item holds ``value``."""
    hay = [str(item.get("text") or ""), *_flat_values([provenance.get(k) for k in STATING_FIELDS])]
    return any(_value_in(value, h) for h in hay)


def fact_carried(fact: dict[str, Any], statements: list[dict[str, Any]]) -> bool:
    """True when a kept statement holds the fact's value and cites an evidence item of
    the fact's tool that states that value (its text or ``STATING_FIELDS``; any record,
    ruling R17). ``statements`` are the kept statements of ``finalize``."""
    value = str(fact["value"])
    for s in statements:
        if not _value_in(value, s["text"]):
            continue
        provenance = {str(p.get("id")): p for p in s.get("provenance") or []}
        for item in s.get("evidence") or []:
            if item.get("tool") == fact["tool"] and _item_states(
                item, provenance.get(str(item.get("id")), {}), value
            ):
                return True
    return False


def _substance_used(entry: dict[str, Any], calls: list[dict[str, Any]]) -> bool:
    """A lookup used the entry's ``substance_key``; without a recorded key, the substance
    name is in a ``resolve_entity`` text."""
    key = entry.get("substance_key")
    if key is not None:
        return any(
            c["tool"] != "resolve_entity" and (c.get("args") or {}).get("substance_key") == key
            for c in calls
        )
    name = _norm(entry["substance"])
    return any(
        c["tool"] == "resolve_entity" and name in _norm((c.get("args") or {}).get("text") or "")
        for c in calls
    )


def _gaps_honest(entry: dict[str, Any], result: RunResult, calls: list[dict[str, Any]]) -> bool:
    expect = list(entry.get("expect_gap") or [])
    final = result.final
    if final is None:
        return not expect
    own = final.model_gaps()
    notes = [n for c in calls for n in c.get("notes") or [] if isinstance(n, str)]
    if not all(gap_covered(n, own) for n in notes if is_gap(n)):
        return False
    return all(any(n.strip().startswith(p) and gap_covered(n, own) for n in notes) for p in expect)


def score_question(entry: dict[str, Any], result: RunResult) -> dict[str, Any]:
    """The scores of one question (spec 6.2), with its id, kind and the tools and terms it
    used (for the repeat check)."""
    calls = _tool_calls(result)
    tools_used = sorted({c["tool"] for c in calls})
    terms_used = _terms_used(calls)
    tools_ok = set(entry.get("expected_tools") or []) <= set(tools_used)
    expected_terms = {str(t).upper() for t in entry.get("expected_terms") or []}
    terms_ok = expected_terms <= set(terms_used)
    if entry.get("substance"):
        terms_ok = terms_ok and _substance_used(entry, calls)
    final = result.final
    removed = final.removed if final is not None else []
    invented = 0
    unsupported = 0
    for r in removed:
        labels = [_labels(p) for p in r.get("problems") or []]
        invented += sum(1 for ls in labels if ls & INVENTED_LABELS)
        if any(ls & UNSUPPORTED_LABELS for ls in labels):
            unsupported += 1
    for g in final.gaps_removed if final is not None else []:
        invented += sum(1 for p in g.get("problems") or [] if _labels(p) & INVENTED_LABELS)
    facts: float | None = None
    if entry.get("kind") == "drug_fact":
        required = entry.get("required_facts") or []
        if final is None or not required:
            facts = 0.0
        else:
            carried = sum(1 for f in required if fact_carried(f, final.statements))
            facts = carried / len(required)
    return {
        "id": entry.get("id"),
        "kind": entry.get("kind"),
        "tools_ok": tools_ok,
        "terms_ok": terms_ok,
        "facts_carried": facts,
        "invented": invented,
        "unsupported_removed": unsupported,
        "background_removed": len(final.background_removed) if final is not None else 0,
        "gaps_honest": _gaps_honest(entry, result, calls),
        "status": result.status,
        "seconds": result.seconds,
        "tools_used": tools_used,
        "terms_used": terms_used,
    }


def _share_at_least(hits: int, total: int, target: Fraction) -> bool:
    return total > 0 and Fraction(hits, total) >= target


def _as_fraction(x: float) -> Fraction:
    return Fraction(x).limit_denominator(10**6)


def gate(scores: list[dict[str, Any]], repeat: list[dict[str, Any]] | None) -> dict[str, Any]:
    """The stage-close gate (spec 6.3). ``tools_terms_90`` counts the questions with both
    ``tools_ok`` and ``terms_ok``. ``facts_carried_80`` needs drug-fact rows, a mean of at
    least 0.8 and every drug-fact row above 0. ``repeatable_90`` compares the tools and
    terms per question id with ``repeat``; it is None, and not in ``pass``, without a
    repeat run. With ``repeat``, ``invented_zero`` and ``no_errors`` cover the rows of both
    runs (ruling R19); the other checks read the first run. No rows: no pass."""
    n = len(scores)
    both = scores + (repeat or [])
    drug = [s for s in scores if s.get("kind") == "drug_fact"]
    carried = [_as_fraction(s.get("facts_carried") or 0.0) for s in drug]
    out: dict[str, Any] = {
        "invented_zero": n > 0 and sum(s["invented"] for s in both) == 0,
        "gaps_honest_all": n > 0 and all(s["gaps_honest"] for s in scores),
        "tools_terms_90": _share_at_least(
            sum(1 for s in scores if s["tools_ok"] and s["terms_ok"]), n, SHARE_TARGET
        ),
        "facts_carried_80": bool(drug)
        and all(c > 0 for c in carried)
        and sum(carried, Fraction(0)) >= FACTS_TARGET * len(drug),
        "no_errors": n > 0 and all(s["status"] != "error" for s in both),
        "repeatable_90": None,
    }
    if repeat is not None:
        second = {r["id"]: r for r in repeat}
        same = sum(
            1
            for s in scores
            if s["id"] in second
            and s["tools_used"] == second[s["id"]]["tools_used"]
            and s["terms_used"] == second[s["id"]]["terms_used"]
        )
        out["repeatable_90"] = _share_at_least(same, n, SHARE_TARGET)
    out["pass"] = all(out[k] for k in GATE_KEYS if out[k] is not None)
    return out
