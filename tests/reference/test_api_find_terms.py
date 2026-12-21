"""Ontology term search (migration 0024): tables and indexes (pg: episteme_test only).
The functions are tested here when Task 5 adds them."""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.pg

_ONTO_TERM = {
    "element_id": "text",
    "system": "text",
    "label": "text",
    "text": "text",
    "text_norm": "text",
    "text_kind": "text",
    "definition": "text",
    "is_obsolete": "bool",
    "replaced_by": "text",
    "release": "text",
    "source_file": "text",
}
_ONTO_TERM_VEC = {
    "element_id": "text",
    "system": "text",
    "text_kind": "text",
    "text": "text",
    "embedding": "halfvec",
    "model": "text",
    "model_revision": "text",
    "release": "text",
}


def _columns(conn, table):
    with conn.cursor() as cur:
        cur.execute(
            "SELECT column_name, udt_name FROM information_schema.columns "
            "WHERE table_schema = 'episteme' AND table_name = %s",
            (table,),
        )
        return dict(cur.fetchall())


def _indexes(conn, table):
    with conn.cursor() as cur:
        cur.execute(
            "SELECT indexname, indexdef FROM pg_indexes "
            "WHERE schemaname = 'episteme' AND tablename = %s",
            (table,),
        )
        return dict(cur.fetchall())


def test_onto_term_tables_exist(ref_db):
    assert _columns(ref_db, "onto_term") == _ONTO_TERM
    assert _columns(ref_db, "onto_term_vec") == _ONTO_TERM_VEC
    term = _indexes(ref_db, "onto_term")
    assert any("(text_norm)" in d for d in term.values())
    assert any("(system, element_id)" in d for d in term.values())
    vec = _indexes(ref_db, "onto_term_vec")
    assert "USING hnsw" in vec["onto_term_vec_hnsw_idx"]
    assert "halfvec_ip_ops" in vec["onto_term_vec_hnsw_idx"]
    assert any("(system, element_id)" in d for d in vec.values())
    assert any("(model_revision)" in d for d in vec.values())


# ---------------------------------------------------------------------------
# find_terms (migration 0024, part 2): rows built by hand, tiny synthetic vectors.
# ---------------------------------------------------------------------------
_REV = "rev-test"
_COLS = (
    'kind, element_id, system, label, matched_text, "match", score, release, '
    "source_file, licence, note"
)


def _vec(*values: float) -> str:
    """A 768-dimension vector literal: ``values`` first, then zeros."""
    full = list(values) + [0.0] * (768 - len(values))
    return "[" + ",".join(repr(v) for v in full) + "]"


_Q = _vec(1.0)

# (element_id, system, label, text, text_kind, obsolete)
_TERMS = [
    ("MONDO:1", "mondo", "liver disease", "liver disease", "label", False),
    ("MONDO:1", "mondo", "liver disease", "hepatic disease", "synonym", False),
    ("MONDO:2", "mondo", "hepatopathy", "hepatic disease", "synonym", False),
    ("MONDO:3", "mondo", "old liver disease", "old liver disease", "label", True),
    ("HP:1", "hpo", "Hepatomegaly", "Hepatomegaly", "label", False),
    ("GO:1", "go", "liver development", "liver development", "label", False),
    ("R-HSA-1", "reactome", "Liver pathway", "Liver pathway", "label", False),
]
# (descriptor_ui, term, term_kind)
_MESH = [
    ("D008107", "Liver Diseases", "name"),
    ("D008107", "Hepatic Diseases", "entry"),
    ("D006529", "Hepatomegaly", "name"),
]
# (element_id, system, text, vector): inner products with _Q are exact in fp16.
_ONTO_VECS = [
    ("MONDO:1", "mondo", "liver disease", _vec(0.5)),
    ("MONDO:3", "mondo", "old liver disease", _vec(0.875)),
    ("HP:1", "hpo", "Hepatomegaly", _vec(0.25)),
    ("GO:1", "go", "liver development", _vec(0.75)),
]
_MESH_VECS = [("D008107", "Liver Diseases", _vec(0.625)), ("D006529", "Hepatomegaly", _vec(0.125))]


