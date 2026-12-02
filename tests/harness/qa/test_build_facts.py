"""Frozen facts through the run's tools over a fake reader, and the build-facts command."""

from __future__ import annotations

import dataclasses
import io
from datetime import date

import episteme.config as cfg
from episteme.harness.qa import __main__ as cli
from episteme.harness.qa.build_facts import build_facts, dump_set, load_set

TODAY = date(2026, 12, 2)


def _settings(**kw):
    base = dataclasses.replace(
        cfg.get_settings(), harness_max_candidates=8, qa_tool_result_chars=6000
    )
    return dataclasses.replace(base, **kw)


def claim(text, value, record_key, *, group=1, rank=0):
    return (
        "claim",
        group,
        rank,
        text,
        value,
        "fetched",
        1.0,
        "b",
        "src",
        "r1",
        "f.json",
        record_key,
        "US",
        "lic",
    )


def note(text):
    return ("note", None, None, text, None, None, None, None, None, None, None, None, None, None)


class FakeReader:
    def __init__(self, rows):
        self.rows = rows
        self.calls: list[tuple] = []

    def call(self, function, *args):
        self.calls.append((function, *args))
        return list(self.rows.get(function, []))


ROWS = {
    "resolve_entity": [claim("Metformin", "7", "unii:MET")],
    "faers_counts": [
        note("quarters that overlap the interval are counted whole"),
        claim("2024Q1: 120 reports name metformin as suspect", "120", "q:1", group=1),
        claim("2024Q2: 95 reports name metformin as suspect", "95", "q:2", group=2),
        claim("2024Q2 again: 95 reports", "95", "q:3", group=3),
        claim("2024Q3: 80 reports name metformin as suspect", "80", "q:4", group=4),
        claim("2024Q4: 70 reports", "70", "q:5", group=5),
    ],
    "approval_status": [claim("US: approved (NDA020357)", "approved", "fda:NDA020357")],
}

ENTRIES = [
    {
        "id": "lit-01",
        "kind": "literature",
        "question": "SJS",
        "expected_terms": ["D013262"],
        "expected_tools": ["translate_question", "search_passages"],
    },
    {
        "id": "drug-01",
        "kind": "drug_fact",
        "question": "How many FAERS reports named metformin from 2024-01-01 to 2024-12-31?",
        "substance": "metformin",
        "expected_tools": ["resolve_entity", "faers_counts"],
        "period": {"from": "2024-01-01", "to": "2024-12-31"},
        "required_facts": [],
        "facts_as_of": None,
    },
    {
        "id": "drug-02",
        "kind": "drug_fact",
        "question": "Is metformin approved as of 2026-11-30?",
        "substance": "metformin",
        "expected_tools": ["resolve_entity", "approval_status"],
        "period": {"from": "1900-01-01", "to": "2026-11-30"},
        "required_facts": [],
        "facts_as_of": None,
    },
]


def test_build_facts_fills_from_reader():
    reader = FakeReader(ROWS)
    out = build_facts(ENTRIES, reader, TODAY, settings=_settings())
    assert ENTRIES[1]["required_facts"] == []  # the input is not changed
    assert out[0] == ENTRIES[0]  # not a drug fact: unchanged
    faers = out[1]
    assert faers["facts_as_of"] == "2026-12-02"
    assert faers["substance_key"] == 7
    # The first 3 distinct values, in result order (ruling R17), each with the id and the
    # full text of its first record as an example. q:3 repeats the value 95: no new fact.
    assert faers["required_facts"] == [
        {
            "tool": "faers_counts",
            "id": "faers_counts:q:1",
            "value": "120",
            "text": "2024Q1: 120 reports name metformin as suspect",
        },
        {
            "tool": "faers_counts",
            "id": "faers_counts:q:2",
            "value": "95",
            "text": "2024Q2: 95 reports name metformin as suspect",
        },
        {
            "tool": "faers_counts",
            "id": "faers_counts:q:4",
            "value": "80",
            "text": "2024Q3: 80 reports name metformin as suspect",
        },
    ]
    assert out[2]["required_facts"] == [
        {
            "tool": "approval_status",
            "id": "approval_status:fda:NDA020357",
            "value": "approved",
            "text": "US: approved (NDA020357)",
        }
    ]
    # The same public functions and period the run uses: resolve, then the lookup with the
    # resolved key and the entry's period.
    assert reader.calls[0] == ("resolve_entity", "metformin")
    assert reader.calls[1] == ("faers_counts", 7, date(2024, 1, 1), date(2024, 12, 31))
    assert reader.calls[3] == ("approval_status", 7)
    assert {c[0] for c in reader.calls} == {"resolve_entity", "faers_counts", "approval_status"}


