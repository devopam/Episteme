"""The evidence store of one question: what the tools returned, by evidence id.

Evidence ids:

* an article: its article id (``pmid:…``, ``pmcid:…``);
* a passage of an article: ``<article_id>#<ord>``; the article id also resolves to all
  its passages (``get`` joins their text);
* a lookup claim: ``<tool>:<record_key>`` (the record key of its provenance; the claim's
  position in the result when it has none), with ``#<n>`` from 2 on when another claim
  already holds that id;
* a MeSH term: ``mesh:<descriptor_ui>``.

The store also holds the tool notes, the keys a later tool call may use (descriptor UIs
from ``translate_question``, substance keys from ``resolve_entity``, label article ids
from ``current_label``) and one record per tool call.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field, replace
from typing import Any, Literal, get_args

# A tool note that starts with one of these is a gap: the answer must name it (spec 5.4
# item 4). After the spec list: ``missing dataset:`` (a source with no release) and the
# current-label history gap (controller ruling R5), FAERS quarters with no data and the
# question words with no MeSH match (ruling R12), then the harness's own notes. Notes
# that describe a method (the FAERS quarter rule, the label change rule, ``terms used:``)
# are not gaps. The answer check and the score use this one constant.
GAP_PREFIXES: tuple[str, ...] = (
    "capped:",
    "not run:",
    "partial:",
    "missing index:",
    "history starts",
    "history ends",
    "changes after",
    "one release only",
    "US: no release",
    "EU history starts",
    "EU: no release",
    "limit:",
    "unknown descriptor:",
    "no searchable terms:",
    "not reranked:",
    "missing dataset:",
    "change history not determinable",
    "no FAERS data for quarters",
    "unmatched:",
    "tool error:",
    "period not given;",
    "a statement was removed:",
    "no conclusive match",
    "close matches:",
)

EvidenceKind = Literal["passage", "article", "claim", "term", "entity"]
_KINDS: tuple[str, ...] = get_args(EvidenceKind)


def is_gap(note: str) -> bool:
    """True when ``note`` starts with a ``GAP_PREFIXES`` entry."""
    return note.strip().startswith(GAP_PREFIXES)


@dataclass(frozen=True)
class Evidence:
    id: str
    kind: EvidenceKind
    text: str
    provenance: dict[str, Any] = field(hash=False, compare=True)
    confidence_basis: str | None
    source_tool: str

    def __post_init__(self) -> None:
        if self.kind not in _KINDS:
            raise ValueError(f"kind must be one of {_KINDS}, got {self.kind!r}")


def _article_of(passage_id: str) -> str:
    return passage_id.rsplit("#", 1)[0]


class EvidenceStore:
    """All evidence, notes, allowed keys and tool calls of one question run. Thread-safe:
    the model's tool calls of one response can run at the same time in worker threads,
    so every public method holds one lock."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._items: dict[str, Evidence] = {}
        self._passages: dict[str, list[str]] = {}  # article id -> passage ids, in order
        self._notes: list[tuple[str, str]] = []
        self._descriptors: list[str] = []
        self._substances: list[int] = []
        self._labels: list[str] = []
        self._calls: list[dict[str, Any]] = []

    # -- evidence --------------------------------------------------------------------
    def add(self, e: Evidence) -> None:
        """Store ``e``. The first evidence of an id stays."""
        with self._lock:
            if e.id in self._items:
                return
            self._items[e.id] = e
            if e.kind == "passage":
                self._passages.setdefault(_article_of(e.id), []).append(e.id)

    def add_article(self, e: Evidence) -> None:
        """Store an article. When the id is already stored (another tool gave the same
        article), the text of ``e`` is joined to the stored text, so the store holds every
        description the model saw; the first provenance stays."""
        with self._lock:
            held = self._items.get(e.id)
            if held is None:
                self.add(e)
            elif e.text and e.text not in held.text.split("\n"):
                text = "\n".join(t for t in (held.text, e.text) if t)
                self._items[e.id] = replace(held, text=text)

    def add_claim(
        self,
        tool: str,
        key: str,
        kind: EvidenceKind,
        text: str,
        provenance: dict[str, Any],
        basis: str | None,
    ) -> str:
        """Give a lookup claim its id and store it in one step; return the id. The id is
        ``<tool>:<key>``, or the same with ``#<n>`` (n from 2) when another claim holds it.
        The same claim (text and provenance) keeps its id."""
        with self._lock:
            base = f"{tool}:{key}"
            n = 1
            while True:
                cand = base if n == 1 else f"{base}#{n}"
                held = self._items.get(cand)
                if held is None:
                    self.add(Evidence(cand, kind, text, provenance, basis, tool))
                    return cand
                if held.text == text and held.provenance == provenance:
                    return cand
                n += 1

    def get(self, id: str) -> Evidence | None:  # noqa: A002 - the interface name
        """The evidence of ``id``. An article id gives the article with the text of all its
        passages (also when only its passages are stored)."""
        with self._lock:
            e = self._items.get(id)
            if e is not None and e.kind == "passage":
                return e
            passages = [self._items[p] for p in self._passages.get(id, [])]
            if not passages:
                return e
            if e is None:
                first = passages[0]
                e = Evidence(
                    id, "article", "", first.provenance, first.confidence_basis, first.source_tool
                )
            text = "\n".join(t for t in (e.text, *(p.text for p in passages)) if t)
            return replace(e, text=text)

    def ids(self) -> set[str]:
        with self._lock:
            return set(self._items) | set(self._passages)

    # -- notes -----------------------------------------------------------------------
    def add_note(self, tool: str, note: str) -> None:
        """Record a tool note; the same note of the same tool is kept once."""
        with self._lock:
            if (tool, note) not in self._notes:
                self._notes.append((tool, note))

    def notes(self) -> list[tuple[str, str]]:
        with self._lock:
            return list(self._notes)

    def gap_notes(self) -> list[str]:
        """The notes that are gaps, each once, in the order first seen."""
        with self._lock:
            out: list[str] = []
            for _, note in self._notes:
                if is_gap(note) and note not in out:
                    out.append(note)
            return out

    # -- keys a later call may use ---------------------------------------------------
    def allow_descriptors(self, uis: list[str]) -> None:
        with self._lock:
            for ui in uis:
                if ui not in self._descriptors:
                    self._descriptors.append(ui)

    def descriptor_uis(self) -> set[str]:
        with self._lock:
            return set(self._descriptors)

    def descriptor_order(self) -> list[str]:
        """The descriptor UIs in the order ``translate_question`` gave them."""
        with self._lock:
            return list(self._descriptors)

    def allow_substance_keys(self, keys: list[int]) -> None:
        with self._lock:
            for key in keys:
                if key not in self._substances:
                    self._substances.append(key)

    def substance_keys(self) -> set[int]:
        with self._lock:
            return set(self._substances)

    def allow_label_articles(self, article_ids: list[str]) -> None:
        with self._lock:
            for aid in article_ids:
                if aid not in self._labels:
                    self._labels.append(aid)

    def label_article_ids(self) -> set[str]:
        with self._lock:
            return set(self._labels)

    # -- tool calls ------------------------------------------------------------------
    def record_call(
        self, tool: str, args: dict[str, Any], digest: str, notes: list[str], ms: float
    ) -> None:
        with self._lock:
            self._calls.append(
                {"tool": tool, "args": dict(args), "digest": digest, "notes": list(notes), "ms": ms}
            )

    def calls(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(c) for c in self._calls]
