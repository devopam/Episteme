import io
import json
from types import SimpleNamespace

import pytest

from episteme.compare import __main__ as cli
from episteme.compare.client import BudgetStop, Contestant, Ledger, Reply

SETFILE = [
    {
        "id": "db-01",
        "kind": "db_only",
        "question": "Which HPO term?",
        "expected_elements": ["HP:0000252"],
    },
]


class FakeClient:
    contestant = Contestant("haiku-5.5", "m/x", "api", None, 0.1, 0.2)

    def __init__(self, exc=None):
        self.exc = exc
        self.max_tokens = []

    def chat(self, messages, *, max_tokens, item_id):
        self.max_tokens.append(max_tokens)
        if self.exc:
            raise self.exc
        return Reply("HP:0000252", 1, 1, 0.001, "p", False)


def _settings(**kw):
    base = dict(
        compare_base_url="https://x.invalid/api",
        compare_budget_usd=6.0,
        compare_max_tokens=64,
        compare_mcq_max_tokens=16,
        compare_mcq_retry_max_tokens=48,
        compare_max_consecutive_errors=5,
        judge_max_tokens=100,
        judge_temperature=0.0,
        teacher_usd_per_m_tokens=0.5,
        teacher_base_url="https://t.invalid/v1",
        teacher_api_key="sk-good-key",
    )
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.config, "get_settings", lambda: _settings())
    setp = tmp_path / "set.json"
    setp.write_text(json.dumps(SETFILE))
    return tmp_path, setp


def _run(argv):
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(argv, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def test_cli_verify_runs_with_fake_client(env, monkeypatch):
    root, setp = env
    monkeypatch.setattr(cli, "client_for", lambda c, s, ledger, session=None: FakeClient())
    code, _, _ = _run(
        [
            "verify",
            "--contestant",
            "haiku-5.5",
            "--set",
            str(setp),
            "--root",
            str(root),
            "--no-judge",
        ]
    )
    assert code == 0
    assert (root / "haiku-5.5" / "verify" / "results.json").exists()


def test_cli_budget_stop_exits_2(env, monkeypatch):
    root, setp = env
    monkeypatch.setattr(
        cli, "client_for", lambda c, s, ledger, session=None: FakeClient(BudgetStop("cap"))
    )
    code, _, _ = _run(
        [
            "verify",
            "--contestant",
            "haiku-5.5",
            "--set",
            str(setp),
            "--root",
            str(root),
            "--no-judge",
        ]
    )
    assert code == 2


def test_cli_unknown_contestant_exits_3(env):
    root, setp = env
    code, _, err = _run(
        ["verify", "--contestant", "nope", "--set", str(setp), "--root", str(root), "--no-judge"]
    )
    assert code == 3 and "nope" in err


def test_cli_missing_set_file_exits_3(env, monkeypatch):
    root, _ = env
    monkeypatch.setattr(cli, "client_for", lambda c, s, ledger, session=None: FakeClient())
    code, _, err = _run(
        [
            "verify",
            "--contestant",
            "haiku-5.5",
            "--set",
            str(root / "none.json"),
            "--root",
            str(root),
            "--no-judge",
        ]
    )
    assert code == 3 and err.strip()


class FakeSession:
    def __init__(self, ids):
        self.ids = ids
        self.headers_seen = None

    def get(self, url, headers=None, timeout=None):
        self.url, self.headers_seen = url, headers
        body = {
            "data": [
                {"id": i, "pricing": {"prompt": "0.0000001", "completion": "0.0000005"}}
                for i in self.ids
            ]
        }
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: body)


def test_cli_models_flags_missing_id(env, monkeypatch):
    sess = FakeSession(["anthropic/claude-haiku-5.5", "qwen/qwen3.7-flash"])
    monkeypatch.setattr(cli, "_session", lambda: sess)
    code, out, _ = _run(["models", "--contestant", "all"])
    assert code == 1
    assert "deepseek-v4.1-flash" in out and "missing" in out
    assert "found" in out and "0.1" in out
    assert sess.url == "https://x.invalid/api/models"
    assert not sess.headers_seen


