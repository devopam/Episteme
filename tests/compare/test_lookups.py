import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from episteme.compare.client import BudgetStop, Contestant, Reply
from episteme.compare.lookups import (
    LOOKUPS,
    count_tool_errors,
    draw_sample,
    harness_failed,
    run_mcq_lookups,
)
from episteme.train.mcq import MCQItem, format_prompt

LETTERS = ("A", "B", "C", "D")
NOTHING = "The lookups found nothing."
HEADER = "\n\nFindings from the database lookups:\n"


def _items(n=4, answers=None):
    opts = {k: f"opt {k}" for k in LETTERS}
    answers = answers or ["A"] * n
    return [MCQItem(f"q{i}", f"Question {i}?", opts, answers[i]) for i in range(n)]


class FakeTrace:
    """``errors`` of the ``calls`` tool calls carry a ``tool error:`` note (tools.py R6)."""

    def __init__(self, calls=2, errors=0):
        self.calls = calls
        self.errors = errors

    excluded = 0

    def events(self, kind=None):
        if kind != "tool_call":
            return []
        bad = {"kind": "tool_call", "tool": "drug", "notes": ["tool error: drug: db gone"]}
        good = {"kind": "tool_call", "tool": "drug", "notes": ["period not given"]}
        out = [dict(bad) for _ in range(self.errors)] + [
            dict(good) for _ in range(self.calls - self.errors)
        ]
        if out and self.excluded:
            out[-1]["notes"] = out[-1]["notes"] + ["excluded: own article"] * self.excluded
        return out

    def write(self, path):
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"events": []}), encoding="utf-8")
        return p


def _result(status="answered", text="HP:0001 found", calls=2, errors=0):
    final = None if text is None else SimpleNamespace(text=text)
    trace = FakeTrace(calls, errors)
    return SimpleNamespace(status=status, final=final, trace=trace, seconds=1.5)


class FakeRun:
    def __init__(self, results=None, default=None):
        self.results = results or {}
        self.default = default or _result()
        self.questions = []
        self.kwargs = []
        self.excluded = []

    def __call__(self, question, **kwargs):
        from episteme.harness.qa.evidence import EvidenceStore

        self.questions.append(question)
        self.kwargs.append(kwargs)
        self.excluded.append(kwargs["tools_factory"](EvidenceStore()).exclude_pmids)
        r = self.results.get(question, self.default)
        if isinstance(r, BaseException):
            raise r
        return r


class FakeDB:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class FakeClient:
    contestant = Contestant("ours-r3", "qwen3-4b-r3", "local", "http://x.invalid/v1", 0, 0)

    def __init__(self, replies=None, default="A"):
        self.replies = replies or {}
        self.default = default
        self.calls = []
        self.messages = []
        self.max_tokens = []

    def chat(self, messages, *, max_tokens, item_id):
        self.calls.append(item_id)
        self.messages.append(messages)
        self.max_tokens.append(max_tokens)
        r = self.replies.get(item_id, self.default)
        if isinstance(r, BaseException):
            raise r
        return Reply(r, 10, 2, 0.0, None, not r)


def _go(items, client, root, run=None, db=None, benchmark="medqa", **kw):
    db = db or FakeDB()
    run = run or FakeRun()
    checks = []
    out = run_mcq_lookups(
        benchmark,
        items,
        client,
        root,
        settings=SimpleNamespace(),
        check=lambda s: checks.append(s) or {"models": {}},
        model_factory=lambda s: "model",
        db_factory=lambda s: db,
        run=run,
        today=date(2026, 12, 29),
        max_tokens=256,
        **kw,
    )
    return out, run, db


# -- sample ---------------------------------------------------------------------


def _data(tmp_path, text="line\n"):
    p = tmp_path / "data.jsonl"
    p.write_text(text, encoding="utf-8")
    return p


def test_draw_sample_same_seed_same_ids_in_file_order(tmp_path):
    items = _items(20)
    data = _data(tmp_path)
    a = draw_sample("medqa", items, data, tmp_path / "r1", size=5, seed=7)
    b = draw_sample("medqa", items, data, tmp_path / "r2", size=5, seed=7)
    assert [i.id for i in a] == [i.id for i in b] and len(a) == 5
    order = [i.id for i in items]
    assert [i.id for i in a] == sorted((i.id for i in a), key=order.index)
    stored = json.loads((tmp_path / "r1" / "lookup-sample" / "medqa.json").read_text())
    assert stored["benchmark"] == "medqa" and stored["seed"] == 7 and stored["size"] == 5
    assert stored["ids"] == [i.id for i in a] and len(stored["data_sha256"]) == 64


