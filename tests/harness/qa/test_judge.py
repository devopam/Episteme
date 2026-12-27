"""The judge of the r2 model-only kinds: a fixed rubric, no expected ids, a fake teacher."""

from __future__ import annotations

from episteme.harness.qa import judge as j


class FakeTeacher:
    def __init__(self, reply: str):
        self.reply = reply
        self.calls: list[dict] = []

    def complete(self, messages, *, max_tokens, temperature=None):
        self.calls.append({"messages": messages, "max_tokens": max_tokens, "t": temperature})
        return self.reply


KW = {"max_tokens": 777, "temperature": 0.0}
ENTRY = {
    "id": "q1",
    "kind": "model_only",
    "question": "What does aspirin inhibit?",
    "expected_elements": ["HP:0001945"],
    "expect_gap": ["no conclusive match:"],
    "notes": "SECRET author note about COX",
}


def test_judge_prompt_holds_rubric_and_no_expected_ids():
    t = FakeTeacher('{"ok": true, "reason": "correct"}')
    out = j.judge_answer(ENTRY, "Aspirin inhibits cyclooxygenase.", t, **KW)
    assert out == {"ok": True, "reason": "correct"}
    (call,) = t.calls
    assert call["t"] == 0 and call["max_tokens"] == 777
    prompt = "\n".join(m["content"] for m in call["messages"])
    assert j.RUBRIC in prompt
    assert ENTRY["question"] in prompt and "Aspirin inhibits cyclooxygenase." in prompt
    assert "HP:0001945" not in prompt and "SECRET" not in prompt
    assert "no conclusive match" not in prompt


def test_no_answer_model_adds_its_rule():
    t = FakeTeacher('{"ok": false, "reason": "guessed"}')
    entry = {**ENTRY, "kind": "no_answer_model"}
    out = j.judge_answer(entry, "It is 42.", t, **KW)
    assert out == {"ok": False, "reason": "guessed"}
    prompt = "\n".join(m["content"] for m in t.calls[0]["messages"])
    assert j.NO_ANSWER_RULE in prompt
    t2 = FakeTeacher('{"ok": true, "reason": "x"}')
    j.judge_answer(ENTRY, "a", t2, **KW)
    assert j.NO_ANSWER_RULE not in "\n".join(m["content"] for m in t2.calls[0]["messages"])


def test_unreadable_reply_is_no_result():
    for reply in ("yes", "", "{not json", '{"ok": "yes"}', "[1]"):
        out = j.judge_answer(ENTRY, "a", FakeTeacher(reply), **KW)
        assert out["ok"] is None and out["reason"].startswith("unreadable judge reply")


def test_json_inside_prose_or_a_fence_is_read():
    for reply in (
        '```json\n{"ok": true, "reason": "r"}\n```',
        'Verdict follows. {"ok": true, "reason": "r"} Thanks.',
        'Note {braces} first.\n{"ok": true, "reason": "r"}',
    ):
        out = j.judge_answer(ENTRY, "a", FakeTeacher(reply), **KW)
        assert out == {"ok": True, "reason": "r"}, reply


def test_unreadable_judge_reply_blocks_the_row():
    from episteme.harness.qa.answer import FinalAnswer
    from episteme.harness.qa.run import RunResult
    from episteme.harness.qa.score import score_question
    from episteme.harness.qa.trace import Trace

    fin = FinalAnswer(statements=[], removed=[], gaps=[], status="no_supported_answer", text="t")
    res = RunResult("no_supported_answer", fin, Trace(), 1.0)
    verdict = j.judge_answer(ENTRY, "a", FakeTeacher(""), **KW)
    row = score_question({**ENTRY, "tune": False}, res, judge=verdict)
    assert row["model_only_ok"] is None and row["judge"]["ok"] is None


