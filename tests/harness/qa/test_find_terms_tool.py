"""QATools.find_terms over a fake service: the system check, the evidence ids, the gap note."""

from __future__ import annotations

import dataclasses
from datetime import date

import pytest

import episteme.config as cfg
from episteme.harness.qa.evidence import EvidenceStore, is_gap
from episteme.harness.qa.plan import ALLOWED_TOOLS
from episteme.harness.qa.tools import QATools, ToolRefused

TERM = {
    "element_id": "HP:0001945",
    "system": "hpo",
    "label": "Fever",
    "matched_text": "pyrexia",
    "match": "vector",
    "score": 0.91,
    "release": "2026-01",
    "source_file": "hpo/hp.obo",
    "licence": "unknown (open_metadata)",
    "n": 1,
}


class FakeService:
    def __init__(self, out):
        self.out = out
        self.calls: list[tuple] = []

    def find_terms(self, text, systems=None):
        self.calls.append((text, systems))
        return self.out


def _tools(out):
    store = EvidenceStore()
    service = FakeService(out)
    settings = dataclasses.replace(cfg.get_settings(), qa_tool_result_chars=6000)
    tools = QATools(object(), service, store, settings, date(2026, 12, 21), question="q")
    return tools, store, service


def test_tool_stores_term_evidence_ids():
    tools, store, service = _tools({"terms": [TERM], "notes": [], "conclusive": True})
    out = tools.find_terms("pyrexia", ["hpo"])
    assert service.calls == [("pyrexia", ["hpo"])]
    assert out["terms"][0]["element_id"] == "HP:0001945"
    assert out["terms"][0]["n"] == 1
    ev = store.get("term:HP:0001945")
    assert ev is not None and ev.kind == "term" and ev.source_tool == "find_terms"
    assert ev.provenance == {
        "system": "hpo",
        "release": "2026-01",
        "source_file": "hpo/hp.obo",
        "licence": "unknown (open_metadata)",
        "label": "Fever",
    }


def test_not_conclusive_stores_nothing_and_note_is_a_gap():
    note = 'no conclusive match: "zz" in mesh, mondo, hpo, go, reactome'
    tools, store, _ = _tools({"terms": [], "notes": [note], "conclusive": False})
    out = tools.find_terms("zz")
    assert out["terms"] == [] and note in out["notes"]
    assert store.get("term:HP:0001945") is None
    assert is_gap(note) and note in store.gap_notes()


def test_close_matches_store_term_evidence_and_note_is_a_gap():
    note = 'close matches: "import" in hpo; choose by the label or say that none fits'
    twin = {**TERM, "element_id": "HP:0001946", "label": "Twin", "n": 2}
    tools, store, _ = _tools({"terms": [TERM, twin], "notes": [note], "conclusive": False})
    out = tools.find_terms("import")
    assert out["conclusive"] is False and len(out["terms"]) == 2
    assert store.get("term:HP:0001945") is not None and store.get("term:HP:0001946") is not None
    assert is_gap(note) and note in store.gap_notes()


@pytest.mark.parametrize("systems", [[], ["omim"], ["hpo", "omim"], "hpo"])
def test_unknown_system_refused_without_service_call(systems):
    tools, _, service = _tools({"terms": [], "notes": [], "conclusive": False})
    with pytest.raises(ToolRefused, match="systems must be some of mesh, mondo, hpo, go, reactome"):
        tools.find_terms("x", systems)
    assert service.calls == []


def test_empty_text_refused():
    tools, _, service = _tools({"terms": [], "notes": [], "conclusive": False})
    with pytest.raises(ToolRefused):
        tools.find_terms("  ")
    assert service.calls == []


def test_allowed_tools_lists_find_terms():
    assert ALLOWED_TOOLS.index("find_terms") == ALLOWED_TOOLS.index("translate_question") + 1
