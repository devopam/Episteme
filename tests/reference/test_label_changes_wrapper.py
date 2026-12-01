"""label_changes Python wrapper against a fake connection (no database)."""

from __future__ import annotations

from datetime import date

from episteme.reference import lookups
from episteme.reference._api import envelope_to_result


def _row(change="section_changed", loinc="34066-1", region="us", notes=(), **kw):
    return {
        "safety_section": kw.get("safety", False),
        "effective_before_period": kw.get("early", False),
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
    "rows": [_row(notes=["effective before the period"], safety=True, early=True)],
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
    # The row flags travel on the claim (section 4 orders by them, not by record_key).
    assert c.flags == ("safety_section", "effective_before_period")


def test_envelope_flags_only_when_set():
    env = {**ENVELOPE, "rows": [_row(loinc="42229-5", safety=True), _row(loinc="34067-9")]}
    res = envelope_to_result([(env,)])
    assert [c.flags for c in res.claims] == [("safety_section",), ()]
    assert "flags" in res.claims[0].to_json() and "flags" not in res.claims[1].to_json()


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
