"""The typed answer of the question-answering harness and its post-answer checks (spec 5.4).

The model returns an ``Answer``: statements with the evidence ids they cite, the gaps,
and a status. ``check_answer`` runs the deterministic checks and returns retry messages
for the model (empty = pass). ``finalize`` runs after the last retry: it removes the
statements that still fail, adds the gaps the answer must carry, attaches the provenance
and confidence basis of the cited evidence, and renders the text. No model call.

Checks per statement:

1. it cites at least one id, and every id is in the evidence store of this run (an id
   that differs only in case resolves when exactly one store id matches); an id written
   in its text is also in its cites;
2. every number, date and id in it is stated by its cited evidence (its id without a
   final ``#<n>``, its text, and the provenance fields in ``STATING_FIELDS``) or by the
   question: the ``check.py`` scanner, plus decimals and single digits with a unit or
   ``n =`` (ruling R9) and bare MeSH descriptor UIs. A statement with no known cited
   evidence is scanned against the question only, so its values still count;
3. it has at least 2 content words, and they overlap the text of its cited evidence by
   at least ``min_overlap``; a negation in it is also in the cited evidence. When every
   cited evidence item is a ``term:`` item (a ``find_terms`` element), the statement must
   name the label or the bare element id of a cited term (case and runs of space ignored),
   and the support is the cited evidence, the question and the words that describe a
   lookup result (``TERM_META_WORDS``: term, id, label, entry ...);
4. each cited evidence item has a provenance and a ``confidence_basis``.

Checks of the whole answer: every number, date and id of a gap the model wrote is stated
by the question, a tool note or any evidence of the store (the same scan); a gap that holds
checker text is the format problem ``checker text in gap``; every gap note
of the store is covered by the model's gaps that pass; the status ``no_supported_answer``
has no statements.

The model may also give ``background``: general medical knowledge that no tool result
states. It is never cited and never counts for the status. ``background_findings`` rejects
an item that holds an id or a code (``citation in background``: codes come from tool results
only), a quoted span of 4 words or more (``quote in background``), or a number that a tool
result states (``tool value in background``: a sourced value is cited, not put in
background; a format problem, not an invented value). A number, a unit, a year or a date
that no tool result states is not rejected (owner rule 2026-12-27: numbers are not banned
to stop invented values). ``finalize`` removes the rejected items and renders the rest
under ``BACKGROUND_HEADING``.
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
# The heading of the background part in the rendered answer.
BACKGROUND_HEADING = "Background (not sourced; model knowledge)"

_PREFIX = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s*:\s*(.+)$", re.DOTALL)
_ID_START = r"[A-Za-z_][A-Za-z0-9_]*\s*:"
# Split at a comma or semicolon that an id prefix (``word:``) or a bare ``PMC<n>``
# follows, or at a space that an id prefix follows. A record key that holds a comma (a
# multi-value key of the regulatory loader) stays whole.
_SPLIT = re.compile(
    rf"[,;](?=[\s\[\](){{}}'\"`]*(?:{_ID_START}|PMC\d))|\s+(?=[\[({{'\"`]*{_ID_START})"
)
_BARE_PMC = re.compile(r"^PMC\d+$", re.IGNORECASE)
# A passage ordinal or a claim counter at the end of an id (``#3``): not a stated value.
_ORD = re.compile(r"#\d+$")
# The evidence id prefix of a ``find_terms`` element (``term:<element_id>``).
TERM_EVIDENCE_PREFIX = "term:"
# Words that describe a lookup result, not a medical claim ("the term id is ..."). In a
# statement that cites only ``term:`` evidence they count as supported.
TERM_META_WORDS = (
    "term id identifier label labeled labelled name named entry code stable descriptor "
    "element ontology"
)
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
# Id prefixes that a statement text may hold (``pmcid:PMC1``, ``trials:NCT…``). The
# prefixes of the store ids of the run are added at check time.
ID_PREFIXES: tuple[str, ...] = (
    "pmid",
    "pmcid",
    "doi",
    "mesh",
    "translate_question",
    "find_terms",
    "search_passages",
    "literature_by_terms",
    "literature_by_substance",
    "resolve_entity",
    "approval_status",
    "safety_actions",
    "current_label",
    "label_section_text",
    "label_changes",
    "trials",
    "faers_counts",
)
_TEXT_ID = re.compile(r"(?<![\w:/.#-])([A-Za-z_][A-Za-z0-9_]*):([^\s\[\](),;]+)")
_TEXT_PMC = re.compile(r"(?<![\w:/.#-])PMC\d+(?![\w#])")
# A Reactome stable id written bare (``R-HSA-109582``; the pattern of the background value
# check). It must be a cited or known id (controller ruling R14).
_TEXT_REACTOME = re.compile(r"(?<![\w:/.#-])R-[A-Z]{3}-\d+(?![\w#-])")
_DESCRIPTOR_UI = re.compile(r"(?<![\w:/.#-])[DC]\d{6,9}(?![\w#])")
# Controller ruling R9: a decimal is always an exact value; a single digit is one when a
# unit or percent follows it or ``n =`` comes before it. A plain count ("3 studies") is
# not checked.
_DECIMAL = re.compile(r"(?<![\w.])\d+\.\d+(?!\w|\.\d)")
_UNIT_DIGIT = re.compile(
    r"(?<![\w.,])(\d)\s?(?:mg|mcg|µg|μg|g|kg|ml|mL|l|L|mmol|µmol|μmol|%|h|hours?|days?"
    r"|weeks?|months?|years?|IU|U)(?![A-Za-z])"
)
_N_DIGIT = re.compile(r"\bn\s*=\s*(\d)(?![\d.])", re.IGNORECASE)
_HAY_DIGIT = re.compile(r"(?<![\d.])\d(?!\d|\.\d)")
_INTEGER = re.compile(r"(?<![\w.])(?:\d{1,3}(?:,\d{3})+|\d{2,})(?!\w|\.\d)")
# The ``_VALUE_*`` unit, count, frequency, year and date patterns below are not used by any
# background check any more (owner 2026-12-27: no number ban); ``_VALUE_CODE`` is still part
# of ``_id_tokens``, which both the harness and ``sft.checks.check_background`` read.
# Dose and unit words. A number that one of these follows is an exact value, also in
# ``background`` (a bare number such as "type 2" or "chromosome 21" is not).
DOSE_UNITS: tuple[str, ...] = (
    "mg",
    "mcg",
    "µg",
    "μg",
    "ug",
    "ng",
    "pg",
    "kg",
    "ml",
    "dl",
    "iu",
    "units?",
    "meq",
    "mmol",
    "µmol",
    "μmol",
    "mol",
    "mmhg",
    "percent",
    "per cent",
    "%",
    "mg/kg",
    "tablets?",
    "capsules?",
    "doses?",
    "puffs?",
    "(?:milli|micro|nano|kilo)?grams?",
    "(?:milli|micro)?litres?",
    "(?:milli|micro)?liters?",
    "international units?",
    "(?:milli|micro)?moles?",
)
# A single-letter unit (g, l, u) is too short to trust: "Type 2 U-shaped", "stage 2 L-dopa"
# are not doses. It counts joined to the number ("5g", "2L") when no hyphen or letter
# follows; or after one space when "/", a closing mark, the end or a dose word follows
# ("10 g/day", "2 L of fluid", "5 g."), but not "chromosome 21 g bands".
_SINGLE_UNIT = (
    r"(?:(?<=\d)[glLuU](?![-\w])"
    r"|\s[glLuU](?:(?=/)|(?=\s*(?:[.,;:)]|$))"
    r"|(?=\s(?:of|per|daily|twice|once|every|orally|by|iv|a day)\b)))"
)
# Durations ("2 weeks", "1 to 2 hours") are not flagged: they are descriptive course of
# illness (controller ruling R8, round 2). Recheck when a later round sets another rule.
_UNIT_PART = "|".join(u if any(c in u for c in "?(") else re.escape(u) for u in DOSE_UNITS)
_NUMBER = r"(?<![\w.,])\d+(?:[.,]\d+)*"
_VALUE_UNIT = re.compile(
    rf"{_NUMBER}\s?(?:{_UNIT_PART})(?![A-Za-z])|{_NUMBER}{_SINGLE_UNIT}", re.IGNORECASE
)
# A count of 3 digits or more (ruling R7) is a value; "1 in 3", "type 2", "trisomy 21" pass.
_VALUE_COUNT = re.compile(r"(?<![\w.])(?:\d{1,3}(?:,\d{3})+|\d{3,})(?![\w]|\.\d)")
_VALUE_FREQUENCY = re.compile(
    r"(?<![\w.,])\d+\s?(?:x|times)?\s?(?:per day|a day|/day|daily|per week|a week|weekly"
    r"|per hour|hourly)\b",
    re.IGNORECASE,
)
# A year, a range ("1990-2000") and a decade ("1990s") are values.
_VALUE_YEAR = re.compile(r"(?<![\w.,/])(?:18|19|20)\d{2}s?(?![\w/])")
_MONTHS = (
    "Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|June?|July?|Aug(?:ust)?"
    "|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?"
)
_VALUE_DATE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}\b|\b\d{1,2}/\d{1,2}/\d{2,4}\b"
    rf"|\b(?:{_MONTHS})\.?\s+\d{{1,2}}(?:st|nd|rd|th)?\b"
    rf"|\b\d{{1,2}}(?:st|nd|rd|th)?\s+(?:{_MONTHS})\b"
)
# Codes that are not ``word:key`` ids: trial, ICD-like, dbSNP and DOI codes.
_VALUE_CODE = re.compile(
    r"\bNCT\d{8}\b|(?<![\w.])[A-Z]\d{2}\.\d{1,4}\b|\brs\d{4,}\b|\b10\.\d{4,}/\S+"
    r"|\bR-[A-Z]{3}-\d+\b"
)
# An ontology id written as ``PREFIX:digits`` (HP:0000256, MONDO:0009061, GO:0006606).
_ONTOLOGY_ID = re.compile(r"(?<![\w:/.#-])[A-Z][A-Za-z]{1,9}:\d{3,}(?!\w)")
# An ontology id in a gap, also written as ``term:<id>``; group 1 is the bare id.
_GAP_ONTOLOGY_ID = re.compile(
    r"(?<![\w:/.#-])(?:term:)?([A-Z][A-Za-z]{1,9}:\d{3,})(?!\w)", re.IGNORECASE
)
# An ATC code (A10BA02).
_ATC = re.compile(r"(?<![\w.])[A-Z]\d{2}[A-Z]{2}\d{2}(?!\w)")
# A code-system word: a code that follows it within a few words is a code, not a number.
# The plain words "code" and "concept" need a mixed letter-digit token or 5 digits.
_CODE_SYSTEM_WORD = re.compile(
    r"\b(?:LOINC|SNOMED|RxNorm|ATC|ICD(?:-?\d+)?|UMLS|CUI|NDC|UNII|EDQM)\b", re.IGNORECASE
)
_CODE_PLAIN_WORD = re.compile(r"\b(?:code|concept)\b", re.IGNORECASE)
_TWO_DIGITS = re.compile(r"(?:\D*\d){2}")
_MIXED_CODE = re.compile(r"(?=.*[A-Za-z])(?=.*\d)|(?=.*\d)(?=.*[.-])|\d{5,}")
_CODE_WINDOW_SYSTEM = 5
_CODE_WINDOW_PLAIN = 3
_QUOTED = re.compile(r"\"([^\"]*)\"|“([^”]*)”")
_QUOTE_MIN_WORDS = 4
_NEGATION = re.compile(r"\b(?:no|not|nor|without|never|none|cannot)\b|n't\b")
_STRIP = " \t\r\n[](){}'\"`"
_WORD = re.compile(r"[a-z]+")
_TOKEN = re.compile(r"[a-z0-9]+")
_SIBILANT_ES = ("ses", "xes", "zes", "ches", "shes")
_SIS_PLURAL = ("yses", "eses", "noses")  # analyses -> analysis, diagnoses -> diagnosis
_STOP = frozenset(
    """
    a about above after again against all also am an and any are as at be because been
    before being below between both but by can could did do does doing down during each
    few for from further had has have having he her here hers him his how i if in into is
    it its itself just may me might more most must my of off on once only or other our
    ours out over own per same she should so some such than that the their theirs them
    then there these they this those through to too under until up upon us very was we
    were what when where which while who whom why will with within would you your
    """.split()
)
_EXCERPT_CHARS = 40
# Singular words that end like a plural. A suffix rule (-as, -ens) would also catch
# medical plurals (edemas, carcinomas, specimens), so these are listed.
_KEEP = frozenset({"bias", "lens", "atlas", "alias", "pancreas", "canvas"})


def parse_cites(raw: list[str], *, keep_repeats: bool = False) -> list[str]:
    """The evidence ids of ``raw``, one by one, each once, in order (with ``keep_repeats``,
    each as often as written, so ``finalize`` can report a repeat).

    One entry may hold several ids (``"[pmcid:A, pmcid:B]"``, ``"pmcid:A pmcid:B"``). It
    is split at each comma or semicolon that an id prefix (``word:``) or a bare ``PMC<n>``
    follows, and at each space that an id prefix follows, so a record key that holds a
    comma stays whole. Brackets, quotes and spaces around each id are removed. The prefix
    before the first colon is lower-cased and the space around that colon is removed; the
    rest of the id keeps its case. A bare ``PMC<n>`` becomes ``pmcid:PMC<n>``."""
    out: list[str] = []
    for entry in raw:
        for part in _SPLIT.split(entry or ""):
            token = part.strip(_STRIP)
            if not token:
                continue
            m = _PREFIX.match(token)
            if m:
                token = f"{m.group(1).lower()}:{m.group(2).strip()}"
            elif _BARE_PMC.match(token):
                token = f"pmcid:{token.upper()}"
            if keep_repeats or token not in out:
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
            return parse_cites(value, keep_repeats=True)
        return value


class Answer(BaseModel):
    statements: list[Statement]
    gaps: list[str]
    status: Literal["answered", "no_supported_answer"]
    background: list[str] = []


@dataclass
class StatementFinding:
    index: int  # 1-based, as the retry message names it
    problems: list[str]


@dataclass
class FinalAnswer:
    """The answer after ``finalize``. ``gaps`` holds the model's own gaps that passed the
    value scan, then ``gaps_added`` (the tool notes the model left out, and
    ``REMOVED_GAP``). ``gaps_removed`` holds the model's gaps that failed the value scan
    (``index``, ``text``, ``problems``). ``background`` holds the background items that passed
    ``background_findings``; ``background_removed`` the others (``index``, ``text``,
    ``problems``)."""

    statements: list[dict[str, Any]]
    removed: list[dict[str, Any]]
    gaps: list[str]
    status: str
    text: str = field(default="")
    gaps_added: list[str] = field(default_factory=list)
    gaps_removed: list[dict[str, Any]] = field(default_factory=list)
    background: list[str] = field(default_factory=list)
    background_removed: list[dict[str, Any]] = field(default_factory=list)
    # Findings ``repeated``: a statement whose normalized text equals an earlier one
    # (dropped) and a citation id written twice in one statement (reduced to one). Each
    # holds ``index`` (1-based statement), ``text`` and ``problems``.
    repeated: list[dict[str, Any]] = field(default_factory=list)

    def model_gaps(self) -> list[str]:
        """The gaps the model wrote and that ``finalize`` kept."""
        return [g for g in self.gaps if g not in self.gaps_added]


# -- word handling -------------------------------------------------------------------
def _undouble(w: str) -> str:
    """``stopp`` -> ``stop``, ``add`` stays; a double l, s or z stays (``fall``)."""
    if len(w) > 3 and w[-1] == w[-2] and w[-1] not in "aeioulsz":
        return w[:-1]
    return w


def _stem(word: str) -> str:
    """Simple suffix stemming, deterministic. A word of 3 letters or less, and a word that
    ends in ``us``, ``is`` or ``ss`` (``virus``, ``analysis``, ``class``), or is in
    ``_KEEP`` (``bias``, ``lens``), stays. Else the
    first rule that fits:

    * ``yses``/``eses``/``noses`` -> ``-sis`` (``analyses`` -> ``analysis``);
    * ``ies`` -> ``y``;
    * ``ing`` (stem of 3 letters or more), then a final double consonant is undoubled;
    * ``ed`` (stem of 3 letters or more; not ``-eed``, so ``bleed`` and ``exceed`` stay),
      then the same undoubling (``added`` -> ``add``);
    * ``es`` after s, x, z, ch, sh (``viruses`` -> ``virus``);
    * ``s``.

    Then a final ``e`` goes (stem of more than 3 letters), so that ``reduce``,
    ``reduces``, ``reduced`` and ``reducing`` all give ``reduc``."""
    w = word
    if len(w) <= 3 or w.endswith(("us", "is", "ss")) or w in _KEEP:
        return w
    if w.endswith(_SIS_PLURAL):
        return w[:-2] + "is"
    if w.endswith("ies") and len(w) > 4:
        w = w[:-3] + "y"
    elif w.endswith("ing") and len(w) - 3 >= 3:
        w = _undouble(w[:-3])
    elif w.endswith("ed") and not w.endswith("eed") and len(w) - 2 >= 3:
        w = _undouble(w[:-2])
    elif w.endswith(_SIBILANT_ES) and len(w) > 4:
        w = w[:-2]
    elif w.endswith("s"):
        w = w[:-1]
    if w.endswith("e") and len(w) > 3:
        w = w[:-1]
    return w


def _content_words(text: str) -> set[str]:
    return {_stem(w) for w in _WORD.findall(text.lower()) if w not in _STOP and len(w) > 1}


def _key_words(text: str) -> set[str]:
    """Content words and numbers, for the gap match."""
    return {_stem(w) for w in _TOKEN.findall(text.lower()) if w not in _STOP}


def _negated(text: str) -> bool:
    return bool(_NEGATION.search(text.lower()))


def _excerpt(text: str) -> str:
    flat = " ".join(text.split())
    if len(flat) <= _EXCERPT_CHARS:
        return flat
    return flat[:_EXCERPT_CHARS].rstrip() + "…"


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


def _resolve(eid: str, store: EvidenceStore) -> Evidence | None:
    """The evidence of ``eid``; when there is none, the evidence of the one store id that
    equals ``eid`` but for case (none when no id or several ids match)."""
    e = store.get(eid)
    if e is not None:
        return e
    folded = eid.lower()
    matches = [i for i in store.ids() if i.lower() == folded]
    return store.get(matches[0]) if len(matches) == 1 else None


REPEATED = "repeated"
_TRAILING = " \t\r\n.,;:!?"


def _normalize_statement(text: str) -> str:
    """``text`` case-folded, spaces collapsed, closing punctuation removed."""
    return " ".join(text.casefold().split()).rstrip(_TRAILING)


def _merge_cites(entry: dict[str, Any], evidence: list[Evidence]) -> None:
    """Add the items of ``evidence`` that the kept statement ``entry`` does not cite."""
    for e in evidence:
        if e.id in entry["cites"]:
            continue
        entry["cites"].append(e.id)
        entry["provenance"].append({**e.provenance, "id": e.id})
        entry["confidence_basis"].append(e.confidence_basis)
        entry["evidence"].append({"id": e.id, "tool": e.source_tool, "text": e.text})


def _cited(statement: Statement, store: EvidenceStore) -> tuple[list[Evidence], list[str]]:
    """The cited evidence found in the store and the ids not found."""
    found: list[Evidence] = []
    unknown: list[str] = []
    for eid in statement.cites:
        e = _resolve(eid, store)
        if e is None:
            unknown.append(eid)
        elif e not in found:
            found.append(e)
    return found, unknown


def _id_prefixes(store: EvidenceStore) -> set[str]:
    return set(ID_PREFIXES) | {i.split(":", 1)[0].lower() for i in store.ids() if ":" in i}


def _blank_known(text: str, known: list[str]) -> tuple[str, list[tuple[int, int]]]:
    """``text`` with each id of ``known`` (longest first, any case, as a whole token)
    blanked out, and the blanked spans. A key that holds a comma or a space stays whole
    this way, which the token scan cannot do."""
    spans: list[tuple[int, int]] = []
    for eid in sorted(set(known), key=len, reverse=True):
        pat = re.compile(rf"(?<![\w:/.#-]){re.escape(eid)}(?![\w#/-]|\.\w)", re.IGNORECASE)
        for m in pat.finditer(text):
            spans.append((m.start(), m.end()))
        text = pat.sub(lambda m: " " * len(m.group(0)), text)
    return text, spans


def _written_ids(
    text: str, prefixes: set[str], known: tuple[str, ...] | list[str] = ()
) -> tuple[list[str], str]:
    """The ids written in ``text`` (``prefix:value`` with a known prefix, a bare
    ``PMC<n>``, or a bare Reactome stable id as ``term:R-XXX-<n>``) that are not in
    ``known``, and the text with all of them (and the ``known`` ids) blanked out, so the
    value scan and the overlap do not read them."""
    ids: list[str] = []
    text, spans = _blank_known(text, list(known))
    for m in _TEXT_ID.finditer(text):
        if m.group(1).lower() not in prefixes:
            continue
        value = m.group(2).rstrip(".:'\"`")
        if not value:
            continue
        ids.append(f"{m.group(1).lower()}:{value}")
        spans.append((m.start(), m.start() + len(m.group(1)) + 1 + len(value)))
    for m in _TEXT_PMC.finditer(text):
        if any(a <= m.start() < b for a, b in spans):
            continue
        ids.append(f"pmcid:{m.group(0)}")
        spans.append((m.start(), m.end()))
    for m in _TEXT_REACTOME.finditer(text):
        if any(a <= m.start() < b for a, b in spans):
            continue
        ids.append(f"{TERM_EVIDENCE_PREFIX}{m.group(0)}")
        spans.append((m.start(), m.end()))
    chars = list(text)
    for a, b in spans:
        chars[a:b] = " " * (b - a)
    return ids, "".join(chars)


def _hay(evidence: list[Evidence], question: str) -> str:
    """What states values for a statement: the question, and per cited evidence its id
    without a final ``#<n>``, its text and the ``STATING_FIELDS`` of its provenance."""
    hay = [question]
    for e in evidence:
        prov = e.provenance or {}
        hay.extend(
            (_ORD.sub("", e.id), e.text, *_flat_values([prov.get(k) for k in STATING_FIELDS]))
        )
    return "\n".join(hay)


