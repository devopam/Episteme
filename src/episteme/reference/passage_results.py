"""Pure ordering of ``episteme_api.search_passages`` rows into articles with passages.

Rules (spec 6.3, owner decision 2026-11-27):

* Tiers are strict: ``full_text`` articles first, then ``abstract`` articles. Scores of
  two tiers are never compared.
* Inside a tier, the rows are first put in BM25 order (``bm25_score`` descending, then
  ``article_id``, then ``ord``: the SQL order). The rows with a cross-encoder score (the
  caller scores the top ``rerank_max`` of each tier) come first, by that score
  descending, then ``article_id``, then ``ord``. The other rows follow in BM25 order. A
  cross-encoder score is never compared with a BM25 score: only positions in this
  combined list are.
* An article's place inside its tier is the position of its best-placed passage; its
  passages keep their positional order, at most ``passages_per_article`` of them.
* At most ``max_articles`` articles in all.

Each passage states the score that placed it: ``score`` and ``scored_by``
(``cross_encoder`` or ``bm25``), next to its ``bm25_score``.

Python string order is code-point order, the same as ``COLLATE "C"`` in the SQL, so the
tie breaks match the SQL ones and the result is repeatable.
"""

from __future__ import annotations

from typing import Any

TIERS = ("full_text", "abstract")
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


def bm25_key(row: dict[str, Any]) -> tuple[float, str, int]:
    """The SQL order of the rows of one tier."""
    return (-float(row["bm25_score"]), row["article_id"], row["ord"])


def order_results(
    rows: list[dict[str, Any]],
    scores: list[float | None] | None,
    *,
    passages_per_article: int,
    max_articles: int,
) -> list[dict[str, Any]]:
    """Group ``rows`` by article and order them (module docstring). ``scores``, when
    given, has one entry per row, in the order of ``rows``: the cross-encoder score, or
    None for a row that was not scored. ``scores=None`` means BM25 order throughout."""
    if scores is not None and len(scores) != len(rows):
        raise ValueError(f"{len(scores)} scores for {len(rows)} rows")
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
        items.sort(key=lambda it: bm25_key(it[0]))
        scored = [it for it in items if it[1] is not None]
        scored.sort(key=lambda it: (-float(it[1]), it[0]["article_id"], it[0]["ord"]))
        ordered = scored + [it for it in items if it[1] is None]
        articles: dict[str, dict[str, Any]] = {}  # insertion order = best-placed passage
        for row, ce in ordered:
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
                bm25 = float(row["bm25_score"])
                article["passages"].append(
                    {
                        **{k: row.get(k) for k in PASSAGE_KEYS},
                        "score": bm25 if ce is None else float(ce),
                        "scored_by": "bm25" if ce is None else "cross_encoder",
                        "bm25_score": bm25,
                    }
                )
        out.extend(articles.values())
    return out[:max_articles]
