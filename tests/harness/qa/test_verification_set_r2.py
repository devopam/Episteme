"""The committed round 2 verification set (file checks, no database)."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

from episteme.harness.qa.score import R2_KINDS, r2_set_problems

PATH = Path(__file__).resolve().parents[2] / "reference/data/qa_verification_r2.json"
FIND_KINDS = {"both", "db_only", "no_answer_db"}


def _entries():
    return json.loads(PATH.read_text(encoding="utf-8"))


def test_set_size_and_kinds():
    entries = _entries()
    assert 60 <= len(entries) <= 100
    kinds = Counter(e["kind"] for e in entries)
    assert set(kinds) == R2_KINDS
    assert all(n >= 10 for n in kinds.values()), kinds


def test_ids_unique_and_set_valid():
    entries = _entries()
    ids = [e["id"] for e in entries]
    assert len(ids) == len(set(ids))
    assert r2_set_problems(entries) == []
    for e in entries:
        assert e["question"].strip()
        if e["kind"] in {"both", "db_only"}:
            assert e["expected_elements"]
            assert all(not x.startswith("term:") for x in e["expected_elements"])


def test_tune_share():
    entries = _entries()
    share = sum(1 for e in entries if e.get("tune")) / len(entries)
    assert 0.15 <= share <= 0.25, share


def test_tune_entries_spread_over_find_kinds():
    tuned = [e for e in _entries() if e.get("tune")]
    assert {e["kind"] for e in tuned} & FIND_KINDS


def test_find_kinds_have_find_text_and_systems():
    for e in _entries():
        if e["kind"] in FIND_KINDS:
            assert e.get("find_text"), e["id"]
            # null: no vocabulary named, find_terms searches all five systems
            assert "find_systems" in e, e["id"]
            assert e["find_systems"] is None or e["find_systems"], e["id"]


def test_db03_neonatal_first_with_fallback():
    e = next(x for x in _entries() if x["id"] == "db-03")
    assert e["expected_elements"] == ["HP:0001319"]
    assert e["fallback_elements"] == ["HP:0001252"]
    assert e["find_text"] == "low muscle tone in an infant"
