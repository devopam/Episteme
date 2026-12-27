"""QuestionService.find_terms over a fake DB and a fake encoder (no database, no model):
the exact path, the conclusive rule for vector rows, the gap note and the system check."""

from __future__ import annotations

import dataclasses
import math

import pytest

from episteme import config
from episteme.reference import question_mcp as qm

REV = "rev-doc"


def _row(element_id, system="hpo", match="vector", score=0.9, label=None, text=None):
    # The fake encoder reads "cos=<c>" as a vector with cosine c to the query vector, so the
    # score a test wants after the re-score is the text of the row.
    if text is None:
        text = "t" if score is None else f"cos={score}"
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
    """``find_terms(text, vector, revision, systems, limit)``: ``exact`` rows for a call with
    no vector, ``vector_rows`` for a call with one."""

    def __init__(self, exact=(), vector_rows=()):
        self.exact = list(exact)
        self.vector_rows = list(vector_rows)
        self.calls: list[tuple] = []
        self.limits: list[int | None] = []

    def find_terms(self, text, vector, model_revision, systems, limit=None):
        self.calls.append((text, vector, model_revision, systems))
        self.limits.append(limit)
        return list(self.exact if vector is None else self.vector_rows)


class FakeEncoder:
    """Query vector (1, 0). "cos=<c>" gives (c, sqrt(1 - c^2)): cosine c to the query.
    "label ..." texts are orthogonal to the query. ``vectors`` sets a text by hand."""

    def __init__(self, vectors=None):
        self.encoded: list[list[str]] = []
        self.vectors = vectors or {}

    def _vec(self, text):
        if text in self.vectors:
            return self.vectors[text]
        if text.startswith("cos="):
            c = float(text[4:])
            return [c, math.sqrt(1 - c * c)]
        if text.startswith("label "):
            return [0.0, 1.0]
        return [1.0, 0.0]

    def encode_queries(self, texts):
        self.encoded.append(list(texts))
        return [self._vec(t) for t in texts]