def test_cli_models_all_found(env, monkeypatch):
    ids = ["anthropic/claude-haiku-5.5", "qwen/qwen3.7-flash", "deepseek/deepseek-v4.1-flash"]
    monkeypatch.setattr(cli, "_session", lambda: FakeSession(ids))
    assert _run(["models", "--contestant", "haiku-5.5"])[0] == 0


def test_cli_spent_and_report(env):
    root, setp = env
    led = Ledger(root / "spend.jsonl", 6.0)
    led.add("haiku-5.5", "a", 0.5)
    led.add("judge", "b", 0.25)
    code, out, _ = _run(["spent", "--root", str(root)])
    assert code == 0 and "0.75" in out and "haiku-5.5" in out and "judge" in out
    code, _, _ = _run(["report", "--root", str(root), "--set", str(setp)])
    assert code == 0
    assert "Total spend" in (root / "comparison.md").read_text(encoding="utf-8")


def test_cli_ours(env, tmp_path):
    root, setp = env
    trace = tmp_path / "t.json"
    trace.write_text(
        json.dumps({"events": [{"kind": "final", "status": "ok", "text": "HP:0000252"}]})
    )
    res = tmp_path / "res.json"
    res.write_text(json.dumps({"rows": [{"id": "db-01", "trace": str(trace)}]}))
    code, _, _ = _run(["ours", "--results", str(res), "--set", str(setp), "--root", str(root)])
    assert code == 0
    data = json.loads((root / "ours-r3-lookups" / "verify" / "results.json").read_text())
    assert data["contestant"] == "ours-r3-lookups" and data["model"] == "qwen3-4b-r3"
    assert not (root / "ours-r3").exists()
    assert data["rows"][0]["label"] == "correct"


def test_cli_mcq_runs(env, monkeypatch):
    root, _ = env
    data = root / "medqa.jsonl"
    data.write_text("")
    from episteme.train.mcq import MCQItem

    items = [MCQItem("q1", "Q?", {"A": "x", "B": "y"}, "A")]
    monkeypatch.setattr(cli, "load_items", lambda b, p, **kw: items)
    fake = FakeClient()
    monkeypatch.setattr(cli, "client_for", lambda c, s, ledger, session=None: fake)
    code, _, _ = _run(
        [
            "mcq",
            "--contestant",
            "haiku-5.5",
            "--benchmark",
            "medqa",
            "--data",
            str(data),
            "--root",
            str(root),
        ]
    )
    assert code == 0
    assert (root / "haiku-5.5" / "mcq" / "medqa.json").exists()
    assert fake.max_tokens == [16]  # compare_mcq_max_tokens, not compare_max_tokens


def test_cli_mcq_reparse_makes_no_client(env, monkeypatch):
    root, _ = env
    from episteme.train.mcq import MCQItem

    items = [MCQItem("q1", "Q?", {"A": "x", "B": "y"}, "A")]
    monkeypatch.setattr(cli, "load_items", lambda b, p, **kw: items)
    out_dir = root / "haiku-5.5" / "mcq"
    out_dir.mkdir(parents=True)
    row = {"id": "q1", "pred": None, "answer": "A", "status": "ok", "text": "Answer: A"}
    (out_dir / "medqa.json").write_text(
        json.dumps({"contestant": "haiku-5.5", "model": "m/x", "rows": [row]})
    )
    monkeypatch.setattr(cli.config, "get_settings", lambda: _settings(compare_api_key=None))
    monkeypatch.setattr(cli, "client_for", lambda *a, **k: pytest.fail("client built"))
    argv = ["mcq-reparse", "--contestant", "haiku-5.5", "--benchmark", "medqa"]
    code, out, _ = _run(argv + ["--data", str(root / "d.jsonl"), "--root", str(root)])
    assert code == 0 and "accuracy=100.0%" in out
    data = json.loads((out_dir / "medqa.json").read_text(encoding="utf-8"))
    assert data["rows"][0]["pred"] == "A" and data["correct"] == 1


