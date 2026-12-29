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


# -- lookups on MCQ (sample) -------------------------------------------------------


def _mcq(root, name, bench, rows):
    d = root / name / "mcq"
    d.mkdir(parents=True, exist_ok=True)
    payload = {"rows": rows, "accuracy_percent": 0.0, "no_answer": 0, "errors": 0, "n": len(rows)}
    (d / f"{bench}.json").write_text(json.dumps(payload))


def _m(i, pred, answer="A", status="ok", **extra):
    return {"id": i, "pred": pred, "answer": answer, "status": status, **extra}


def _lookups_fixture(root):
    _mcq(
        root,
        "ours-r3-lookups",
        "medqa",
        [
            # right, plain right: same; 1 of 3 tool calls errored
            _m("q1", "A", harness_status="answered", tool_calls=3, tool_errors=1),
            # right, plain wrong: wrong to right; every tool call errored
            _m("q2", "A", harness_status="answered", tool_calls=2, tool_errors=2),
            _m("q3", "B", harness_status="limit"),  # wrong, plain right: right to wrong
            _m("q4", None, harness_status="error"),  # no answer = wrong; plain wrong: same
            _m("q5", "A", harness_status="answered"),  # not on the plain side: unpaired
            _m("q6", "A", status="error", error="boom"),  # error rows do not count
        ],
    )
    _mcq(
        root,
        "ours-r3",
        "medqa",
        [_m("q1", "A"), _m("q2", "B"), _m("q3", "A"), _m("q4", "C"), _m("q9", "A")],
    )
    _mcq(root, "haiku-5.5", "medqa", [_m("q1", "A"), _m("q2", "A"), _m("q3", "B"), _m("q9", "A")])
    sample = root / "lookup-sample"
    sample.mkdir()
    ids = ["q1", "q2", "q3", "q4", "q5", "q6"]
    (sample / "medqa.json").write_text(json.dumps({"benchmark": "medqa", "ids": ids}))


def test_report_lookups_section_pairs_the_same_ids(tmp_path):
    _lookups_fixture(tmp_path)
    text = render_report(tmp_path, set_entries=SET)
    assert "## Lookups on MCQ (sample)" in text
    # n paired 4 (q1-q4); lookups right 2 of 4 = 50.0; plain right 2 of 4 = 50.0 (q1, q3); +0.0
    # harness answered: q1 only (q2 every tool call failed; q3 limit; q4 error) = 100.0 (1)
    # own article columns: pubmedqa only
    assert "| medqa | 4 | 1 | 1 | 50.0 | 100.0 (1) | 50.0 | +0.0 | 1 | 1 | - | - | - |" in text
    assert "unpaired" in text.lower()


def test_report_lookups_section_other_contestants_on_the_sample_ids(tmp_path):
    _lookups_fixture(tmp_path)
    text = render_report(tmp_path, set_entries=SET)
    # haiku on the sample ids q1-q3 (q9 is outside): 2 of 3 right
    assert "| haiku-5.5 | medqa | 3 | 66.7 |" in text


def test_report_lookups_section_counts_harness_status(tmp_path):
    _lookups_fixture(tmp_path)
    text = render_report(tmp_path, set_entries=SET)
    # tool calls: q1 1 of 3 errored, q2 2 of 2: 3 of 5; one row where every call failed
    assert "| medqa | answered: 3, error: 1, limit: 1 | 3/5 | 1 |" in text


def test_report_lookups_section_caption_of_other_contestants(tmp_path):
    _lookups_fixture(tmp_path)
    text = render_report(tmp_path, set_entries=SET)
    assert "its own ok rows among the sample ids" in text


def _trace(root, name, text):
    d = root / "traces"
    d.mkdir(exist_ok=True)
    path = d / name
    path.write_text(text, encoding="utf-8")
    return str(path)


def test_report_lookups_pubmedqa_own_article_seen(tmp_path):
    seen = _trace(tmp_path, "a.json", '{"args": {"pmid": "12345678"}}')
    longer = _trace(tmp_path, "b.json", '{"args": {"query": "123456789"}}')  # not a token
    none = _trace(tmp_path, "d.json", '{"events": []}')
    gone = str(tmp_path / "traces" / "missing.json")
    _mcq(
        tmp_path,
        "ours-r3-lookups",
        "pubmedqa",
        [
            _m("12345678", "A", harness_status="answered", trace=seen),  # right, plain wrong
            _m("23456789", "A", harness_status="answered", trace=longer),  # right, plain right
            _m("34567890", "B", harness_status="answered", trace=gone),  # wrong, plain wrong
            _m("45678901", "A", harness_status="answered", trace=none),  # right, plain wrong
        ],
    )
    _mcq(
        tmp_path,
        "ours-r3",
        "pubmedqa",
        [_m("12345678", "B"), _m("23456789", "A"), _m("34567890", "B"), _m("45678901", "B")],
    )
    text = render_report(tmp_path, set_entries=SET)
    # all: 3 of 4 vs 1 of 4 = +50.0; without the seen row: 2 of 3 vs 1 of 3 = +33.3
    want = "| pubmedqa | 4 | 0 | 0 | 75.0 | 75.0 (4) | 25.0 | +50.0 | 2 | 0 | 1 | +33.3 | 1 |"
    assert want in text
    assert "Own article seen" in text and "PMID" in text and "should be 0" in text


def test_report_without_lookups_folder_has_no_lookups_section(tmp_path):
    _mcq(tmp_path, "ours-r3", "medqa", [_m("q1", "A")])
    assert "Lookups on MCQ" not in render_report(tmp_path, set_entries=SET)


def test_report_headline_mcq_table_leaves_out_the_lookup_contestant(tmp_path):
    _lookups_fixture(tmp_path)
    text = render_report(tmp_path, set_entries=SET)
    head, _, rest = text.partition("## Lookups on MCQ (sample)")
    assert "| ours-r3-lookups |" not in head
    assert "| ours-r3 | medqa |" in head
    assert "Not yet ok" in rest
