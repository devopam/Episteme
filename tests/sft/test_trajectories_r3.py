"""Round 3 capture rules: checker text in a gap, no_answer_db status. No model server,
no database."""

from __future__ import annotations

from episteme.sft.trajectories import REJECT_REASONS

from .test_trajectories import _lines
from .test_trajectories_r2 import (
    TERM_ANSWER,
    _capture,
    _q,
    _term,
    _term_turns,
)

TERMS = [_term("mondo", "CC BY (commercial)")]


def test_reject_reasons_list_checker_text_in_gap():
    assert "checker_text_in_gap" in REJECT_REASONS
    assert "no_answer_status" in REJECT_REASONS


def test_checker_text_in_gap_is_rejected(tmp_path):
    answer = {
        "statements": [TERM_ANSWER["statements"][0]],
        "gaps": ["statement 1 (word overlap 0.10, needs 0.30): keep to what the cited result says"],
        "status": "answered",
    }
    out = _capture(tmp_path, _q(), _term_turns(answer=answer), TERMS)
    assert out["kept"] == 0 and out["rejected"]["checker_text_in_gap"] == 1, out
    detail = [e["detail"] for e in _lines(tmp_path / "requests.jsonl") if e["event"] == "outcome"]
    assert detail == ["a gap holds checker text"]


def test_plain_gap_is_kept(tmp_path):
    answer = {**TERM_ANSWER, "gaps": ["The lookup does not cover the dose."]}
    out = _capture(tmp_path, _q(), _term_turns(answer=answer), TERMS)
    assert out["kept"] == 1 and out["rejected"]["checker_text_in_gap"] == 0, out


def test_no_answer_db_run_needs_status_no_supported_answer(tmp_path):
    q = _q("no_answer_db", "Which term covers a made-up concept?")
    out = _capture(tmp_path, q, _term_turns(), TERMS)  # status answered
    assert out["kept"] == 0 and out["rejected"]["no_answer_status"] == 1, out
    detail = [e["detail"] for e in _lines(tmp_path / "requests.jsonl") if e["event"] == "outcome"]
    assert detail == ["a no_answer_db run did not give no_supported_answer"]
    gap_answer = {
        "statements": [],
        "gaps": ["no conclusive match: the term is not in the lookup"],
        "status": "no_supported_answer",
    }
    out = _capture(tmp_path / "ok", q, _term_turns(answer=gap_answer), TERMS)
    assert out["kept"] == 1 and out["rejected"]["no_answer_status"] == 0, out