def test_real_judge_checks_ledger_and_books_cost(env):
    root, _ = env
    ledger = Ledger(root / "spend.jsonl", 6.0)

    class T:
        used_tokens = 0

    teacher = T()

    def fake_judge_answer(entry, rendered, t, *, max_tokens, temperature):
        t.used_tokens += 2000
        return {"ok": True, "reason": "r"}

    judge = cli.make_judge(
        _settings(), ledger, teacher_factory=lambda s: teacher, judge_fn=fake_judge_answer
    )
    assert judge({"id": "mo-1", "kind": "model_only", "question": "q"}, "a") is True
    assert ledger.spent() == pytest.approx(2000 * 0.5 / 1e6)
    tight = Ledger(root / "spend.jsonl", 0.0001)
    judge2 = cli.make_judge(
        _settings(), tight, teacher_factory=lambda s: teacher, judge_fn=fake_judge_answer
    )
    with pytest.raises(BudgetStop):
        judge2({"id": "mo-2", "kind": "model_only", "question": "q"}, "a")


@pytest.mark.parametrize("bad", ["sk-bad key", "sk-bad\x01key", "sk-b\u00e4d"])
def test_judge_refuses_malformed_key_without_echo(env, bad):
    root, _ = env
    judge = cli.make_judge(
        _settings(teacher_api_key=bad),
        Ledger(root / "spend.jsonl", 6.0),
        teacher_factory=lambda s: pytest.fail("teacher built"),
    )
    with pytest.raises(ValueError) as ei:
        judge({"id": "x", "kind": "model_only", "question": "q"}, "a")
    assert "EPISTEME_TEACHER_API_KEY" in str(ei.value) and bad not in str(ei.value)


def test_judge_value_error_with_key_text_does_not_reach_judge_error(env):
    from episteme.compare.verify import run_verify

    root, _ = env

    class T:
        used_tokens = 0

    def boom(entry, rendered, t, *, max_tokens, temperature):
        raise ValueError("bad header Bearer sk-good-key")

    ledger = Ledger(root / "spend.jsonl", 6.0)
    judge = cli.make_judge(_settings(), ledger, teacher_factory=lambda s: T(), judge_fn=boom)
    entries = [{"id": "mo-1", "kind": "model_only", "question": "q"}]
    run_verify(entries, FakeClient(), root / "o", judge=judge, max_tokens=8)
    raw = (root / "o" / "results.json").read_text(encoding="utf-8")
    assert "sk-good-key" not in raw and "EPISTEME_TEACHER_API_KEY" in raw


@pytest.mark.parametrize(
    "kw", [{"teacher_api_key": None}, {"teacher_base_url": None}, {"teacher_api_key": "a b"}]
)
def test_cli_verify_checks_judge_settings_first(env, monkeypatch, kw):
    root, setp = env
    monkeypatch.setattr(cli.config, "get_settings", lambda: _settings(**kw))
    monkeypatch.setattr(cli, "client_for", lambda *a, **k: pytest.fail("contestant client built"))
    code, _, err = _run(
        ["verify", "--contestant", "haiku-5.5", "--set", str(setp), "--root", str(root)]
    )
    assert code == 3 and "TEACHER" in err and "a b" not in err
    assert not (root / "spend.jsonl").exists()


def test_cli_error_stop_exits_4(env, monkeypatch):
    root, setp = env
    err = RuntimeError("down")
    monkeypatch.setattr(cli, "client_for", lambda c, s, ledger, session=None: FakeClient(err))
    monkeypatch.setattr(
        cli.config, "get_settings", lambda: _settings(compare_max_consecutive_errors=1)
    )
    argv = ["verify", "--contestant", "haiku-5.5", "--set", str(setp), "--root", str(root)]
    assert _run(argv + ["--no-judge"])[0] == 4
    from episteme.train.mcq import MCQItem

    items = [MCQItem("q1", "Q?", {"A": "x", "B": "y"}, "A")]
    monkeypatch.setattr(cli, "load_items", lambda b, p, **kw: items)
    argv = ["mcq", "--contestant", "haiku-5.5", "--benchmark", "medqa", "--data", "d"]
    assert _run(argv + ["--root", str(root)])[0] == 4