def test_draw_sample_size_above_items_takes_all(tmp_path):
    items = _items(3)
    got = draw_sample("medqa", items, _data(tmp_path), tmp_path, size=100, seed=1)
    assert [i.id for i in got] == ["q0", "q1", "q2"]


def test_draw_sample_reuses_the_stored_file(tmp_path):
    items = _items(20)
    data = _data(tmp_path)
    first = draw_sample("medqa", items, data, tmp_path, size=5, seed=7)
    path = tmp_path / "lookup-sample" / "medqa.json"
    stored = json.loads(path.read_text())
    stored["ids"] = ["q19", "q0"]  # the stored ids win over a new draw
    path.write_text(json.dumps(stored))
    again = draw_sample("medqa", items, data, tmp_path, size=5, seed=7)
    assert [i.id for i in again] == ["q0", "q19"]
    assert [i.id for i in first] != ["q0", "q19"]


@pytest.mark.parametrize(
    ("size", "seed", "text"),
    [(6, 7, "line\n"), (5, 8, "line\n"), (5, 7, "other\n")],
)
def test_draw_sample_refuses_another_size_seed_or_data(tmp_path, size, seed, text):
    items = _items(20)
    draw_sample("medqa", items, _data(tmp_path), tmp_path, size=5, seed=7)
    with pytest.raises(ValueError, match="lookup-sample"):
        draw_sample("medqa", items, _data(tmp_path, text), tmp_path, size=size, seed=seed)


# -- runner ---------------------------------------------------------------------


def test_run_mcq_lookups_sends_prompt_with_findings(tmp_path):
    items = _items(1)
    client = FakeClient()
    out, run, db = _go(items, client, tmp_path)
    expected = format_prompt(items[0]) + HEADER + "HP:0001 found"
    assert client.messages == [[{"role": "user", "content": expected}]]
    assert client.max_tokens == [256]
    assert run.questions == [format_prompt(items[0])]
    assert run.kwargs[0]["mode"] == "verify" and run.kwargs[0]["model"] == "model"
    assert run.kwargs[0]["server"] == {"models": {}}
    row = out["rows"][0]
    assert row["pred"] == "A" and row["status"] == "ok" and row["prompt"] == expected
    assert row["findings"] == "HP:0001 found" and row["harness_status"] == "answered"
    assert row["tool_calls"] == 2 and row["harness_seconds"] == 1.5
    assert Path(row["trace"]).exists()
    assert Path(row["trace"]).parent == tmp_path / LOOKUPS / "traces" / "medqa"
    assert out["contestant"] == LOOKUPS and out["model"] == "qwen3-4b-r3"
    assert out["n"] == 1 and out["correct"] == 1
    assert (tmp_path / LOOKUPS / "mcq" / "medqa.json").exists()
    assert db.closed


@pytest.mark.parametrize(
    ("status", "text"),
    [("limit", None), ("over_context", None), ("error", None), ("error", "partial")],
)
def test_run_mcq_lookups_no_final_answer_gives_nothing(tmp_path, status, text):
    items = _items(1)
    client = FakeClient()
    out, _, _ = _go(items, client, tmp_path, run=FakeRun(default=_result(status, text)))
    row = out["rows"][0]
    assert row["findings"] == NOTHING and row["harness_status"] == status
    assert client.messages[0][0]["content"] == format_prompt(items[0]) + HEADER + NOTHING
    assert row["status"] == "ok" and row["pred"] == "A"


def test_run_mcq_lookups_no_supported_answer_keeps_its_text(tmp_path):
    out, _, _ = _go(
        _items(1),
        FakeClient(),
        tmp_path,
        run=FakeRun(default=_result("no_supported_answer", "No source.")),
    )
    assert out["rows"][0]["findings"] == "No source."


def test_run_mcq_lookups_trace_names_are_safe_and_unique(tmp_path):
    opts = {k: f"opt {k}" for k in LETTERS}
    items = [MCQItem("a/b:c", "Q1?", opts, "A"), MCQItem("a_b_c", "Q2?", opts, "A")]
    out, _, _ = _go(items, FakeClient(), tmp_path)
    paths = [Path(r["trace"]) for r in out["rows"]]
    assert len(set(paths)) == 2 and all(p.exists() for p in paths)
    assert all(p.parent == tmp_path / LOOKUPS / "traces" / "medqa" for p in paths)


