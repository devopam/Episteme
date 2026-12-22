"""Element ids of ``find_terms`` written in statement text (final review C1).

A statement that cites ``term:<element_id>`` may write the bare element id
(``MONDO:0009061``) in its text; ``finalize`` keeps it. A wrong id is still removed.
The integration tests run fake service -> QATools.find_terms -> answer -> finalize ->
score_question for each element kind.
"""

from __future__ import annotations

import dataclasses
from datetime import date

import pytest

import episteme.config as cfg
from episteme.harness.qa.answer import Answer, finalize
from episteme.harness.qa.evidence import EvidenceStore
from episteme.harness.qa.run import RunResult
from episteme.harness.qa.score import score_question
from episteme.harness.qa.tools import QATools
from episteme.harness.qa.trace import Trace


def _term(element_id, label, system):
    return {
        "element_id": element_id,
        "system": system,
        "label": label,
        "matched_text": label,
        "match": "exact",
        "score": None,
        "release": "2026-11-04",
        "source_file": f"ontologies/{system}/x.obo",
        "licence": "CC BY (commercial)",
        "n": 1,
    }


class _Service:
    def __init__(self, terms):
        self.terms = terms

    def find_terms(self, text, systems=None):
        return {"terms": list(self.terms), "notes": [], "conclusive": True}


def _run_find(terms, text, systems):
    store = EvidenceStore()
    settings = dataclasses.replace(cfg.get_settings(), qa_tool_result_chars=6000)
    tools = QATools(object(), _Service(terms), store, settings, date(2026, 12, 21), question="q")
    tools.find_terms(text, systems)
    return store


def _final(store, question, text, cites):
    answer = Answer.model_validate(
        {"statements": [{"text": text, "cites": cites}], "gaps": [], "status": "answered"}
    )
    return finalize(answer, store, question, 0.5)


@pytest.mark.parametrize(
    ("element_id", "label", "system", "text", "cite"),
    [
        (
            "MONDO:0009061",
            "cystic fibrosis",
            "mondo",
            "The MONDO term for cystic fibrosis is MONDO:0009061.",
            "term:MONDO:0009061",
        ),
        (
            "MONDO:0009061",
            "cystic fibrosis",
            "mondo",
            "Cystic fibrosis (MONDO:0009061) is the matching cystic fibrosis term.",
            "term:mondo:0009061",  # another case of the same id
        ),
        ("HP:0001250", "Seizure", "hpo", "The term for seizure is HP:0001250.", "term:HP:0001250"),
        (
            "HP:1234567",
            "Seizure cluster",
            "hpo",
            "The HPO term for seizure cluster is HP:1234567.",
            "term:HP:1234567",
        ),
        (
            "GO:0008150",
            "biological process",
            "go",
            "The GO term for biological process is GO:0008150.",
            "term:GO:0008150",
        ),
    ],
)
def test_finalize_keeps_element_ids_written_in_the_text(element_id, label, system, text, cite):
    store = _run_find([_term(element_id, label, system)], label, [system])
    final = _final(store, f"Which {system} term is {label}?", text, [cite])
    assert final.removed == [], final.removed
    assert [s["cites"] for s in final.statements] == [[f"term:{element_id}"]]


def test_finalize_removes_a_wrong_element_id():
    store = _run_find([_term("MONDO:0009061", "cystic fibrosis", "mondo")], "cf", ["mondo"])
    final = _final(
        store,
        "Which MONDO term is cystic fibrosis?",
        "The MONDO term for cystic fibrosis is MONDO:0009062.",
        ["term:MONDO:0009061"],
    )
    assert final.statements == []
    assert any("0009062" in p for r in final.removed for p in r["problems"])


def test_unknown_cite_does_not_make_an_element_id_known():
    store = _run_find([_term("MONDO:0009061", "cystic fibrosis", "mondo")], "cf", ["mondo"])
    final = _final(
        store,
        "Which MONDO term is cystic fibrosis?",
        "The MONDO term for cystic fibrosis is MONDO:0009062.",
        ["term:MONDO:0009062"],
    )
    assert final.statements == []


# One correct ``both`` answer per element kind, scored end to end.
KINDS = [
    ("mesh", "D003924", "Diabetes Mellitus, Type 2"),
    ("mondo", "MONDO:0009061", "cystic fibrosis"),
    ("hpo", "HP:0001250", "Seizure"),
    ("go", "GO:0008150", "biological process"),
    ("reactome", "R-HSA-109582", "Hemostasis"),
]


@pytest.mark.parametrize(("system", "element_id", "label"), KINDS)
def test_both_answer_per_element_kind_scores_element_ok(system, element_id, label):
    store = _run_find([_term(element_id, label, system)], label, [system])
    question = f"What is {label}? Give its {system} term."
    final = _final(
        store,
        question,
        # Mostly label words: the support check (word overlap) passes on its own.
        f"The term for {label} is {element_id}.",
        [f"term:{element_id}"],
    )
    assert final.removed == [], final.removed
    trace = Trace()
    trace.event("tool_call", tool="find_terms", args={"text": label, "systems": [system]}, notes=[])
    result = RunResult(status=final.status, final=final, trace=trace, seconds=1.0)
    entry = {
        "id": f"both-{system}",
        "kind": "both",
        "question": question,
        "tune": False,
        "expected_elements": [element_id],
        "expected_tools": ["find_terms"],
    }
    row = score_question(entry, result)
    assert row["element_ok"] is True
    assert row["invented"] == 0


