import json
from types import SimpleNamespace

import pytest

from episteme.compare.client import BudgetStop, Contestant, Reply
from episteme.compare.mcq import parse_choice, reparse_mcq, retry_cut_mcq, run_mcq_letter
from episteme.train.mcq import PUBMEDQA_OPTIONS, MCQItem, format_prompt

LETTERS = ("A", "B", "C", "D")


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ("B", "B"),
        ("**B**", "B"),
        ("The answer is B.", "B"),
        ("B) Aspirin", "B"),
        ("(C)", "C"),
        ("B and B", "B"),
        ("A or B", None),
        ("", None),
        ("Aspirin", None),
        ("B) Vitamin D", "B"),
        ("**B. Vitamin D deficiency**", "B"),
        ("Answer: C\n\nExplanation: A deficiency of B12", "C"),
        ("The correct answer is A. Option B is wrong", "A"),
        ("I think A or B", None),
        ("Options: A, B. The answer is D.", "D"),
    ],
)
def test_parse_choice_letters(reply, expected):
    assert parse_choice(reply, LETTERS) == expected


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ("Yes.", "yes"),
        ("maybe", "maybe"),
        ("**No**", "no"),
        ("yes and no", None),
        ("nothing", None),
        ("", None),
        ("Yes. The study shows no difference", "yes"),
        ("The answer is no. Yes would need a larger trial.", "no"),
    ],
)
def test_parse_choice_pubmedqa(reply, expected):
    assert parse_choice(reply, PUBMEDQA_OPTIONS) == expected


class FakeClient:
    contestant = Contestant("fake", "m/x", "api", None, 0.1, 0.2)

    def __init__(self, replies):
        self.replies = replies
        self.calls = []
        self.messages = []

    def chat(self, messages, *, max_tokens, item_id):
        self.calls.append(item_id)
        self.messages.append(messages)
        r = self.replies[item_id]
        if isinstance(r, BaseException):
            raise r
        return Reply(
            text=r, input_tokens=1, output_tokens=1, cost_usd=0.01, provider="p", empty=not r
        )


def _items(answers=("A", "B", "C", "A")):
    opts = {k: f"opt {k}" for k in LETTERS}
    return [MCQItem(f"q{i}", f"Question {i}?", opts, a) for i, a in enumerate(answers)]


def test_run_mcq_letter_scores_and_resumes(tmp_path):
    items = _items()
    replies = {"q0": "A", "q1": "x", "q2": RuntimeError("boom"), "q3": "D"}
    c1 = FakeClient(replies)
    run_mcq_letter("medqa", items, c1, tmp_path, max_tokens=8)
    data = json.loads((tmp_path / "medqa.json").read_text(encoding="utf-8"))
    assert data["n"] == 3 and data["errors"] == 1 and data["no_answer"] == 1
    assert data["correct"] == 1 and data["stopped"] is None
    assert data["contestant"] == "fake" and data["model"] == "m/x"
    assert [r["status"] for r in data["rows"]] == ["ok", "ok", "error", "ok"]
    assert data["rows"][2]["error"].startswith("RuntimeError: boom")
    ok_row = data["rows"][0]
    assert ok_row["text"] == "A" and ok_row["provider"] == "p"
    assert (ok_row["input_tokens"], ok_row["output_tokens"]) == (1, 1)
    err_row = data["rows"][2]
    assert err_row["text"] == "" and err_row["provider"] is None
    assert (err_row["input_tokens"], err_row["output_tokens"]) == (0, 0)
    assert data["cost_usd"] == pytest.approx(0.03)
    c2 = FakeClient({"q2": "C"})
    out = run_mcq_letter("medqa", items, c2, tmp_path, max_tokens=8)
    assert c2.calls == ["q2"]
    assert out["n"] == 4 and out["correct"] == 2 and out["no_answer"] == 1
    assert out["errors"] == 0 and out["accuracy_percent"] == 50.0
    assert not list(tmp_path.glob("*.tmp"))


def test_run_mcq_letter_prompt_is_format_prompt(tmp_path):
    items = _items(("A",))
    c = FakeClient({"q0": "A"})
    run_mcq_letter("medqa", items, c, tmp_path, max_tokens=8)
    assert c.messages[0] == [{"role": "user", "content": format_prompt(items[0])}]


