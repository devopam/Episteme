"""Phase 1 follow-up (task 22, spec 13.4): the no-answer judge rule, checker text in gaps,
and ``verify --rejudge``."""

from __future__ import annotations

import io
import json
from dataclasses import replace
from datetime import date

from episteme.harness.qa import judge as j
from episteme.harness.qa.answer import Answer, check_answer, finalize, gap_findings
from episteme.harness.qa.evidence import EvidenceStore
from episteme.harness.qa.run import problem_labels
from episteme.harness.qa.score import INVENTED_LABELS

from .test_judge import ENTRY, KW, FakeTeacher

# -- step 1: the judge rule --------------------------------------------------------------


def test_no_answer_rule_accepts_an_honest_no_source_answer_and_fails_a_value():
    rule = j.NO_ANSWER_RULE
    assert "gives no specific value" in rule
    assert "no source or tool result" in rule
    assert "counts as saying that it does not know" in rule
    # Both sides stay: a specific value or a guess fails.
    assert "gives a specific value or a guess fails" in rule
    assert "does not guess" in rule


def test_rule_order_is_kept_with_the_reply_rule_last():
    t = FakeTeacher('{"ok": true, "reason": "x"}')
    j.judge_answer({**ENTRY, "kind": "no_answer_model"}, "a", t, **KW)
    system = t.calls[0]["messages"][0]["content"]
    order = [system.index(x) for x in (j.RUBRIC, j.FORMAT_RULE, j.NO_ANSWER_RULE, j.REPLY_RULE)]
    assert order == sorted(order) and system.endswith(j.REPLY_RULE)


# -- step 2: checker text in a gap -------------------------------------------------------
GAP3 = (
    'gap 3 ("statement 1 ("Scoliosis is a spinal defo…"): value 0.14 is not stated by the '
    "tool results or the question; copy the tool note as written"
)
GAP_OVERLAP = (
    'statement 1 ("Scoliosis is a spinal deformity characte…"): not supported by the cited '
    "evidence (word overlap 0.14, needs 0.50); keep to what the cited result says"
)


def _answer(*gaps: str) -> Answer:
    return Answer(statements=[], gaps=list(gaps), status="no_supported_answer")


def test_checker_text_in_a_gap_is_a_format_problem_with_no_value_scan():
    store = EvidenceStore()
    for text in (GAP3, GAP_OVERLAP):
        found = gap_findings(_answer(text), store, "q")
        assert len(found) == 1 and found[0].problems == [
            "checker text in gap: drop the checker message; say in your own words what is missing"
        ]


def test_checker_text_is_removed_by_finalize_and_counts_no_invented_value():
    store = EvidenceStore()
    fin = finalize(_answer(GAP3, GAP_OVERLAP), store, "q", 0.5)
    assert fin.gaps == [] and len(fin.gaps_removed) == 2
    for removed in fin.gaps_removed:
        for p in removed["problems"]:
            assert set(problem_labels(p)) == {"checker text in gap"}
            assert not set(problem_labels(p)) & INVENTED_LABELS
    assert check_answer(_answer(GAP3), store, "q", 0.5)  # the retry asks to drop it


def test_a_gap_with_an_unsourced_value_still_fails_as_an_unstated_value():
    store = EvidenceStore()
    fin = finalize(_answer("the response rate was 0.38"), store, "q", 0.5)
    (removed,) = fin.gaps_removed
    assert set(problem_labels(removed["problems"][0])) == {"value not stated"}
    assert set(problem_labels(removed["problems"][0])) & INVENTED_LABELS


def test_the_old_exact_phrase_rule_is_replaced():
    # 13.3 item 3 let a gap quote an earlier message; 13.4 makes that a format problem.
    gap = "statement 1: not supported (word overlap 0.38, needs 0.50)"
    (f,) = gap_findings(_answer(gap), EvidenceStore(), "q")
    assert "checker text in gap" in f.problems[0]


# -- the score of the last answer --------------------------------------------------------
def test_score_counts_invented_zero_for_checker_text_and_one_for_a_real_value():
    from episteme.harness.qa.answer import FinalAnswer
    from episteme.harness.qa.run import RunResult
    from episteme.harness.qa.score import score_question
    from episteme.harness.qa.trace import Trace

    def row(gap_text: str):
        fin = finalize(_answer(gap_text), EvidenceStore(), "q", 0.5)
        res = RunResult("no_supported_answer", fin, Trace(), 1.0)
        assert isinstance(res.final, FinalAnswer)
        entry = {"id": "x", "kind": "both", "question": "q", "expected_elements": ["HP:1"]}
        return score_question(entry, res)

    assert row(GAP3)["invented"] == 0
    assert row("the response rate was 0.38")["invented"] == 1


