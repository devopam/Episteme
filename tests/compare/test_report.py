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


# -- like for like: our model against base Qwen3-4B -----------------------------------

LFL = "## Like for like: our model against base Qwen3-4B"
T1 = "### Test 1: Base Qwen3-4B against our model without lookups"
T2 = "### Test 2: Base Qwen3-4B against our model with lookups"


def _lfl(text):
    return text.split(LFL)[1].split("## Contemporary")[0]


def _lfl_verify(root):
    _write(
        root, "ours-r3", [_row("db-01", "db_only", "correct"), _row("db-02", "db_only", "wrong")]
    )
    _write(
        root,
        "ours-r3-lookups",
        [_row("db-01", "db_only", "correct"), _row("db-02", "db_only", "correct")],
    )
    _write(
        root,
        "qwen3-4b-base",
        [_row("db-01", "db_only", "correct"), _row("db-02", "db_only", "abstain")],
    )
    _write(root, "haiku-5.5", [_row("db-01", "db_only", "wrong")])


def test_like_for_like_section_comes_first_with_two_tests(tmp_path):
    _lfl_verify(tmp_path)
    text = render_report(tmp_path, set_entries=SET)
    assert (
        text.index(LFL)
        < text.index(T1)
        < text.index(T2)
        < text.index("## Contemporary models")
        < text.index("## Verify set")
    )


def test_like_for_like_verify_rows_per_test(tmp_path):
    _lfl_verify(tmp_path)
    section = _lfl(render_report(tmp_path, set_entries=SET))
    t1, t2 = section.split(T2)
    assert "| qwen3-4b-base | 1 | 0 | 1 | 0 | 0 | 0 | 2 | 0 |" in t1
    assert "| ours-r3 | 1 | 1 | 0 | 0 | 0 | 0 | 2 | 0 |" in t1
    assert "ours-r3-lookups" not in t1
    assert "| qwen3-4b-base | 1 | 0 | 1 | 0 | 0 | 0 | 2 | 0 |" in t2
    assert "| ours-r3-lookups | 2 | 0 | 0 | 0 | 0 | 0 | 2 | 0 |" in t2
    assert "haiku-5.5" not in section


def test_like_for_like_test1_mcq_paired_on_all_ids(tmp_path):
    _lfl_verify(tmp_path)
    _mcq(tmp_path, "ours-r3", "medqa", [_m("a", "A"), _m("b", "A"), _m("c", "B"), _m("e", "A")])
    _mcq(
        tmp_path, "qwen3-4b-base", "medqa", [_m("a", "A"), _m("b", "B"), _m("c", "A"), _m("d", "A")]
    )
    t1 = _lfl(render_report(tmp_path, set_entries=SET)).split(T2)[0]
    assert (
        "| Benchmark | n paired | Unpaired | Accuracy % ours-r3 | Accuracy % qwen3-4b-base |" in t1
    )
    # paired a, b, c; unpaired d, e; ours 2/3, base 2/3; wrong to right: b; right to wrong: c
    assert "| medqa | 3 | 2 | 66.7 | 66.7 | +0.0 | 1 | 1 | 1 |" in t1


def test_like_for_like_test2_paired_with_lookups(tmp_path):
    _lfl_verify(tmp_path)
    _mcq(
        tmp_path,
        "ours-r3-lookups",
        "medqa",
        [_m("a", "A"), _m("b", "A"), _m("c", "A"), _m("d", "B")],
    )
    _mcq(
        tmp_path,
        "qwen3-4b-base",
        "medqa",
        [_m("a", "A"), _m("b", "B"), _m("c", "A", status="error", error="x"), _m("d", "A")],
    )
    (tmp_path / "lookup-sample").mkdir()
    (tmp_path / "lookup-sample" / "medqa.json").write_text(json.dumps({"ids": list("abcd")}))
    t2 = _lfl(render_report(tmp_path, set_entries=SET)).split(T2)[1]
    assert "Accuracy % qwen3-4b-base" in t2
    assert "| medqa | 3 | 1 | 66.7 | 66.7 | +0.0 | 1 | 1 | 1 |" in t2


def test_like_for_like_absent_without_base(tmp_path):
    _write(tmp_path, "ours-r3", [_row("db-01", "db_only", "correct")])
    text = render_report(tmp_path, set_entries=SET)
    assert LFL not in text
    assert "## Contemporary models" in text


