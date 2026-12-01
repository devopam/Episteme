"""passage_results.order_results: pure ordering of search_passages rows (non-pg)."""

from __future__ import annotations

import pytest

from episteme.reference.passage_results import order_results, sigmoid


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
        "basis",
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
            "score": sigmoid(0.5),
            "scored_by": "cross_encoder",
            "weight": 1.0,
            "bm25_score": 2.0,
            "cross_encoder_score": 0.5,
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
        "weight": 1.0,
        "bm25_score": 8.0,
        "cross_encoder_score": None,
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


# ---------------------------------------------------------------------------
# Table passage weight (owner decision 2026-11-30)


def _table(article_id, ord_, bm25, **kw):
    return _row(article_id, ord_, bm25, kind="table", **kw)


def test_table_and_paragraph_with_the_same_bm25_score_paragraph_first():
    # PMC1 < PMC2: without the weight the table would win the article_id tie break.
    rows = [_table("PMC1", 0, 5.0), _row("PMC2", 0, 5.0)]
    out = order_results(rows, None, passages_per_article=3, max_articles=10, table_weight=0.5)
    assert _ids(out) == ["PMC2", "PMC1"]
    table = out[1]["passages"][0]
    assert (table["kind"], table["weight"], table["score"], table["bm25_score"]) == (
        "table",
        0.5,
        2.5,
        5.0,
    )
    assert out[0]["passages"][0]["weight"] == 1.0
    # Weight 1: the plain BM25 order (article_id tie break).
    same = order_results(rows, None, passages_per_article=3, max_articles=10, table_weight=1.0)
    assert _ids(same) == ["PMC1", "PMC2"]


@pytest.mark.parametrize(("table_bm25", "first"), [(10.0, "PMC2"), (13.0, "PMC1")])
def test_table_beats_paragraph_only_when_its_weighted_score_is_higher(table_bm25, first):
    # Weighted: 10 * 0.5 = 5 < 6 (paragraph first); 13 * 0.5 = 6.5 > 6 (table first).
    rows = [_table("PMC1", 0, table_bm25), _row("PMC2", 0, 6.0)]
    out = order_results(rows, None, passages_per_article=3, max_articles=10, table_weight=0.5)
    assert _ids(out)[0] == first


def test_caption_is_not_weighted():
    rows = [_row("PMC1", 0, 5.0, kind="caption"), _row("PMC2", 0, 5.0)]
    out = order_results(rows, None, passages_per_article=3, max_articles=10, table_weight=0.5)
    assert _ids(out) == ["PMC1", "PMC2"]
    assert out[0]["passages"][0]["weight"] == 1.0


def test_rerank_uses_weighted_sigmoid_with_a_negative_logit():
    # Table logit 1.0: sigmoid 0.731 * 0.5 = 0.366. Paragraph logit -0.5: 0.378 (first,
    # although its raw logit is lower and negative). Paragraph logit -1.0: 0.269 (after).
    for para_logit, first in [(-0.5, "PMC2"), (-1.0, "PMC1")]:
        rows = [_table("PMC1", 0, 9.0), _row("PMC2", 0, 1.0)]
        out = order_results(
            rows, [1.0, para_logit], passages_per_article=3, max_articles=10, table_weight=0.5
        )
        assert _ids(out)[0] == first
        para = next(a for a in out if a["article_id"] == "PMC2")["passages"][0]
        assert para["cross_encoder_score"] == para_logit  # the raw score is kept
        assert para["score"] == pytest.approx(sigmoid(para_logit))
        table = next(a for a in out if a["article_id"] == "PMC1")["passages"][0]
        assert table["score"] == pytest.approx(sigmoid(1.0) * 0.5)
        assert (table["weight"], table["cross_encoder_score"]) == (0.5, 1.0)


def test_sigmoid_is_stable_for_large_logits():
    assert sigmoid(-1000.0) == 0.0 and sigmoid(1000.0) == 1.0
    assert sigmoid(0.0) == 0.5


def test_weighted_order_is_repeatable_and_input_order_free():
    rows = [
        _table("PMC1", 0, 9.0),
        _row("PMC1", 1, 4.0),
        _row("PMC2", 0, 4.5),
        _table("PMC3", 2, 8.0),
        _row("PUB7", 0, 3.0, tier="abstract"),
    ]
    scores = [2.0, None, -0.3, None, 0.1]
    kw = {"passages_per_article": 3, "max_articles": 10, "table_weight": 0.5}
    out = order_results(rows, scores, **kw)
    assert order_results(rows, scores, **kw) == out
    perm = [4, 2, 0, 3, 1]
    assert order_results([rows[i] for i in perm], [scores[i] for i in perm], **kw) == out


@pytest.mark.parametrize("bad", [0.0, -0.1, 1.5, float("nan")])
def test_order_results_refuses_a_bad_weight(bad):
    with pytest.raises(ValueError, match="table_weight"):
        order_results([], None, passages_per_article=3, max_articles=10, table_weight=bad)


def test_order_results_copies_basis_onto_the_article():
    """Migration 0021: each row carries its article's basis; the article keeps it."""
    basis = {"D9000001": "mesh", "D9000002": "text"}
    rows = [
        _row("PMC1", 1, 2.0, basis=basis),
        _row("PMC1", 2, 1.0, basis=basis),
        _row("PUB2", 0, 3.0, tier="abstract", basis={"D9000001": "mesh+text"}),
    ]
    out = order_results(rows, None, passages_per_article=3, max_articles=10)
    assert [a["basis"] for a in out] == [basis, {"D9000001": "mesh+text"}]
    assert all("basis" not in p for a in out for p in a["passages"])
    # A row without basis (a 0019 database): the article has basis None.
    assert (
        order_results([_row("PMC3", 0, 1.0)], None, passages_per_article=3, max_articles=10)[0][
            "basis"
        ]
        is None
    )