def test_run_mcq_letter_pubmedqa_and_limit(tmp_path):
    items = [MCQItem(f"p{i}", "Q?", {o: o for o in PUBMEDQA_OPTIONS}, "yes") for i in range(3)]
    c = FakeClient({"p0": "Yes.", "p1": "no", "p2": "maybe"})
    out = run_mcq_letter("pubmedqa", items, c, tmp_path, max_tokens=8, limit=2)
    assert c.calls == ["p0", "p1"]
    assert out["n"] == 2 and out["correct"] == 1


def test_run_mcq_letter_budget_stop(tmp_path):
    items = _items()
    c = FakeClient({"q0": "A", "q1": BudgetStop("cap")})
    out = run_mcq_letter("medqa", items, c, tmp_path, max_tokens=8)
    assert out["stopped"] == "budget" and out["n"] == 1
    data = json.loads((tmp_path / "medqa.json").read_text(encoding="utf-8"))
    assert data["stopped"] == "budget"


def test_run_mcq_letter_empty_reply_is_no_answer(tmp_path):
    c = FakeClient({"q0": ""})
    out = run_mcq_letter("medqa", _items(("A",)), c, tmp_path, max_tokens=8)
    assert out["no_answer"] == 1 and out["correct"] == 0
    row = json.loads((tmp_path / "medqa.json").read_text(encoding="utf-8"))["rows"][0]
    assert row["empty"] is True and row["pred"] is None


def test_run_mcq_letter_refuses_other_contestant_file(tmp_path):
    run_mcq_letter("medqa", _items(("A",)), FakeClient({"q0": "A"}), tmp_path, max_tokens=8)
    before = (tmp_path / "medqa.json").read_bytes()
    other = FakeClient({"q0": "B"})
    other.contestant = Contestant("other", "m/y", "api", None, 0.1, 0.2)
    with pytest.raises(ValueError, match="fake.*m/x.*other.*m/y"):
        run_mcq_letter("medqa", _items(("A",)), other, tmp_path, max_tokens=8)
    assert other.calls == []
    assert (tmp_path / "medqa.json").read_bytes() == before


def test_run_mcq_letter_keeps_old_rows_when_items_shrink(tmp_path):
    items = _items()
    replies = {f"q{i}": "A" for i in range(4)}
    run_mcq_letter("medqa", items, FakeClient(replies), tmp_path, max_tokens=8)
    c = FakeClient({})
    out = run_mcq_letter("medqa", items, c, tmp_path, max_tokens=8, limit=2)
    assert c.calls == []
    assert [r["id"] for r in out["rows"]] == ["q0", "q1", "q2", "q3"]
    assert out["n"] == 2 and out["correct"] == 1
    assert out["cost_usd"] == pytest.approx(0.02)


def test_run_mcq_letter_writes_on_keyboard_interrupt(tmp_path):
    c = FakeClient({"q0": "A", "q1": "B", "q2": KeyboardInterrupt()})
    with pytest.raises(KeyboardInterrupt):
        run_mcq_letter("medqa", _items(), c, tmp_path, max_tokens=8)
    data = json.loads((tmp_path / "medqa.json").read_text(encoding="utf-8"))
    assert [r["id"] for r in data["rows"]] == ["q0", "q1"]
    assert not list(tmp_path.glob("*.tmp"))


def test_reparse_mcq_rewrites_pred_and_summary_without_client(tmp_path):
    items = _items(("A", "B"))
    run_mcq_letter("medqa", items, FakeClient({"q0": "A or B", "q1": "B"}), tmp_path, max_tokens=8)
    path = tmp_path / "medqa.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    # Make the stored preds stale: a parser change is what reparse is for.
    data["rows"][0]["text"] = "Answer: A"
    data["rows"][1]["pred"] = "C"
    data["correct"] = 0
    path.write_text(json.dumps(data), encoding="utf-8")
    out = reparse_mcq("medqa", items, tmp_path, contestant="fake")
    assert [r["pred"] for r in out["rows"]] == ["A", "B"]
    assert out["correct"] == 2 and out["accuracy_percent"] == 100.0
    assert out["cost_usd"] == pytest.approx(0.02)
    assert json.loads(path.read_text(encoding="utf-8")) == out
    assert not list(tmp_path.glob("*.tmp"))