def _unstated(text: str, hay: str) -> list[str]:
    """The numbers, dates and ids of ``text`` that ``hay`` does not state: the tokens of
    the ``check.py`` scanner, decimals, single digits with a unit or ``n =`` (ruling R9),
    and bare MeSH descriptor UIs."""
    stated = _stated(hay)
    found: list[tuple[int, str, bool]] = []
    for _, key, written, start, _ in _scan(text):
        if key[0] == "dates":
            ok = any(("date", d) in stated for d in key[1])
        else:
            ok = key in stated
        found.append((start, written, ok))
    decimals = set(_DECIMAL.findall(hay))
    for m in _DECIMAL.finditer(text):
        found.append((m.start(), m.group(0), m.group(0) in decimals))
    digits = set(_HAY_DIGIT.findall(hay))
    for pat in (_UNIT_DIGIT, _N_DIGIT):
        for m in pat.finditer(text):
            found.append((m.start(1), m.group(1), m.group(1) in digits))
    uis = set(_DESCRIPTOR_UI.findall(hay))
    for m in _DESCRIPTOR_UI.finditer(text):
        found.append((m.start(), m.group(0), m.group(0) in uis))
    out: list[str] = []
    for _, written, ok in sorted(found):
        if not ok and written not in out:
            out.append(written)
    return out


