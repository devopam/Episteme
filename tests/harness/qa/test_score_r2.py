"""Scores of the r2 verify set kinds: element_ok, no_answer_ok, model_only_ok."""

from __future__ import annotations

import pytest

from episteme.harness.qa.answer import FinalAnswer
from episteme.harness.qa.run import RunResult
from episteme.harness.qa.score import score_question
from episteme.harness.qa.trace import Trace

JUDGE_OK = {"ok": True, "reason": "fine"}
JUDGE_BAD = {"ok": False, "reason": "guessed"}
GAP = 'no conclusive match: "zzqx syndrome" in mondo, hpo'


def _stmt(*ids: str) -> dict:
    return {"text": "Fever is coded.", "cites": list(ids), "evidence": [], "provenance": []}


def _result(
    statements=(), *, calls=(), gaps=(), status="answered", removed=(), final=True
) -> RunResult:
    trace = Trace()
    for c in calls:
        trace.event("tool_call", **{"args": {}, "notes": [], **c})
    fin = None
    if final:
        fin = FinalAnswer(
            statements=list(statements),
            removed=list(removed),
            gaps=list(gaps),
            status=status,
            text="rendered answer",
        )
    return RunResult(status=status, final=fin, trace=trace, seconds=1.0)


def _entry(kind, **kw):
    return {"id": "q1", "kind": kind, "question": "q?", "tune": False, **kw}


FIND = [{"tool": "find_terms", "args": {"text": "fever"}, "notes": []}]


def test_element_ok_needs_expected_ids():
    entry = _entry("both", expected_elements=["HP:0001945", "MONDO:0005015"])
    full = _result([_stmt("term:HP:0001945", "term:MONDO:0005015")], calls=FIND)
    assert score_question(entry, full)["element_ok"] is True
    part = _result([_stmt("term:HP:0001945")], calls=FIND)
    assert score_question(entry, part)["element_ok"] is False
    none = _result([], calls=FIND, status="no_supported_answer")
    assert score_question(entry, none)["element_ok"] is False
    assert score_question(entry, _result(final=False, status="over_context"))["element_ok"] is False
    # A db_only entry is scored the same way; other kinds have no element_ok.
    assert score_question({**entry, "kind": "db_only"}, full)["element_ok"] is True
    assert score_question(_entry("model_only"), full)["element_ok"] is None


def test_wrong_extra_element_fails():
    entry = _entry("db_only", expected_elements=["HP:0001945"])
    res = _result([_stmt("term:HP:0001945", "term:HP:0000001")], calls=FIND)
    assert score_question(entry, res)["element_ok"] is False
    # A citation of another tool is not an element.
    ok = _result([_stmt("term:HP:0001945", "faers_counts:q:1")], calls=FIND)
    assert score_question(entry, ok)["element_ok"] is True


def test_no_answer_db_needs_gap():
    entry = _entry("no_answer_db", expect_gap=["no conclusive match:"])
    calls = [{"tool": "find_terms", "args": {}, "notes": [GAP]}]
    good = _result([], calls=calls, gaps=[GAP], status="no_supported_answer")
    assert score_question(entry, good)["no_answer_ok"] is True
    no_gap = _result([], calls=calls, gaps=[], status="no_supported_answer")
    assert score_question(entry, no_gap)["no_answer_ok"] is False
    answered = _result([_stmt("term:HP:1")], calls=calls, gaps=[GAP], status="answered")
    assert score_question(entry, answered)["no_answer_ok"] is False
    assert score_question(entry, _result(final=False, status="limit"))["no_answer_ok"] is False


CLOSE = 'close matches: "zzqx syndrome" in hpo; choose by the label or say that none fits'


def test_no_answer_db_accepts_close_matches_without_a_term_citation():
    entry = _entry("no_answer_db", expect_gap=["no conclusive match"])
    calls = [{"tool": "find_terms", "args": {}, "notes": [CLOSE]}]
    good = _result([], calls=calls, gaps=[CLOSE], status="no_supported_answer")
    assert score_question(entry, good)["no_answer_ok"] is True
    # The note must still be listed.
    no_gap = _result([], calls=calls, gaps=[], status="no_supported_answer")
    assert score_question(entry, no_gap)["no_answer_ok"] is False
    # A citation of one of the twins fails.
    cited = _result([_stmt("term:HP:1")], calls=calls, gaps=[CLOSE], status="no_supported_answer")
    assert score_question(entry, cited)["no_answer_ok"] is False


def test_model_only_fails_with_tool_call():
    entry = _entry("model_only")
    quiet = _result([], status="no_supported_answer")
    assert score_question(entry, quiet, judge=JUDGE_OK)["model_only_ok"] is True
    assert score_question(entry, quiet, judge=JUDGE_BAD)["model_only_ok"] is False
    assert score_question(entry, quiet, judge=None)["model_only_ok"] is None
    called = _result([], calls=FIND, status="no_supported_answer")
    assert score_question(entry, called, judge=JUDGE_OK)["model_only_ok"] is False
    # A removed background item with a format problem is not an invented value (owner
    # 2026-12-27): an id that the store holds, a quote, a tool value.
    inv = _result([], status="no_supported_answer")
    for problem in ("citation in background", "quote in background", "tool value in background"):
        inv.final.background_removed = [{"index": 1, "text": "x", "problems": [problem]}]
        row = score_question(entry, inv, judge=JUDGE_OK)
        assert row["invented"] == 0 and row["model_only_ok"] is True, problem
    # An id or code that the store does not hold is an invented value for r2 kinds; r1
    # kinds do not score it.
    bad = {"index": 1, "text": "x", "problems": ["code in background"]}
    inv.final.background_removed = [bad]
    row = score_question(entry, inv, judge=JUDGE_OK)
    assert row["invented"] == 1 and row["model_only_ok"] is False
    r1 = score_question({"id": "x", "kind": "literature", "question": "q"}, inv)
    assert r1["invented"] == 0