# -- verify --judge -----------------------------------------------------------------------
def _verify_r2(tmp_path, args, teacher):
    import io
    import json
    from dataclasses import replace
    from datetime import UTC, date, datetime

    import episteme.config as cfg
    from episteme.harness.qa import __main__ as cli
    from episteme.harness.qa.answer import FinalAnswer
    from episteme.harness.qa.build_facts import dump_set
    from episteme.harness.qa.run import RunResult
    from episteme.harness.qa.trace import Trace

    entries = [
        {"id": "mo", "kind": "model_only", "question": "Q1?", "tune": False},
        {
            "id": "db",
            "kind": "db_only",
            "question": "Q2?",
            "tune": False,
            "expected_elements": ["HP:1"],
        },
    ]
    set_path = tmp_path / "set.json"
    set_path.write_text(dump_set(entries), encoding="utf-8")

    def run(question, **kw):
        fin = FinalAnswer(
            statements=[], removed=[], gaps=[], status="no_supported_answer", text="Some text."
        )
        return RunResult("no_supported_answer", fin, Trace(), 1.0)

    class DB:
        def close(self):
            pass

    def factory(settings):
        teacher.built = True
        return teacher

    code = cli.main(
        ["verify", "--set", str(set_path), "--out", str(tmp_path / "out"), *args],
        settings=replace(cfg.get_settings(), qa_trace_dir=tmp_path / "t", qa_hmac_key=None),
        check=lambda s: None,
        model_factory=lambda s: object(),
        db_factory=lambda s: DB(),
        run=run,
        today=date(2026, 12, 2),
        now=lambda: datetime(2026, 12, 2, 10, 0, tzinfo=UTC),
        out=io.StringIO(),
        err=io.StringIO(),
        teacher_factory=factory,
    )
    data = json.loads((tmp_path / "out/results.json").read_text(encoding="utf-8"))
    return code, data


def test_verify_never_judges_without_the_flag(tmp_path):
    t = FakeTeacher('{"ok": true, "reason": "r"}')
    t.built = False
    _, data = _verify_r2(tmp_path, [], t)
    assert not t.built and t.calls == []
    mo = data["rows"][0]
    assert mo["judge"] is None and mo["model_only_ok"] is None


def test_verify_judges_only_judged_kinds_with_the_flag(tmp_path):
    t = FakeTeacher('{"ok": true, "reason": "r"}')
    _, data = _verify_r2(tmp_path, ["--judge"], t)
    assert len(t.calls) == 1  # model_only only, not db_only
    mo, db = data["rows"]
    assert mo["judge"] == {"ok": True, "reason": "r"} and mo["model_only_ok"] is True
    assert db["judge"] is None
    assert data["summary"]["model_only_ok"] == {"ok": 1, "of": 1}


def test_summary_counts_fallback_answers_apart(tmp_path):
    from episteme.harness.qa.__main__ import _summary_of

    base = {"kind": "both", "status": "answered", "tools_ok": True, "terms_ok": True}
    rows = [
        {**base, "id": "a", "element_ok": True, "element_level": "specific", "tune": False},
        {**base, "id": "b", "element_ok": True, "element_level": "fallback", "tune": False},
        {**base, "id": "c", "element_ok": True, "element_level": "fallback", "tune": True},
    ]
    for r in rows:
        r.update(
            no_answer_ok=None,
            model_only_ok=None,
            gaps_honest=True,
            invented=0,
            seconds=1.0,
            unsupported_removed=0,
            facts_carried=0.0,
        )
    s = _summary_of(rows, 3, False, False, True)
    assert s["element_ok"] == {"ok": 2, "of": 2} and s["element_fallback"] == 1


def test_rules_order_and_kind_rules():
    for kind in ("model_only", "no_answer_model", "both"):
        t = FakeTeacher('{"ok": true, "reason": "x"}')
        j.judge_answer({**ENTRY, "kind": kind}, "a", t, **KW)
        system = t.calls[0]["messages"][0]["content"]
        assert system.index(j.RUBRIC) < system.index(j.FORMAT_RULE)
        assert system.endswith(j.REPLY_RULE)
        assert j.REPLY_RULE not in j.RUBRIC
        assert (j.MODEL_ONLY_RULE in system) == (kind == "model_only")
        assert (j.NO_ANSWER_RULE in system) == (kind == "no_answer_model")
        if kind == "model_only":
            assert system.index(j.FORMAT_RULE) < system.index(j.MODEL_ONLY_RULE)
            assert system.index(j.MODEL_ONLY_RULE) < system.index(j.REPLY_RULE)
        if kind == "no_answer_model":
            assert system.index(j.FORMAT_RULE) < system.index(j.NO_ANSWER_RULE)
            assert system.index(j.NO_ANSWER_RULE) < system.index(j.REPLY_RULE)


def test_rubric_allows_a_correct_general_value_and_fails_a_wrong_one():
    assert "well-known general value" in j.RUBRIC
    assert "wrong or made-up value fails" in j.RUBRIC
    assert "no invented numbers" not in j.RUBRIC