def _support_words(evidence: list[Evidence]) -> set[str]:
    words: set[str] = set()
    for e in evidence:
        words |= _content_words(e.text)
    return words


def _is_term(e: Evidence) -> bool:
    return _ORD.sub("", e.id).lower().startswith(TERM_EVIDENCE_PREFIX)


def _norm_space(text: str) -> str:
    return " ".join(text.casefold().split())


def _names_term(text: str, evidence: list[Evidence]) -> bool:
    """True when ``text`` holds the label or the bare element id of one of the ``term:``
    items of ``evidence`` (case and runs of space ignored; whole words)."""
    flat = _norm_space(text)
    for e in evidence:
        label = _norm_space(str((e.provenance or {}).get("label") or ""))
        bare = _norm_space(_ORD.sub("", e.id)[len(TERM_EVIDENCE_PREFIX) :])
        for name in (label, bare):
            if name and re.search(rf"(?<!\w){re.escape(name)}(?!\w)", flat):
                return True
    return False


def _problems(
    statement: Statement, store: EvidenceStore, question: str, min_overlap: float
) -> list[str]:
    evidence, unknown = _cited(statement, store)
    problems = [
        f"unknown id {eid}; cite only ids exactly as the tool results give them" for eid in unknown
    ]
    if not statement.cites:
        problems.append("no citation; cite at least one id from the tool results")
    known = [*statement.cites, *(e.id for e in evidence)]
    # A passage suffix (``#<ord>``) does not matter here, in either direction.
    cited = {_ORD.sub("", c).lower() for c in known}
    # A cited ``term:<element_id>`` also states its bare element id (``MONDO:0009061``):
    # the text may write it. Only resolved evidence counts, so an unknown cite adds none.
    known += [
        _ORD.sub("", e.id)[len(TERM_EVIDENCE_PREFIX) :]
        for e in evidence
        if _ORD.sub("", e.id).lower().startswith(TERM_EVIDENCE_PREFIX)
    ]
    written, text = _written_ids(statement.text, _id_prefixes(store), known)
    for wid in dict.fromkeys(written):
        if _ORD.sub("", wid).lower() not in cited:
            problems.append(f"id {wid} is written in the text but not cited; cite it or remove it")
    # With no known cited evidence the hay is the question only: the values still count.
    for value in _unstated(text, _hay(evidence, question)):
        problems.append(
            f"value {value} is not stated by the cited evidence; "
            "write only values that the cited result states"
        )
    if not evidence:
        return problems
    terms_only = all(_is_term(e) for e in evidence)
    if terms_only and not _names_term(statement.text, evidence):
        problems.append("name the cited term by its label or id")
    words = _content_words(text)
    if len(words) < 2:
        problems.append(
            "too short to check support (fewer than 2 content words); write a full statement"
        )
    else:
        support = _support_words(evidence)
        if terms_only:
            # A term statement may repeat the question and name the lookup result.
            support |= _content_words(question) | _content_words(TERM_META_WORDS)
        overlap = len(words & support) / len(words)
        if overlap < min_overlap:
            problems.append(
                f"not supported by the cited evidence (word overlap {overlap:.2f}, "
                f"needs {min_overlap:.2f}); keep to what the cited result says"
            )
    if _negated(text) and not any(_negated(e.text) for e in evidence):
        problems.append("the negation is not in the cited evidence; keep to what it says")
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
def gap_covered(note: str, gaps: list[str]) -> bool:
    """True when one entry of ``gaps`` holds ``note`` itself or all its key words after
    the prefix (all key words of the note when nothing follows the prefix)."""
    flat = " ".join(note.lower().split())
    if any(flat in " ".join(g.lower().split()) for g in gaps):
        return True
    stripped = note.strip()
    prefix = next((p for p in GAP_PREFIXES if stripped.startswith(p)), "")
    keys = _key_words(stripped[len(prefix) :]) or _key_words(stripped)
    return bool(keys) and any(keys <= _key_words(g) for g in gaps)


