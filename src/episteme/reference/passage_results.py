"""Pure ordering of ``episteme_api.search_passages`` rows into articles with passages.

Rules (spec 6.3, global constraints):

* Tiers are strict: ``full_text`` articles first, then ``abstract`` articles.
* Inside a tier, articles by their best passage score (the cross-encoder score when
  ``scores`` is given, else ``bm25_score``) descending, then ``article_id``.
* Inside an article, passages by score descending, then ``ord``.
* At most ``passages_per_article`` passages per article and ``max_articles`` articles.

Python string order is code-point order, the same as ``COLLATE "C"`` in the SQL, so the
tie breaks match the SQL ones and the result is repeatable.
"""

from __future__ import annotations

from typing import Any

TIER_ORDER = {"full_text": 0, "abstract": 1}
ARTICLE_KEYS = (
    "article_id",
    "source",
    "pmid",
    "pmcid",
    "doi",
    "source_file",
    "title",
    "journal",
    "year",
    "license",
    "tier",
)
PASSAGE_KEYS = ("section_path", "kind", "text", "ord")


def order_results(
    rows: list[dict[str, Any]],
    scores: list[float] | None,
    *,
    passages_per_article: int,
    max_articles: int,
) -> list[dict[str, Any]]:
    """Group ``rows`` by article and order them (module docstring). ``scores``, when
    given, has one cross-encoder score per row, in the order of ``rows``."""
    if scores is not None and len(scores) != len(rows):
        raise ValueError(f"{len(scores)} scores for {len(rows)} rows")
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    heads: dict[tuple[str, str], dict[str, Any]] = {}
    for i, row in enumerate(rows):
        bm25 = float(row["bm25_score"])
        score = float(scores[i]) if scores is not None else bm25
        key = (row["tier"], row["article_id"])
        heads.setdefault(key, row)
        groups.setdefault(key, []).append(
            {**{k: row.get(k) for k in PASSAGE_KEYS}, "score": score, "bm25_score": bm25}
        )
    articles: list[tuple[tuple[int, float, str], dict[str, Any]]] = []
    for key, passages in groups.items():
        passages.sort(key=lambda p: (-p["score"], p["ord"]))
        head = heads[key]
        article = {k: head.get(k) for k in ARTICLE_KEYS}
        article["passages"] = passages[:passages_per_article]
        article["read_more"] = {"lookup": "article_passages", "article_id": head["article_id"]}
        tier_rank = TIER_ORDER.get(head["tier"], len(TIER_ORDER))
        articles.append(((tier_rank, -passages[0]["score"], head["article_id"]), article))
    articles.sort(key=lambda pair: pair[0])
    return [article for _, article in articles[:max_articles]]
