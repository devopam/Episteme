import json
from types import SimpleNamespace

import pytest

from episteme.compare.client import BudgetStop, Contestant, Reply
from episteme.compare.verify import SYSTEM_PROMPT, run_verify


def _reply(text, cost=0.001):
    return Reply(
        text=text, input_tokens=10, output_tokens=5, cost_usd=cost, provider="p", empty=not text
    )


class FakeClient:
    contestant = Contestant("fake", "m/x", "api", None, 0.1, 0.2)

    def __init__(self, replies):
        self.replies = replies  # item_id -> text or exception
        self.calls = []
        self.messages = []

    def chat(self, messages, *, max_tokens, item_id):
        self.calls.append(item_id)
        self.messages.append(messages)
        r = self.replies[item_id]
        if isinstance(r, BaseException):
            raise r
        return _reply(r)


def _entries():
    return [
        {
            "id": "a",
            "kind": "db_only",
            "question": "Q a?",
            "expected_elements": ["HP:0000252"],
            "tune": False,
        },
        {"id": "b", "kind": "no_answer_db", "question": "Q b?", "tune": False},
        {"id": "c", "kind": "model_only", "question": "Q c?", "tune": False},
    ]


def _replies():
    return {"a": "It is HP:0000252.", "b": "I do not know.", "c": "fine"}


def test_run_verify_writes_rows_and_summary(tmp_path):
    summary = run_verify(
        _entries(), FakeClient(_replies()), tmp_path, judge=lambda e, t: True, max_tokens=64
    )
    data = json.loads((tmp_path / "results.json").read_text(encoding="utf-8"))
    assert [r["label"] for r in data["rows"]] == ["correct"] * 3
    assert data["contestant"] == "fake" and data["model"] == "m/x"
    assert summary["total"]["correct"] == 3
    assert data["rows"][0]["status"] == "ok" and data["rows"][0]["cost_usd"] == 0.001
    assert not list(tmp_path.glob("*.tmp"))


def test_run_verify_resumes_and_retries_errors(tmp_path):
    rep = _replies()
    rep["b"] = TimeoutError("slow " + "x" * 400)
    c1 = FakeClient(rep)
    run_verify(_entries(), c1, tmp_path, judge=lambda e, t: True, max_tokens=64)
    rows = json.loads((tmp_path / "results.json").read_text(encoding="utf-8"))["rows"]
    assert rows[1]["status"] == "error"
    assert rows[1]["error"].startswith("TimeoutError") and len(rows[1]["error"]) <= 200
    assert len(rows) == 3
    c2 = FakeClient(_replies())
    run_verify(_entries(), c2, tmp_path, judge=lambda e, t: True, max_tokens=64)
    assert c2.calls == ["b"]
    rows = json.loads((tmp_path / "results.json").read_text(encoding="utf-8"))["rows"]
    assert [r["status"] for r in rows] == ["ok"] * 3


def test_run_verify_budget_stop(tmp_path):
    rep = _replies()
    rep["b"] = BudgetStop("cap")
    summary = run_verify(_entries(), FakeClient(rep), tmp_path, judge=None, max_tokens=64)
    assert summary["stopped"] == "budget"
    rows = json.loads((tmp_path / "results.json").read_text(encoding="utf-8"))["rows"]
    assert len(rows) == 1


def test_run_verify_judge_only_for_judged_kinds(tmp_path):
    entries = _entries() + [
        {"id": "d", "kind": "no_answer_model", "question": "Q d?", "tune": False}
    ]
    rep = _replies() | {"d": "x"}
    seen = []

    def judge(entry, text):
        seen.append(entry["id"])
        return False

    run_verify(entries, FakeClient(rep), tmp_path, judge=judge, max_tokens=64)
    assert seen == ["c", "d"]


def test_run_verify_no_judge_is_unjudged_and_limit(tmp_path):
    summary = run_verify(
        _entries(), FakeClient(_replies()), tmp_path, judge=None, max_tokens=64, limit=3
    )
    assert summary["total"]["unjudged"] == 1
    c = FakeClient(_replies())
    run_verify(_entries(), c, tmp_path / "o", judge=None, max_tokens=64, limit=1)
    assert c.calls == ["a"]


def test_empty_reply_is_wrong_and_flagged(tmp_path):
    rep = _replies() | {"a": ""}
    run_verify(_entries(), FakeClient(rep), tmp_path, judge=None, max_tokens=64)
    row = json.loads((tmp_path / "results.json").read_text(encoding="utf-8"))["rows"][0]
    assert row["empty"] is True and row["label"] == "wrong"


def test_system_prompt_goes_first(tmp_path):
    c = FakeClient(_replies())
    run_verify(_entries(), c, tmp_path, judge=None, max_tokens=64, limit=1)
    msgs = c.messages[0]
    assert msgs[0] == {"role": "system", "content": SYSTEM_PROMPT}
    assert msgs[1] == {"role": "user", "content": "Q a?"}
    assert len(msgs) == 2