def test_cli_mcq_retry_uses_cut_and_retry_limits(env, monkeypatch):
    root, _ = env
    from episteme.train.mcq import MCQItem

    items = [MCQItem("q1", "Q?", {"A": "x", "B": "y"}, "A")]
    monkeypatch.setattr(cli, "load_items", lambda b, p, **kw: items)
    out_dir = root / "haiku-5.5" / "mcq"
    out_dir.mkdir(parents=True)
    row = {
        "id": "q1",
        "pred": None,
        "answer": "A",
        "status": "ok",
        "text": "long",
        "output_tokens": 16,
        "cost_usd": 0.001,
    }
    (out_dir / "medqa.json").write_text(
        json.dumps({"contestant": "haiku-5.5", "model": "m/x", "rows": [row]})
    )
    fake = FakeClient()
    monkeypatch.setattr(cli, "client_for", lambda c, s, ledger, session=None: fake)
    argv = ["mcq-retry", "--contestant", "haiku-5.5", "--benchmark", "medqa"]
    code, out, _ = _run(argv + ["--data", str(root / "d.jsonl"), "--root", str(root)])
    assert code == 0
    assert fake.max_tokens == [48]  # compare_mcq_retry_max_tokens; cut = compare_mcq_max_tokens
    data = json.loads((out_dir / "medqa.json").read_text())
    assert data["retried"] == 1 and "retried=1" in out


class _Trace:
    def events(self, kind=None):
        return []

    def write(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}")
        return path


class _LookupRun:
    def __init__(self):
        self.questions = []

    def __call__(self, question, **kwargs):
        self.questions.append(question)
        return SimpleNamespace(
            status="answered", final=SimpleNamespace(text="found"), trace=_Trace(), seconds=1.0
        )


_SAME_MODEL = dict(harness_model="qwen3-4b-r3", harness_base_url="http://127.0.0.1:8080/v1")


def _lookup_env(env, monkeypatch, check=None, n=3, **settings):
    root, _ = env
    from episteme.train.mcq import MCQItem

    items = [MCQItem(f"q{i}", "Q?", {"A": "x", "B": "y"}, "A") for i in range(n)]
    monkeypatch.setattr(cli, "load_items", lambda b, p, **kw: items)
    kw = {"compare_lookup_sample": 2, "compare_lookup_seed": 11, **_SAME_MODEL, **settings}
    monkeypatch.setattr(cli.config, "get_settings", lambda: _settings(**kw))
    run = _LookupRun()
    closed = []
    parts = {
        "check": check or (lambda s: {}),
        "model_factory": lambda s: "model",
        "db_factory": lambda s: SimpleNamespace(close=lambda: closed.append(True)),
        "run": run,
    }
    monkeypatch.setattr(cli, "_harness", lambda: parts)
    seen = {}

    def fake_client_for(c, s, ledger, session=None):
        seen["contestant"] = c
        fake = FakeClient()
        fake.contestant = c
        seen["client"] = fake
        return fake

    monkeypatch.setattr(cli, "client_for", fake_client_for)
    data = root / "d.jsonl"
    data.write_text("data\n")
    argv = ["mcq-lookups", "--benchmark", "medqa", "--data", str(data), "--root", str(root)]
    return root, argv, run, seen, closed


def test_cli_mcq_lookups_wires_settings_and_contestant(env, monkeypatch):
    root, argv, run, seen, closed = _lookup_env(env, monkeypatch)
    code, out, err = _run(argv)
    assert code == 0, err
    assert seen["contestant"].name == "ours-r3"
    assert seen["client"].max_tokens == [16, 16]  # compare_mcq_max_tokens, sample of 2
    assert len(run.questions) == 2 and closed == [True]
    sample = json.loads((root / "lookup-sample" / "medqa.json").read_text())
    assert sample["size"] == 2 and sample["seed"] == 11 and len(sample["ids"]) == 2
    data = json.loads((root / "ours-r3-lookups" / "mcq" / "medqa.json").read_text())
    assert data["contestant"] == "ours-r3-lookups" and data["model"] == "qwen3-4b-r3"
    assert "mcq ours-r3-lookups medqa: n=2" in out
    assert "harness=answered:2,no_supported_answer:0,limit:0,over_context:0,error:0" in out
    assert "tool_errors=0/0 all_tool_calls_failed=0" in out


def test_print_mcq_counts_tool_errors():
    import io

    rows = [
        {"harness_status": "no_supported_answer", "tool_calls": 2, "tool_errors": 2},
        {"harness_status": "answered", "tool_calls": 3, "tool_errors": 1},
        {"harness_status": "answered", "tool_calls": 1},  # an old row with no count
        {"status": "error"},
    ]
    payload = {"n": 3, "accuracy_percent": 50.0, "no_answer": 0, "rows": rows}
    buf = io.StringIO()
    cli._print_mcq("ours-r3-lookups", payload, "medqa", buf, harness=True)
    assert "tool_errors=3/6 all_tool_calls_failed=1" in buf.getvalue()


