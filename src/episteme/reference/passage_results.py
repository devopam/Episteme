"""Pure ordering of ``episteme_api.search_passages`` rows into articles with passages.

Rules (spec 6.3, owner decisions 2026-11-27 and 2026-11-30):

* Tiers are strict: ``full_text`` articles first, then ``abstract`` articles. Scores of
  two tiers are never compared.
* Weight: a raw table passage (``kind == 'table'``) has the weight ``table_weight``
  (setting ``table_passage_weight``); every other passage, captions included, has 1.
* Inside a tier, the rows are first put in weighted BM25 order (``bm25_score * weight``
  descending, then ``article_id``, then ``ord``). The rows with a cross-encoder score
  (the caller scores the top ``rerank_max`` of each tier in that order) come first, by
  ``sigmoid(cross_encoder_score) * weight`` descending, then ``article_id``, then
  ``ord`` (the sigmoid because a raw logit can be negative). The other rows follow in
  weighted BM25 order. A cross-encoder score is never compared with a BM25 score: only
  positions in this combined list are.
* An article's place inside its tier is the position of its best-placed passage; its
  passages keep their positional order, at most ``passages_per_article`` of them.
* At most ``max_articles`` articles in all.

Each article carries the ``basis`` of its row (migration 0021: {descriptor UI: ``mesh``,
``text`` or ``mesh+text``}, the same on every row of one article).

Each passage states the score that placed it (``score``, ``scored_by``: ``cross_encoder``
or ``bm25``), its ``weight``, its raw ``bm25_score`` and its raw
``cross_encoder_score`` (None when it was not scored).

Python string order is code-point order, the same as ``COLLATE "C"`` in the SQL, so the
tie breaks match the SQL ones and the result is repeatable.
"""

from __future__ import annotations

import math
from typing import Any

TIERS = ("full_text", "abstract")
TABLE_KIND = "table"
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
    "basis",
)
PASSAGE_KEYS = ("section_path", "kind", "text", "ord")


def passage_weight(row: dict[str, Any], table_weight: float) -> float:
    """``table_weight`` for a raw table passage, else 1."""
    return table_weight if row.get("kind") == TABLE_KIND else 1.0


def sigmoid(x: float) -> float:
    """The logistic function, without overflow for large negative ``x``."""
    if x >= 0:
        return 1.0 / (1.0 + math.exp(-x))
    e = math.exp(x)
    return e / (1.0 + e)


def bm25_key(row: dict[str, Any], table_weight: float = 1.0) -> tuple[float, str, int]:
    """The weighted BM25 order of the rows of one tier (with weight 1: the SQL order)."""
    weighted = float(row["bm25_score"]) * passage_weight(row, table_weight)
    return (-weighted, row["article_id"], row["ord"])


def order_results(
    rows: list[dict[str, Any]],
    scores: list[float | None] | None,
    *,
    passages_per_article: int,
    max_articles: int,
    table_weight: float = 1.0,
) -> list[dict[str, Any]]:
    """Group ``rows`` by article and order them (module docstring). ``scores``, when
    given, has one entry per row, in the order of ``rows``: the raw cross-encoder score,
    or None for a row that was not scored. ``scores=None`` means weighted BM25 order
    throughout."""
    if scores is not None and len(scores) != len(rows):
        raise ValueError(f"{len(scores)} scores for {len(rows)} rows")
    if not (math.isfinite(table_weight) and 0 < table_weight <= 1):
        raise ValueError(f"table_weight must be 0 < w <= 1, got {table_weight}")
    unknown = {r.get("tier") for r in rows} - set(TIERS)
    if unknown:
        raise ValueError(f"unknown tier: {sorted(map(str, unknown))}")
    out: list[dict[str, Any]] = []
    for tier in TIERS:
        items = [
            (row, None if scores is None else scores[i])
            for i, row in enumerate(rows)
            if row["tier"] == tier
        ]
        items.sort(key=lambda it: bm25_key(it[0], table_weight))
        scored = [
            (row, ce, sigmoid(float(ce)) * passage_weight(row, table_weight))
            for row, ce in items
            if ce is not None
        ]
        scored.sort(key=lambda it: (-it[2], it[0]["article_id"], it[0]["ord"]))
        ordered = scored + [
            (row, None, float(row["bm25_score"]) * passage_weight(row, table_weight))
            for row, ce in items
            if ce is None
        ]
        articles: dict[str, dict[str, Any]] = {}  # insertion order = best-placed passage
        for row, ce, rank in ordered:
            article = articles.get(row["article_id"])
            if article is None:
                article = {k: row.get(k) for k in ARTICLE_KEYS}
                article["passages"] = []
                article["read_more"] = {
                    "lookup": "article_passages",
                    "article_id": row["article_id"],
                }
                articles[row["article_id"]] = article
            if len(article["passages"]) < passages_per_article:
                article["passages"].append(
                    {
                        **{k: row.get(k) for k in PASSAGE_KEYS},
                        "score": rank,
                        "scored_by": "bm25" if ce is None else "cross_encoder",
                        "weight": passage_weight(row, table_weight),
                        "bm25_score": float(row["bm25_score"]),
                        "cross_encoder_score": None if ce is None else float(ce),
                    }
                )
        out.extend(articles.values())
    return out[:max_articles]