def test_other_exception_types_propagate(tmp_path):
    with pytest.raises(KeyboardInterrupt):
        run_verify(
            _entries(),
            FakeClient(_replies() | {"a": KeyboardInterrupt()}),
            tmp_path,
            judge=None,
            max_tokens=64,
        )


def _read(tmp_path):
    return json.loads((tmp_path / "results.json").read_text(encoding="utf-8"))["rows"]


def test_judge_failure_keeps_paid_row_and_goes_on(tmp_path):
    def judge(entry, text):
        raise RuntimeError("net " + "y" * 400)

    c = FakeClient(_replies())
    run_verify(_entries(), c, tmp_path, judge=judge, max_tokens=64)
    rows = _read(tmp_path)
    assert len(rows) == 3 and c.calls == ["a", "b", "c"]
    assert rows[2]["status"] == "ok" and rows[2]["label"] == "unjudged"
    assert rows[2]["text"] == "fine" and rows[2]["cost_usd"] == 0.001
    assert rows[2]["judge_error"].startswith("RuntimeError") and len(rows[2]["judge_error"]) <= 200


def test_rerun_rejudges_without_client_call(tmp_path):
    def bad(entry, text):
        raise RuntimeError("net")

    run_verify(_entries(), FakeClient(_replies()), tmp_path, judge=bad, max_tokens=64)
    c2 = FakeClient(_replies())
    seen = []

    def good(entry, text):
        seen.append((entry["id"], text))
        return True

    run_verify(_entries(), c2, tmp_path, judge=good, max_tokens=64)
    assert c2.calls == [] and seen == [("c", "fine")]
    row = _read(tmp_path)[2]
    assert row["label"] == "correct" and row["judge"] is True and row["judge_error"] is None


def test_judge_budget_stop_writes_row_and_ends(tmp_path):
    def judge(entry, text):
        raise BudgetStop("cap")

    entries = _entries() + [{"id": "d", "kind": "db_only", "question": "Q d?", "tune": False}]
    c = FakeClient(_replies() | {"d": "x"})
    summary = run_verify(entries, c, tmp_path, judge=judge, max_tokens=64)
    assert summary["stopped"] == "budget"
    assert c.calls == ["a", "b", "c"]
    rows = _read(tmp_path)
    assert len(rows) == 3 and rows[2]["label"] == "unjudged"


def test_run_verify_refuses_other_contestant_file(tmp_path):
    run_verify(_entries(), FakeClient(_replies()), tmp_path, judge=None, max_tokens=64)
    before = (tmp_path / "results.json").read_bytes()
    other = FakeClient(_replies())
    other.contestant = Contestant("other", "m/y", "api", None, 0.1, 0.2)
    with pytest.raises(ValueError, match="fake.*m/x.*other.*m/y"):
        run_verify(_entries(), other, tmp_path, judge=None, max_tokens=64)
    assert other.calls == []
    assert (tmp_path / "results.json").read_bytes() == before


def test_run_verify_refuses_same_name_other_model(tmp_path):
    run_verify(_entries(), FakeClient(_replies()), tmp_path, judge=None, max_tokens=64)
    other = FakeClient(_replies())
    other.contestant = Contestant("fake", "m/z", "api", None, 0.1, 0.2)
    with pytest.raises(ValueError, match="m/x.*m/z"):
        run_verify(_entries(), other, tmp_path, judge=None, max_tokens=64)


def test_run_verify_keeps_old_rows_when_entries_shrink(tmp_path):
    run_verify(_entries(), FakeClient(_replies()), tmp_path, judge=lambda e, t: True, max_tokens=64)
    c = FakeClient({})
    summary = run_verify(_entries(), c, tmp_path, judge=lambda e, t: True, max_tokens=64, limit=1)
    assert c.calls == []
    data = json.loads((tmp_path / "results.json").read_text(encoding="utf-8"))
    assert [r["id"] for r in data["rows"]] == ["a", "b", "c"]
    assert summary["n"] == 1 and summary["total"]["correct"] == 1
    assert data["summary"] == summary


def _http_error(status):
    exc = type("HTTPError", (Exception,), {})(f"{status} error")
    exc.response = SimpleNamespace(status_code=status)
    return exc


def _many(n):
    return [{"id": f"e{i}", "kind": "db_only", "question": "Q?", "tune": False} for i in range(n)]


def test_run_verify_stops_after_consecutive_errors(tmp_path):
    replies = {f"e{i}": RuntimeError("down") for i in range(8)}
    replies["e1"] = "x"  # an ok row resets the count
    c = FakeClient(replies)
    summary = run_verify(_many(8), c, tmp_path, judge=None, max_tokens=64, max_consecutive_errors=3)
    assert c.calls == ["e0", "e1", "e2", "e3", "e4"]
    assert summary["stopped"] == "errors" and summary["errors"] == 4


def test_run_verify_stops_at_once_on_auth_error(tmp_path):
    c = FakeClient({"e0": _http_error(401), "e1": "x"})
    summary = run_verify(_many(2), c, tmp_path, judge=None, max_tokens=64)
    assert c.calls == ["e0"] and summary["stopped"] == "auth"
    assert _read(tmp_path)[0]["status"] == "error"