def test_run_mcq_lookups_resume_asks_only_missing_rows(tmp_path):
    items = _items(3)
    first = FakeClient({"q1": RuntimeError("boom")})
    _go(items, first, tmp_path)
    second = FakeClient()
    out, run, _ = _go(items, second, tmp_path)
    assert second.calls == ["q1"] and len(run.questions) == 1
    assert out["n"] == 3 and out["errors"] == 0


def test_run_mcq_lookups_refuses_another_contestant_file(tmp_path):
    out_dir = tmp_path / LOOKUPS / "mcq"
    out_dir.mkdir(parents=True)
    (out_dir / "medqa.json").write_text(json.dumps({"contestant": "ours-r3", "model": "m"}))
    with pytest.raises(ValueError, match="belongs to contestant"):
        _go(_items(1), FakeClient(), tmp_path)


def test_run_mcq_lookups_budget_stop(tmp_path):
    client = FakeClient({"q1": BudgetStop("cap")})
    out, _, db = _go(_items(3), client, tmp_path)
    assert out["stopped"] == "budget" and client.calls == ["q0", "q1"]
    assert db.closed


def test_run_mcq_lookups_errors_in_a_row_stop(tmp_path):
    client = FakeClient(default=RuntimeError("down"))
    out, _, _ = _go(_items(7), client, tmp_path)
    assert out["stopped"] == "errors" and len(client.calls) == 5 and out["errors"] == 5


def test_run_mcq_lookups_step1_exception_is_an_error_row(tmp_path):
    items = _items(2)
    run = FakeRun({format_prompt(items[0]): RuntimeError("tool blew up")})
    client = FakeClient()
    out, _, _ = _go(items, client, tmp_path, run=run)
    rows = {r["id"]: r for r in out["rows"]}
    assert rows["q0"]["status"] == "error" and "tool blew up" in rows["q0"]["error"]
    assert rows["q1"]["status"] == "ok" and client.calls == ["q1"]


def test_run_mcq_lookups_closes_db_when_run_raises(tmp_path):
    db = FakeDB()

    class Boom(BaseException):
        pass

    run = FakeRun(default=Boom())
    with pytest.raises(Boom):
        _go(_items(1), FakeClient(), tmp_path, run=run, db=db)
    assert db.closed
    assert (tmp_path / LOOKUPS / "mcq" / "medqa.json").exists()


def test_run_mcq_lookups_stops_after_harness_errors_in_a_row(tmp_path):
    client = FakeClient()
    run = FakeRun(default=_result("error", None))
    out, _, db = _go(_items(7), client, tmp_path, run=run)
    assert out["stopped"] == "errors" and len(client.calls) == 5
    assert len(out["rows"]) == 5 and out["n"] == 5 and out["errors"] == 0
    assert all(r["findings"] == NOTHING and r["harness_status"] == "error" for r in out["rows"])
    assert db.closed


def test_run_mcq_lookups_answered_resets_the_harness_error_count(tmp_path):
    items = _items(8)
    statuses = ["error", "error", "error", "error", "answered", "error", "limit", "error"]
    run = FakeRun(
        {
            format_prompt(i): _result(s, None if s == "error" else "found")
            for i, s in zip(items, statuses, strict=True)
        }
    )
    out, _, _ = _go(items, FakeClient(), tmp_path, run=run)
    assert out["stopped"] is None and out["n"] == 8


def test_run_mcq_lookups_step2_error_keeps_the_trace(tmp_path):
    client = FakeClient({"q0": RuntimeError("server gone")})
    out, _, _ = _go(_items(1), client, tmp_path)
    row = out["rows"][0]
    assert row["status"] == "error" and "server gone" in row["error"]
    assert Path(row["trace"]).exists() and row["harness_status"] == "answered"
    assert row["findings"] == "HP:0001 found"


def test_run_mcq_lookups_rerun_asks_again_ok_rows_with_a_harness_error(tmp_path):
    items = _items(3)
    first = FakeRun({format_prompt(items[1]): _result("error", None)})
    _go(items, FakeClient(), tmp_path, run=first)
    second_run, second = FakeRun(), FakeClient()
    out, run, _ = _go(items, second, tmp_path, run=second_run)
    assert second.calls == ["q1"] and len(run.questions) == 1
    assert out["n"] == 3
    path = tmp_path / LOOKUPS / "mcq" / "medqa.json"
    rows = {r["id"]: r for r in json.loads(path.read_text(encoding="utf-8"))["rows"]}
    assert rows["q1"]["harness_status"] == "answered"


# -- tool errors (every tool exception is a ``tool error:`` gap, not a harness error) ----


