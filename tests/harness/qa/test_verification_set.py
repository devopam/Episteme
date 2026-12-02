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
FACT_TOOLS = {"approval_status", "safety_actions", "label_changes", "trials", "faers_counts"}


def test_verification_set_shape():
    entries = load_set(DATA / "qa_verification.json")
    assert DEFAULT_SET == DATA / "qa_verification.json"
    kinds = Counter(e["kind"] for e in entries)
    assert kinds == {"literature": 41, "drug_fact": 15, "gap": 5}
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
    # question text and in ``period``; no facts until build-facts runs.
    drug = [e for e in entries if e["kind"] == "drug_fact"]
    assert {e["substance"] for e in drug} == SUBSTANCES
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
        assert e["required_facts"] == []

    # Gap questions: each names the prefix its answer must show.
    gaps = [e for e in entries if e["kind"] == "gap"]
    assert all(e["expect_gap"] for e in gaps)
    by_prefix = {p for e in gaps for p in e["expect_gap"]}
    assert {"missing dataset:", "history starts", "capped:"} <= by_prefix
    label_gap = next(e for e in gaps if "label_changes" in e["expected_tools"])
    assert label_gap["period"]["to"] == "2026-11-01"
    for e in gaps:
        for d in re.findall(r"\d{4}-\d{2}-\d{2}", e["question"]):
            assert d in (e["period"]["from"], e["period"]["to"]), e["id"]


def test_set_file_is_in_dump_format():
    path = DATA / "qa_verification.json"
    assert path.read_text(encoding="utf-8") == dump_set(load_set(path))