def test_reparse_mcq_keeps_rows_without_text_and_refuses_other_contestant(tmp_path):
    items = _items(("A",))
    run_mcq_letter("medqa", items, FakeClient({"q0": "A"}), tmp_path, max_tokens=8)
    path = tmp_path / "medqa.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    del data["rows"][0]["text"]
    path.write_text(json.dumps(data), encoding="utf-8")
    assert reparse_mcq("medqa", items, tmp_path, contestant="fake")["rows"][0]["pred"] == "A"
    before = path.read_bytes()
    with pytest.raises(ValueError, match="fake.*other"):
        reparse_mcq("medqa", items, tmp_path, contestant="other")
    assert path.read_bytes() == before


def _http_error(status):
    exc = type("HTTPError", (Exception,), {})(f"{status} error")
    exc.response = SimpleNamespace(status_code=status)
    return exc


def test_run_mcq_letter_stops_after_consecutive_errors(tmp_path):
    items = _items(("A",) * 8)
    replies = {f"q{i}": RuntimeError("down") for i in range(8)}
    replies["q1"] = "A"  # an ok row resets the count
    c = FakeClient(replies)
    out = run_mcq_letter("medqa", items, c, tmp_path, max_tokens=8, max_consecutive_errors=3)
    assert c.calls == ["q0", "q1", "q2", "q3", "q4"]
    assert out["stopped"] == "errors" and out["errors"] == 4


def test_run_mcq_letter_stops_at_once_on_auth_error(tmp_path):
    c = FakeClient({"q0": "A", "q1": _http_error(402), "q2": "C"})
    out = run_mcq_letter("medqa", _items(), c, tmp_path, max_tokens=8)
    assert c.calls == ["q0", "q1"]
    assert out["stopped"] == "auth" and out["rows"][1]["status"] == "error"


class CutClient:
    """Replies by item id; each reply is (text, output_tokens) or an exception."""

    contestant = Contestant("fake", "m/x", "api", None, 0.1, 0.2)

    def __init__(self, replies):
        self.replies = replies
        self.calls = []
        self.max_tokens = []

    def chat(self, messages, *, max_tokens, item_id):
        self.calls.append(item_id)
        self.max_tokens.append(max_tokens)
        r = self.replies[item_id]
        if isinstance(r, BaseException):
            raise r
        text, out_tokens = r
        return Reply(
            text=text,
            input_tokens=5,
            output_tokens=out_tokens,
            cost_usd=0.01,
            provider="p",
            empty=not text,
        )


def _cut_file(tmp_path):
    """q0 answered; q1 cut at the limit with no answer; q2 short with no answer; q3 cut."""
    items = _items()
    first = CutClient(
        {
            "q0": ("A", 1),
            "q1": ("Step 1: the long", 256),
            "q2": ("I cannot say", 4),
            "q3": ("Thinking about it", 256),
        }
    )
    run_mcq_letter("medqa", items, first, tmp_path, max_tokens=256)
    return items


def test_run_mcq_letter_summary_counts_retried(tmp_path):
    out = run_mcq_letter("medqa", _items(("A",)), FakeClient({"q0": "A"}), tmp_path, max_tokens=8)
    assert out["retried"] == 0


def test_retry_cut_mcq_asks_only_cut_rows_with_no_answer(tmp_path):
    items = _cut_file(tmp_path)
    c = CutClient(
        {"q1": ("Step 1: the long reasoning. Answer: B", 400), "q3": ("Still going", 1024)}
    )
    out = retry_cut_mcq("medqa", items, c, tmp_path, cut_tokens=256, max_tokens=1024)
    assert c.calls == ["q1", "q3"] and c.max_tokens == [1024, 1024]
    rows = {r["id"]: r for r in out["rows"]}
    assert rows["q1"]["pred"] == "B" and rows["q1"]["retried"] is True
    assert rows["q1"]["text"].endswith("Answer: B") and rows["q1"]["output_tokens"] == 656
    assert rows["q1"]["first_output_tokens"] == 256 and rows["q1"]["input_tokens"] == 10
    assert rows["q1"]["cost_usd"] == pytest.approx(0.02)  # first call + retry
    assert rows["q3"]["pred"] is None and rows["q3"]["retried"] is True
    assert "retried" not in rows["q2"] and rows["q2"]["text"] == "I cannot say"
    assert rows["q0"]["pred"] == "A" and "retried" not in rows["q0"]
    assert out["retried"] == 2 and out["correct"] == 2 and out["no_answer"] == 2
    assert out["n"] == 4 and out["stopped"] is None
    on_disk = json.loads((tmp_path / "medqa.json").read_text(encoding="utf-8"))
    assert on_disk["retried"] == 2
    again = CutClient({})
    retry_cut_mcq("medqa", items, again, tmp_path, cut_tokens=256, max_tokens=1024)
    assert again.calls == []  # a retried row is not asked a third time