def test_count_tool_errors_reads_plain_and_redacted_notes():
    events = [
        {"kind": "tool_call", "notes": ["period not given", "tool error: drug: boom"]},
        {"kind": "tool_call", "notes": [{"label": "tool error:", "hmac": "x"}]},
        {"kind": "tool_call", "notes": ["period not given"]},
        {"kind": "tool_call"},
    ]
    assert count_tool_errors(events) == 2


@pytest.mark.parametrize(
    ("row", "failed"),
    [
        ({"harness_status": "error", "tool_calls": 0, "tool_errors": 0}, True),
        ({"harness_status": "no_supported_answer", "tool_calls": 2, "tool_errors": 2}, True),
        ({"harness_status": "no_supported_answer", "tool_calls": 3, "tool_errors": 1}, False),
        ({"harness_status": "no_supported_answer", "tool_calls": 0, "tool_errors": 0}, False),
        ({"harness_status": "answered", "tool_calls": 2}, False),  # an old row
        ({"status": "error"}, False),  # no step 1 fields
    ],
)
def test_harness_failed(row, failed):
    assert harness_failed(row) is failed


def test_run_mcq_lookups_stores_tool_errors(tmp_path):
    run = FakeRun(default=_result(calls=3, errors=1))
    out, _, _ = _go(_items(1), FakeClient(), tmp_path, run=run)
    row = out["rows"][0]
    assert row["tool_calls"] == 3 and row["tool_errors"] == 1


def test_run_mcq_lookups_stops_when_every_tool_call_errors(tmp_path):
    client = FakeClient()
    run = FakeRun(default=_result("no_supported_answer", "nothing found", calls=2, errors=2))
    out, _, db = _go(_items(7), client, tmp_path, run=run)
    assert out["stopped"] == "errors" and len(client.calls) == 5
    assert len(out["rows"]) == 5 and out["errors"] == 0
    assert all(r["tool_errors"] == 2 and r["tool_calls"] == 2 for r in out["rows"])
    assert db.closed


def test_run_mcq_lookups_some_tool_calls_ok_is_not_a_harness_error(tmp_path):
    run = FakeRun(default=_result("no_supported_answer", "nothing found", calls=3, errors=1))
    out, _, _ = _go(_items(7), FakeClient(), tmp_path, run=run)
    assert out["stopped"] is None and out["n"] == 7


def test_run_mcq_lookups_step2_error_keeps_tool_errors(tmp_path):
    client = FakeClient({"q0": RuntimeError("server gone")})
    run = FakeRun(default=_result(calls=2, errors=1))
    out, _, _ = _go(_items(1), client, tmp_path, run=run)
    row = out["rows"][0]
    assert row["status"] == "error" and row["tool_errors"] == 1


def test_run_mcq_lookups_rerun_asks_again_rows_where_every_tool_call_errored(tmp_path):
    items = _items(3)
    bad = _result("no_supported_answer", "nothing found", calls=2, errors=2)
    _go(items, FakeClient(), tmp_path, run=FakeRun({format_prompt(items[1]): bad}))
    second = FakeClient()
    out, run, _ = _go(items, second, tmp_path, run=FakeRun())
    assert second.calls == ["q1"] and len(run.questions) == 1
    rows = {r["id"]: r for r in out["rows"]}
    assert rows["q1"]["tool_errors"] == 0 and out["n"] == 3


# -- own article left out (PubMedQA ids are PMIDs) --------------------------------------


def test_run_mcq_lookups_excludes_the_item_pmid_for_pubmedqa_only(tmp_path):
    items = _items(2)
    _, run, _ = _go(items, FakeClient(), tmp_path / "p", benchmark="pubmedqa")
    assert run.excluded == [frozenset({"q0"}), frozenset({"q1"})]
    _, run, _ = _go(items, FakeClient(), tmp_path / "m", benchmark="medqa")
    assert run.excluded == [frozenset(), frozenset()]
    _, run, _ = _go(items, FakeClient(), tmp_path / "c", benchmark="medmcqa")
    assert run.excluded == [frozenset(), frozenset()]


def test_run_mcq_lookups_stores_excluded_own(tmp_path):
    result = _result(calls=2)
    result.trace.excluded = 3
    out, _, _ = _go(_items(1), FakeClient(), tmp_path, run=FakeRun(default=result))
    assert out["rows"][0]["excluded_own"] == 3


def test_excluded_note_matches_the_harness():
    from episteme.compare.lookups import EXCLUDED_NOTE
    from episteme.harness.qa.tools import EXCLUDED_NOTE as HARNESS_NOTE

    assert EXCLUDED_NOTE == HARNESS_NOTE
