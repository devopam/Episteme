"""passage_results.order_results: pure ordering of search_passages rows (non-pg)."""

from __future__ import annotations

from episteme.reference.passage_results import order_results


def _row(article_id, ord_, bm25, tier="full_text", **kw):
    return {
        "tier": tier,
        "article_id": article_id,
        "source": "pmc" if tier == "full_text" else "pubmed",
        "pmid": "1" + article_id[-1],
        "pmcid": "PMC" + article_id[-1] if tier == "full_text" else None,
        "doi": None,
        "title": f"title {article_id}",
        "journal": "J",
        "year": 2024,
        "license": "cc-by",
        "ord": ord_,
        "section_path": "Results" if tier == "full_text" else "Abstract",
        "kind": "paragraph" if tier == "full_text" else "abstract",
        "text": f"text {article_id} {ord_}",
        "bm25_score": bm25,
        "matched_descriptors": ["D9000001"],
        "source_file": f"{article_id}.xml",
        **kw,
    }


def _ids(articles):
    return [a["article_id"] for a in articles]


def test_order_results_tiers():
    # An abstract with a higher score never comes before a full-text article.
    rows = [
        _row("PMC1", 1, 2.0),
        _row("PUB9", 0, 50.0, tier="abstract"),
        _row("PMC2", 3, 9.0),
    ]
    # Inside a tier the cross-encoder score decides, not BM25.
    out = order_results(rows, [0.5, 99.0, 0.1], passages_per_article=3, max_articles=10)
    assert _ids(out) == ["PMC1", "PMC2", "PUB9"]
    assert [a["tier"] for a in out] == ["full_text", "full_text", "abstract"]
    art = out[0]
    assert set(art) == {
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
        "passages",
        "read_more",
    }
    assert art["read_more"] == {"lookup": "article_passages", "article_id": "PMC1"}
    assert art["passages"] == [
        {
            "section_path": "Results",
            "kind": "paragraph",
            "text": "text PMC1 1",
            "ord": 1,
            "score": 0.5,
            "scored_by": "cross_encoder",
            "bm25_score": 2.0,
        }
    ]


def test_order_results_caps():
    rows = [_row("PMC1", o, 10.0 - o) for o in range(5)] + [
        _row(f"PMC{i}", 0, 1.0) for i in range(2, 6)
    ]
    out = order_results(rows, None, passages_per_article=2, max_articles=3)
    assert _ids(out) == ["PMC1", "PMC2", "PMC3"]
    assert [p["ord"] for p in out[0]["passages"]] == [0, 1]
    assert all(len(a["passages"]) <= 2 for a in out)


def test_order_results_tie_breaks():
    # Equal best scores: article_id order; equal passage scores: ord order.
    rows = [
        _row("PMC2", 7, 1.0),
        _row("PMC1", 9, 1.0),
        _row("PMC1", 4, 1.0),
        _row("PMC10", 1, 1.0),
    ]
    out = order_results(rows, [3.0, 3.0, 3.0, 3.0], passages_per_article=3, max_articles=10)
    assert _ids(out) == ["PMC1", "PMC10", "PMC2"]
    assert [p["ord"] for p in out[0]["passages"]] == [4, 9]
    # The input order does not change the output.
    again = order_results(
        list(reversed(rows)), [3.0, 3.0, 3.0, 3.0], passages_per_article=3, max_articles=10
    )
    assert again == out


def test_order_results_bm25_when_no_scores():
    rows = [_row("PMC1", 1, 2.0), _row("PMC2", 2, 5.0), _row("PMC1", 3, 7.0)]
    out = order_results(rows, None, passages_per_article=3, max_articles=10)
    assert _ids(out) == ["PMC1", "PMC2"]
    assert [(p["ord"], p["score"]) for p in out[0]["passages"]] == [(3, 7.0), (1, 2.0)]
    assert all(p["score"] == p["bm25_score"] for a in out for p in a["passages"])
    assert all(p["scored_by"] == "bm25" for a in out for p in a["passages"])


def test_order_results_scored_top_then_bm25_rest():
    # The caller scored the top two by BM25; the rest follow in BM25 order, after them.
    # The article order is the position of its best-placed passage.
    rows = [
        _row("PMC1", 0, 10.0),
        _row("PMC2", 0, 9.0),
        _row("PMC3", 0, 8.0),
        _row("PMC1", 1, 7.0),
        _row("PUB8", 0, 4.0, tier="abstract"),
        _row("PUB9", 0, 3.0, tier="abstract"),
    ]
    scores = [1.0, 5.0, None, None, None, 2.0]
    out = order_results(rows, scores, passages_per_article=3, max_articles=10)
    assert _ids(out) == ["PMC2", "PMC1", "PMC3", "PUB9", "PUB8"]
    assert [(p["ord"], p["scored_by"]) for p in out[1]["passages"]] == [
        (0, "cross_encoder"),
        (1, "bm25"),
    ]
    assert out[2]["passages"][0] == {
        "section_path": "Results",
        "kind": "paragraph",
        "text": "text PMC3 0",
        "ord": 0,
        "score": 8.0,
        "scored_by": "bm25",
        "bm25_score": 8.0,
    }
    # Input order does not matter: the tier is put in BM25 order first.
    perm = [3, 5, 0, 4, 2, 1]
    again = order_results(
        [rows[i] for i in perm],
        [scores[i] for i in perm],
        passages_per_article=3,
        max_articles=10,
    )
    assert again == out