def _missing_gaps(gaps: list[str], store: EvidenceStore) -> list[str]:
    return [n for n in store.gap_notes() if not gap_covered(n, gaps)]


# Text that only the answer check writes into a retry message (spec 13.4 item 2): the word
# overlap of a statement, an unstated value of a gap with the tail of its message, the tail
# of the overlap message and the message of this rule itself. A gap that holds it copies the
# checker, not the tool results. The quoted excerpt that a message puts after
# ``statement N`` / ``gap N`` / ``background N`` goes with it.
CHECKER_TEXT_IN_GAP = (
    "checker text in gap: drop the checker message; say in your own words what is missing"
)
_CHECKER_TEXT = re.compile(
    r"\(word overlap \d+(?:\.\d+)?, needs \d+(?:\.\d+)?\)"
    r"|value \S+ is not stated by the tool results or the question"
    r"|copy the tool note as written"
    r"|keep to what the cited result says"
    r"|checker text in gap(?:: drop the checker message; say in your own words what is missing)?"
)
_QUOTED_EXCERPT = re.compile(r'(?:statement|gap|background) \d+ \(".*?"\)')


def has_checker_text(gap: str) -> bool:
    """True when ``gap`` holds text that the answer check writes into a retry message."""
    return bool(_CHECKER_TEXT.search(gap))


