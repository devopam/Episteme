"""Passage acceptance runner, driven by a fake service (no database)."""

from __future__ import annotations

import json
from pathlib import Path

from episteme.bench import passage_acceptance as pa

QUESTIONS = [
    {
        "question": "Does metformin lower HbA1c?",
        "kind": "drug",
        "expected": ["D008687", "D006442"],
        "expected_names": ["Metformin", "Hemoglobin A, Glycosylated"],
    },
    {"question": "Second?", "kind": "x", "expected": ["D000001"], "expected_names": ["N"]},
]


def _article(i: int) -> dict:
    return {
        "article_id": i,
        "source": "pmc",
        "pmid": str(i),
        "pmcid": f"PMC{i}",
        "doi": None,
        "source_file": "f.xml",
        "title": f"Title {i}",
        "journal": "J Test",
        "year": 2020,
        "license": "cc-by",
        "tier": "full_text",
        "passages": [
            {"section_path": f"Results > Sub{i}", "text": f"text {i}a", "score": 0.9},
            {"section_path": "Methods", "text": f"text {i}b", "score": 0.5},
        ],
    }


class FakeService:
    def __init__(self, vary: bool = False) -> None:
        self.calls: list[tuple] = []
        self.vary = vary

    def _search_passages_for(self, descriptor_uis, question, include_narrower, max_articles):
        self.calls.append((list(descriptor_uis), question, include_narrower, max_articles))
        n = len(self.calls) if self.vary else 0
        return {
            "status": "searched",
            "articles": [_article(i + n) for i in range(5)],
            "provenance": {"reranked": True, "notes": []},
            "stats": {
                "counts": {"candidates": 40, "scored": 40, "articles": 5},
                "timings_ms": {"sql": 12.5, "rerank": 30.0},
            },
        }


def test_sheet_lists_top3_with_paths(tmp_path: Path) -> None:
    svc = FakeService()
    pa.run(svc, QUESTIONS, tmp_path)
    sheet = (tmp_path / "sheet.md").read_text(encoding="utf-8")
    assert "Does metformin lower HbA1c?" in sheet
    assert "D008687" in sheet and "Metformin" in sheet
    for i in range(3):
        assert f"Title {i}" in sheet
        assert f"Results > Sub{i}" in sheet
        assert f"text {i}a" in sheet
    assert "PMID 0 | PMC0 | J Test, 2020 | cc-by" in sheet
    assert "()" not in sheet
    assert "Title 3" not in sheet
    assert "text 0b" not in sheet  # only the top passage
    # Expected UIs are the terms and the question is the re-rank text; two runs each.
    assert svc.calls[0] == (["D008687", "D006442"], "Does metformin lower HbA1c?", False, None)
    assert len(svc.calls) == 4


def test_repeat_check_flags_difference(tmp_path: Path) -> None:
    same = pa.run(FakeService(), QUESTIONS, tmp_path / "a")
    assert all(r["repeat_ok"] for r in same["questions"])
    diff = pa.run(FakeService(vary=True), QUESTIONS, tmp_path / "b")
    assert not any(r["repeat_ok"] for r in diff["questions"])
    assert diff["repeat_failures"] == 2


def test_latency_fields_present(tmp_path: Path) -> None:
    out = pa.run(FakeService(), QUESTIONS, tmp_path, limit=1)
    assert len(out["questions"]) == 1
    row = json.loads((tmp_path / "results.json").read_text(encoding="utf-8"))["questions"][0]
    assert row["sql_ms"] == 12.5 and row["rerank_ms"] == 30.0
    assert row["total_ms"] >= 0
    assert row["reranked"] is True
    assert row["counts"]["candidates"] == 40
    assert row["repeat_ok"] is True


def test_not_reranked_counts_only_questions_with_candidates(tmp_path: Path) -> None:
    class Empty(FakeService):
        def _search_passages_for(self, *a):
            r = super()._search_passages_for(*a)
            r["articles"] = []
            r["provenance"]["reranked"] = False
            r["stats"]["counts"]["candidates"] = 0
            return r

    assert pa.run(Empty(), QUESTIONS, tmp_path)["not_reranked"] == 0
