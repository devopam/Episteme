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
