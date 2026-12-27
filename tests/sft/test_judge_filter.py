"""Judge filter: candidates, verdicts, the token cap and resume. A fake teacher; no call."""

from __future__ import annotations

import json

from episteme import config
from episteme.sft import __main__ as sft_main
from episteme.sft import judge_filter as jf
from episteme.sft.reuse import file_sha256, read_jsonl, write_jsonl
from episteme.sft.teacher import BudgetExceeded, TeacherError

SETTINGS = config.get_settings()


def _final(background, statements=None, gaps=None) -> dict:
    return {
        "statements": statements or [],
        "gaps": gaps or [],
        "status": "no_supported_answer",
        "background": background,
    }


def _call(args: dict) -> dict:
    fn = {"name": "final_result", "arguments": json.dumps(args)}
    return {"role": "assistant", "tool_calls": [{"id": "c", "type": "function", "function": fn}]}


def bg_example(row: str, text: str = "fact") -> dict:
    return {
        "kind": "background",
        "messages": [
            {"role": "system", "content": "S"},
            {"role": "user", "content": f"Question {row}?"},
            _call(_final([text])),
        ],
        "tools": [],
        "lineage": {"row": row},
    }


def model_only_rows(row: str, text: str = "fact") -> list[dict]:
    lin = {"row": row, "question_kind": "model_only", "step": "plan"}
    plan = {"kind": "tool_use", "messages": [], "tools": [], "lineage": lin}
    ans = {
        "kind": "tool_use",
        "messages": [{"role": "user", "content": f"Question {row}?"}, _call(_final([text]))],
        "tools": [],
        "lineage": {**lin, "step": "answer"},
    }
    return [plan, ans]


def other_row(row: str) -> list[dict]:
    lin = {"row": row, "question_kind": "db_only", "step": "answer"}
    return [{"kind": "tool_use", "messages": [], "tools": [], "lineage": lin}]


class FakeTeacher:
    """Fails an answer that holds ``WRONG``; counts 100 tokens a call."""

    def __init__(self, cap: int = 10**9, per_call: int = 100, replies: dict | None = None):
        self.cap, self.per_call, self.used_tokens = cap, per_call, 0
        self.calls: list[list[dict]] = []
        self.replies = replies or {}

    def complete(self, messages, *, max_tokens, temperature=None):
        if self.used_tokens + self.per_call > self.cap:
            raise BudgetExceeded(self.used_tokens, self.per_call, self.cap)
        self.calls.append(messages)
        self.used_tokens += self.per_call
        user = messages[1]["content"]
        for key, reply in self.replies.items():
            if key in user:
                if isinstance(reply, Exception):
                    raise reply
                return reply
        ok = "WRONG" not in user
        return json.dumps({"ok": ok, "reason": "fine" if ok else "wrong fact"})


def run(tmp_path, records, teacher, cap=10**9, name="in.jsonl"):
    src = tmp_path / name
    write_jsonl(src, records)
    return jf.run_judge_filter([src], tmp_path / "out", SETTINGS, teacher, cap_tokens=cap)


def test_only_model_only_answers_and_background_are_judged(tmp_path):
    recs = [*model_only_rows("m1"), *other_row("d1"), bg_example("b1")]
    t = FakeTeacher()
    manifest = run(tmp_path, recs, t)
    assert len(t.calls) == 2
    assert manifest["candidates_by_kind"] == {"tool_use": 1, "background": 1}
    assert manifest["judged"] == 2 and manifest["passed"] == 2 and manifest["complete"]
    assert len(read_jsonl(tmp_path / "out" / "records.jsonl")) == 4


def test_the_judge_sees_the_question_and_the_rendered_answer(tmp_path):
    run(tmp_path, [bg_example("b1", "A fact.")], t := FakeTeacher())
    system, user = t.calls[0]
    assert "An answer with no Background items" in system["content"]
    assert "Question b1?" in user["content"]
    assert "No supported answer." in user["content"] and "- A fact." in user["content"]


def test_a_failed_model_only_row_loses_plan_and_answer_records(tmp_path):
    recs = [*model_only_rows("m1", "WRONG dose"), *model_only_rows("m2"), bg_example("b1", "WRONG")]
    manifest = run(tmp_path, recs, FakeTeacher())
    out = tmp_path / "out"
    kept = read_jsonl(out / "records.jsonl")
    assert {r["lineage"]["row"] for r in kept} == {"m2"} and len(kept) == 2
    assert manifest["failed"] == 2
    assert manifest["dropped_ids"] == ["tool_use/m1", "background/b1"]
    dropped = read_jsonl(out / "dropped.jsonl")
    assert dropped[0] == {"id": "tool_use/m1", "reason": "judge_failed", "detail": "wrong fact"}


