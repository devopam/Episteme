"""QA tools against episteme_test as a throwaway member of episteme_api_reader (pg).

Reuses the reference fixtures: ``ref_schema``/``ref_db`` (tests/reference/conftest.py) and
``fts``/``api`` with its seed (tests/reference/test_api_roles.py), so the schema, grants
and rows are the ones the role tests check. ``api`` skips without TEST_PG_DSN or a
superuser.
"""

from __future__ import annotations

import dataclasses
from datetime import date

import pytest
from psycopg.conninfo import make_conninfo

import episteme.config as cfg
from episteme.harness.qa.evidence import EvidenceStore
from episteme.harness.qa.tools import PublicReader, QATools
from episteme.reference import _api
from episteme.reference.question_mcp import ReaderDB
from reference.conftest import ref_db, ref_schema  # noqa: F401  (pg fixtures)
from reference.test_api_roles import _dsn_parts, api, fts  # noqa: F401  (pg fixtures)

# One call per public function the QA tools use, on the rows test_api_roles seeds.
_ARGS: dict[str, tuple] = {
    "resolve_entity": ("metformin",),
    "approval_status": (1,),
    "safety_actions": (1, date(2024, 1, 1), date(2024, 12, 31)),
    "current_label": (2,),
    "label_section_text": ("dailymed:set1", "34084-4"),
    "trials": (1,),
    "faers_counts": (1, date(2025, 1, 1), date(2025, 3, 31)),
    "literature_by_mesh": (1, "", None, None),
    "search_terms": (["D008107"], ["dailymed"]),
    "label_changes": (1, date(2026, 1, 1), date(2026, 6, 30)),
}
_ARTICLE_ROWS = {"literature_by_mesh", "search_terms"}


def _reader_db(api) -> ReaderDB:  # noqa: F811
    parts = _dsn_parts()
    parts.update(user=api.role, password=api.password)
    return ReaderDB(make_conninfo(**parts))


@pytest.mark.pg
def test_call_public_returns_rows_as_the_reader(api):  # noqa: F811
    assert set(_ARGS) == _api.PUBLIC_FUNCTIONS
    db = _reader_db(api)
    try:
        for name, args in _ARGS.items():
            rows = PublicReader(db).call(name, *args)
            assert rows, name
            assert all(isinstance(r, tuple) for r in rows), name
            if name == "label_changes":
                assert set(rows[0][0]) >= {"rows", "notes", "provenance"}
                _api.envelope_to_result(rows)
            elif name in _ARTICLE_ROWS:
                assert {r[0] for r in rows} & {"article", "note", "missing"}, (name, rows)
                _api.article_rows_to_result(rows, describe=lambda r: "x", confidence_basis="b")
            else:
                assert {r[0] for r in rows} & {"claim"}, (name, rows)
                _api.rows_to_result(rows)
    finally:
        db.close()


class _NoService:
    def translate_question(self, question):
        raise AssertionError("not used")

    def _search_passages_for(self, *args):
        raise AssertionError("not used")


@pytest.mark.pg
def test_resolve_then_approval_status_stores_claim_evidence(api):  # noqa: F811
    db = _reader_db(api)
    store = EvidenceStore()
    tools = QATools(
        PublicReader(db),
        _NoService(),
        store,
        dataclasses.replace(cfg.get_settings(), qa_tool_result_chars=6000),
        date(2026, 12, 2),
        question="Is metformin approved?",
    )
    try:
        resolved = tools.resolve_entity("metformin")
        keys = [i["substance_key"] for i in resolved["items"]]
        assert 1 in keys
        out = tools.approval_status(1)
        assert "error" not in out, out
        ids = [i["id"] for i in out["items"]]
        assert ids and all(i.startswith("approval_status:") for i in ids)
        ev = store.get(ids[0])
        assert ev.kind == "claim"
        assert ev.confidence_basis
        assert ev.provenance["source"]
        assert ev.provenance["record_key"] and ev.provenance["record_key"] in ids[0]
    finally:
        db.close()