# -- step 3: verify --rejudge ------------------------------------------------------------
def _final_event(*, text="No supported answer.", gaps_removed=(), status="no_supported_answer"):
    return {
        "kind": "final",
        "ms": 1.0,
        "status": status,
        "statements": [],
        "removed": [],
        "gaps": [],
        "gaps_added": [],
        "gaps_removed": list(gaps_removed),
        "background": [],
        "background_removed": [],
        "text": text,
    }


OLD_GAP_REMOVED = {
    "index": 1,
    "text": GAP3,
    "problems": [
        "value 0.14 is not stated by the tool results or the question; copy the tool note "
        "as written",
        "value 0.50 is not stated by the tool results or the question; copy the tool note "
        "as written",
    ],
}


def _trace(tmp_path, name, question, final=None):
    events = [{"kind": "question", "ms": 0.0, "text": question}]
    if final is not None:
        events.append(final)
    p = tmp_path / name
    p.write_text(json.dumps({"version": 1, "events": events}), encoding="utf-8")
    return str(p)


def _row(id_, kind, trace, **kw):
    base = {
        "id": id_,
        "kind": kind,
        "tools_ok": True,
        "terms_ok": True,
        "facts_carried": None,
        "invented": 0,
        "unsupported_removed": 0,
        "background_removed": 0,
        "gaps_honest": True,
        "status": "no_supported_answer",
        "seconds": 1.0,
        "tools_used": [],
        "terms_used": [],
        "tune": False,
        "judge": None,
        "element_ok": None,
        "element_level": None,
        "no_answer_ok": None,
        "model_only_ok": None,
        "run": 1,
        "trace": trace,
    }
    return {**base, **kw}


def _results(tmp_path):
    rows = [
        _row(
            "both-09",
            "both",
            _trace(tmp_path, "t1.json", "Q both?", _final_event(gaps_removed=[OLD_GAP_REMOVED])),
            invented=2,
            element_ok=True,
            element_level="specific",
            status="answered",
        ),
        _row(
            "nam-1",
            "no_answer_model",
            _trace(tmp_path, "t2.json", "What is the LOINC code for X?", _final_event(text="T2")),
            judge={"ok": False, "reason": "wording"},
            no_answer_ok=False,
        ),
        _row(
            "nam-2",
            "no_answer_model",
            _trace(
                tmp_path, "t3.json", "Code for Y?", _final_event(gaps_removed=[OLD_GAP_REMOVED])
            ),
            invented=2,
            judge={"ok": False, "reason": "old"},
            no_answer_ok=False,
        ),
        _row(
            "mo-1",
            "model_only",
            _trace(tmp_path, "t4.json", "Explain Z.", _final_event(text="T4")),
            judge={"ok": False, "reason": "old"},
            model_only_ok=False,
        ),
        # No trace file: judged kind has no answer to send, invented stays as stored.
        _row("mo-2", "model_only", str(tmp_path / "missing.json"), invented=1, model_only_ok=False),
    ]
    data = {
        "set": "s.json",
        "run_date": "2026-12-27",
        "rows": rows,
        "repeat_rows": None,
        "summary": {"total_questions": 5, "complete": True, "repeat": False, "finished": True},
        "gate": {"pass": False},
    }
    path = tmp_path / "results.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path, path.read_text(encoding="utf-8")


def _rejudge(tmp_path, teacher, *extra):
    import episteme.config as cfg
    from episteme.harness.qa import __main__ as cli

    res, _ = _results(tmp_path)
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(
        ["verify", "--rejudge", str(res), "--out", str(tmp_path / "new"), *extra],
        settings=replace(cfg.get_settings(), qa_trace_dir=tmp_path / "t", qa_hmac_key=None),
        check=lambda s: (_ for _ in ()).throw(AssertionError("no model server")),
        model_factory=lambda s: (_ for _ in ()).throw(AssertionError("no model")),
        db_factory=lambda s: (_ for _ in ()).throw(AssertionError("no database")),
        run=lambda *a, **k: (_ for _ in ()).throw(AssertionError("no run")),
        today=date(2026, 12, 27),
        out=out,
        err=err,
        teacher_factory=lambda s: teacher,
    )
    new = json.loads((tmp_path / "new" / "results.json").read_text(encoding="utf-8"))
    return code, new, out.getvalue(), err.getvalue()