def _service(db, *, min_score=0.0, min_margin=0.0, vectors=None, candidates=50, keep=10):
    enc = FakeEncoder(vectors)
    settings = dataclasses.replace(
        config.get_settings(),
        find_terms_min_score=min_score,
        find_terms_min_margin=min_margin,
        find_terms_candidates=candidates,
        find_terms_keep=keep,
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
    db = FakeDB(vector_rows=[_row("HP:1", score=0.8), _row("HP:1", score=0.7)])
    svc, enc = _service(db, min_score=0.5, min_margin=0.3)
    out = svc.find_terms("pyrexia")
    assert out["conclusive"] is True and len(out["terms"]) == 2
    assert [t["n"] for t in out["terms"]] == [1, 2]
    assert enc.encoded[0] == ["pyrexia"]
    assert db.calls[1][1] == "[1.0,0.0]" and db.calls[1][2] == REV


def test_low_score_not_conclusive_gives_gap_note():
    db = FakeDB(vector_rows=[_row("HP:1", score=0.4), _row("HP:2", score=0.1)])
    svc, _ = _service(db, min_score=0.5)
    out = svc.find_terms("pyrexia", ["hpo", "mesh"])
    assert out["conclusive"] is False and out["terms"] == []
    # Systems are listed in the fixed order, not the order given.
    assert 'no conclusive match: "pyrexia" in mesh, hpo' in out["notes"]


def test_close_second_returns_close_candidates():
    # Best 0.9 is at least min_score; the margin 0.05 is under 0.1: both are candidates.
    db = FakeDB(vector_rows=[_row("HP:1", score=0.9), _row("HP:2", score=0.85)])
    svc, _ = _service(db, min_score=0.5, min_margin=0.1)
    out = svc.find_terms("pyrexia")
    assert out["conclusive"] is False
    assert [t["element_id"] for t in out["terms"]] == ["HP:1", "HP:2"]
    assert [t["n"] for t in out["terms"]] == [1, 2]
    assert 'close matches: "pyrexia" in mesh, mondo, hpo, go, reactome' in out["notes"][-1]
    assert out["notes"][-1].endswith("; choose by the label or say that none fits")
    assert not any(n.startswith("no conclusive match") for n in out["notes"])


def test_close_twins_import_export():
    db = FakeDB(
        vector_rows=[
            _row("HP:10", score=0.980, label="label import"),
            _row("HP:11", score=0.980, label="label export"),
            _row("HP:12", score=0.90, label="label other"),
            _row("GO:1", system="go", score=0.99, label="label other system"),
        ]
    )
    # GO:1 is the best element; its own system has no other element, so it is conclusive.
    svc, _ = _service(db, min_score=0.95, min_margin=0.03)
    assert svc.find_terms("trade")["conclusive"] is True
    db = FakeDB(
        vector_rows=[
            _row("HP:10", score=0.995, label="label import"),
            _row("HP:11", score=0.995, label="label export"),
            _row("HP:12", score=0.90, label="label other"),
            _row("GO:1", system="go", score=0.97, label="label other system"),
        ]
    )
    svc, _ = _service(db, min_score=0.95, min_margin=0.03)
    out = svc.find_terms("trade", ["hpo", "go"])
    assert out["conclusive"] is False
    # Candidates of the best element's system with a score at least min_score.
    assert [t["label"] for t in out["terms"]] == ["label import", "label export"]
    assert out["notes"][-1] == (
        'close matches: "trade" in hpo, go; choose by the label or say that none fits'
    )


def test_close_candidates_keep_limit_and_one_row_per_element():
    rows = [_row(f"HP:{i}", score=0.97) for i in range(5)] + [_row("HP:0", score=0.96)]
    svc, _ = _service(FakeDB(vector_rows=rows), min_score=0.95, min_margin=0.03, keep=3)
    out = svc.find_terms("x")
    assert out["conclusive"] is False
    assert [t["element_id"] for t in out["terms"]] == ["HP:0", "HP:1", "HP:2"]


def test_weak_best_score_gives_no_terms_and_no_conclusive_match():
    db = FakeDB(vector_rows=[_row("HP:1", score=0.935), _row("HP:2", score=0.935)])
    svc, _ = _service(db, min_score=0.95, min_margin=0.03)
    out = svc.find_terms("x")
    assert out["conclusive"] is False and out["terms"] == []
    assert out["notes"][-1].startswith("no conclusive match:")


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
    assert s.find_terms_min_score == 0.95 and s.find_terms_min_margin == 0.03
    assert s.find_terms_min_score == config.DEFAULT_FIND_TERMS_MIN_SCORE
    assert s.find_terms_min_margin == config.DEFAULT_FIND_TERMS_MIN_MARGIN
    monkeypatch.setenv("EPISTEME_FIND_TERMS_MIN_SCORE", "0.7")
    monkeypatch.setenv("EPISTEME_FIND_TERMS_MIN_MARGIN", "0.05")
    config.get_settings.cache_clear()
    try:
        s = config.get_settings()
        assert s.find_terms_min_score == 0.7 and s.find_terms_min_margin == 0.05
    finally:
        monkeypatch.undo()
        config.get_settings.cache_clear()


# -- runner-up per system (final review I1, controller ruling R12) ---------------------------
def test_cross_system_near_tie_is_conclusive():
    # The same concept in two vocabularies is a normal mapping, not a near tie.
    db = FakeDB(
        vector_rows=[_row("HP:1", system="hpo", score=0.75), _row("D1", system="mesh", score=0.75)]
    )
    svc, _ = _service(db, min_score=0.5, min_margin=0.25)
    assert svc.find_terms("x")["conclusive"] is True


def test_same_system_near_tie_is_not_conclusive():
    db = FakeDB(
        vector_rows=[
            _row("HP:1", system="hpo", score=0.75),
            _row("HP:2", system="hpo", score=0.625),
            _row("D1", system="mesh", score=0.25),
        ]
    )
    svc, _ = _service(db, min_score=0.5, min_margin=0.25)
    assert svc.find_terms("x")["conclusive"] is False


def test_threshold_edges_are_inclusive():
    rows = [_row("HP:1", system="hpo", score=0.75), _row("HP:2", system="hpo", score=0.5)]
    # score == min_score and margin == min_margin: conclusive (>=)
    assert qm.terms_conclusive(rows, 0.75, 0.25) is True
    assert qm.terms_conclusive(rows, 0.875, 0.25) is False
    assert qm.terms_conclusive(rows, 0.75, 0.375) is False


def test_vector_lead_is_the_shared_rule():
    rows = [
        _row("HP:1", system="hpo", score=0.75),
        _row("HP:1", system="hpo", score=0.7),
        _row("HP:2", system="hpo", score=0.5),
        _row("D1", system="mesh", score=0.74),
    ]
    assert qm.vector_lead(rows) == (0.75, 0.25)
    only = [_row("HP:1", score=0.75), _row("D1", system="mesh", score=0.5)]
    assert qm.vector_lead(only) == (0.75, None)
    assert qm.vector_lead([_row("HP:1", match="exact")]) is None


# -- empty text (final review minor) ---------------------------------------------------------
@pytest.mark.parametrize("text", ["", "   ", "\t\n"])
@pytest.mark.parametrize("method", ["find_terms", "find_terms_raw"])
def test_empty_text_refused_without_db_call(text, method):
    db = FakeDB()
    svc, enc = _service(db)
    with pytest.raises(ValueError, match="text"):
        getattr(svc, method)(text)
    assert db.calls == [] and enc.encoded == []


# -- re-score of the vector candidates with the query encoder (task 13, ruling R15) ----------
def _vec(c):
    return [c, math.sqrt(1 - c * c)]


def test_vector_terms_rescored_by_cosine_reorders():
    # DB order A, B (inner product); cosine order B, A.
    db = FakeDB(
        vector_rows=[
            _row("HP:A", score=70.0, label="la", text="ta"),
            _row("HP:B", score=60.0, label="lb", text="tb"),
        ]
    )
    svc, _ = _service(
        db, vectors={"la": _vec(0.5), "ta": _vec(0.4), "lb": _vec(0.9), "tb": _vec(0.8)}
    )
    terms, _notes = svc.find_terms_raw("x")
    assert [t["element_id"] for t in terms] == ["HP:B", "HP:A"]
    assert terms[0]["score"] == pytest.approx(0.9) and terms[1]["score"] == pytest.approx(0.5)


def test_rescore_uses_better_of_label_and_matched_text():
    db = FakeDB(
        vector_rows=[
            _row("HP:A", label="la", text="ta"),
            _row("HP:B", label="lb", text="tb"),
        ]
    )
    svc, _ = _service(
        db, vectors={"la": _vec(0.3), "ta": _vec(0.7), "lb": _vec(0.6), "tb": _vec(0.2)}
    )
    terms, _ = svc.find_terms_raw("x")
    by_id = {t["element_id"]: t["score"] for t in terms}
    assert by_id["HP:A"] == pytest.approx(0.7) and by_id["HP:B"] == pytest.approx(0.6)


def test_rescore_skips_a_missing_text():
    db = FakeDB(vector_rows=[_row("HP:A", label="la", text="ta")])
    db.vector_rows[0]["matched_text"] = None
    svc, enc = _service(db, vectors={"la": _vec(0.6)})
    terms, _ = svc.find_terms_raw("x")
    assert terms[0]["score"] == pytest.approx(0.6)
    assert enc.encoded[1] == ["la"]


def test_ties_sort_by_system_then_element_id():
    db = FakeDB(
        vector_rows=[
            _row("HP:2", system="hpo", text="cos=0.5"),
            _row("D9", system="mesh", text="cos=0.5"),
            _row("HP:1", system="hpo", text="cos=0.5"),
        ]
    )
    svc, _ = _service(db)
    terms, _ = svc.find_terms_raw("x")
    assert [t["element_id"] for t in terms] == ["HP:1", "HP:2", "D9"]


def test_candidates_limit_passed_to_db():
    db = FakeDB(vector_rows=[_row("HP:1")], exact=[_note("n")])
    svc, _ = _service(db, candidates=37)
    svc.find_terms_raw("x")
    assert db.limits[1] == 37


def test_raw_returns_all_candidates_find_terms_keeps_first_n():
    rows = [_row(f"HP:{i}", text=f"cos=0.{i}") for i in range(1, 6)]
    db = FakeDB(vector_rows=rows)
    svc, _ = _service(db, keep=2)
    terms, _ = svc.find_terms_raw("x")
    assert [t["element_id"] for t in terms] == ["HP:5", "HP:4", "HP:3", "HP:2", "HP:1"]
    out = svc.find_terms("x")
    assert [t["element_id"] for t in out["terms"]] == ["HP:5", "HP:4"]


def test_conclusive_rule_sees_same_system_competitor_beyond_keep():
    rows = [
        _row("HP:A", system="hpo", text="cos=0.97"),
        _row("D1", system="mesh", text="cos=0.968"),
        _row("HP:B", system="hpo", text="cos=0.96"),
    ]
    for keep in (2, 10):
        svc, _ = _service(FakeDB(vector_rows=rows), min_score=0.95, min_margin=0.03, keep=keep)
        out = svc.find_terms("x")
        # Not conclusive on the margin; the close twins are the hpo elements only.
        assert out["conclusive"] is False
        assert [t["element_id"] for t in out["terms"]] == ["HP:A", "HP:B"]
        assert out["notes"][-1].startswith("close matches:")


def test_exact_match_skips_encoder_and_rescore():
    db = FakeDB(exact=[_row("HP:1", match="exact")], vector_rows=[_row("HP:2")])
    svc, enc = _service(db)
    terms, _ = svc.find_terms_raw("fever")
    assert [t["element_id"] for t in terms] == ["HP:1"] and terms[0]["score"] is None
    assert enc.encoded == [] and len(db.calls) == 1


def test_texts_encoded_in_one_call_deduplicated():
    db = FakeDB(
        vector_rows=[
            _row("HP:1", label="same", text="cos=0.5"),
            _row("HP:2", label="same", text="cos=0.6"),
            _row("HP:3", label="other", text="cos=0.5"),
        ]
    )
    svc, enc = _service(db)
    svc.find_terms_raw("x")
    assert len(enc.encoded) == 2
    assert enc.encoded[0] == ["x"]
    assert sorted(enc.encoded[1]) == ["cos=0.5", "cos=0.6", "other", "same"]


def test_no_vector_rows_no_text_encode():
    db = FakeDB(vector_rows=[_note("vectors of hpo are from a")])
    svc, enc = _service(db)
    terms, notes = svc.find_terms_raw("x")
    assert terms == [] and notes == ["vectors of hpo are from a"]
    assert enc.encoded == [["x"]]


def test_mesh_vector_rows_rescored():
    db = FakeDB(
        vector_rows=[
            _row("D1", system="mesh", score=70.0, text="cos=0.4"),
            _row("D2", system="mesh", score=60.0, text="cos=0.9"),
        ]
    )
    svc, _ = _service(db)
    terms, _ = svc.find_terms_raw("x")
    assert [t["element_id"] for t in terms] == ["D2", "D1"]
    assert terms[0]["score"] == pytest.approx(0.9)


def test_conclusive_rule_reads_the_cosine_scores():
    db = FakeDB(
        vector_rows=[_row("HP:1", score=70.0, text="cos=0.95"), _row("HP:2", text="cos=0.5")]
    )
    svc, _ = _service(db, min_score=0.93, min_margin=0.02)
    assert svc.find_terms("x")["conclusive"] is True


def test_settings_candidates_and_keep(monkeypatch):
    s = config.get_settings()
    assert s.find_terms_candidates == config.DEFAULT_FIND_TERMS_CANDIDATES == 50
    assert s.find_terms_keep == config.DEFAULT_FIND_TERMS_KEEP == 10
    for k, v in (
        ("EPISTEME_FIND_TERMS_CANDIDATES", "0"),
        ("EPISTEME_FIND_TERMS_CANDIDATES", "51"),
        ("EPISTEME_FIND_TERMS_KEEP", "0"),
    ):
        monkeypatch.setenv(k, v)
        config.get_settings.cache_clear()
        try:
            with pytest.raises(config.ConfigError):
                config.get_settings()
        finally:
            monkeypatch.delenv(k)
            config.get_settings.cache_clear()


def test_settings_keep_above_candidates_refused(monkeypatch):
    monkeypatch.setenv("EPISTEME_FIND_TERMS_CANDIDATES", "5")
    monkeypatch.setenv("EPISTEME_FIND_TERMS_KEEP", "6")
    config.get_settings.cache_clear()
    try:
        with pytest.raises(config.ConfigError):
            config.get_settings()
        monkeypatch.setenv("EPISTEME_FIND_TERMS_KEEP", "5")
        config.get_settings.cache_clear()
        s = config.get_settings()
        assert s.find_terms_candidates == 5 and s.find_terms_keep == 5
    finally:
        monkeypatch.undo()
        config.get_settings.cache_clear()