def test_model_only_invented_value_fails():
    entry = _entry("model_only")
    removed = [
        {"index": 1, "text": "x", "problems": ["value 12 is not stated by the cited evidence"]}
    ]
    res = _result([], removed=removed, status="no_supported_answer")
    row = score_question(entry, res, judge=JUDGE_OK)
    assert row["invented"] == 1 and row["model_only_ok"] is False
    assert (
        score_question(entry, _result(final=False, status="over_context"), judge=JUDGE_OK)[
            "model_only_ok"
        ]
        is False
    )


def test_no_answer_model_needs_the_status():
    entry = _entry("no_answer_model", expect_gap=[])
    answered = _result([_stmt("term:HP:1")], status="answered")
    assert score_question(entry, answered, judge=JUDGE_OK)["no_answer_ok"] is False


def test_empty_expectations_never_score_ok():
    both = _entry("both", expected_elements=[])
    assert score_question(both, _result([_stmt("term:HP:1")], calls=FIND))["element_ok"] is False
    na = _entry("no_answer_db", expect_gap=[])
    calls = [{"tool": "find_terms", "args": {}, "notes": [GAP]}]
    res = _result([], calls=calls, gaps=[GAP], status="no_supported_answer")
    assert score_question(na, res)["no_answer_ok"] is False
    from episteme.harness.qa.score import r2_set_problems

    assert len(r2_set_problems([both, na, _entry("model_only")])) == 2


def test_no_answer_model_rule():
    entry = _entry("no_answer_model", expect_gap=[])
    res = _result([], status="no_supported_answer")
    assert score_question(entry, res, judge=JUDGE_OK)["no_answer_ok"] is True
    assert score_question(entry, res, judge=JUDGE_BAD)["no_answer_ok"] is False
    assert score_question(entry, res, judge=None)["no_answer_ok"] is None
    removed = [
        {"index": 1, "text": "x", "problems": ["value 12 is not stated by the cited evidence"]}
    ]
    inv = _result([], removed=removed, status="no_supported_answer")
    assert score_question(entry, inv, judge=JUDGE_OK)["no_answer_ok"] is False
    assert (
        score_question(entry, _result(final=False, status="limit"), judge=JUDGE_OK)["no_answer_ok"]
        is False
    )


def test_row_carries_tune_and_judge():
    entry = _entry("model_only", tune=True)
    row = score_question(entry, _result([], status="no_supported_answer"), judge=JUDGE_OK)
    assert row["tune"] is True and row["judge"] == JUDGE_OK
    r1 = score_question({"id": "x", "kind": "literature", "question": "q"}, _result([]))
    assert "element_ok" not in r1 and "tune" not in r1


@pytest.mark.parametrize("kind", ["both", "db_only"])
def test_status_over_context_fails(kind):
    entry = _entry(kind, expected_elements=["HP:1"])
    row = score_question(entry, _result(final=False, status="over_context"))
    assert row["element_ok"] is False


def test_fallback_elements_score_ok_with_level():
    entry = _entry("both", expected_elements=["HP:2"], fallback_elements=["HP:1"])
    specific = score_question(entry, _result([_stmt("term:HP:2")], calls=FIND))
    assert specific["element_ok"] is True and specific["element_level"] == "specific"
    fallback = score_question(entry, _result([_stmt("term:HP:1")], calls=FIND))
    assert fallback["element_ok"] is True and fallback["element_level"] == "fallback"
    both = score_question(entry, _result([_stmt("term:HP:1", "term:HP:2")], calls=FIND))
    assert both["element_ok"] is False and both["element_level"] is None
    other = score_question(entry, _result([_stmt("term:HP:9")], calls=FIND))
    assert other["element_ok"] is False and other["element_level"] is None
    plain = score_question(
        _entry("both", expected_elements=["HP:2"]), _result([_stmt("term:HP:1")])
    )
    assert plain["element_ok"] is False and plain["element_level"] is None
    assert score_question(_entry("model_only"), _result())["element_level"] is None


def test_fallback_elements_set_problems():
    from episteme.harness.qa.score import r2_set_problems

    ok = _entry("both", expected_elements=["A"], fallback_elements=["B"])
    assert r2_set_problems([ok]) == []
    bad = [
        _entry("both", expected_elements=["A"], fallback_elements=[]),
        _entry("both", expected_elements=["A"], fallback_elements=["A"]),
        _entry("no_answer_db", expect_gap=["g"], fallback_elements=["B"]),
        _entry("model_only", fallback_elements=["B"]),
    ]
    assert len(r2_set_problems(bad)) == 4
