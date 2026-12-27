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

Verify set r2 (kinds in ``R2_KINDS``; other kinds are scored as before). The row adds
``tune``, ``judge``, ``element_ok``, ``no_answer_ok`` and ``model_only_ok``; a field that
does not apply to the kind is None. For an r2 kind ``invented`` also counts the background
items that ``finalize`` removed for ``code in background``: an id or code that the evidence
store of the run does not hold (codes come from tool results only). Numbers are not banned
(owner 2026-12-27). ``citation in background`` (an id that the store holds), ``quote in
background`` and ``tool value in background`` are format problems, not invented values.

* ``element_ok`` (``both``, ``db_only``): the ``term:`` ids cited by the kept statements
  equal the ``expected_elements`` ids, or equal the ``fallback_elements`` ids (a broader
  term that the owner accepts only when the specific term is not found). No answer: False.
  ``element_level`` is ``"specific"``, ``"fallback"`` or None (not ok, or not an element
  kind).
* ``no_answer_ok`` for ``no_answer_db``: status ``no_supported_answer``, a non-empty
  ``expect_gap`` list, and every ``expect_gap`` prefix starts a tool note that the
  model's gaps cover (the ``gaps_honest`` rule). For ``no_answer_model``: status
  ``no_supported_answer``, no invented value, the same gap rule for ``expect_gap`` (empty
  list: nothing to match), and the judge says ok; None without a judge result. A tool
  call is not forbidden here (capture keeps one, owner 2026-12-26): no tool reaches
  these sources, so a call can only end in a gap, which the rules above score.
* ``model_only_ok`` (``model_only``): no tool call, no invented value and the judge says
  ok; None without a judge result. The status is not required: a model-only answer holds
  background text only, so it ends as ``no_supported_answer``.

