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


class CancelService(FakeService):
    """Raises QueryCanceled on the calls whose 1-based numbers are in ``cancel_on``."""

    def __init__(self, cancel_on: set[int]) -> None:
        super().__init__()
        self.cancel_on = cancel_on

    def _search_passages_for(self, *a):
        from psycopg.errors import QueryCanceled

        if len(self.calls) + 1 in self.cancel_on:
            self.calls.append(a)
            raise QueryCanceled("canceling statement due to statement timeout\nCONTEXT: x")
        return super()._search_passages_for(*a)


def test_cancelled_first_call_skips_repeat_and_continues(tmp_path: Path) -> None:
    svc = CancelService({1})
    out = pa.run(svc, QUESTIONS, tmp_path)
    first, second = out["questions"]
    assert first["status"] == "cancelled"
    assert first["repeat_ok"] is False
    assert first["error"] == "canceling statement due to statement timeout"
    assert second["status"] == "searched" and second["repeat_ok"] is True
    assert len(svc.calls) == 3  # 1 cancelled + 2 for the second question
    sheet = (tmp_path / "sheet.md").read_text(encoding="utf-8")
    assert "Status: cancelled (canceling statement due to statement timeout)" in sheet
    assert out["cancelled"] == 1
    assert out["latency_ms"]["n"] == 1


def test_cancelled_second_call_marks_repeat(tmp_path: Path) -> None:
    out = pa.run(CancelService({2}), QUESTIONS[:1], tmp_path)
    row = out["questions"][0]
    assert row["status"] == "searched"
    assert row["repeat_ok"] is False
    assert row["repeat_status"] == "cancelled"
    assert out["cancelled"] == 0
    assert out["gate"]["max_under_120000"] is False
    assert out["gate"]["pass"] is False


def test_other_errors_propagate() -> None:
    class Boom(FakeService):
        def _search_passages_for(self, *a):
            raise RuntimeError("boom")

    try:
        pa._call(Boom(), QUESTIONS[0])
    except RuntimeError:
        return
    raise AssertionError("RuntimeError did not propagate")


def _row(status: str = "searched", total: float = 100.0, repeat_ok: bool = True) -> dict:
    return {
        "status": status,
        "total_ms": total,
        "repeat_ok": repeat_ok,
        "counts": None,
        "reranked": None,
    }


def _sum(rows: list[dict], **kw) -> dict:
    return pa._summarize(rows, kw.pop("total", len(rows)), kw.pop("limited", False))


def test_summary_counts_and_percentiles() -> None:
    rows = [_row(total=t) for t in (10.0, 20.0, 30.0, 40.0)]
    rows += [_row("not_run", 50.0), _row("cancelled", 99999.0, False)]
    s = _sum(rows)
    assert s["cancelled"] == 1 and s["not_run"] == 1
    # Cancelled rows are left out; not_run rows stay. Nearest rank: p90 of 5 values is the
    # 5th (50.0); linear interpolation would give 46.0.
    assert s["latency_ms"] == {"n": 5, "p50": 30.0, "p90": 50.0, "max": 50.0}
    four = _sum([_row(total=t) for t in (10.0, 20.0, 30.0, 40.0)])["latency_ms"]
    assert four["p50"] == 20.0 and four["p90"] == 40.0  # linear: 25.0 and 37.0
    assert _sum([])["latency_ms"] == {"n": 0, "p50": None, "p90": None, "max": None}


def test_gate_pass_and_fail_cases() -> None:
    ok = _sum([_row(total=1000.0), _row(total=2000.0)])["gate"]
    assert ok == {
        "complete": True,
        "no_not_run_or_cancelled": True,
        "all_repeat_ok": True,
        "p90_under_60000": True,
        "max_under_120000": True,
        "pass": True,
    }
    assert _sum([_row(), _row("not_run")])["gate"]["no_not_run_or_cancelled"] is False
    assert _sum([_row(), _row(repeat_ok=False)])["gate"]["all_repeat_ok"] is False
    # Owner decision 2026-12-02: accepted service level up to 120 s (p90 under 60 s,
    # max under 120 s).
    assert _sum([_row(total=59999.0)])["gate"]["pass"] is True
    slow = _sum([_row(total=60000.0)])["gate"]
    assert slow["p90_under_60000"] is False and slow["pass"] is False
    assert slow["max_under_120000"] is True
    huge = _sum([_row(total=120000.0)])["gate"]
    assert huge["max_under_120000"] is False
    cancelled = _sum([_row(), _row("cancelled", 1.0, False)])["gate"]
    assert cancelled["max_under_120000"] is False and cancelled["pass"] is False
    rc = _row()
    rc["repeat_status"] = "cancelled"
    rc["repeat_ok"] = False
    g = _sum([rc])
    assert g["repeat_cancelled"] == 1
    assert g["gate"]["no_not_run_or_cancelled"] is False
    assert _sum([_row()], total=2)["gate"]["complete"] is False
    assert _sum([_row()], limited=True)["gate"]["pass"] is False


