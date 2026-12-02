"""The typed answer of the question-answering harness and its post-answer checks (spec 5.4).

The model returns an ``Answer``: statements with the evidence ids they cite, the gaps,
and a status. ``check_answer`` runs the deterministic checks and returns retry messages
for the model (empty = pass). ``finalize`` runs after the last retry: it removes the
statements that still fail, adds the gaps the answer must carry, attaches the provenance
and confidence basis of the cited evidence, and renders the text. No model call.

Checks per statement:

1. it cites at least one id, and every id is in the evidence store of this run;
2. every number, date and id in it is stated by its cited evidence (its id without a
   final ``#<n>``, its text, and the provenance fields in ``STATING_FIELDS``) or by the
   question (the ``check.py`` scanner);
3. its content words overlap the text of its cited evidence by at least ``min_overlap``;
4. each cited evidence item has a provenance and a ``confidence_basis``.

Checks of the whole answer: every gap note of the store is in ``gaps``; the status
``no_supported_answer`` has no statements.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, field_validator

from episteme.harness.check import _scan, _stated
from episteme.harness.qa.evidence import GAP_PREFIXES, Evidence, EvidenceStore

# The harness's gap when ``finalize`` removes a statement (a GAP_PREFIXES entry).
REMOVED_GAP = "a statement was removed: not supported by the sources"

_PREFIX = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s*:\s*(.+)$", re.DOTALL)
# Split at a comma or semicolon only when an id prefix (``word:``) follows, so a record
# key that holds a comma (a multi-value key of the regulatory loader) stays whole.
_SPLIT = re.compile(r"[,;](?=[\s\[\](){}'\"`]*[A-Za-z_][A-Za-z0-9_]*\s*:)")
# A passage ordinal or a claim counter at the end of an id (``#3``): not a stated value.
_ORD = re.compile(r"#\d+$")
# The provenance fields that state values (identity, release, year). Scores, ranks and
# passage ordinals are not stated values: ``ord: 42`` must not let "42 adults" pass.
STATING_FIELDS: tuple[str, ...] = (
    "record_key",
    "release",
    "value",
    "article_id",
    "pmid",
    "pmcid",
    "doi",
    "year",
    "descriptor_ui",
)
_STRIP = " \t\r\n[](){}'\"`"
_WORD = re.compile(r"[a-z]+")
_TOKEN = re.compile(r"[a-z0-9]+")
_SIBILANT_ES = ("ses", "xes", "zes", "ches", "shes")
_STOP = frozenset(
    """
    a about above after again against all also am an and any are as at be because been
    before being below between both but by can could did do does doing down during each
    few for from further had has have having he her here hers him his how i if in into is
    it its itself just may me might more most must my no nor not of off on once only or
    other our ours out over own per same she should so some such than that the their
    theirs them then there these they this those through to too under until up upon us
    very was we were what when where which while who whom why will with within without
    would you your
    """.split()
)


def parse_cites(raw: list[str]) -> list[str]:
    """The evidence ids of ``raw``, one by one, each once, in order.

    One entry may hold several ids (``"[pmcid:A, pmcid:B]"``): it is split at each comma or
    semicolon that an id prefix (``word:``) follows, so a record key that holds a comma
    stays whole. Brackets, quotes and spaces around each id are removed. The prefix before
    the first colon is lower-cased and the space around that colon is removed; the rest of
    the id keeps its case."""
    out: list[str] = []
    for entry in raw:
        for part in _SPLIT.split(entry or ""):
            token = part.strip(_STRIP)
            if not token:
                continue
            m = _PREFIX.match(token)
            if m:
                token = f"{m.group(1).lower()}:{m.group(2).strip()}"
            if token not in out:
                out.append(token)
    return out


class Statement(BaseModel):
    text: str
    cites: list[str]

    @field_validator("cites", mode="before")
    @classmethod
    def _parse(cls, value: Any) -> Any:
        if isinstance(value, str):
            value = [value]
        if isinstance(value, list) and all(isinstance(v, str) for v in value):
            return parse_cites(value)
        return value


class Answer(BaseModel):
    statements: list[Statement]
    gaps: list[str]
    status: Literal["answered", "no_supported_answer"]


@dataclass
class StatementFinding:
    index: int  # 1-based, as the retry message names it
    problems: list[str]


@dataclass
class FinalAnswer:
    statements: list[dict[str, Any]]
    removed: list[dict[str, Any]]
    gaps: list[str]
    status: str
    text: str = field(default="")


# -- word handling -------------------------------------------------------------------
def _stem(word: str) -> str:
    """Simple suffix stemming: ``ies`` -> ``y``, then ``ing``, ``ed``, ``es`` (after s, x,
    z, ch, sh) or ``s`` (not ``ss``); then a final ``e``. A stem keeps at least 3 letters.
    The final ``e`` goes so that ``case``/``cases`` and ``use``/``used`` match."""
    w = word
    if w.endswith("ies") and len(w) > 4:
        w = w[:-3] + "y"
    elif w.endswith("ing") and len(w) > 5:
        w = w[:-3]
    elif w.endswith("ed") and len(w) > 4:
        w = w[:-2]
    elif w.endswith(_SIBILANT_ES) and len(w) > 4:
        w = w[:-2]
    elif w.endswith("s") and not w.endswith("ss") and len(w) > 3:
        w = w[:-1]
    if w.endswith("e") and len(w) > 3:
        w = w[:-1]
    return w


def _content_words(text: str) -> set[str]:
    return {_stem(w) for w in _WORD.findall(text.lower()) if w not in _STOP and len(w) > 1}


def _key_words(text: str) -> set[str]:
    """Content words and numbers, for the gap match."""
    return {_stem(w) for w in _TOKEN.findall(text.lower()) if w not in _STOP}


# -- evidence of a statement ---------------------------------------------------------
def _flat_values(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, dict):
        return [s for v in value.values() for s in _flat_values(v)]
    if isinstance(value, (list, tuple, set)):
        return [s for v in value for s in _flat_values(v)]
    return [str(value)]


def _has_provenance(e: Evidence) -> bool:
    return bool(_flat_values(e.provenance))


def _cited(statement: Statement, store: EvidenceStore) -> tuple[list[Evidence], list[str]]:
    """The cited evidence found in the store and the ids not found."""
    found: list[Evidence] = []
    unknown: list[str] = []
    for eid in statement.cites:
        e = store.get(eid)
        if e is None:
            unknown.append(eid)
        else:
            found.append(e)
    return found, unknown


def _unstated(text: str, evidence: list[Evidence], question: str) -> list[str]:
    """The numbers, dates and ids of ``text`` that neither the cited evidence (id without
    a final ``#<n>``, text, ``STATING_FIELDS`` of the provenance) nor the question
    states."""
    hay = [question]
    for e in evidence:
        prov = e.provenance or {}
        hay.extend(
            (_ORD.sub("", e.id), e.text, *_flat_values([prov.get(k) for k in STATING_FIELDS]))
        )
    stated = _stated("\n".join(hay))
    out: list[str] = []
    for _, key, written, _, _ in sorted(_scan(text), key=lambda t: t[3]):
        if key[0] == "dates":
            ok = any(("date", d) in stated for d in key[1])
        else:
            ok = key in stated
        if not ok and written not in out:
            out.append(written)
    return out


def _overlap(text: str, evidence: list[Evidence]) -> float:
    words = _content_words(text)
    if not words:
        return 0.0
    support: set[str] = set()
    for e in evidence:
        support |= _content_words(e.text)
    return len(words & support) / len(words)


def _problems(
    statement: Statement, store: EvidenceStore, question: str, min_overlap: float
) -> list[str]:
    if not statement.cites:
        return ["no citation; cite at least one id from the tool results"]
    evidence, unknown = _cited(statement, store)
    # A cited id written into the text (``... [pmcid:PMC1#4]``) is a citation, not a value.
    text = statement.text
    for eid in statement.cites:
        text = re.sub(re.escape(eid), " ", text, flags=re.IGNORECASE)
    problems = [
        f"unknown id {eid}; cite only ids exactly as the tool results give them" for eid in unknown
    ]
    if not evidence:
        return problems
    for value in _unstated(text, evidence, question):
        problems.append(
            f"value {value} is not stated by the cited evidence; "
            "write only values that the cited result states"
        )
    overlap = _overlap(text, evidence)
    if overlap < min_overlap:
        problems.append(
            f"not supported by the cited evidence (word overlap {overlap:.2f}, "
            f"needs {min_overlap:.2f}); keep to what the cited result says"
        )
    for e in evidence:
        if not _has_provenance(e):
            problems.append(f"cited {e.id} has no provenance; cite another result")
        elif not e.confidence_basis:
            problems.append(f"cited {e.id} has no confidence basis; cite another result")
    return problems


def statement_findings(
    answer: Answer, store: EvidenceStore, question: str, min_overlap: float
) -> list[StatementFinding]:
    """The problems of each statement that fails a check (statements that pass are not
    listed)."""
    out: list[StatementFinding] = []
    for i, statement in enumerate(answer.statements, start=1):
        problems = _problems(statement, store, question, min_overlap)
        if problems:
            out.append(StatementFinding(i, problems))
    return out


# -- answer level --------------------------------------------------------------------
def _gap_covered(note: str, gaps: list[str]) -> bool:
    """True when one entry of ``gaps`` holds ``note`` itself or all its key words after
    the prefix (all key words of the note when nothing follows the prefix)."""
    flat = " ".join(note.lower().split())
    if any(flat in " ".join(g.lower().split()) for g in gaps):
        return True
    stripped = note.strip()
    prefix = next((p for p in GAP_PREFIXES if stripped.startswith(p)), "")
    keys = _key_words(stripped[len(prefix) :]) or _key_words(stripped)
    return bool(keys) and any(keys <= _key_words(g) for g in gaps)


def _missing_gaps(answer: Answer, store: EvidenceStore) -> list[str]:
    return [n for n in store.gap_notes() if not _gap_covered(n, answer.gaps)]


def check_answer(
    answer: Answer, store: EvidenceStore, question: str, min_overlap: float
) -> list[str]:
    """The retry messages for ``answer``; empty when it passes every check."""
    messages = [
        f"statement {f.index}: " + "; ".join(f.problems)
        for f in statement_findings(answer, store, question, min_overlap)
    ]
    messages += [
        f"gaps: the tool note {note!r} is missing; list it in gaps"
        for note in _missing_gaps(answer, store)
    ]
    if answer.status == "no_supported_answer" and answer.statements:
        messages.append(
            "status: no_supported_answer must have no statements; "
            "use status answered or remove the statements"
        )
    return messages


# -- final answer --------------------------------------------------------------------
def finalize(
    answer: Answer, store: EvidenceStore, question: str, min_overlap: float
) -> FinalAnswer:
    """The answer after the checks: failing statements removed (with the gap
    ``REMOVED_GAP``), gap notes the model left out added as written, provenance and
    confidence basis attached. The status is ``answered`` when a statement remains."""
    failing = {
        f.index: f.problems for f in statement_findings(answer, store, question, min_overlap)
    }
    kept: list[dict[str, Any]] = []
    removed: list[dict[str, Any]] = []
    for i, statement in enumerate(answer.statements, start=1):
        if i in failing:
            removed.append(
                {
                    "index": i,
                    "text": statement.text,
                    "cites": list(statement.cites),
                    "problems": failing[i],
                }
            )
            continue
        evidence, _ = _cited(statement, store)
        kept.append(
            {
                "text": statement.text,
                "cites": list(statement.cites),
                "provenance": [{"id": e.id, **e.provenance} for e in evidence],
                "confidence_basis": [e.confidence_basis for e in evidence],
            }
        )
    gaps = list(answer.gaps) + _missing_gaps(answer, store)
    if removed and REMOVED_GAP not in gaps:
        gaps.append(REMOVED_GAP)
    status = "answered" if kept else "no_supported_answer"
    final = FinalAnswer(statements=kept, removed=removed, gaps=gaps, status=status)
    final.text = render(final)
    return final


def render(final: FinalAnswer) -> str:
    """The answer as text: numbered statements with their ids in brackets, then the
    gaps."""
    if final.statements:
        lines = [
            f"{i}. {s['text']} [{', '.join(s['cites'])}]"
            for i, s in enumerate(final.statements, start=1)
        ]
    else:
        lines = ["No supported answer."]
    if final.gaps:
        lines += ["", "Gaps:", *(f"- {g}" for g in final.gaps)]
    return "\n".join(lines)
