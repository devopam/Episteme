"""The committed verification set (spec 6.1)."""

from __future__ import annotations

import json
import re
from collections import Counter
from datetime import date
from pathlib import Path

from episteme.harness.qa.build_facts import DEFAULT_SET, PERIOD_ARGS, dump_set, load_set
from episteme.harness.qa.plan import ALLOWED_TOOLS

DATA = Path(__file__).resolve().parents[2] / "reference/data"
SUBSTANCES = {
    "metformin",
    "atorvastatin",
    "ibuprofen",
    "amiodarone",
    "vancomycin",
    "allopurinol",
    "tramadol",
    "ondansetron",
    "warfarin",
    "isotretinoin",
    "valproic acid",
    "acetaminophen",
    "carbamazepine",
    "lisinopril",
    "levofloxacin",
}
# Ruling R13: one DailyMed snapshot, so the label-change questions are gap questions.
LABEL_GAP_SUBSTANCES = {"tramadol", "ondansetron", "warfarin"}
FACT_TOOLS = {"approval_status", "safety_actions", "trials", "faers_counts"}


def test_verification_set_shape():
    entries = load_set(DATA / "qa_verification.json")
    assert DEFAULT_SET == DATA / "qa_verification.json"
    kinds = Counter(e["kind"] for e in entries)
    assert kinds == {"literature": 41, "drug_fact": 12, "gap": 8}
    ids = [e["id"] for e in entries]
    assert len(set(ids)) == len(ids)
    for e in entries:
        assert e["question"].strip(), e["id"]
        assert e["expected_tools"], e["id"]
        assert set(e["expected_tools"]) <= set(ALLOWED_TOOLS), e["id"]

    # The literature items are the passage acceptance questions, as written.
    acceptance = json.loads((DATA / "question_terms_acceptance.json").read_text("utf-8"))
    lit = [e for e in entries if e["kind"] == "literature"]
    assert [(e["question"], e["expected_terms"]) for e in lit] == [
        (q["question"], q["expected"]) for q in acceptance
    ]
    assert all(e["expected_tools"] == ["translate_question", "search_passages"] for e in lit)

    # Drug facts: each substance once; each lookup tool at least twice; the period in the
    # question text and in ``period``; the facts in the shape build-facts writes.
    drug = [e for e in entries if e["kind"] == "drug_fact"]
    assert {e["substance"] for e in drug} == SUBSTANCES - LABEL_GAP_SUBSTANCES
    assert len(drug) == len(SUBSTANCES - LABEL_GAP_SUBSTANCES)
    tools = Counter(t for e in drug for t in e["expected_tools"] if t != "resolve_entity")
    assert set(tools) == FACT_TOOLS
    assert all(n >= 2 for n in tools.values())
    for e in drug:
        assert e["expected_tools"][0] == "resolve_entity"
        p = e["period"]
        assert date.fromisoformat(p["from"]) <= date.fromisoformat(p["to"])
        assert p["to"] in e["question"], e["id"]
        if any(t in PERIOD_ARGS for t in e["expected_tools"]):
            assert p["from"] in e["question"], e["id"]
        _check_facts(e)

    # Gap questions: each names the prefix its answer must show.
    gaps = [e for e in entries if e["kind"] == "gap"]
    assert all(e["expect_gap"] for e in gaps)
    by_prefix = {p for e in gaps for p in e["expect_gap"]}
    assert {"missing dataset:", "history starts", "capped:"} <= by_prefix
    label_gaps = [e for e in gaps if "label_changes" in e["expected_tools"]]
    assert [e["period"]["to"] for e in label_gaps].count("2026-11-01") == 1
    moved = [e for e in label_gaps if e["substance"] in LABEL_GAP_SUBSTANCES]
    assert {e["substance"] for e in moved} == LABEL_GAP_SUBSTANCES
    assert all(e["expect_gap"] == ["history starts", "one release only"] for e in moved)
    for e in gaps:
        for d in re.findall(r"\d{4}-\d{2}-\d{2}", e["question"]):
            assert d in (e["period"]["from"], e["period"]["to"]), e["id"]


def _check_facts(e):
    """The required facts as build-facts writes them (none before it runs): {tool, id,
    value, text}; a lookup tool of the entry; an id with no ``#<n>``; one fact per
    (tool, value) (ruling R17); ``facts_as_of`` an ISO date."""
    facts = e["required_facts"]
    assert isinstance(facts, list), e["id"]
    for f in facts:
        assert set(f) == {"tool", "id", "value", "text"}, e["id"]
        assert f["tool"] in e["expected_tools"] and f["tool"] != "resolve_entity", e["id"]
        assert all(isinstance(f[k], str) and f[k].strip() for k in ("id", "value")), e["id"]
        assert isinstance(f["text"], str), e["id"]
        assert f["id"].startswith(f"{f['tool']}:") and not re.search(r"#\d+$", f["id"]), e["id"]
    pairs = [(f["tool"], f["value"]) for f in facts]
    assert len(set(pairs)) == len(pairs), e["id"]
    if facts:
        assert date.fromisoformat(e["facts_as_of"]).isoformat() == e["facts_as_of"], e["id"]
        assert isinstance(e.get("substance_key"), int), e["id"]


def test_fact_shape_check_accepts_built_facts():
    built = {
        "id": "drug-x",
        "expected_tools": ["resolve_entity", "faers_counts"],
        "required_facts": [
            {"tool": "faers_counts", "id": "faers_counts:q:1", "value": "120", "text": "Q1: 120"},
            {"tool": "faers_counts", "id": "faers_counts:q:1", "value": "121", "text": "Q1: 121"},
        ],
        "facts_as_of": "2026-12-02",
        "substance_key": 7,
    }
    _check_facts(built)
    _check_facts({**built, "required_facts": [], "facts_as_of": None})


def test_set_file_is_in_dump_format():
    path = DATA / "qa_verification.json"
    assert path.read_text(encoding="utf-8") == dump_set(load_set(path))
