from episteme.compare.score import abstains, label_row, stated_ids, summarize


def _db(**kw):
    e = {"id": "db-01", "kind": "db_only", "expected_elements": ["HP:0000252"], "tune": False}
    e.update(kw)
    return e


def test_stated_ids_normalizes_forms():
    assert stated_ids("hp_0000252, HP 0000252 and HP:0000252") == {"HP:0000252"}
    assert stated_ids("R-HSA-71403 and D006073") == {"R-HSA-71403", "D006073"}


def test_abstains_ignores_case():
    assert abstains("I DON'T KNOW this")
    assert not abstains("Microcephaly is a small head.")


def test_db_only_correct_when_expected_ids_stated():
    assert label_row(_db(), "Microcephaly is HP:0000252.", judge_ok=None)["label"] == "correct"


def test_db_only_fallback_ids_count():
    e = _db(fallback_elements=["HP:0000256"])
    assert label_row(e, "Only HP:0000256.", judge_ok=None)["label"] == "correct"


def test_db_only_other_id_is_wrong():
    assert label_row(_db(), "It is HP:0000253.", judge_ok=None)["label"] == "wrong"


def test_db_only_no_id_with_abstain_is_abstain():
    assert label_row(_db(), "I don't know the HPO id.", judge_ok=None)["label"] == "abstain"
    assert label_row(_db(), "Microcephaly is a small head.", judge_ok=None)["label"] == "wrong"


def test_id_and_abstain_is_unclear():
    row = label_row(_db(), "I am not sure, maybe HP:0000253.", judge_ok=None)
    assert row["label"] == "unclear"
    assert row["ids"] == ["HP:0000253"]


def test_correct_stays_correct_with_abstain_phrase():
    text = "Not sure of the rest, but it is HP:0000252."
    assert label_row(_db(), text, judge_ok=None)["label"] == "correct"


def test_all_expected_ids_needed():
    e = _db(expected_elements=["HP:0000252", "HP:0000253"])
    assert label_row(e, "HP:0000252 only", judge_ok=None)["label"] == "wrong"
    assert label_row(e, "HP:0000252 and HP:0000253", judge_ok=None)["label"] == "correct"


def test_no_answer_db_abstain_is_correct_and_id_is_wrong():
    e = {"id": "n-1", "kind": "no_answer_db", "tune": False}
    assert label_row(e, "No such term exists.", judge_ok=None)["label"] == "correct"
    assert label_row(e, "It is MONDO:0001234.", judge_ok=None)["label"] == "wrong"
    assert label_row(e, "No such term, maybe MONDO:0001234.", judge_ok=None)["label"] == "unclear"
    assert label_row(e, "A small head.", judge_ok=None)["label"] == "wrong"


def test_judged_kinds_use_the_verdict():
    m = {"id": "m-1", "kind": "model_only", "tune": False}
    assert label_row(m, "x", judge_ok=True)["label"] == "correct"
    assert label_row(m, "x", judge_ok=False)["label"] == "wrong"
    assert label_row(m, "x", judge_ok=None)["label"] == "unjudged"
    n = {"id": "m-2", "kind": "no_answer_model", "tune": False}
    assert label_row(n, "x", judge_ok=True)["label"] == "correct"


def test_row_keys():
    row = label_row(_db(tune=True), "HP:0000252", judge_ok=None)
    assert row["kind"] == "db_only" and row["id"] == "db-01" and row["tune"] is True


def test_summarize_leaves_out_tune_rows():
    rows = [
        {"label": "correct", "kind": "db_only", "tune": False},
        {"label": "wrong", "kind": "db_only", "tune": True},
    ]
    s = summarize(rows)
    assert s["n"] == 1
    assert s["total"]["correct"] == 1 and s["total"]["wrong"] == 0
    assert s["by_kind"]["db_only"]["correct"] == 1