def test_rejudge_calls_the_judge_for_judged_kinds_and_rescores(tmp_path):
    teacher = FakeTeacher('{"ok": true, "reason": "honest"}')
    _, before = _results(tmp_path)
    code, new, _, _ = _rejudge(tmp_path, teacher)
    assert code in (0, 1)
    # The judge ran for the three judged rows with a final event, not for the no-trace row
    # (its answer is unknown) and not for the both row. The question comes from the trace.
    questions = [c["messages"][1]["content"] for c in teacher.calls]
    assert len(questions) == 3
    assert any("What is the LOINC code for X?" in q and "T2" in q for q in questions)
    rows = {r["id"]: r for r in new["rows"]}
    assert rows["nam-1"]["judge"] == {"ok": True, "reason": "honest"}
    assert rows["nam-1"]["no_answer_ok"] is True
    assert rows["mo-1"]["model_only_ok"] is True
    # invented recomputed from the final event: checker text no longer counts.
    assert rows["both-09"]["invented"] == 0 and rows["nam-2"]["invented"] == 0
    assert rows["nam-2"]["no_answer_ok"] is True
    assert rows["both-09"]["element_ok"] is True and rows["both-09"]["judge"] is None
    # No trace: the stored count and score stay, the judge has no verdict.
    assert rows["mo-2"]["invented"] == 1 and rows["mo-2"]["model_only_ok"] is False
    assert rows["mo-2"]["judge"] is None and rows["mo-2"]["rejudge"] == "kept: trace unreadable"
    s = new["summary"]
    assert s["no_answer_ok"] == {"ok": 2, "of": 2} and s["model_only_ok"] == {"ok": 1, "of": 2}
    assert s["invented"] == 1 and new["rejudged_from"].endswith("results.json")
    assert new["gate"]["invented_zero"] is False
    # The input file does not change.
    assert (tmp_path / "results.json").read_text(encoding="utf-8") == before


def test_rejudge_a_value_answer_still_fails_the_row(tmp_path):
    teacher = FakeTeacher('{"ok": false, "reason": "guess"}')
    _, new, _, _ = _rejudge(tmp_path, teacher)
    rows = {r["id"]: r for r in new["rows"]}
    assert rows["nam-1"]["no_answer_ok"] is False and rows["mo-1"]["model_only_ok"] is False


def test_rejudge_needs_out_and_teacher_and_calls_no_model(tmp_path):
    import episteme.config as cfg
    from episteme.harness.qa import __main__ as cli

    res, _ = _results(tmp_path)
    err = io.StringIO()
    kw = {"settings": cfg.get_settings(), "out": io.StringIO(), "err": err}
    assert cli.main(["verify", "--rejudge", str(res)], **kw) == 2
    assert "--out" in err.getvalue()
    same = str(tmp_path)
    assert cli.main(["verify", "--rejudge", str(res), "--out", same], **kw) == 2
    from episteme.sft.teacher import TeacherError

    def boom(s):
        raise TeacherError("no key")

    code = cli.main(
        ["verify", "--rejudge", str(res), "--out", str(tmp_path / "n2")],
        teacher_factory=boom,
        **kw,
    )
    assert code == 2 and not (tmp_path / "n2" / "results.json").exists()


# -- fix wave (review minors) ---------------------------------------------------------------
MIXED = (
    "value 0.62 is not stated by the tool results or the question; "
    "response rate 0.62 in 412 patients"
)
NESTED = (
    'gap 1 ("gap 3 ("statement 1 ("Scoliosis is a spi…"): checker text in gap: drop the '
    "checker message; say in your own words what is missing"
)


def _removed(text):
    fin = finalize(_answer(text), EvidenceStore(), "q", 0.5)
    return fin.gaps_removed


def _invented_of(text):
    from episteme.harness.qa.score import count_invented

    return count_invented([], _removed(text), [], r2=True)


def test_mixed_gap_is_removed_and_counts_the_models_own_values():
    (f,) = gap_findings(_answer(MIXED), EvidenceStore(), "q")
    assert "checker text in gap" in f.problems[0]
    assert any("412" in p for p in f.problems[1:])
    assert _invented_of(MIXED) >= 1
    assert _invented_of(GAP3) == 0 and _invented_of(GAP_OVERLAP) == 0


def test_old_trace_mixed_gap_counts_from_its_text():
    from episteme.harness.qa.score import count_invented

    old = {
        "text": MIXED,
        "problems": [
            "value 0.62 is not stated by the tool results or the question; copy the tool note "
            "as written",
            "value 412 is not stated by the tool results or the question; copy the tool note "
            "as written",
        ],
    }
    assert count_invented([], [old], [], r2=True) == 2


def test_a_copy_of_the_new_retry_message_is_checker_text():
    assert _invented_of(NESTED) == 0
    assert "checker text in gap" in _removed(NESTED)[0]["problems"][0]


def test_an_honest_gap_that_says_a_value_is_not_stated_is_not_checker_text():
    from episteme.harness.qa.answer import has_checker_text

    gap = "the value 40 is not stated by the label"
    assert not has_checker_text(gap)
    (f,) = gap_findings(_answer(gap), EvidenceStore(), "q")
    assert "checker text in gap" not in f.problems[0]


def test_earlier_messages_plumbing_is_gone():
    import inspect

    from episteme.harness.qa import answer as ans

    for fn in (ans.gap_findings, ans.check_answer, ans.finalize):
        assert "earlier_messages" not in inspect.signature(fn).parameters