def test_like_for_like_base_without_mcq_or_lookups(tmp_path):
    _write(tmp_path, "ours-r3", [_row("db-01", "db_only", "correct")])
    _write(tmp_path, "qwen3-4b-base", [_row("db-01", "db_only", "correct")])
    section = _lfl(render_report(tmp_path, set_entries=SET))
    assert T1 in section and T2 not in section
    assert "Benchmark" not in section


def test_verify_table_includes_lookups_but_mcq_table_does_not(tmp_path):
    _lfl_verify(tmp_path)
    _mcq(tmp_path, "ours-r3-lookups", "medqa", [_m("a", "A")])
    rest = render_report(tmp_path, set_entries=SET).split("## Contemporary models")[1]
    verify, mcq = rest.split("## MCQ (letter method)")
    assert "| ours-r3-lookups | 2 |" in verify
    assert "| ours-r3-lookups | medqa |" not in mcq.split("## Lookups")[0]


def test_headline_order(tmp_path):
    _lfl_verify(tmp_path)
    verify = render_report(tmp_path, set_entries=SET).split("## Verify set")[1]
    names = ("ours-r3", "ours-r3-lookups", "qwen3-4b-base", "haiku-5.5")
    order = [verify.index(f"| {n} |") for n in names]
    assert order == sorted(order)


def test_mcnemar_exact():
    import pytest

    from episteme.compare.report import mcnemar_exact

    assert mcnemar_exact(0, 0) is None
    assert mcnemar_exact(1, 1) == 1.0
    assert mcnemar_exact(0, 6) == pytest.approx(0.03125)
    assert mcnemar_exact(2, 10) == pytest.approx(0.0386, abs=1e-4)


def test_like_for_like_paired_tables_have_mcnemar_column(tmp_path):
    _lfl_verify(tmp_path)
    _mcq(tmp_path, "ours-r3", "medqa", [_m("a", "A"), _m("b", "A"), _m("c", "B")])
    _mcq(tmp_path, "qwen3-4b-base", "medqa", [_m("a", "A"), _m("b", "B"), _m("c", "A")])
    t1 = _lfl(render_report(tmp_path, set_entries=SET)).split(T2)[0]
    assert "| Right to wrong | McNemar p (exact, two-sided) |" in t1
    assert "| medqa | 3 | 0 | 66.7 | 66.7 | +0.0 | 1 | 1 | 1 |" in t1
    assert "differ" in t1


def test_like_for_like_leaves_out_a_benchmark_when_one_side_has_no_mcq(tmp_path):
    _lfl_verify(tmp_path)
    _mcq(tmp_path, "ours-r3", "medqa", [_m("a", "A"), _m("b", "A")])
    _mcq(tmp_path, "ours-r3-lookups", "medqa", [_m("a", "A")])
    section = _lfl(render_report(tmp_path, set_entries=SET))
    assert "| medqa |" not in section and "| Benchmark |" not in section
    assert "| ours-r3 | 1 |" in section  # the verify rows stay


def test_like_for_like_leaves_out_a_benchmark_when_ours_has_no_mcq(tmp_path):
    _lfl_verify(tmp_path)
    _mcq(tmp_path, "qwen3-4b-base", "medqa", [_m("a", "A"), _m("b", "A")])
    (tmp_path / "lookup-sample").mkdir()
    (tmp_path / "lookup-sample" / "medqa.json").write_text(json.dumps({"ids": ["a", "b"]}))
    section = _lfl(render_report(tmp_path, set_entries=SET))
    assert "| medqa |" not in section and "| Benchmark |" not in section


def test_contemporary_verify_heading_and_caption(tmp_path):
    _lfl_verify(tmp_path)
    text = render_report(tmp_path, set_entries=SET)
    assert "own knowledge only)" not in text
    rest = text.split("## Verify set\n")[1]
    assert "`ours-r3-lookups` used the database lookups (re-scored A40 traces)" in rest


def test_like_for_like_captions(tmp_path):
    _lfl_verify(tmp_path)
    t1, t2 = _lfl(render_report(tmp_path, set_entries=SET)).split(T2)
    assert "Verify set (no tools on either side):" in t1
    assert "Verify set (ours with lookups, base own knowledge, no tools):" in t2