# Controller ruling R13: the term evidence states its system and matched text, so a short
# correct statement passes the word-overlap check; an unsupported claim still fails.
SHORT = [
    (
        "mesh",
        "D003924",
        "Diabetes Mellitus, Type 2",
        "The MeSH term for type 2 diabetes mellitus is D003924.",
    ),
    (
        "mondo",
        "MONDO:0009061",
        "cystic fibrosis",
        "The MONDO term for cystic fibrosis is MONDO:0009061.",
    ),
    ("hpo", "HP:0001250", "Seizure", "The HPO term for seizure is HP:0001250."),
    ("go", "GO:0008150", "biological process", "The GO term for biological process is GO:0008150."),
    ("reactome", "R-HSA-109582", "Hemostasis", "The Reactome term for hemostasis is R-HSA-109582."),
]


@pytest.mark.parametrize(("system", "element_id", "label", "text"), SHORT)
def test_short_system_statement_is_kept_and_scores(system, element_id, label, text):
    store = _run_find([_term(element_id, label, system)], label, [system])
    question = f"Which term is {label}?"
    final = _final(store, question, text, [f"term:{element_id}"])
    assert final.removed == [], final.removed
    trace = Trace()
    trace.event("tool_call", tool="find_terms", args={"text": label, "systems": [system]}, notes=[])
    result = RunResult(status=final.status, final=final, trace=trace, seconds=1.0)
    entry = {"id": "b", "kind": "both", "question": question, "expected_elements": [element_id]}
    row = score_question(entry, result)
    assert row["element_ok"] is True and row["invented"] == 0


def test_unsupported_claim_is_still_removed():
    store = _run_find([_term("MONDO:0009061", "cystic fibrosis", "mondo")], "cf", ["mondo"])
    final = _final(
        store,
        "Which term is cystic fibrosis?",
        "The MONDO term for cystic fibrosis is MONDO:0009061, which is caused by a CFTR "
        "mutation inherited recessively.",
        ["term:MONDO:0009061"],
    )
    assert final.statements == []
    assert any("not supported" in p for r in final.removed for p in r["problems"])


def test_term_evidence_text_states_system_and_matched_text():
    t = {**_term("HP:0001945", "Fever", "hpo"), "matched_text": "pyrexia", "match": "vector"}
    store = _run_find([t], "pyrexia", ["hpo"])
    assert store.get("term:HP:0001945").text == "HPO term Fever (HP:0001945); matched text: pyrexia"
    store = _run_find([_term("HP:0001250", "Seizure", "hpo")], "seizure", ["hpo"])
    assert store.get("term:HP:0001250").text == "HPO term Seizure (HP:0001250)"


# Controller ruling R14: a written Reactome stable id must be a cited (or known) id.
def _reactome_store():
    return _run_find(
        [
            _term("R-HSA-109582", "Hemostasis", "reactome"),
            _term("R-HSA-76002", "Platelet activation", "reactome"),
        ],
        "hemostasis",
        ["reactome"],
    )


def test_wrong_reactome_id_is_removed():
    final = _final(
        _reactome_store(),
        "Which Reactome term is hemostasis?",
        "The reactome term for Hemostasis is R-HSA-109583.",
        ["term:R-HSA-109582"],
    )
    assert final.statements == []
    assert any(
        "R-HSA-109583" in p and "not cited" in p for r in final.removed for p in r["problems"]
    )


def test_uncited_stored_reactome_id_is_removed():
    final = _final(
        _reactome_store(),
        "Which Reactome term is hemostasis?",
        "The reactome term for Hemostasis is R-HSA-76002.",
        ["term:R-HSA-109582"],
    )
    assert final.statements == []
    assert any(
        "R-HSA-76002" in p and "not cited" in p for r in final.removed for p in r["problems"]
    )


def test_correct_reactome_id_is_kept_and_scored():
    question = "Which Reactome term is hemostasis?"
    final = _final(
        _reactome_store(),
        question,
        "The Reactome term for hemostasis is R-HSA-109582.",
        ["term:R-HSA-109582"],
    )
    assert final.removed == [], final.removed
    trace = Trace()
    trace.event("tool_call", tool="find_terms", args={"text": "hemostasis"}, notes=[])
    result = RunResult(status=final.status, final=final, trace=trace, seconds=1.0)
    entry = {"id": "r", "kind": "both", "question": question, "expected_elements": ["R-HSA-109582"]}
    row = score_question(entry, result)
    assert row["element_ok"] is True and row["invented"] == 0
