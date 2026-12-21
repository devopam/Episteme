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
    "is_obsolete": "boolean",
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