def _norm(text: str) -> str:
    return " ".join("".join(c if c.isalnum() else " " for c in text.lower()).split())


def _seed(conn, *, onto_vecs=_ONTO_VECS, mesh_vecs=_MESH_VECS) -> None:
    with conn.cursor() as cur:
        for el, system, label, text, kind, obs in _TERMS:
            cur.execute(
                "INSERT INTO episteme.onto_term (element_id, system, label, text, text_norm, "
                "text_kind, is_obsolete, release, source_file) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, 'rel-1', %s)",
                (el, system, label, text, _norm(text), kind, obs, f"onto/{system}.owl"),
            )
        for ui, term, kind in _MESH:
            cur.execute(
                "INSERT INTO episteme.mesh_term (descriptor_ui, term, term_norm, term_kind, "
                "is_preferred, mesh_release, source_file) "
                "VALUES (%s, %s, %s, %s, true, '2026', 'mesh/desc2026.gz')",
                (ui, term, _norm(term), kind),
            )
        for el, system, text, vec in onto_vecs:
            cur.execute(
                "INSERT INTO episteme.onto_term_vec (element_id, system, text_kind, text, "
                "embedding, model, model_revision, release) "
                "VALUES (%s, %s, 'label', %s, %s::public.halfvec, 'medcpt', %s, 'rel-1')",
                (el, system, text, vec, _REV),
            )
        for ui, text, vec in mesh_vecs:
            cur.execute(
                "INSERT INTO episteme.mesh_term_vec (descriptor_ui, text_kind, text, embedding, "
                "model, model_revision, mesh_release) "
                "VALUES (%s, 'descriptor', %s, %s::public.halfvec, 'medcpt', %s, '2026')",
                (ui, text, vec, _REV),
            )


def _find(conn, text, vector=None, systems=None, *, internal_limit=None):
    with conn.cursor() as cur:
        if internal_limit is None:
            cur.execute(
                f"SELECT {_COLS} FROM episteme_api.find_terms("
                "%s, %s::public.halfvec, %s, %s::text[])",
                (text, vector, _REV if vector else None, systems),
            )
        else:
            cur.execute(
                f"SELECT {_COLS} FROM episteme_api_internal.find_terms("
                "%s, %s::public.halfvec, %s, %s::text[], %s)",
                (text, vector, _REV if vector else None, systems, internal_limit),
            )
        return cur.fetchall()


def _terms(rows):
    return [r for r in rows if r[0] == "term"]


def _notes(rows):
    return [r[10] for r in rows if r[0] == "note"]


def test_exact_before_vector(ref_db):
    _seed(ref_db)
    rows = _find(ref_db, "Hepatomegaly", _Q)
    terms = _terms(rows)
    assert [(r[1], r[2], r[5]) for r in terms[:2]] == [
        ("D006529", "mesh", "exact"),
        ("HP:1", "hpo", "exact"),
    ]
    assert all(r[6] is None for r in terms[:2])
    vec = [r for r in terms if r[5] == "vector"]
    assert vec and all(r[6] is not None for r in vec)
    # An element found exactly is not repeated by the vector step.
    keys = [(r[2], r[1]) for r in terms]
    assert len(keys) == len(set(keys))
    # The vector rows follow the exact rows, best score first.
    assert [r[5] for r in terms] == ["exact"] * 2 + ["vector"] * len(vec)
    scores = [r[6] for r in vec]
    assert scores == sorted(scores, reverse=True)
    assert [r[1] for r in vec][:3] == ["GO:1", "D008107", "MONDO:1"]
    assert vec[0][6] == pytest.approx(0.75)