def test_build_facts_max_facts_and_unknown_substance():
    out = build_facts(ENTRIES, FakeReader(ROWS), TODAY, settings=_settings(), max_facts=1)
    assert [f["value"] for f in out[1]["required_facts"]] == ["120"]
    none = build_facts(ENTRIES, FakeReader({}), TODAY, settings=_settings())
    assert none[1]["required_facts"] == [] and none[1]["facts_as_of"] == "2026-12-02"
    assert none[1]["substance_key"] is None


def test_build_facts_dedups_by_value_and_strips_the_id_suffix():
    # Two claims with the same record key: the store gives the second the id ``...#2``;
    # the example id has no suffix. The same value again (" 95 ") gives no new fact.
    rows = {
        "resolve_entity": ROWS["resolve_entity"],
        "faers_counts": [
            claim("2024Q1: 120 reports", "120", "q:1", group=1),
            claim("2024Q1 again: 121 reports", "121", "q:1", group=2),
            claim("2024Q2: 95 reports", "95", "q:2", group=3),
            claim("2024Q2 again: 95 reports", " 95 ", "q:3", group=4),
        ],
    }
    out = build_facts(ENTRIES, FakeReader(rows), TODAY, settings=_settings())
    facts = out[1]["required_facts"]
    assert [(f["id"], f["value"]) for f in facts] == [
        ("faers_counts:q:1", "120"),
        ("faers_counts:q:1", "121"),
        ("faers_counts:q:2", "95"),
    ]


def test_build_facts_records_the_key_of_gap_questions():
    gap = {
        "id": "gap-1",
        "kind": "gap",
        "question": "Which label changes were made for metformin from 2020-01-01 to 2026-11-01?",
        "substance": "metformin",
        "expected_tools": ["resolve_entity", "label_changes"],
        "period": {"from": "2020-01-01", "to": "2026-11-01"},
        "expect_gap": ["history starts"],
    }
    reader = FakeReader(ROWS)
    out = build_facts([gap], reader, TODAY, settings=_settings())
    assert out[0]["substance_key"] == 7
    assert "required_facts" not in out[0]
    assert reader.calls == [("resolve_entity", "metformin")]  # no lookup for a gap


def test_build_facts_tool_error_gives_no_facts():
    class Broken(FakeReader):
        def call(self, function, *args):
            if function == "faers_counts":
                raise RuntimeError("canceling statement due to statement timeout")
            return super().call(function, *args)

    out = build_facts(ENTRIES, Broken(ROWS), TODAY, settings=_settings())
    assert out[1]["required_facts"] == []


class FakeDB:
    def __init__(self, rows):
        self.reader = FakeReader(rows)
        self.closed = False

    def call_public(self, function, *args):
        return self.reader.call(function, *args)

    def close(self):
        self.closed = True


def test_build_facts_command_writes_set_and_flags_empty(tmp_path):
    src = tmp_path / "set.json"
    src.write_text(dump_set(ENTRIES), encoding="utf-8")
    dst = tmp_path / "built.json"
    db = FakeDB(ROWS)
    out = io.StringIO()
    code = cli.main(
        ["build-facts", "--set", str(src), "--out", str(dst)],
        settings=_settings(),
        db_factory=lambda s: db,
        today=TODAY,
        out=out,
        err=io.StringIO(),
    )
    assert code == 0, out.getvalue()
    assert db.closed
    built = load_set(dst)
    assert len(built[1]["required_facts"]) == 3
    assert "drug-01: 3 facts" in out.getvalue()
    assert load_set(src) == ENTRIES  # --out leaves the source alone

    rows = {k: v for k, v in ROWS.items() if k != "approval_status"}
    out = io.StringIO()
    code = cli.main(
        ["build-facts", "--set", str(src)],
        settings=_settings(),
        db_factory=lambda s: FakeDB(rows),
        today=TODAY,
        out=out,
        err=io.StringIO(),
    )
    assert code == 1  # a drug-fact question without facts is not silent
    assert "drug-02: 0 facts" in out.getvalue()
    assert load_set(src)[1]["facts_as_of"] == "2026-12-02"  # written in place by default