def strip_checker_text(gap: str) -> str:
    """``gap`` without its checker text and the excerpts it quotes: what the model added."""
    return _CHECKER_TEXT.sub(" ", _QUOTED_EXCERPT.sub(" ", gap))


def _gap_hay(store: EvidenceStore, question: str) -> str:
    """What states values for a gap the model wrote: the question, every tool note and
    every evidence item of the store (its id, text and ``STATING_FIELDS``)."""
    evidence = [e for i in sorted(store.ids()) if (e := store.get(i)) is not None]
    return "\n".join([_hay(evidence, question), *(note for _, note in store.notes())])


def _without_stated_ids(gap: str, hay: str) -> str:
    """``gap`` without the ontology ids (``GO:0005739``, also as ``term:GO:0005739``) that
    ``hay`` writes exactly, case ignored: their digits are not values. An id that ``hay``
    does not write stays, so its digits still count as unstated (spec round 3 section 7)."""
    known = {m.group(1).lower() for m in _GAP_ONTOLOGY_ID.finditer(hay)}
    return _GAP_ONTOLOGY_ID.sub(lambda m: " " if m.group(1).lower() in known else m.group(0), gap)


def gap_findings(answer: Answer, store: EvidenceStore, question: str) -> list[StatementFinding]:
    """The gaps of ``answer`` (1-based) with checker text (a format problem, listed first;
    only the text left after ``strip_checker_text`` is scanned) or with a number, date or id
    that no tool note, no evidence of the store and not the question states."""
    if not answer.gaps:
        return []
    hay = _gap_hay(store, question)
    out: list[StatementFinding] = []
    for i, gap in enumerate(answer.gaps, start=1):
        checker = has_checker_text(gap)
        scan = strip_checker_text(gap) if checker else gap
        values = _unstated(_without_stated_ids(scan, hay), hay)
        problems = [CHECKER_TEXT_IN_GAP] if checker else []
        problems += [
            f"value {v} is not stated by the tool results or the question; "
            "copy the tool note as written"
            for v in values
        ]
        if problems:
            out.append(StatementFinding(i, problems))
    return out