def test_null_vector_gives_exact_only(ref_db):
    _seed(ref_db)
    rows = _find(ref_db, "liver development")
    assert [(r[0], r[1], r[5]) for r in rows] == [("term", "GO:1", "exact")]
    assert _find(ref_db, "no such words") == []


def test_shared_exact_synonym_returns_all_with_note(ref_db):
    _seed(ref_db)
    rows = _find(ref_db, "Hepatic disease", None, ["mondo"])
    assert [(r[0], r[1], r[2], r[5]) for r in rows] == [
        ("term", "MONDO:1", "mondo", "exact"),
        ("term", "MONDO:2", "mondo", "exact"),
        ("note", None, None, None),
    ]
    assert rows[0][3] == "liver disease" and rows[1][3] == "hepatopathy"
    assert rows[0][4] == "hepatic disease"
    assert _notes(rows) == ["several elements match exactly: hepatic disease"]
    # Across systems: the MeSH entry term "Hepatic Diseases" is a different text (plural).
    assert not [r for r in _find(ref_db, "Hepatic disease") if r[2] == "mesh"]


def test_obsolete_never_returned(ref_db):
    _seed(ref_db)
    assert _find(ref_db, "old liver disease", None, ["mondo"]) == []
    rows = _find(ref_db, "old liver disease", _Q, ["mondo"])
    assert "MONDO:3" not in [r[1] for r in rows]
    assert [r[1] for r in _terms(rows)] == ["MONDO:1"]


def test_mesh_included(ref_db):
    _seed(ref_db)
    rows = _find(ref_db, "hepatic diseases", None, ["mesh"])
    assert [(r[1], r[2], r[3], r[4], r[5]) for r in rows] == [
        ("D008107", "mesh", "Liver Diseases", "Hepatic Diseases", "exact")
    ]
    assert rows[0][7] == "2026" and rows[0][8] == "mesh/desc2026.gz"
    vec = _find(ref_db, "unrelated", _Q, ["mesh"])
    assert [(r[1], r[3], r[5]) for r in vec] == [
        ("D008107", "Liver Diseases", "vector"),
        ("D006529", "Hepatomegaly", "vector"),
    ]
    assert vec[0][6] == pytest.approx(0.625)


def test_licence_per_system(ref_db):
    _seed(ref_db)
    rows = _find(ref_db, "x", _Q)
    got = {r[2]: r[9] for r in _terms(rows)}
    assert got["go"] == "CC BY (commercial)"
    assert got["mondo"] == "CC BY (commercial)"
    assert got["hpo"] == "unknown (open_metadata)"
    assert got["mesh"] == "public_domain (commercial)"
    exact = _find(ref_db, "Liver pathway", None, ["reactome"])
    assert exact[0][9] == "CC0 (commercial)"


def test_refusals_and_systems(ref_db):
    _seed(ref_db)
    rows = _find(ref_db, "liver development", _Q, ["go", "nonsense"])
    assert _notes(rows) == ["unknown system: nonsense"]
    with ref_db.cursor() as cur:
        cur.execute(
            "SELECT note FROM episteme_api.find_terms(%s, %s::public.halfvec, %s, %s::text[]) "
            "WHERE kind = 'note'",
            ("x", _Q, "other-rev", ["go"]),
        )
        assert cur.fetchall() == [
            (
                "model revision other-rev does not match the stored vectors of onto_term_vec "
                f"({_REV})",
            )
        ]


def test_limit_and_truncation(ref_db):
    _seed(ref_db)
    rows = _find(ref_db, "x", _Q, None, internal_limit=2)
    assert [r[1] for r in _terms(rows)] == ["GO:1", "D008107"]
    # Exact rows count toward the limit and come first.
    rows = _find(ref_db, "Hepatomegaly", _Q, None, internal_limit=3)
    assert [(r[1], r[5]) for r in _terms(rows)] == [
        ("D006529", "exact"),
        ("HP:1", "exact"),
        ("GO:1", "vector"),
    ]
    with ref_db.cursor() as cur:
        cur.execute(
            "UPDATE episteme_api_internal.result_limit SET default_limit = 2 WHERE family = 'terms'"
        )
    rows = _find(ref_db, "x", _Q)
    assert len(_terms(rows)) == 2 and _notes(rows) == ["truncated: 2 of more than 2"]
    with ref_db.cursor() as cur:
        cur.execute(
            "SELECT count(*) FROM episteme_api.find_terms(%s, %s::public.halfvec, %s, NULL, 1) "
            "WHERE kind = 'term'",
            ("x", _Q, _REV),
        )
        assert cur.fetchone() == (1,)


