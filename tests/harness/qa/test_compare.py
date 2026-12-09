"""The round keep decision (spec 7.3): measures of a ``verify --repeat`` result, margins,
the forgetting guard, and the ``compare`` command. No model server and no database."""

from __future__ import annotations

import io
import json

import pytest

from episteme.harness.qa import __main__ as cli
from episteme.harness.qa.compare import (
    COUNT_MARGIN,
    FACTS_MARGIN,
    FORGET_POINTS,
    keep_decision,
    measures,
)


def _row(n: int, *, tools_terms: bool, answered: bool, facts: float | None, invented: int = 0):
    return {
        "id": f"q{n}",
        "kind": "drug_fact" if facts is not None else "literature",
        "tools_ok": tools_terms,
        "terms_ok": True,
        "facts_carried": facts,
        "invented": invented,
        "status": "answered" if answered else "no_supported_answer",
    }


def _run(tools_terms: int, answered: int, facts: float, *, total: int = 20, invented: int = 0):
    """``total`` rows: the first ``tools_terms`` have tools and terms, the first
    ``answered`` are answered, the last 4 are drug-fact rows with ``facts`` carried."""
    rows = []
    for n in range(total):
        drug = n >= total - 4
        rows.append(
            _row(
                n,
                tools_terms=n < tools_terms,
                answered=n < answered,
                facts=facts if drug else None,
                invented=invented if n == 0 else 0,
            )
        )
    return rows


def _results(run1, run2, *, complete: bool = True):
    return {
        "rows": run1,
        "repeat_rows": run2,
        "summary": {"total_questions": len(run1), "complete": complete, "finished": True},
    }


def _m(tools_terms, answered, facts, *, invented=0):
    return measures(
        _results(
            _run(tools_terms, answered, facts, invented=invented),
            _run(tools_terms, answered, facts),
        )
    )


MCQ = {"medqa": 61.0, "medmcqa": 50.0, "pubmedqa": 70.0}


def test_constants():
    assert (COUNT_MARGIN, FACTS_MARGIN, FORGET_POINTS) == (3, 0.05, 3.0)


def test_measures_mean_of_two_runs_and_invented_sum():
    m = measures(
        _results(
            _run(10, 12, 0.5, invented=1),
            _run(13, 14, 0.7, invented=2),
        )
    )
    assert m["tools_terms"] == 11.5
    assert m["answered"] == 13.0
    assert m["facts_carried_mean"] == pytest.approx(0.6)
    assert m["invented"] == 3
    assert m["complete"] is True


def test_measures_incomplete_without_repeat_or_when_limited():
    assert measures(_results(_run(10, 10, 0.5), None))["complete"] is False
    assert (
        measures(_results(_run(10, 10, 0.5), _run(10, 10, 0.5), complete=False))["complete"]
        is False
    )
    assert measures(_results(_run(10, 10, 0.5), _run(10, 10, 0.5, total=19)))["complete"] is False


def test_equal_within_margin():
    base = _m(10, 10, 0.50)
    tuned = _m(12, 12, 0.54)  # +2 questions and +0.04: equal, not better
    out = keep_decision(base, tuned, MCQ, MCQ)
    assert out["keep"] is False
    assert out["table"]["tools_terms"]["verdict"] == "equal"
    assert out["table"]["answered"]["verdict"] == "equal"
    assert out["table"]["facts_carried_mean"]["verdict"] == "equal"


def test_keep_two_better_none_worse():
    base = _m(10, 10, 0.50)
    tuned = _m(13, 12, 0.55)  # +3 questions and +0.05: better on two, equal on one
    out = keep_decision(base, tuned, MCQ, {**MCQ, "medqa": 58.0})  # exactly 3 points: ok
    assert out["keep"] is True, out["reasons"]
    assert out["table"]["tools_terms"]["verdict"] == "better"
    assert out["table"]["facts_carried_mean"]["verdict"] == "better"
    assert out["table"]["answered"]["verdict"] == "equal"


def test_drop_when_worse_on_one():
    base = _m(10, 10, 0.50)
    tuned = _m(14, 7, 0.60)  # better on two, worse on answered
    out = keep_decision(base, tuned, MCQ, MCQ)
    assert out["keep"] is False
    assert any("answered" in r and "worse" in r for r in out["reasons"])


def test_drop_on_invented():
    base = _m(10, 10, 0.50)
    tuned = _m(15, 15, 0.70, invented=1)
    out = keep_decision(base, tuned, MCQ, MCQ)
    assert out["keep"] is False
    assert any("invented" in r for r in out["reasons"])


def test_drop_on_forgetting():
    base = _m(10, 10, 0.50)
    tuned = _m(15, 15, 0.70)
    out = keep_decision(base, tuned, MCQ, {**MCQ, "medqa": 57.5})  # 61.0 -> 57.5
    assert out["keep"] is False
    assert any("medqa" in r for r in out["reasons"])
    assert not any("medmcqa" in r or "pubmedqa" in r for r in out["reasons"])


def test_forgetting_guard_reads_shared_benchmarks_only():
    base = _m(10, 10, 0.50)
    tuned = _m(15, 15, 0.70)
    out = keep_decision(base, tuned, {"medqa": 61.0}, {"medqa": 60.0, "pubmedqa": 10.0})
    # pubmedqa is on one side only: no forgetting reason for it, but no evidence either.
    assert out["keep"] is False
    assert out["reasons"] == ["no benchmark evidence: medmcqa, pubmedqa"]
    assert out["table"]["benchmarks"]["pubmedqa"]["forgetting"] is False


