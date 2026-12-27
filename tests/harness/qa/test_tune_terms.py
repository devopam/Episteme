"""tune-terms: the threshold search (pure) and the CLI with a fake service."""

from __future__ import annotations

import io
import json

from episteme.harness.qa import tune_terms
from episteme.harness.qa.tune_terms import best_thresholds, outcome, tune_rows


def _t(eid, score, match="vector"):
    return {"element_id": eid, "score": score, "match": match}


def _row(kind, expected, terms, id_="x"):
    return {"id": id_, "kind": kind, "expected": expected, "terms": terms}


def test_best_thresholds_picks_max_right():
    rows = [
        _row("db_only", ["A"], [_t("A", 0.9), _t("B", 0.5)], "r1"),
        _row("both", ["C"], [_t("C", 0.8), _t("D", 0.7)], "r2"),
        _row("no_answer_db", [], [_t("E", 0.6), _t("F", 0.1)], "r3"),
    ]
    score, margin = best_thresholds(rows)
    outs = [outcome(r, score, margin) for r in rows]
    assert all(o["right"] for o in outs)
    assert 0.6 < score <= 0.8


def test_best_thresholds_prefers_fewer_wrong_over_more_right():
    # Low thresholds: 3 right, 1 wrong (the no-answer entry at 0.85 is conclusive). A
    # min_score above 0.85 rejects it, but the 0.8 and 0.5 entries are missed: 2 right
    # (the 0.9 entry and the rejection), 0 wrong. R15 picks that pair.
    rows = [
        _row("db_only", ["A"], [_t("A", 0.9)], "r1"),
        _row("db_only", ["B"], [_t("B", 0.8)], "r2"),
        _row("db_only", ["C"], [_t("C", 0.5)], "r3"),
        _row("no_answer_db", [], [_t("E", 0.85)], "r4"),
    ]
    ranked = tune_terms.ranked_pairs(rows)
    assert (3, 1, 0.0, 0.0) in [(r, w, s, m) for r, w, s, m in ranked]
    right, wrong, score, margin = ranked[0]
    assert (right, wrong) == (2, 0) and score > 0.85
    assert best_thresholds(rows) == (score, margin)


def test_wrong_top_element_counts_as_wrong():
    row = _row("db_only", ["A"], [_t("B", 0.9), _t("A", 0.1)])
    o = outcome(row, 0.0, 0.0)
    assert o["wrong"] and not o["right"]
    assert not outcome(row, 0.95, 0.0)["wrong"]  # not conclusive: a miss, not wrong


def test_best_thresholds_tie_goes_to_higher_min_score():
    # one db_only entry: every pair with score <= 0.9 and margin <= 0.4 is right
    rows = [_row("db_only", ["A"], [_t("A", 0.9), _t("B", 0.5)])]
    score, margin = best_thresholds(rows)
    assert score == 0.9
    assert margin == 0.4  # then the higher min_margin


def test_exact_match_is_conclusive_at_any_threshold():
    rows = [_row("db_only", ["A"], [_t("A", None, "exact")])]
    assert outcome(rows[0], 0.99, 0.99)["right"]
    wrong_first = _row("db_only", ["A"], [_t("B", None, "exact"), _t("A", None, "exact")])
    assert not outcome(wrong_first, 0.0, 0.0)["right"]


def test_no_terms_not_conclusive():
    assert outcome(_row("no_answer_db", [], []), 0.0, 0.0)["right"]
    assert not outcome(_row("db_only", ["A"], []), 0.0, 0.0)["right"]


def test_empty_rows():
    assert best_thresholds([]) == (0.0, 0.0)


class _Service:
    def find_terms_raw(self, text, systems=None):
        return [_t("A", 0.9), _t("B", 0.2)], []


def test_tune_rows_skips_entries_without_find_text():
    entries = [
        {
            "id": "a",
            "kind": "db_only",
            "tune": True,
            "expected_elements": ["A"],
            "find_text": "t",
            "find_systems": ["hpo"],
        },
        {"id": "b", "kind": "db_only", "tune": True, "expected_elements": ["A"]},
        {"id": "c", "kind": "db_only", "tune": False, "expected_elements": ["A"], "find_text": "t"},
        {"id": "d", "kind": "model_only", "tune": True, "find_text": "t"},
    ]
    err = io.StringIO()
    rows = tune_rows(entries, _Service(), err)
    assert [r["id"] for r in rows] == ["a"]
    assert "b" in err.getvalue()


def test_main_prints_chosen_pair(tmp_path):
    path = tmp_path / "set.json"
    path.write_text(
        json.dumps(
            [
                {
                    "id": "a",
                    "kind": "db_only",
                    "tune": True,
                    "expected_elements": ["A"],
                    "find_text": "t",
                    "find_systems": ["hpo"],
                },
                {
                    "id": "n",
                    "kind": "no_answer_db",
                    "tune": True,
                    "expect_gap": "g",
                    "find_text": "u",
                    "find_systems": ["hpo"],
                },
            ]
        ),
        encoding="utf-8",
    )

    class Svc:
        def find_terms_raw(self, text, systems=None):
            return (
                [_t("A", 0.9), _t("B", 0.2)] if text == "t" else [_t("Z", 0.4), _t("Y", 0.38)]
            ), []

    out, err = io.StringIO(), io.StringIO()
    code = tune_terms.run(path, Svc(), out=out, err=err)
    text = out.getvalue()
    assert code == 0
    assert "chosen: find_terms_min_score=" in text
    assert "R15" in text and "right=2 wrong=0" in text
    assert "a: right" in text and "n: right" in text


def _ts(eid, score, system):
    return {"element_id": eid, "score": score, "match": "vector", "system": system}


def test_grid_margin_is_against_the_same_system():
    # The mesh element at 0.75 is another system: the margin is 0.875 - 0.5 in hpo.
    rows = [
        _row(
            "db_only",
            ["HP:1"],
            [_ts("HP:1", 0.875, "hpo"), _ts("D1", 0.75, "mesh"), _ts("HP:2", 0.5, "hpo")],
        )
    ]
    _scores, margins = tune_terms._grid(rows)
    assert margins == [0.0, 0.375]


def test_outcome_cross_system_near_tie_is_right():
    row = _row("db_only", ["HP:1"], [_ts("HP:1", 0.75, "hpo"), _ts("D1", 0.75, "mesh")])
    assert outcome(row, 0.5, 0.25)["right"]
    same = _row("db_only", ["HP:1"], [_ts("HP:1", 0.75, "hpo"), _ts("HP:2", 0.625, "hpo")])
    assert not outcome(same, 0.5, 0.25)["conclusive"]


def test_conclusive_top_in_fallback_counts_right():
    row = {
        "id": "f",
        "kind": "db_only",
        "expected": ["S"],
        "fallback": ["B"],
        "terms": [_t("B", 0.99), _t("C", 0.2)],
    }
    assert outcome(row, 0.9, 0.1)["right"] is True
    other = {**row, "fallback": []}
    assert outcome(other, 0.9, 0.1)["wrong"] is True


def test_tune_rows_carry_fallback():
    entries = [
        {
            "id": "a",
            "kind": "db_only",
            "tune": True,
            "expected_elements": ["A"],
            "fallback_elements": ["B"],
            "find_text": "t",
        }
    ]
    rows = tune_rows(entries, _Service(), io.StringIO())
    assert rows[0]["fallback"] == ["B"]