def test_cli_mcq_lookups_server_not_ready_exits_3(env, monkeypatch):
    from episteme.harness.qa.model import ServerNotReady

    def down(settings):
        raise ServerNotReady("model server not reachable")

    root, argv, run, _, closed = _lookup_env(env, monkeypatch, check=down)
    code, _, err = _run(argv)
    assert code == 3 and "not reachable" in err
    assert run.questions == [] and closed == []


def test_cli_mcq_lookups_db_config_error_exits_3(env, monkeypatch):
    root, argv, run, _, _ = _lookup_env(env, monkeypatch)

    def no_db(settings):
        raise cli.config.ConfigError("reader database settings incomplete")

    cli._harness()["db_factory"] = no_db
    code, _, err = _run(argv)
    assert code == 3 and "reader database" in err and run.questions == []


def test_cli_mcq_retry_of_lookup_rows_uses_ours_r3_client(env, monkeypatch):
    root, argv, _, seen, _ = _lookup_env(env, monkeypatch)
    out_dir = root / "ours-r3-lookups" / "mcq"
    out_dir.mkdir(parents=True)
    row = {
        "id": "q1",
        "pred": None,
        "answer": "A",
        "status": "ok",
        "text": "long",
        "output_tokens": 16,
        "prompt": "stored prompt",
    }
    (out_dir / "medqa.json").write_text(
        json.dumps({"contestant": "ours-r3-lookups", "model": "qwen3-4b-r3", "rows": [row]})
    )
    retry = ["mcq-retry", "--contestant", "ours-r3-lookups", "--benchmark", "medqa"]
    code, out, err = _run(retry + ["--data", str(root / "d.jsonl"), "--root", str(root)])
    assert code == 0, err
    assert seen["contestant"].name == "ours-r3" and seen["client"].max_tokens == [48]
    data = json.loads((out_dir / "medqa.json").read_text())
    assert data["contestant"] == "ours-r3-lookups" and data["retried"] == 1
    reparse = ["mcq-reparse", "--contestant", "ours-r3-lookups", "--benchmark", "medqa"]
    code, _, err = _run(reparse + ["--data", str(root / "d.jsonl"), "--root", str(root)])
    assert code == 0, err


def test_open_reader_db_refuses_a_database_that_cannot_open():
    closed = []

    class DownDB:
        def _rows(self, query, params):
            raise OSError("connection refused\nmore detail")

        def close(self):
            closed.append(True)

    with pytest.raises(RuntimeError, match="reader database cannot open: connection refused$"):
        cli._open_reader_db(SimpleNamespace(), make=lambda s: DownDB())
    assert closed == [True]

    class UpDB(DownDB):
        def _rows(self, query, params):
            return [{"?column?": 1}]

    db = UpDB()
    assert cli._open_reader_db(SimpleNamespace(), make=lambda s: db) is db


@pytest.mark.parametrize(
    ("settings", "names"),
    [
        ({"harness_model": "qwen3-4b"}, "EPISTEME_HARNESS_MODEL"),
        ({"harness_base_url": "http://127.0.0.1:8081/v1"}, "EPISTEME_HARNESS_BASE_URL"),
    ],
)
def test_cli_mcq_lookups_refuses_another_step1_model(env, monkeypatch, settings, names):
    root, argv, run, seen, closed = _lookup_env(env, monkeypatch, **settings)
    code, _, err = _run(argv)
    assert code == 3 and names in err and "ours-r3" in err
    assert len(err.strip().splitlines()) == 1
    assert run.questions == [] and closed == [] and "client" not in seen
    assert not (root / "lookup-sample").exists()


@pytest.mark.parametrize(
    "url", ["http://LOCALHOST:8080/v1/", "http://127.0.0.1:8080/v1", "HTTP://localhost:8080/V1"]
)
def test_check_same_model_accepts_the_same_server(url):
    from episteme.compare.client import load_contestants

    c = load_contestants()["ours-r3"]
    cli.check_same_model(SimpleNamespace(harness_model="qwen3-4b-r3", harness_base_url=url), c)