@pytest.mark.parametrize(
    ("base_mcq", "tuned_mcq", "missing"),
    [
        ({}, {}, "medmcqa, medqa, pubmedqa"),
        (MCQ, {}, "medmcqa, medqa, pubmedqa"),
        ({**MCQ, "pubmedqa": None}, MCQ, "pubmedqa"),
    ],
)
def test_no_keep_without_all_three_benchmarks(base_mcq, tuned_mcq, missing):
    base = _m(10, 10, 0.50)
    tuned = _m(15, 15, 0.70)  # better on every measure
    base_mcq = {k: v for k, v in base_mcq.items() if v is not None}
    out = keep_decision(base, tuned, base_mcq, tuned_mcq)
    assert out["keep"] is False
    assert out["reasons"] == [f"no benchmark evidence: {missing}"]


def test_incomplete_run_not_kept():
    base = _m(10, 10, 0.50)
    tuned = measures(_results(_run(15, 15, 0.7), None))
    out = keep_decision(base, tuned, MCQ, MCQ)
    assert out["keep"] is False
    assert "incomplete run" in out["reasons"]


def _write_verify(path, run1, run2):
    path.mkdir(parents=True)
    (path / "results.json").write_text(json.dumps(_results(run1, run2)), encoding="utf-8")


def _write_mcq(path, benchmark, percent, *, n=1273, limit=None):
    path.write_text(
        json.dumps(
            {
                "benchmark": benchmark,
                "n": n,
                "limit": limit,
                "accuracy": percent / 100,
                "accuracy_percent": percent,
            }
        ),
        encoding="utf-8",
    )
    return str(path)


def test_compare_command_writes_json_and_markdown(tmp_path):
    _write_verify(tmp_path / "base", _run(10, 10, 0.5), _run(10, 10, 0.5))
    _write_verify(tmp_path / "tuned", _run(14, 14, 0.6), _run(14, 14, 0.6))
    base_mcq = [_write_mcq(tmp_path / "b-medqa.json", "medqa", 61.0)]
    tuned_mcq = [_write_mcq(tmp_path / "t-medqa.json", "medqa", 57.5)]
    out_file = tmp_path / "cmp" / "compare.json"
    out = io.StringIO()
    code = cli.main(
        [
            "compare",
            "--base",
            str(tmp_path / "base"),
            "--tuned",
            str(tmp_path / "tuned"),
            "--base-mcq",
            *base_mcq,
            "--tuned-mcq",
            *tuned_mcq,
            "--out",
            str(out_file),
        ],
        out=out,
        err=io.StringIO(),
    )
    assert code == 1  # dropped on medqa forgetting
    data = json.loads(out_file.read_text(encoding="utf-8"))
    assert data["keep"] is False
    assert data["mcq"]["base"] == {"medqa": 61.0}
    md = out_file.with_suffix(".md").read_text(encoding="utf-8")
    for name in ("invented", "tools_terms", "facts_carried_mean", "answered", "medqa"):
        assert name in md
    assert "keep: False" in out.getvalue() or "keep: no" in out.getvalue()


def test_compare_command_refuses_a_missing_results_file(tmp_path):
    err = io.StringIO()
    code = cli.main(
        [
            "compare",
            "--base",
            str(tmp_path / "nope"),
            "--tuned",
            str(tmp_path / "nope2"),
            "--out",
            str(tmp_path / "c.json"),
        ],
        out=io.StringIO(),
        err=err,
    )
    assert code == 2
    assert "compare:" in err.getvalue()


def test_compare_command_refuses_an_md_out_file(tmp_path):
    err = io.StringIO()
    code = cli.main(
        ["compare", "--base", "b", "--tuned", "t", "--out", str(tmp_path / "c.md")],
        out=io.StringIO(),
        err=err,
    )
    assert code == 2
    assert "--out" in err.getvalue()
    assert not (tmp_path / "c.md").exists()


@pytest.mark.parametrize(
    ("base_files", "tuned_files", "message"),
    [
        ([("medqa", {})], [("medqa", {"n": 50})], "n"),
        ([("medqa", {})], [("medqa", {"limit": 50})], "limit"),
        ([("medqa", {}), ("pubmedqa", {"n": 1000})], [("medqa", {})], "pubmedqa"),
        ([("medqa", {})], [("medqa", {}), ("medmcqa", {"n": 4183})], "medmcqa"),
        ([("medqa", {})], [("medmcqa", {})], "medqa"),
    ],
)
def test_compare_command_refuses_mismatched_mcq_files(tmp_path, base_files, tuned_files, message):
    _write_verify(tmp_path / "base", _run(10, 10, 0.5), _run(10, 10, 0.5))
    _write_verify(tmp_path / "tuned", _run(14, 14, 0.6), _run(14, 14, 0.6))
    base = [_write_mcq(tmp_path / f"b-{b}.json", b, 60.0, **kw) for b, kw in base_files]
    tuned = [_write_mcq(tmp_path / f"t-{b}.json", b, 60.0, **kw) for b, kw in tuned_files]
    out_file = tmp_path / "cmp" / "compare.json"
    err = io.StringIO()
    code = cli.main(
        ["compare", "--base", str(tmp_path / "base"), "--tuned", str(tmp_path / "tuned")]
        + ["--base-mcq", *base, "--tuned-mcq", *tuned, "--out", str(out_file)],
        out=io.StringIO(),
        err=err,
    )
    assert code == 2
    assert "compare:" in err.getvalue() and message in err.getvalue()
    assert not out_file.exists()
    assert not out_file.with_suffix(".md").exists()
