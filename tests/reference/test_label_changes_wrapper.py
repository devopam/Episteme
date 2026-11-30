"""label_changes Python wrapper against a fake connection (no database)."""

from __future__ import annotations

from datetime import date

from episteme.reference import lookups
from episteme.reference._api import envelope_to_result


def _row(change="section_changed", loinc="34066-1", region="us", notes=()):
    return {
        "region": region,
        "set_id": "S1",
        "change": change,
        "loinc_code": loinc,
        "text": f"S1 {change}",
        "method": "computed",
        "confidence": 1.0,
        "confidence_basis": "rule",
        "source": "dailymed_sections",
        "release_id": "2026-06-30",
        "source_file": None,
        "record_key": f"dailymed:S1#{loinc}#boxed warning#1",
        "jurisdiction": "US" if region == "us" else "EU",
        "notes": list(notes),
    }


ENVELOPE = {
    "rows": [_row(notes=["effective before the period"])],
    "notes": [
        "net changes between two releases; a change made and undone between them is not visible"
    ],
    "matched": 1,
    "missing": [],
    "provenance": {
        "change_rule": "changed = different sha256",
        "us": {"base_release": "2025-12-31", "end_release": "2026-06-30"},
    },
}


class FakeCursor:
    def __init__(self, log, rows):
        self.log, self.rows = log, rows

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, query, args=None):
        self.log.append(args)

    def fetchall(self):
        return self.rows


class FakeConn:
    def __init__(self, envelope):
        self.log: list = []
        self.envelope = envelope

    def cursor(self):
        return FakeCursor(self.log, [(self.envelope,)])


def test_label_changes_wrapper_passes_dates():
    conn = FakeConn(ENVELOPE)
    res = lookups.label_changes(
        conn, 7, date(2026, 1, 1), date(2026, 6, 30), tenant="t", caller="c"
    )
    assert conn.log == [(7, date(2026, 1, 1), date(2026, 6, 30))]
    assert res.coverage.matched == 1
    c = res.claims[0]
    assert c.value == "section_changed" and c.method == "computed"
    assert c.provenance.jurisdiction == "US" and c.provenance.release == "2026-06-30"
    assert c.text.endswith("(effective before the period)")


def test_envelope_basis_note_first():
    res = envelope_to_result([(ENVELOPE,)])
    assert res.coverage.notes[0] == (
        "changes between release 2025-12-31 and 2026-06-30; changed = different sha256"
    )
    assert len(res.coverage.notes) == 2


def test_envelope_no_basis_for_one_release():
    env = {**ENVELOPE, "provenance": {"us": {"base_release": "x", "end_release": "x"}}}
    assert not envelope_to_result([(env,)]).coverage.notes[0].startswith("changes between")


def test_envelope_accepts_json_text_and_eu_note_not_in_text():
    import json

    env = {
        **ENVELOPE,
        "rows": [_row("eu_revised", None, "eu", notes=[lookups._api.EU_NOTE])],
    }
    res = envelope_to_result([(json.dumps(env),)])
    assert res.claims[0].text == "S1 eu_revised"


def test_envelope_missing_passes_through():
    res = envelope_to_result(
        [({"rows": [], "notes": [], "matched": 0, "missing": ["dailymed_sections"]},)]
    )
    assert res.coverage.missing == ("dailymed_sections",)
    assert res.claims == ()