def test_an_unreadable_answer_is_dropped_without_a_call(tmp_path):
    bad = bg_example("b1")
    bad["messages"][-1] = {"role": "assistant", "content": "no tool call"}
    t = FakeTeacher()
    manifest = run(tmp_path, [bad, bg_example("b2")], t)
    assert len(t.calls) == 1 and manifest["unreadable"] == 1
    assert read_jsonl(tmp_path / "out" / "dropped.jsonl")[0]["reason"] == "unreadable_record"


def test_the_cap_stops_cleanly_and_writes_what_was_judged(tmp_path):
    recs = [bg_example(f"b{i}") for i in range(5)]
    manifest = run(tmp_path, recs, FakeTeacher(cap=250), cap=250)
    assert manifest["stopped"] == "cap" and not manifest["complete"]
    assert manifest["judged"] == 2 and manifest["unjudged"] == 3
    out = tmp_path / "out"
    assert len(read_jsonl(out / "judged.jsonl")) == 2
    assert len(read_jsonl(out / "records.jsonl")) == 2
    assert len(read_jsonl(out / "unjudged.jsonl")) == 3


def test_a_rerun_skips_judged_records_and_counts_earlier_tokens(tmp_path):
    recs = [bg_example(f"b{i}") for i in range(5)]
    run(tmp_path, recs, FakeTeacher(cap=250), cap=250)
    t = FakeTeacher()
    manifest = run(tmp_path, recs, t, cap=10**9)
    assert len(t.calls) == 3 and manifest["complete"] and manifest["judged"] == 5
    assert manifest["tokens_used_earlier"] == 200 and manifest["tokens_used_this_run"] == 300
    assert len(read_jsonl(tmp_path / "out" / "judged.jsonl")) == 5
    # A cap that earlier runs have used up sends nothing.
    t3 = FakeTeacher()
    again = run(tmp_path, recs, t3, cap=500)
    assert t3.calls == [] and again["judged"] == 5


def test_an_exhausted_cap_from_earlier_runs_sends_nothing(tmp_path):
    recs = [bg_example(f"b{i}") for i in range(3)]
    run(tmp_path, recs, FakeTeacher(cap=200), cap=200)
    t = FakeTeacher()
    manifest = run(tmp_path, recs, t, cap=200)
    assert t.calls == [] and manifest["stopped"] == "cap" and manifest["unjudged"] == 1


def test_a_reply_with_no_verdict_is_not_judged_and_is_tried_again(tmp_path):
    recs = [bg_example("b1", "ODD"), bg_example("b2")]
    t = FakeTeacher(replies={"ODD": "I cannot say"})
    manifest = run(tmp_path, recs, t)
    assert manifest["judged"] == 1 and manifest["unjudged"] == 1
    assert manifest["failed_calls_this_run"] == 1
    assert read_jsonl(tmp_path / "out" / "unjudged.jsonl")[0]["lineage"]["row"] == "b1"
    t2 = FakeTeacher()
    assert run(tmp_path, recs, t2)["complete"] and len(t2.calls) == 1


def test_repeated_failed_calls_stop_the_step(tmp_path):
    recs = [bg_example(f"b{i}", "ODD") for i in range(9)]
    t = FakeTeacher(replies={"ODD": TeacherError("down")})
    manifest = run(tmp_path, recs, t)
    assert manifest["stopped"] == "failures" and manifest["judged"] == 0
    assert manifest["failed_calls_this_run"] == jf.MAX_CONSECUTIVE_FAILURES


def test_a_row_in_two_inputs_is_judged_once(tmp_path):
    a, b = tmp_path / "a.jsonl", tmp_path / "b.jsonl"
    write_jsonl(a, [bg_example("b1")])
    write_jsonl(b, [bg_example("b1"), bg_example("b2")])
    t = FakeTeacher()
    manifest = jf.run_judge_filter([a, b], tmp_path / "o", SETTINGS, t, cap_tokens=10**9)
    assert len(t.calls) == 2 and manifest["records_in"] == 2
    assert manifest["inputs"][0]["sha256"] == file_sha256(a)


def test_background_paths_read_only_background_records(tmp_path):
    a, b = tmp_path / "a.jsonl", tmp_path / "round.jsonl"
    write_jsonl(a, model_only_rows("m1"))
    write_jsonl(b, [*model_only_rows("m9"), bg_example("b1"), *other_row("d1")])
    t = FakeTeacher()
    manifest = jf.run_judge_filter(
        [a], tmp_path / "o", SETTINGS, t, cap_tokens=10**9, background_paths=[b]
    )
    assert len(t.calls) == 2 and manifest["records_in"] == 3
    assert manifest["candidates_by_kind"] == {"tool_use": 1, "background": 1}


def test_count_estimates_tokens_and_usd_without_a_teacher():
    recs = [*model_only_rows("m1"), *other_row("d1"), bg_example("b1")]
    r = jf.count_candidates(recs, max_tokens=2000, usd_per_m_tokens=0.5)
    assert r["calls"] == 2 and r["by_kind"] == {"tool_use": 1, "background": 1}
    assert r["tokens_upper_bound"] == r["prompt_tokens"] + 4000
    assert r["prompt_tokens"] > 0 and r["usd_upper_bound"] > r["usd_prompt_only"]