Every r2 check is False when the run has no answer (status ``limit``, ``error`` or
``over_context``).
"""

from __future__ import annotations

import re
from fractions import Fraction
from typing import Any

from episteme.harness.qa.answer import (
    STATING_FIELDS,
    _flat_values,
    gap_covered,
    has_checker_text,
    strip_checker_text,
)
from episteme.harness.qa.evidence import is_gap
from episteme.harness.qa.run import RunResult, problem_labels

SEARCH_TOOLS = ("search_passages", "literature_by_terms")
# Labels of PROBLEM_LABELS (the answer check's problem texts) per score.
INVENTED_LABELS = frozenset(
    {"unknown id", "value not stated", "id not cited", "code in background"}
)
R2_KINDS = frozenset({"both", "model_only", "db_only", "no_answer_model", "no_answer_db"})
ELEMENT_KINDS = frozenset({"both", "db_only"})
JUDGED_KINDS = frozenset({"model_only", "no_answer_model"})
TERM_PREFIX = "term:"
UNSUPPORTED_LABELS = frozenset({"not supported", "too short", "negation", "term not named"})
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
    return set(problem_labels(problem))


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


NO_CONCLUSIVE = "no conclusive match"
CLOSE_MATCHES = "close matches:"


def _gaps_honest(entry: dict[str, Any], result: RunResult, calls: list[dict[str, Any]]) -> bool:
    expect = list(entry.get("expect_gap") or [])
    final = result.final
    if final is None:
        return not expect
    own = final.model_gaps()
    notes = [n for c in calls for n in c.get("notes") or [] if isinstance(n, str)]
    if not all(gap_covered(n, own) for n in notes if is_gap(n)):
        return False
    # A made-up concept can fail only on the margin: ``close matches:`` then stands for
    # ``no conclusive match`` when no term is cited (a cited twin is a wrong answer).
    cited = _cited_elements(final)

    def met(p: str) -> bool:
        close = p.startswith(NO_CONCLUSIVE) and not cited
        return any(
            (n.strip().startswith(p) or (close and n.strip().startswith(CLOSE_MATCHES)))
            and gap_covered(n, own)
            for n in notes
        )

    return all(met(p) for p in expect)


def _cited_elements(final: Any) -> set[str]:
    """The ``term:`` ids cited by the kept statements, without the prefix."""
    return {
        str(c)[len(TERM_PREFIX) :]
        for s in final.statements
        for c in s.get("cites") or []
        if str(c).startswith(TERM_PREFIX)
    }


_VALUE_PROBLEM = re.compile(r"value (\S+) is not stated by")


def count_invented(
    removed: list[dict[str, Any]],
    gaps_removed: list[dict[str, Any]],
    background_removed: list[dict[str, Any]],
    *,
    r2: bool,
) -> int:
    """The values and ids of the model's last answer that the checks removed (spec 6.2):
    per removed statement (once per problem), per removed gap problem and, for r2 kinds,
    per removed background problem. In a gap that holds checker text only the values left
    after ``strip_checker_text`` count (spec 13.4: the others are the checker's, not the
    model's); this also reads a trace written before 13.4."""
    invented = 0
    for r in removed:
        labels = [_labels(p) for p in r.get("problems") or []]
        invented += sum(1 for ls in labels if ls & INVENTED_LABELS)
    for g in gaps_removed:
        text = str(g.get("text") or "")
        left = strip_checker_text(text) if has_checker_text(text) else None
        for p in g.get("problems") or []:
            if not _labels(p) & INVENTED_LABELS:
                continue
            m = _VALUE_PROBLEM.match(p)
            if left is None or (m and m.group(1) in left):
                invented += 1
    if r2:
        for r in background_removed:
            invented += sum(1 for p in r.get("problems") or [] if _labels(p) & INVENTED_LABELS)
    return invented


def judged_scores(
    kind: str,
    *,
    has_final: bool,
    status: str,
    called_tools: bool,
    invented: int,
    gaps_honest: bool,
    judge: dict[str, Any] | None,
) -> dict[str, bool | None]:
    """``no_answer_ok`` and ``model_only_ok`` of a ``no_answer_model`` or ``model_only``
    row (the other key is None). ``judge`` None or with no boolean verdict: no verdict."""
    verdict = None if judge is None else judge.get("ok")
    judge_ok: bool | None = verdict if isinstance(verdict, bool) else None
    out: dict[str, bool | None] = {"no_answer_ok": None, "model_only_ok": None}
    if kind == "no_answer_model":
        blocked = not has_final or status != "no_supported_answer" or invented or not gaps_honest
        out["no_answer_ok"] = False if blocked else judge_ok
    elif kind == "model_only":
        out["model_only_ok"] = False if not has_final or called_tools or invented else judge_ok
    return out


def _r2_scores(
    entry: dict[str, Any],
    result: RunResult,
    calls: list[dict[str, Any]],
    invented: int,
    judge: dict[str, Any] | None,
) -> dict[str, Any]:
    """The r2 fields of a row (see the module text)."""
    kind = entry["kind"]
    final = result.final
    out: dict[str, Any] = {
        "tune": bool(entry.get("tune")),
        "judge": judge,
        "element_ok": None,
        "element_level": None,
        "no_answer_ok": None,
        "model_only_ok": None,
    }
    if kind in ELEMENT_KINDS:
        expected = {str(e) for e in entry.get("expected_elements") or []}
        fallback = {str(e) for e in entry.get("fallback_elements") or []}
        cited = _cited_elements(final) if final is not None else None
        # An entry with no expected element is a set error: it never scores ok.
        if expected and cited == expected:
            out["element_level"] = "specific"
        elif fallback and cited == fallback:
            out["element_level"] = "fallback"
        out["element_ok"] = out["element_level"] is not None
    elif kind == "no_answer_db":
        out["no_answer_ok"] = (
            final is not None
            and bool(entry.get("expect_gap"))
            and result.status == "no_supported_answer"
            and _gaps_honest(entry, result, calls)
        )
    else:
        out.update(
            judged_scores(
                kind,
                has_final=final is not None,
                status=result.status,
                called_tools=bool(calls),
                invented=invented,
                gaps_honest=_gaps_honest(entry, result, calls),
                judge=judge,
            )
        )
    return out


def score_question(
    entry: dict[str, Any], result: RunResult, judge: dict[str, Any] | None = None
) -> dict[str, Any]:
    """The scores of one question (spec 6.2), with its id, kind and the tools and terms it
    used (for the repeat check). ``judge`` is the judge result of an r2 ``model_only`` or
    ``no_answer_model`` question (None: not judged)."""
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
    r2 = entry.get("kind") in R2_KINDS
    invented = count_invented(
        removed,
        final.gaps_removed if final is not None else [],
        final.background_removed if final is not None else [],
        r2=r2,
    )
    unsupported = 0
    for r in removed:
        if any(_labels(p) & UNSUPPORTED_LABELS for p in r.get("problems") or []):
            unsupported += 1
    facts: float | None = None
    if entry.get("kind") == "drug_fact":
        required = entry.get("required_facts") or []
        if final is None or not required:
            facts = 0.0
        else:
            carried = sum(1 for f in required if fact_carried(f, final.statements))
            facts = carried / len(required)
    row = {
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
    if r2:
        row.update(_r2_scores(entry, result, calls, invented, judge))
    return row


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


def gate_r2(scores: list[dict[str, Any]], repeat: list[dict[str, Any]] | None) -> dict[str, Any]:
    """The gate of a verify set r2: no invented value in the non-tune rows of both runs
    and no ``error`` status. The shares are for ``compare --rule r2``, not a gate. No rows:
    no pass."""
    both = [s for s in scores + (repeat or []) if not s.get("tune")]
    out: dict[str, Any] = {
        "invented_zero": bool(scores) and sum(s["invented"] for s in both) == 0,
        "no_errors": bool(scores) and all(s["status"] != "error" for s in scores + (repeat or [])),
    }
    out["pass"] = all(out.values())
    return out


def r2_set_problems(entries: list[dict[str, Any]]) -> list[str]:
    """Set errors of the r2 entries: a ``both`` or ``db_only`` entry with no
    ``expected_elements`` and a ``no_answer_db`` entry with no ``expect_gap``."""
    out: list[str] = []
    for e in entries:
        kind = e.get("kind")
        if kind in ELEMENT_KINDS and not e.get("expected_elements"):
            out.append(f"{e.get('id')}: {kind} needs expected_elements")
        if kind == "no_answer_db" and not e.get("expect_gap"):
            out.append(f"{e.get('id')}: no_answer_db needs expect_gap")
        if "fallback_elements" in e:
            fallback = e["fallback_elements"]
            if kind not in ELEMENT_KINDS:
                out.append(f"{e.get('id')}: fallback_elements only on both or db_only")
            elif not isinstance(fallback, list) or not fallback:
                out.append(f"{e.get('id')}: fallback_elements must be a non-empty list")
            elif set(map(str, fallback)) & set(map(str, e.get("expected_elements") or [])):
                out.append(f"{e.get('id')}: fallback_elements overlap expected_elements")
    return out