def test_limited_run_never_passes(tmp_path: Path) -> None:
    out = pa.run(FakeService(), QUESTIONS, tmp_path, limit=1)
    assert out["total_questions"] == 2 and out["completed"] == 1
    assert out["gate"]["complete"] is False and out["gate"]["pass"] is False
    full = pa.run(FakeService(), QUESTIONS, tmp_path / "full")
    assert full["gate"]["complete"] is True and full["gate"]["pass"] is True


def test_cancelled_first_call_marks_repeat_skipped(tmp_path: Path) -> None:
    row = pa.run(CancelService({1}), QUESTIONS[:1], tmp_path)["questions"][0]
    assert row["repeat_status"] == "skipped"


def test_cancelled_repeat_keeps_error(tmp_path: Path) -> None:
    out = pa.run(CancelService({2}), QUESTIONS[:1], tmp_path)
    assert out["questions"][0]["repeat_error"] == "canceling statement due to statement timeout"
    assert out["repeat_cancelled"] == 1
    assert out["gate"]["no_not_run_or_cancelled"] is False


def test_first_call_row_saved_before_repeat(tmp_path: Path) -> None:
    class RepeatRaises(FakeService):
        def _search_passages_for(self, *a):
            if len(self.calls) >= 1:
                raise RuntimeError("boom")
            return super()._search_passages_for(*a)

    try:
        pa.run(RepeatRaises(), QUESTIONS, tmp_path)
    except RuntimeError:
        pass
    else:
        raise AssertionError("expected RuntimeError")
    rows = json.loads((tmp_path / "results.json").read_text(encoding="utf-8"))["questions"]
    assert len(rows) == 1 and rows[0]["status"] == "searched"
    assert rows[0]["repeat_status"] == "pending" and rows[0]["repeat_ok"] is False
    assert not list(tmp_path.glob("*.tmp"))


def test_files_written_after_each_question(tmp_path: Path) -> None:
    class SecondRaises(FakeService):
        def _search_passages_for(self, *a):
            if len(self.calls) >= 2:
                raise RuntimeError("boom")
            return super()._search_passages_for(*a)

    try:
        pa.run(SecondRaises(), QUESTIONS, tmp_path)
    except RuntimeError:
        pass
    else:
        raise AssertionError("expected RuntimeError")
    data = json.loads((tmp_path / "results.json").read_text(encoding="utf-8"))
    assert len(data["questions"]) == 1
    assert "Does metformin" in (tmp_path / "sheet.md").read_text(encoding="utf-8")


def test_limit_zero_writes_header_files(tmp_path: Path) -> None:
    out = pa.run(FakeService(), QUESTIONS, tmp_path, limit=0)
    assert out["questions"] == []
    assert json.loads((tmp_path / "results.json").read_text(encoding="utf-8"))["questions"] == []
    assert (tmp_path / "sheet.md").read_text(encoding="utf-8").startswith("# Passage search")


def _run_main(monkeypatch, tmp_path: Path, service: FakeService) -> int:
    from episteme.reference import question_mcp

    class FakeDB:
        def __init__(self, conninfo, passage_statement_timeout_s) -> None:
            assert (
                passage_statement_timeout_s == pa.config.get_settings().passage_statement_timeout_s
            )

        def close(self) -> None:
            pass

    acceptance = tmp_path / "acc.json"
    acceptance.write_text(json.dumps(QUESTIONS[:1]), encoding="utf-8")
    monkeypatch.setattr(question_mcp, "reader_conninfo", lambda settings: "x")
    monkeypatch.setattr(question_mcp, "ReaderDB", FakeDB)
    monkeypatch.setattr(question_mcp, "QuestionService", lambda db, log: service)
    return pa.main(["--acceptance", str(acceptance), "--out", str(tmp_path / "out")])


def test_main_exit_code_follows_gate(monkeypatch, tmp_path: Path, capsys) -> None:
    assert _run_main(monkeypatch, tmp_path, FakeService()) == 0
    assert "gate {" in capsys.readouterr().out
    assert _run_main(monkeypatch, tmp_path, CancelService({1})) == 1


def test_main_exit_1_when_gate_fails_but_repeats_pass(monkeypatch, tmp_path: Path) -> None:
    class NotRun(FakeService):
        def _search_passages_for(self, *a):
            r = super()._search_passages_for(*a)
            r["status"] = "not_run"
            return r

    assert _run_main(monkeypatch, tmp_path, NotRun()) == 1