def test_token_cap_from_usd():
    assert jf.token_cap(5, 0.5) == 10_000_000


def test_cli_count_and_run(tmp_path, capsys):
    src = tmp_path / "in.jsonl"
    write_jsonl(src, [bg_example("b1"), bg_example("b2", "WRONG")])
    assert sft_main.main(["judge-filter", "--in", str(src), "--out", "x", "--count"]) == 0
    assert json.loads(capsys.readouterr().out)["calls"] == 2
    assert sft_main.main(["judge-filter", "--in", str(src), "--out", "x", "--budget-usd", "0"]) == 2
    t = FakeTeacher()
    ns = _cli_args(src, tmp_path / "o", 5.0)
    import io

    out = io.StringIO()
    assert sft_main._judge_filter(ns, out, io.StringIO(), lambda s: t) == 0
    assert json.loads(out.getvalue())["failed"] == 1
    assert t.cap == 10**9  # the fake ignores the settings; the factory got a capped copy


class StubResponse:
    def __init__(self, tokens: int):
        self.tokens = tokens

    def raise_for_status(self):
        pass

    def json(self):
        content = json.dumps({"ok": True, "reason": "fine"})
        return {
            "choices": [{"message": {"content": content}}],
            "usage": {"total_tokens": self.tokens},
        }


class StubSession:
    def __init__(self, tokens: int):
        self.tokens, self.posts = tokens, 0

    def post(self, *a, **kw):
        self.posts += 1
        return StubResponse(self.tokens)


def _cli_args(src, out, budget_usd):
    return sft_main.argparse.Namespace(
        in_paths=[str(src)],
        background_paths=[],
        out=str(out),
        count=False,
        budget_usd=budget_usd,
        usd_per_m_tokens=1.0,
    )


def test_the_cap_holds_across_resumes_with_a_real_teacher(tmp_path):
    import dataclasses
    import io

    from episteme.sft.teacher import Teacher

    src = tmp_path / "in.jsonl"
    write_jsonl(src, [bg_example(f"b{i}") for i in range(10)])
    settings = dataclasses.replace(SETTINGS, teacher_base_url="http://x", teacher_api_key="k")
    session = StubSession(3000)

    def factory(s):
        return Teacher.from_settings(s, session=session)

    # USD 0.01 at USD 1 per M tokens: a cap of 10,000 tokens.
    def go():
        ns = _cli_args(src, tmp_path / "o", 0.01)
        return sft_main._judge_filter(ns, io.StringIO(), io.StringIO(), factory, settings)

    assert go() == 0
    first = session.posts
    assert first == 3
    assert jf.tokens_used_before(tmp_path / "o") == 9000
    assert go() == 0  # 1,000 tokens left: the next request is refused before it is sent
    assert session.posts == first
    assert jf.tokens_used_before(tmp_path / "o") <= 10_000


def test_a_cap_used_up_by_earlier_runs_refuses_to_start(tmp_path, capsys):
    import io

    src, out = tmp_path / "in.jsonl", tmp_path / "o"
    write_jsonl(src, [bg_example("b1")])
    out.mkdir()
    write_jsonl(out / "spend.jsonl", [{"id": "x", "tokens": 10_000, "reason": "t"}])
    ns = _cli_args(src, out, 0.01)
    err = io.StringIO()
    assert sft_main._judge_filter(ns, io.StringIO(), err, lambda s: FakeTeacher(), SETTINGS) == 2
    assert "used up" in err.getvalue()


def test_tokens_of_calls_with_no_verdict_are_kept_and_counted(tmp_path):
    recs = [bg_example("b1", "ODD"), bg_example("b2", "BOOM"), bg_example("b3")]
    t = FakeTeacher(replies={"ODD": "no verdict", "BOOM": TeacherError("down")})
    seen: list[str] = []
    src = tmp_path / "in.jsonl"
    write_jsonl(src, recs)
    manifest = jf.run_judge_filter(
        [src], tmp_path / "out", SETTINGS, t, cap_tokens=10**9, progress=seen.append
    )
    spend = read_jsonl(tmp_path / "out" / "spend.jsonl")
    assert [s["id"] for s in spend] == ["background/b1", "background/b2"]
    assert spend[0]["tokens"] == 100 and spend[0]["reason"].startswith("unreadable judge reply")
    assert spend[1]["reason"] == "TeacherError"
    assert any("no verdict" in m and "b1" in m for m in seen)
    assert jf.tokens_used_before(tmp_path / "out") == 300
    assert manifest["tokens_used_this_run"] == 300
    # A re-run counts all of it as earlier spend.
    again = run(tmp_path, recs, FakeTeacher())
    assert again["tokens_used_earlier"] == 300
