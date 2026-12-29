import json

from episteme.compare.report import JUDGE_NOTE, render_report

SET = [
    {"id": "db-01", "kind": "db_only", "question": "q", "expected_elements": ["HP:0000252"]},
    {"id": "db-02", "kind": "db_only", "question": "q", "expected_elements": ["HP:0000118"]},
]


def _row(i, kind, label, ids=(), tune=False):
    return {"id": i, "kind": kind, "tune": tune, "label": label, "ids": list(ids), "status": "ok"}


def _write(root, name, rows):
    d = root / name / "verify"
    d.mkdir(parents=True)
    (d / "results.json").write_text(json.dumps({"contestant": name, "rows": rows}))


def test_render_report_tables(tmp_path):
    _write(
        tmp_path,
        "haiku-5.5",
        [
            _row("db-01", "db_only", "correct", ["HP:0000252", "HP:0000001"]),
            _row("db-02", "db_only", "wrong"),
            _row("t-1", "db_only", "wrong", tune=True),
        ],
    )
    _write(tmp_path, "ours-r3", [_row("db-01", "db_only", "correct", ["HP:0000252"])])
    m = tmp_path / "haiku-5.5" / "mcq"
    m.mkdir()
    (m / "medqa.json").write_text(
        json.dumps({"accuracy_percent": 61.5, "no_answer": 3, "errors": 0, "n": 20})
    )
    o = tmp_path / "ours-r3" / "mcq"
    o.mkdir()
    (o / "medqa.json").write_text(
        json.dumps({"accuracy_percent": 50.0, "no_answer": 1, "errors": 0, "n": 20})
    )
    lp = tmp_path / "lp"
    lp.mkdir()
    (lp / "qwen3-4b-r3-medqa.json").write_text(json.dumps({"accuracy_percent": 56.6}))
    (tmp_path / "spend.jsonl").write_text(
        json.dumps({"contestant": "haiku-5.5", "item_id": "a", "cost_usd": 0.25})
        + "\n"
        + json.dumps({"contestant": "judge", "item_id": "b", "cost_usd": 0.0125})
        + "\n"
    )
    text = render_report(tmp_path, set_entries=SET, logprob_dir=lp)
    assert "haiku-5.5" in text and "ours-r3" in text
    assert "| haiku-5.5 | 1 | 1 | 0 | 0 | 0 | 0 | 2 | 1 |" in text  # tune row not counted
    assert "61.5" in text and "56.6" in text
    assert JUDGE_NOTE in text and "DeepSeek" in text
    assert "0.2625" in text
    assert text.index("ours-r3") < text.index("haiku-5.5")


def test_render_report_without_logprob_has_no_column(tmp_path):
    _write(tmp_path, "ours-r3", [_row("db-01", "db_only", "correct", ["HP:0000252"])])
    assert "Log-prob" not in render_report(tmp_path, set_entries=SET)


def test_report_lists_unclear_rows_for_a_check_by_hand(tmp_path):
    long_text = "I do not know | maybe HP:0000252\nor not " + "x" * 200
    rows = [
        _row("db-01", "db_only", "unclear", ["HP:0000252"]) | {"text": long_text},
        _row("t-1", "db_only", "unclear", ["HP:0000118"], tune=True) | {"text": "tune"},
        _row("db-02", "db_only", "wrong"),
    ]
    _write(tmp_path, "haiku-5.5", rows)
    text = render_report(tmp_path, set_entries=SET)
    assert "Unclear rows" in text
    line = next(ln for ln in text.splitlines() if ln.startswith("| haiku-5.5 | db-01 |"))
    assert "HP:0000252" in line and "\\|" in line and "x" * 200 not in line
    assert line.count("x") <= 120
    assert "| haiku-5.5 | t-1 |" not in text


def test_report_shows_stopped_runs(tmp_path):
    d = tmp_path / "haiku-5.5" / "verify"
    d.mkdir(parents=True)
    (d / "results.json").write_text(
        json.dumps({"rows": [], "summary": {"stopped": "budget"}}), encoding="utf-8"
    )
    m = tmp_path / "haiku-5.5" / "mcq"
    m.mkdir()
    (m / "medqa.json").write_text(
        json.dumps(
            {"accuracy_percent": 50.0, "no_answer": 0, "errors": 5, "n": 2, "stopped": "errors"}
        )
    )
    (m / "pubmedqa.json").write_text(
        json.dumps({"accuracy_percent": 50.0, "no_answer": 0, "errors": 0, "n": 2, "stopped": None})
    )
    text = render_report(tmp_path, set_entries=SET)
    assert "haiku-5.5 verify: stopped (budget)" in text
    assert "haiku-5.5 mcq medqa: stopped (errors)" in text
    assert "pubmedqa: stopped" not in text


def test_report_mcq_table_shows_retried_rows(tmp_path):
    d = tmp_path / "haiku-5.5" / "mcq"
    d.mkdir(parents=True)
    payload = {"accuracy_percent": 80.0, "no_answer": 2, "errors": 0, "n": 20, "retried": 7}
    (d / "medqa.json").write_text(json.dumps(payload))
    text = render_report(tmp_path, set_entries=SET)
    assert "Retried (cut at the token limit)" in text
    assert "| haiku-5.5 | medqa | 80.0 | 2 | 0 | 20 | 7 |" in text