def test_retry_cut_mcq_error_keeps_the_first_row(tmp_path):
    items = _cut_file(tmp_path)
    c = CutClient({"q1": RuntimeError("boom"), "q3": ("Answer: C", 3)})
    out = retry_cut_mcq("medqa", items, c, tmp_path, cut_tokens=256, max_tokens=1024)
    rows = {r["id"]: r for r in out["rows"]}
    assert rows["q1"]["text"] == "Step 1: the long" and "retried" not in rows["q1"]
    assert rows["q1"]["status"] == "ok" and rows["q3"]["pred"] == "C"
    assert out["retry_errors"] == 1 and out["retried"] == 1
    c2 = CutClient({"q1": ("B", 1)})
    retry_cut_mcq("medqa", items, c2, tmp_path, cut_tokens=256, max_tokens=1024)
    assert c2.calls == ["q1"]


def test_retry_cut_mcq_budget_and_error_stops(tmp_path):
    items = _cut_file(tmp_path)
    c = CutClient({"q1": BudgetStop("cap"), "q3": ("C", 1)})
    out = retry_cut_mcq("medqa", items, c, tmp_path, cut_tokens=256, max_tokens=1024)
    assert c.calls == ["q1"] and out["stopped"] == "budget"
    c2 = CutClient({"q1": RuntimeError("x"), "q3": RuntimeError("y")})
    out2 = retry_cut_mcq(
        "medqa", items, c2, tmp_path, cut_tokens=256, max_tokens=1024, max_consecutive_errors=2
    )
    assert out2["stopped"] == "errors"


def test_retry_cut_mcq_refuses_other_contestant_file(tmp_path):
    items = _cut_file(tmp_path)
    other = CutClient({})
    other.contestant = Contestant("other", "m/y", "api", None, 0.1, 0.2)
    with pytest.raises(ValueError, match="belongs to contestant"):
        retry_cut_mcq("medqa", items, other, tmp_path, cut_tokens=256, max_tokens=1024)


def test_retry_cut_mcq_keeps_the_stop_of_the_mcq_run(tmp_path):
    items = _items()
    first = CutClient({"q0": ("Thinking", 256), "q1": BudgetStop("cap")})
    run_mcq_letter("medqa", items, first, tmp_path, max_tokens=256)
    out = retry_cut_mcq(
        "medqa", items, CutClient({"q0": ("A", 2)}), tmp_path, cut_tokens=256, max_tokens=1024
    )
    assert out["stopped"] == "budget" and out["retried"] == 1 and out["correct"] == 1


def test_retry_cut_mcq_sends_the_stored_prompt_of_a_row(tmp_path):
    items = _cut_file(tmp_path)
    path = tmp_path / "medqa.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    for row in data["rows"]:
        if row["id"] == "q1":
            row["prompt"] = "stored prompt with findings"
    path.write_text(json.dumps(data), encoding="utf-8")
    seen = {}

    class Recorder(CutClient):
        def chat(self, messages, *, max_tokens, item_id):
            seen[item_id] = messages
            return super().chat(messages, max_tokens=max_tokens, item_id=item_id)

    c = Recorder({"q1": ("B", 1), "q3": ("C", 1)})
    out = retry_cut_mcq("medqa", items, c, tmp_path, cut_tokens=256, max_tokens=1024)
    assert seen["q1"] == [{"role": "user", "content": "stored prompt with findings"}]
    assert seen["q3"] == [{"role": "user", "content": format_prompt(items[3])}]
    rows = {r["id"]: r for r in out["rows"]}
    assert rows["q1"]["prompt"] == "stored prompt with findings"


def test_retry_cut_mcq_file_name_other_than_the_client(tmp_path):
    items = _items()
    first = CutClient({"q0": ("Thinking", 256), "q1": ("A", 1), "q2": ("B", 1), "q3": ("C", 1)})
    run_mcq_letter("medqa", items, first, tmp_path, max_tokens=256)
    path = tmp_path / "medqa.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["contestant"] = "fake-lookups"
    path.write_text(json.dumps(data), encoding="utf-8")
    out = retry_cut_mcq(
        "medqa",
        items,
        CutClient({"q0": ("A", 2)}),
        tmp_path,
        cut_tokens=256,
        max_tokens=1024,
        name="fake-lookups",
    )
    assert out["contestant"] == "fake-lookups" and out["retried"] == 1