def _evidence_numbers(store: EvidenceStore) -> set[str]:
    """The numbers (plain digits) that any evidence item of the store states in its text
    or provenance."""
    out: set[str] = set()
    for i in store.ids():
        e = store.get(i)
        if e is None:
            continue
        for v in (e.text, *_flat_values(e.provenance)):
            out.update(n.replace(",", "") for n in _INTEGER.findall(v))
            out.update(_DECIMAL.findall(v))
    return out


# A name token: letters, an optional hyphen, 1 to 3 digits, then at most two groups of
# letters with up to 3 digits (IL-18, COVID-19, CA-125, miR-155, CYP3A4, HbA1c, H1N1).
# Not a name token: a decimal (HR-0.65), a run of 4 digits or more (PMID-12345678), or a
# token with an id or statistic prefix (PMID, PMC, NCT, LOINC, MIM, HR, OR, RR, CI).
# Each part has a fixed bound, so the match does not backtrack without limit.
_NAME_PREFIX_EXCLUDED = r"(?:PMID|PMCID|PMC|NCT|LOINC|OMIM|MIM|aHR|aOR|HR|OR|RR|CI)-?\d"
_NAME_TOKEN = re.compile(
    rf"(?<![A-Za-z0-9.])(?!{_NAME_PREFIX_EXCLUDED})"
    r"[A-Za-z]{1,12}-?\d{1,3}(?:[A-Za-z]{1,6}\d{0,3}){0,2}(?![A-Za-z0-9]|[.,]\d)"
)


