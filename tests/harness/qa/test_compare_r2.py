"""The r2 keep rule: three shares, two of three better, invented 0, benchmark guard."""

from __future__ import annotations

import io
import json

from episteme.harness.qa import __main__ as cli
from episteme.harness.qa.compare import keep_decision_r2, measures_r2

MCQ_BASE = {"medmcqa": 50.0, "medqa": 50.0, "pubmedqa": 50.0}


def _rows(el, na, mo, *, n=20, invented=0, tune_bad=False, judge=True):
    """``n`` rows of each of both, no_answer_db, model_only; the first ``el``/``na``/``mo``
    are ok. A tune row is wrong and invents a value when ``tune_bad``."""
    rows = []
    for i in range(n):
        rows.append(_r("both", i, element_ok=i < el, invented=invented if i == 0 else 0))
        rows.append(_r("no_answer_db", i, no_answer_ok=i < na))
        rows.append(_r("model_only", i, model_only_ok=(i < mo) if judge else None))
    if tune_bad:
        rows.append(_r("both", 99, element_ok=False, invented=5, tune=True))
        rows.append(_r("model_only", 99, model_only_ok=False, tune=True))
    return rows


def _r(kind, i, *, element_ok=None, no_answer_ok=None, model_only_ok=None, invented=0, tune=False):
    return {
        "id": f"{kind}-{i}",
        "kind": kind,
        "tune": tune,
        "status": "answered",
        "invented": invented,
        "element_ok": element_ok,
        "no_answer_ok": no_answer_ok,
        "model_only_ok": model_only_ok,
    }


def _m(a, b=None, *, complete=True):
    res = {"rows": a, "repeat_rows": b if b is not None else a, "summary": {"complete": complete}}
    return measures_r2(res)


def _decide(base, tuned, mcq_tuned=None, *, margin=0.05, min_better=2):
    return keep_decision_r2(
        base, tuned, MCQ_BASE, mcq_tuned or MCQ_BASE, margin=margin, min_better=min_better
    )


def test_r2_defaults_are_in_the_settings():
    import episteme.config as cfg

    s = cfg.get_settings()
    assert (s.r2_share_margin, s.r2_min_better) == (0.05, 2)
    assert (s.judge_max_tokens, s.judge_temperature) == (2000, 0.0)


def test_r2_keep_two_of_three():
    base = _m(_rows(10, 10, 10))
    better2 = _m(_rows(12, 12, 10))  # +0.10, +0.10, equal
    d = _decide(base, better2)
    assert d["keep"] and d["reasons"] == []
    better1 = _m(_rows(12, 10, 10))
    d = _decide(base, better1)
    assert not d["keep"] and "better on 1 of 3 shares (need 2)" in d["reasons"]
    # The thresholds are arguments: one better share is enough when min_better is 1.
    assert _decide(base, better1, min_better=1)["keep"]
    # A gain of exactly the margin counts; one question short of it does not.
    edge = _m(_rows(11, 11, 10))  # exactly +0.05 on two shares
    assert _decide(base, edge)["keep"]
    shy = _m(_rows(11, 10, 10), _rows(10, 11, 10))  # mean +0.025 on two
    assert not _decide(base, shy)["keep"]


def test_r2_shares_average_the_two_passes():
    m = _m(_rows(10, 10, 10), _rows(20, 10, 10))
    assert m["element_ok"] == 0.75 and m["no_answer_ok"] == 0.5 and m["model_only_ok"] == 0.5


def test_r2_tune_rows_excluded():
    plain = _m(_rows(10, 10, 10))
    with_tune = _m(_rows(10, 10, 10, tune_bad=True))
    assert with_tune["element_ok"] == plain["element_ok"]
    assert with_tune["model_only_ok"] == plain["model_only_ok"]
    assert with_tune["invented"] == 0  # the tune row invented 5 per pass


def test_r2_invented_blocks_keep():
    base = _m(_rows(10, 10, 10))
    tuned = _m(_rows(14, 14, 14), _rows(14, 14, 14, invented=1))
    assert tuned["invented"] == 1
    d = _decide(base, tuned)
    assert not d["keep"] and any("invented" in r for r in d["reasons"])


def test_r2_benchmark_guard():
    base = _m(_rows(10, 10, 10))
    tuned = _m(_rows(14, 14, 14))
    low = {**MCQ_BASE, "medqa": 46.9}
    d = _decide(base, tuned, low)
    assert not d["keep"] and any("medqa" in r for r in d["reasons"])
    ok = {**MCQ_BASE, "medqa": 47.0}
    assert _decide(base, tuned, ok)["keep"]
    d = keep_decision_r2(base, tuned, MCQ_BASE, {"medqa": 50.0}, margin=0.05, min_better=2)
    assert not d["keep"] and any("no benchmark evidence" in r for r in d["reasons"])


def test_r2_missing_judge_is_refused():
    nojudge = _m(_rows(14, 14, 14, judge=False))
    assert nojudge["judge_missing"] is True
    d = _decide(_m(_rows(10, 10, 10)), nojudge)
    assert not d["keep"] and any("judge" in r for r in d["reasons"])


def test_r2_incomplete_run_is_not_kept():
    d = _decide(_m(_rows(10, 10, 10)), _m(_rows(14, 14, 14), complete=False))
    assert not d["keep"] and "incomplete run" in d["reasons"]


def test_compare_cli_rule_r2(tmp_path):
    for name, rows in (("base", _rows(10, 10, 10)), ("tuned", _rows(14, 14, 14))):
        d = tmp_path / name
        d.mkdir()
        (d / "results.json").write_text(
            json.dumps({"rows": rows, "repeat_rows": rows, "summary": {"complete": True}})
        )
    mcq = []
    for name in ("base", "tuned"):
        files = []
        for b in MCQ_BASE:
            f = tmp_path / f"{name}-{b}.json"
            f.write_text(
                json.dumps({"benchmark": b, "accuracy_percent": 50.0, "n": 10, "limit": None})
            )
            files.append(str(f))
        mcq.append(files)
    out = tmp_path / "decision.json"
    buf = io.StringIO()
    code = cli.main(
        [
            "compare", "--rule", "r2",
            "--base", str(tmp_path / "base"), "--tuned", str(tmp_path / "tuned"),
            "--base-mcq", *mcq[0], "--tuned-mcq", *mcq[1], "--out", str(out),
        ],
        out=buf, err=buf,
    )  # fmt: skip
    assert code == 0, buf.getvalue()
    report = json.loads(out.read_text())
    assert report["keep"] and "element_ok" in report["table"]
    assert "element_ok" in out.with_suffix(".md").read_text()


def test_r2_repeat_rows_none_or_shorter_is_incomplete():
    rows = _rows(10, 10, 10)
    none = measures_r2({"rows": rows, "repeat_rows": None, "summary": {"complete": True}})
    assert none["complete"] is False
    short = measures_r2({"rows": rows, "repeat_rows": rows[:-3], "summary": {"complete": True}})
    assert short["complete"] is False
    d = _decide(_m(rows), short)
    assert not d["keep"] and "incomplete run" in d["reasons"]
