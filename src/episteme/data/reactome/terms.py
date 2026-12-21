"""Parse Reactome human pathways into flat term rows for meaning-based search.

Only Homo sapiens pathways (``R-HSA-`` ids) are used. Each pathway gives
one ``label`` row. The pathway summation is the definition.

This module is pure Python. It has no database or network access.
"""

from __future__ import annotations

import csv
from collections.abc import Iterator
from pathlib import Path

from episteme.data.ontologies.terms import TermRow, file_sha_prefix

SYSTEM = "reactome"
PATHWAYS_FILE = "ReactomePathways.txt"
SUMMATION_FILE = "pathway2summation.txt"
_HUMAN = "Homo sapiens"
_ID_PREFIX = "R-HSA-"


def reactome_release(raw_dir: Path) -> str:
    """Return the release id of a Reactome raw directory.

    The downloader records no release version, only a sync time. So the
    release is the first 12 hex characters of the sha256 of
    ``ReactomePathways.txt``.
    """
    return file_sha_prefix(Path(raw_dir) / PATHWAYS_FILE)


def _read_summations(path: Path) -> dict[str, str]:
    """Map pathway id to summation. Split on the first two tabs only.

    One real row has a raw tab inside the summation. The rest of the line
    after the second tab is kept as the summation. If a pathway has more
    than one summation, the alphabetically first one wins, so the result
    does not depend on file order.
    """
    result: dict[str, str] = {}
    if not path.is_file():
        return result
    with path.open(encoding="utf-8", newline="") as handle:
        next(handle, None)  # header line
        for line in handle:
            parts = line.rstrip("\r\n").split("\t", 2)
            if len(parts) < 3:
                continue
            pathway_id, summation = parts[0].strip(), parts[2].strip()
            if not summation:
                continue
            if pathway_id not in result or summation < result[pathway_id]:
                result[pathway_id] = summation
    return result


def iter_reactome_terms(raw_dir: Path) -> Iterator[TermRow]:
    """Yield one ``label`` row for each human Reactome pathway."""
    raw_dir = Path(raw_dir)
    release = reactome_release(raw_dir)
    summations = _read_summations(raw_dir / SUMMATION_FILE)
    with (raw_dir / PATHWAYS_FILE).open(encoding="utf-8", newline="") as handle:
        for record in csv.reader(handle, delimiter="\t", quoting=csv.QUOTE_NONE):
            if len(record) < 3 or record[2] != _HUMAN or not record[0].startswith(_ID_PREFIX):
                continue
            pathway_id, name = record[0], record[1]
            yield TermRow(
                element_id=pathway_id,
                system=SYSTEM,
                label=name,
                text=name,
                text_kind="label",
                definition=summations.get(pathway_id),
                is_obsolete=False,
                replaced_by=None,
                release=release,
            )