def mask_name_tokens(text: str) -> str:
    """``text`` with each name token (IL-18, CYP3A4) replaced by ``NAME``. Background
    checks use it so that the digits of a name are not read as a value."""
    return _NAME_TOKEN.sub("NAME", text)


def _code_context_tokens(text: str) -> list[str]:
    """The tokens that follow a code-system word (LOINC, SNOMED, RxNorm, ATC, ICD, UMLS,
    CUI, NDC, UNII, EDQM: within 5 words; "code", "concept": within 3 words) and look
    like a code. A bare number such as "type 2" or "in 2027" is not one."""
    out: list[str] = []
    for pattern, window, strict in (
        (_CODE_SYSTEM_WORD, _CODE_WINDOW_SYSTEM, False),
        (_CODE_PLAIN_WORD, _CODE_WINDOW_PLAIN, True),
    ):
        for m in pattern.finditer(text):
            words = re.findall(r"[\w.-]+", text[m.end() :])[:window]
            for w in words:
                w = w.strip(".-")
                if len(w) < 3 or not _TWO_DIGITS.match(w):
                    continue
                if strict and not _MIXED_CODE.match(w):
                    continue
                out.append(w)
    return out


def _id_tokens(text: str) -> list[str]:
    """Every id or code written in a background ``text``."""
    out = [
        m.group(0)
        for p in (_TEXT_ID, _TEXT_PMC, _DESCRIPTOR_UI, _ONTOLOGY_ID)
        for m in p.finditer(text)
    ]
    out += [m.group(0) for p in (_VALUE_CODE, _ATC) for m in p.finditer(text)]
    return out + _code_context_tokens(text)


def _background_problems(text: str, store: EvidenceStore, numbers: set[str]) -> list[str]:
    problems: list[str] = []
    original = text
    text = mask_name_tokens(text)
    lowered = original.lower()
    # An id of this run's store is a format problem (a citation); an id or code that the
    # store does not hold is made up (an invented value): codes come from tool results only.
    held = [i.lower() for i in store.ids()]
    held += [_ORD.sub("", i)[len(TERM_EVIDENCE_PREFIX) :] for i in held if i.startswith("term:")]
    tokens = _id_tokens(original)
    unheld = [t for t in tokens if not any(t.lower() in h for h in held)]
    if unheld:
        problems.append("code in background")
    if any(i in lowered for i in held) or len(unheld) < len(tokens):
        problems.append("citation in background")
    if any(len((a or b).split()) >= _QUOTE_MIN_WORDS for a, b in _QUOTED.findall(text)):
        problems.append("quote in background")
    for token in sorted(tokens, key=len, reverse=True):
        text = text.replace(token, " ")  # the digits of an id are not a tool value
    written = {n.replace(",", "") for n in _INTEGER.findall(text)} | set(_DECIMAL.findall(text))
    if written & numbers:
        problems.append("tool value in background")
    return problems


def background_findings(answer: Answer, store: EvidenceStore) -> list[StatementFinding]:
    """The background items of ``answer`` (1-based) that hold an id or a code, a quoted span
    of 4 words or more, or a number that an evidence item of the store states. A number that
    no tool result states is not a problem."""
    if not answer.background:
        return []
    numbers = _evidence_numbers(store)
    out: list[StatementFinding] = []
    for i, text in enumerate(answer.background, start=1):
        problems = _background_problems(text, store, numbers)
        if problems:
            out.append(StatementFinding(i, problems))
    return out