def test_limit_seed_matches_config(ref_db):
    from episteme import config

    with ref_db.cursor() as cur:
        cur.execute(
            "SELECT default_limit, max_limit FROM episteme_api_internal.result_limit "
            "WHERE family = 'terms'"
        )
        assert cur.fetchone() == config.API_RESULT_LIMITS["terms"] == (10, 50)


def test_cross_system_same_label_gives_no_note(ref_db):
    # Hepatomegaly is a MeSH name and an HPO label: a normal cross-mapping, no note.
    _seed(ref_db)
    rows = _find(ref_db, "Hepatomegaly", None)
    assert [(r[1], r[2]) for r in _terms(rows)] == [("D006529", "mesh"), ("HP:1", "hpo")]
    assert _notes(rows) == []


def test_stale_vectors_are_skipped_per_system_with_a_note(ref_db):
    _seed(ref_db)
    with ref_db.cursor() as cur:
        cur.execute("UPDATE episteme.onto_term_vec SET release = 'rel-0' WHERE system = 'go'")
        cur.execute("UPDATE episteme.mesh_term_vec SET mesh_release = '2025'")
    rows = _find(ref_db, "x", _Q)
    assert sorted(_notes(rows)) == [
        "vectors of go are from rel-0, terms are from rel-1; run the ontology embed",
        "vocabulary vectors are from MeSH 2025, terms are from MeSH 2026; run mesh embed",
    ]
    # The systems with current vectors are still searched.
    assert [r[1] for r in _terms(rows)] == ["MONDO:1", "HP:1"]


def test_vector_of_a_removed_element_never_returns(ref_db):
    _seed(ref_db)
    with ref_db.cursor() as cur:
        # MONDO:1 is gone from the terms of the same release; its vector stays.
        cur.execute("DELETE FROM episteme.onto_term WHERE element_id = 'MONDO:1'")
    rows = _find(ref_db, "x", _Q, ["mondo", "go"])
    assert [r[1] for r in _terms(rows)] == ["GO:1"]


def test_narrow_system_filter_still_finds_vectors(ref_db):
    # 60 mondo vectors are closer to the query than the one reactome vector; ef_search is
    # small. Without the iterative scan the reactome filter could return nothing. (On a
    # table this small the planner may not use the index: the test pins the result only.)
    extra = [(f"MONDO:X{i}", "mondo", f"x{i}", _vec(0.9)) for i in range(60)]
    _seed(
        ref_db, onto_vecs=[*_ONTO_VECS, *extra, ("R-HSA-1", "reactome", "Liver pathway", _vec(0.1))]
    )
    with ref_db.cursor() as cur:
        cur.execute(
            "UPDATE episteme_api_internal.result_limit SET default_limit = 10, max_limit = 10 "
            "WHERE family = 'suggest_ef_search'"
        )
    rows = _find(ref_db, "x", _Q, ["reactome"])
    assert [(r[1], r[2], r[5]) for r in _terms(rows)] == [("R-HSA-1", "reactome", "vector")]


def test_public_limit_zero_returns_nothing(ref_db):
    _seed(ref_db)
    with ref_db.cursor() as cur:
        cur.execute(
            "SELECT count(*) FROM episteme_api.find_terms(%s, %s::public.halfvec, %s, NULL, 0)",
            ("x", _Q, _REV),
        )
        assert cur.fetchone() == (0,)
