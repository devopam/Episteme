"""Parse OBO ontologies into flat term rows for meaning-based search.

One row is made for each label and one row for each synonym of a term.
Every row carries the term definition, the obsolete flag and the
replacement id, so a later step can load and embed the rows.

This module is pure Python. It has no database or network access.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from dataclasses import dataclass, replace
from pathlib import Path

import pronto

_DATA_VERSION = "data-version:"
_SHA_PREFIX_LEN = 12
# An OBO file also holds terms imported from other ontologies. Only the terms of the
# ontology itself are kept. The prefix is a fixed property of each ontology.
SYSTEM_PREFIX = {"mondo": "MONDO:", "hpo": "HP:", "go": "GO:"}
_SCOPE_KINDS = {"EXACT": "exact", "RELATED": "related", "BROAD": "broad", "NARROW": "narrow"}


@dataclass(frozen=True)
class TermRow:
    """One searchable text of one ontology element.

    ``text_kind`` is one of ``label``, ``exact``, ``related``, ``broad``
    or ``narrow``.
    """

    element_id: str
    system: str
    label: str
    text: str
    text_kind: str
    definition: str | None
    is_obsolete: bool
    replaced_by: str | None
    release: str


def file_sha_prefix(path: Path) -> str:
    """Return the first 12 hex characters of the sha256 of a file."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()[:_SHA_PREFIX_LEN]


def obo_release(path: Path) -> str:
    """Return the ``data-version`` of an OBO file.

    Only the header is read. If the header has no ``data-version`` line,
    return the sha256 prefix of the file.
    """
    with Path(path).open(encoding="utf-8") as handle:
        for line in handle:
            stripped = line.strip()
            if stripped.startswith("["):
                break
            if stripped.startswith(_DATA_VERSION):
                value = stripped[len(_DATA_VERSION) :].strip()
                if value:
                    return value
    return file_sha_prefix(path)


def iter_obo_terms(path: Path, system: str) -> Iterator[TermRow]:
    """Yield one row for each label and each synonym of each term.

    Terms are sorted by id. Only terms with the id prefix of the system are
    kept (imported terms of other ontologies are dropped). Obsolete terms are
    kept, with their replacement id when the file names one.
    """
    prefix = SYSTEM_PREFIX[system]
    path = Path(path)
    release = obo_release(path)
    onto = pronto.Ontology(str(path), encoding="utf-8")
    for term in sorted(onto.terms(), key=lambda t: str(t.id)):
        element_id = str(term.id)
        if not element_id.startswith(prefix):
            continue
        label = term.name or element_id
        definition = str(term.definition) if term.definition else None
        is_obsolete = bool(term.obsolete)
        # Raw ids: pronto's replaced_by resolves each id and fails when the target is
        # not in the file.
        replaced = sorted(term._data().replaced_by) if is_obsolete else []
        replaced_by = replaced[0] if replaced else None

        base = TermRow(
            element_id=element_id,
            system=system,
            label=label,
            text=label,
            text_kind="label",
            definition=definition,
            is_obsolete=is_obsolete,
            replaced_by=replaced_by,
            release=release,
        )
        yield base
        seen: set[tuple[str, str]] = set()
        for synonym in sorted(term.synonyms, key=lambda s: (s.scope, s.description)):
            kind = _SCOPE_KINDS.get(str(synonym.scope).upper(), "related")
            key = (synonym.description, kind)
            if not synonym.description or key in seen:
                continue
            seen.add(key)
            yield replace(base, text=synonym.description, text_kind=kind)