def _passing_gaps(answer: Answer, failing: set[int]) -> list[str]:
    return [g for i, g in enumerate(answer.gaps, start=1) if i not in failing]


def check_answer(
    answer: Answer,
    store: EvidenceStore,
    question: str,
    min_overlap: float,
) -> list[str]:
    """The retry messages for ``answer``; empty when it passes every check."""
    messages = [
        f'statement {f.index} ("{_excerpt(answer.statements[f.index - 1].text)}"): '
        + "; ".join(f.problems)
        for f in statement_findings(answer, store, question, min_overlap)
    ]
    bad_gaps = gap_findings(answer, store, question)
    messages += [
        f'gap {f.index} ("{_excerpt(answer.gaps[f.index - 1])}"): ' + "; ".join(f.problems)
        for f in bad_gaps
    ]
    messages += [
        f'background {f.index} ("{_excerpt(answer.background[f.index - 1])}"): '
        + "; ".join(f.problems)
        for f in background_findings(answer, store)
    ]
    passing = _passing_gaps(answer, {f.index for f in bad_gaps})
    messages += [
        f"gaps: the tool note {note!r} is missing; list it in gaps"
        for note in _missing_gaps(passing, store)
    ]
    if answer.status == "no_supported_answer" and answer.statements:
        messages.append(
            "status: no_supported_answer must have no statements; "
            "use status answered or remove the statements"
        )
    return messages


# -- final answer --------------------------------------------------------------------
def finalize(
    answer: Answer,
    store: EvidenceStore,
    question: str,
    min_overlap: float,
) -> FinalAnswer:
    """The answer after the checks: failing statements removed (with the gap
    ``REMOVED_GAP``), the model's gaps with an unstated value removed, gap notes the
    model's remaining gaps do not cover added as written (``gaps_added``), provenance,
    confidence basis and the source tool and text of each cited item attached. The
    status is ``answered`` when a statement remains; background never changes it. Background
    items that fail ``background_findings`` are removed (``background_removed``)."""
    failing = {
        f.index: f.problems for f in statement_findings(answer, store, question, min_overlap)
    }
    kept: list[dict[str, Any]] = []
    removed: list[dict[str, Any]] = []
    repeated: list[dict[str, Any]] = []
    kept_at: dict[str, int] = {}  # normalized text of a kept statement -> its place in kept
    for i, statement in enumerate(answer.statements, start=1):
        norm = _normalize_statement(statement.text)
        evidence, _ = _cited(statement, store)
        if norm in kept_at:
            # A later copy of a kept statement: dropped; its valid new cites join the kept one.
            repeated.append({"index": i, "text": statement.text, "problems": [REPEATED]})
            if i not in failing:
                _merge_cites(kept[kept_at[norm]], evidence)
            continue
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
        if len(set(statement.cites)) < len(statement.cites):
            repeated.append({"index": i, "text": statement.text, "problems": [REPEATED]})
        kept_at[norm] = len(kept)
        kept.append(
            {
                "text": statement.text,
                "cites": [e.id for e in evidence],
                "provenance": [{**e.provenance, "id": e.id} for e in evidence],
                "confidence_basis": [e.confidence_basis for e in evidence],
                "evidence": [{"id": e.id, "tool": e.source_tool, "text": e.text} for e in evidence],
            }
        )
    bad_gaps = {f.index: f.problems for f in gap_findings(answer, store, question)}
    own = _passing_gaps(answer, set(bad_gaps))
    gaps_removed = [
        {"index": i, "text": answer.gaps[i - 1], "problems": problems}
        for i, problems in sorted(bad_gaps.items())
    ]
    bad_background = {f.index: f.problems for f in background_findings(answer, store)}
    background = [t for i, t in enumerate(answer.background, start=1) if i not in bad_background]
    background_removed = [
        {"index": i, "text": answer.background[i - 1], "problems": problems}
        for i, problems in sorted(bad_background.items())
    ]
    added = _missing_gaps(own, store)
    if removed and REMOVED_GAP not in own + added:
        added.append(REMOVED_GAP)
    status = "answered" if kept else "no_supported_answer"
    final = FinalAnswer(
        statements=kept,
        removed=removed,
        gaps=own + added,
        status=status,
        gaps_added=added,
        gaps_removed=gaps_removed,
        background=background,
        background_removed=background_removed,
        repeated=repeated,
    )
    final.text = render(final)
    return final


def render(final: FinalAnswer) -> str:
    """The answer as text: numbered statements with their ids in brackets, the kept
    background under ``BACKGROUND_HEADING``, then the gaps."""
    if final.statements:
        lines = [
            f"{i}. {s['text']} [{', '.join(s['cites'])}]"
            for i, s in enumerate(final.statements, start=1)
        ]
    else:
        lines = ["No supported answer."]
    if final.background:
        lines += ["", f"{BACKGROUND_HEADING}:", *(f"- {b}" for b in final.background)]
    if final.gaps:
        lines += ["", "Gaps:", *(f"- {g}" for g in final.gaps)]
    return "\n".join(lines)
