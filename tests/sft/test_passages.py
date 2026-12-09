"""Teacher rows of grounded_qa: one passage of each slice row, cut with the passage
search chunker, id ``<article id>#<ord>``."""

from __future__ import annotations

import hashlib

import pytest

from episteme.sft.passages import passage_rows


def _para(i: int, words: int) -> str:
    return " ".join(f"w{i}x{j}" for j in range(words - 1)) + " end."


def _row(aid: str, text: str) -> dict:
    return {
        "id": aid,
        "text": text,
        "source": "pmc",
        "subset": "commercial",
        "license": "cc-by",
        "content_hash": "h0",
    }


def test_passage_rows_one_chunk_per_row_with_lineage():
    text = "\n\n".join(_para(i, 50) for i in range(6))
    (row,) = passage_rows([_row("pmcid:PMC1", text)], seed=1, min_words=20, max_words=60)
    aid, _, ord_ = row["id"].partition("#")
    assert aid == "pmcid:PMC1" and ord_.isdigit()
    chunks = [" ".join(_para(i, 50).split()) for i in range(6)]
    assert row["text"] == chunks[int(ord_)]
    assert row["source"] == "pmc" and row["subset"] == "commercial" and row["license"] == "cc-by"
    assert row["content_hash"] == hashlib.sha256(row["text"].encode("utf-8")).hexdigest()
    assert row["_lineage"] == {
        "article_id": "pmcid:PMC1",
        "article_content_hash": "h0",
        "passage_ord": int(ord_),
    }


def test_passage_rows_cut_long_text_within_max_words():
    text = " ".join(f"Sentence {i} has five words." for i in range(200))
    rows = list(passage_rows([_row("a", text)], seed=3, min_words=20, max_words=60))
    assert len(rows[0]["text"].split()) <= 60


def test_passage_rows_are_deterministic_and_skip_empty():
    rows = [_row(f"pmcid:PMC{i}", "\n".join(_para(j, 40) for j in range(5))) for i in range(4)]
    rows.append(_row("empty", "  "))
    first = list(passage_rows(rows, seed=7, min_words=20, max_words=60))
    assert first == list(passage_rows(rows, seed=7, min_words=20, max_words=60))
    assert [r["id"].split("#")[0] for r in first] == [f"pmcid:PMC{i}" for i in range(4)]


def test_passage_rows_default_to_passage_search_settings():
    from episteme.config import get_settings

    s = get_settings()
    text = " ".join(f"Sentence {i} has five words." for i in range(400))
    (row,) = passage_rows([_row("a", text)], seed=1)
    assert s.passage_min_words <= len(row["text"].split()) <= s.passage_max_words


def test_passage_rows_refuse_an_id_with_an_ordinal():
    with pytest.raises(ValueError, match="ordinal"):
        list(passage_rows([_row("pmcid:PMC1#2", "x " * 50)], seed=1))
