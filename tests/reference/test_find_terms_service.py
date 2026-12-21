"""QuestionService.find_terms over a fake DB and a fake encoder (no database, no model):
the exact path, the conclusive rule for vector rows, the gap note and the system check."""

from __future__ import annotations

import dataclasses

import pytest

from episteme import config
from episteme.reference import question_mcp as qm

REV = "rev-doc"


def _row(element_id, system="hpo", match="vector", score=0.9, label=None, text="t"):
    return {
        "kind": "term",
        "element_id": element_id,
        "system": system,
        "label": label or f"label {element_id}",
        "matched_text": text,
        "match": match,
        "score": None if match == "exact" else score,
        "release": "2026-01",
        "source_file": f"{system}/x.obo",
        "licence": "CC BY (commercial)",
        "note": None,
    }


def _note(text):
    return {
        "kind": "note",
        "element_id": None,
        "system": None,
        "label": None,
        "matched_text": None,
        "match": None,
        "score": None,
        "release": None,
        "source_file": None,
        "licence": None,
        "note": text,
    }


class FakeDB:
    """``find_terms(text, vector, revision, systems)``: ``exact`` rows for a call with no
    vector, ``vector_rows`` for a call with one."""

    def __init__(self, exact=(), vector_rows=()):
        self.exact = list(exact)
        self.vector_rows = list(vector_rows)
        self.calls: list[tuple] = []

    def find_terms(self, text, vector, model_revision, systems):
        self.calls.append((text, vector, model_revision, systems))
        return list(self.exact if vector is None else self.vector_rows)


class FakeEncoder:
    def __init__(self):
        self.encoded: list[list[str]] = []

    def encode_queries(self, texts):
        self.encoded.append(list(texts))
        return [[0.25, 0.5]]


def _service(db, *, min_score=0.0, min_margin=0.0):
    enc = FakeEncoder()
    settings = dataclasses.replace(
        config.get_settings(), find_terms_min_score=min_score, find_terms_min_margin=min_margin
    )
    svc = qm.QuestionService(
        db,
        None,
        encoder_factory=lambda: enc,
        model_revision=lambda: REV,
        settings=lambda: settings,
    )
    return svc, enc


def test_exact_is_conclusive():
    db = FakeDB(exact=[_row("HP:1", match="exact"), _note("several elements match exactly: x")])
    svc, enc = _service(db, min_score=0.99, min_margin=0.5)
    out = svc.find_terms("fever")
    assert out["conclusive"] is True
    assert [t["element_id"] for t in out["terms"]] == ["HP:1"]
    assert out["terms"][0]["n"] == 1 and out["terms"][0]["score"] is None
    assert set(out["terms"][0]) == {
        "element_id",
        "system",
        "label",
        "matched_text",
        "match",
        "score",
        "release",
        "source_file",
        "licence",
        "n",
    }
    assert out["notes"] == ["several elements match exactly: x"]
    assert enc.encoded == []  # no encoder call, no vector call
    assert len(db.calls) == 1 and db.calls[0][1] is None and db.calls[0][2] == REV


def test_vector_rows_conclusive_with_one_element():
    db = FakeDB(vector_rows=[_row("HP:1", score=0.8), _row("HP:1", score=0.7, text="syn")])
    svc, enc = _service(db, min_score=0.5, min_margin=0.3)
    out = svc.find_terms("pyrexia")
    assert out["conclusive"] is True and len(out["terms"]) == 2
    assert [t["n"] for t in out["terms"]] == [1, 2]
    assert enc.encoded == [["pyrexia"]]
    assert db.calls[1][1] == "[0.25,0.5]" and db.calls[1][2] == REV


def test_low_score_not_conclusive_gives_gap_note():
    db = FakeDB(vector_rows=[_row("HP:1", score=0.4), _row("HP:2", score=0.1)])
    svc, _ = _service(db, min_score=0.5)
    out = svc.find_terms("pyrexia", ["hpo", "mesh"])
    assert out["conclusive"] is False and out["terms"] == []
    # Systems are listed in the fixed order, not the order given.
    assert 'no conclusive match: "pyrexia" in mesh, hpo' in out["notes"]


def test_close_second_not_conclusive():
    db = FakeDB(vector_rows=[_row("HP:1", score=0.9), _row("HP:2", score=0.85)])
    svc, _ = _service(db, min_score=0.5, min_margin=0.1)
    out = svc.find_terms("pyrexia")
    assert out["conclusive"] is False and out["terms"] == []
    assert 'no conclusive match: "pyrexia" in mesh, mondo, hpo, go, reactome' in out["notes"]


def test_margin_is_against_another_element_not_the_same_one():
    db = FakeDB(
        vector_rows=[_row("HP:1", score=0.9), _row("HP:1", score=0.89), _row("HP:2", score=0.5)]
    )
    svc, _ = _service(db, min_score=0.5, min_margin=0.3)
    assert svc.find_terms("x")["conclusive"] is True


def test_no_rows_not_conclusive_keeps_sql_notes():
    db = FakeDB(
        vector_rows=[_note("vectors of hpo are from a, terms are from b; run the ontology embed")]
    )
    svc, _ = _service(db)
    out = svc.find_terms("x", ["hpo"])
    assert out["conclusive"] is False and out["terms"] == []
    assert out["notes"][0].startswith("vectors of hpo")
    assert out["notes"][-1] == 'no conclusive match: "x" in hpo'


def test_sql_notes_are_not_repeated():
    note = _note("truncated: 10 of more than 10")
    db = FakeDB(exact=[note], vector_rows=[note, _row("HP:1")])
    svc, _ = _service(db)
    out = svc.find_terms("x")
    assert out["notes"] == ["truncated: 10 of more than 10"]


def test_systems_passed_to_the_database():
    db = FakeDB(exact=[_row("GO:1", system="go", match="exact")])
    svc, _ = _service(db)
    svc.find_terms("x", ["go"])
    assert db.calls[0][3] == ["go"]
    svc.find_terms("x")
    assert db.calls[1][3] is None


@pytest.mark.parametrize("systems", [[], ["omim"], ["mesh", "omim"], "mesh"])
def test_unknown_system_refused_without_db_call(systems):
    db = FakeDB()
    svc, enc = _service(db)
    with pytest.raises(ValueError, match="systems must be some of mesh, mondo, hpo, go, reactome"):
        svc.find_terms("x", systems)
    assert db.calls == [] and enc.encoded == []


def test_settings_defaults_and_env(monkeypatch):
    s = config.get_settings()
    assert s.find_terms_min_score == 0.0 and s.find_terms_min_margin == 0.0
    monkeypatch.setenv("EPISTEME_FIND_TERMS_MIN_SCORE", "0.7")
    monkeypatch.setenv("EPISTEME_FIND_TERMS_MIN_MARGIN", "0.05")
    config.get_settings.cache_clear()
    try:
        s = config.get_settings()
        assert s.find_terms_min_score == 0.7 and s.find_terms_min_margin == 0.05
    finally:
        monkeypatch.undo()
        config.get_settings.cache_clear()
