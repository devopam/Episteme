"""Teacher rows of ``grounded_qa``: one passage of each Stage A slice row.

A slice row is a whole article text. The harness never shows a whole article: passage
search returns passages cut by the passage chunker
(``episteme.data.pmc.passages.chunk_paragraphs``, ``passage_min_words`` and
``passage_max_words``), with ids ``<article id>#<ord>``. ``passage_rows`` cuts each row
the same way and keeps one passage, picked by ``seed``; the teacher sees that passage
and cites its id, and the rendered ``search_passages`` reply holds it.

The text of a slice row is plain text: its lines are the paragraphs (a text with no
line breaks is one paragraph, split at sentence ends). The ordinal is the chunk index
in the row text, not the ``ord`` of ``episteme.passage`` (no database here).
"""

from __future__ import annotations

import hashlib
import random
import re
from collections.abc import Iterable, Iterator

from episteme.config import get_settings
from episteme.data.pmc.passages import chunk_paragraphs

_ORD = re.compile(r"#\d+$")


def _chunks(text: str, min_words: int, max_words: int) -> list[str]:
    paragraphs = [" ".join(line.split()) for line in text.splitlines()]
    paragraphs = [p for p in paragraphs if p]
    if not paragraphs:
        return []
    return chunk_paragraphs(paragraphs, min_words=min_words, max_words=max_words)


def passage_rows(
    rows: Iterable[dict],
    *,
    seed: int,
    min_words: int | None = None,
    max_words: int | None = None,
) -> Iterator[dict]:
    """One teacher row per slice row with text: the row with ``id`` ``<id>#<ord>``,
    ``text`` the passage, ``content_hash`` the sha256 of the passage and ``_lineage``
    the article id, the article content hash and the ordinal. The passage is picked by
    ``seed`` and the article id among the passages of at least ``min_words`` words (all
    passages when none is that long). ``min_words`` and ``max_words`` default to the
    passage search settings. Raises ``ValueError`` for a row id that already ends with
    an ordinal."""
    s = get_settings()
    lo = s.passage_min_words if min_words is None else min_words
    hi = s.passage_max_words if max_words is None else max_words
    for row in rows:
        aid = str(row["id"])
        if _ORD.search(aid):
            raise ValueError(f"row id {aid!r} already ends with a passage ordinal")
        chunks = _chunks(row.get("text") or "", lo, hi)
        if not chunks:
            continue
        candidates = [i for i, c in enumerate(chunks) if len(c.split()) >= lo] or list(
            range(len(chunks))
        )
        ord_ = random.Random(f"{seed}:{aid}").choice(candidates)
        text = chunks[ord_]
        lineage = dict(row.get("_lineage") or {})
        lineage.update(
            {
                "article_id": aid,
                "article_content_hash": row.get("content_hash"),
                "passage_ord": ord_,
            }
        )
        yield {
            **row,
            "id": f"{aid}#{ord_}",
            "text": text,
            "content_hash": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "_lineage": lineage,
        }
