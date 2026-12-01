from __future__ import annotations

from datetime import date

import pytest

from episteme.harness import pbrer
from episteme.harness.pbrer import SECTION_SOURCES, assemble_facts, gate, skeleton
from episteme.reference.claims import Claim, Coverage, LookupResult, Provenance
from episteme.reference.rules import MAH_MARKER, headings, load_rules

START, END = date(2025, 1, 1), date(2025, 12, 31)
TRIALS_HEADING = (
    "7. Summaries of Significant Findings from Clinical Trials during the Reporting Period"
)


def _claim(text: str, source: str = "src") -> Claim:
    return Claim(
        text=text,
        value=None,
        method="fetched",
        provenance=Provenance(source, "r1", None, "k1", None),
        confidence=1.0,
        confidence_basis="exact",
    )


ALLOWED = {n for names in SECTION_SOURCES.values() for n in names}


def substance_result(key: int = 7) -> LookupResult:
    c = Claim(
        text="Examplinib (UNII ABC)",
        value=str(key),
        method="fetched",
        provenance=Provenance("substance", None, None, str(key), None),
        confidence=1.0,
        confidence_basis="exact",
    )
    return LookupResult((c,), Coverage(1))


def make_lookup(empty=(), calls=None):
    def lookup(name: str, kwargs: dict) -> LookupResult:
        assert name in ALLOWED, f"unknown tool {name}"
        if calls is not None:
            calls.append((name, kwargs))
        if name in empty:
            return LookupResult((), Coverage(0, missing=(f"{name}_src",), notes=(f"{name} note",)))
        text = f"{name} fact"
        if name == "faers_counts":
            text += " (US public spontaneous reports (FAERS))"
        return LookupResult((_claim(text, name),), Coverage(1))

    return lookup


def facts(**kw):
    return assemble_facts(make_lookup(**kw), substance_result(), START, END, tenant="t", caller="c")


def test_section_sources_match_spec_map():
    assert SECTION_SOURCES == {
        "2": ("approval_status",),
        "3": ("safety_actions",),
        "4": ("current_label", "label_changes"),
        "7": ("trials",),
        "9": ("faers_counts",),
        "11": ("literature",),
    }


def test_assemble_passes_kwargs():
    calls: list = []
    assemble_facts(make_lookup(calls=calls), substance_result(), START, END, tenant="t", caller="c")
    by = dict(calls)
    assert by["safety_actions"]["start"] == START and by["safety_actions"]["end"] == END
    assert "start" not in by["trials"]
    assert by["trials"]["substance_key"] == 7 and by["trials"]["tenant"] == "t"


@pytest.mark.parametrize("region", ["ich", "eu"])
def test_skeleton_has_every_section_in_order(region):
    rules = load_rules("ich_e2c_r2")
    assert list(skeleton(facts(), region=region)) == headings(rules, region)
    assert ("A6.3" in [s.id for s in rules.sections_for(region)]) == (region == "eu")


@pytest.mark.parametrize("region", ["ich", "eu"])
def test_mah_sections_carry_the_marker(region):
    rules = load_rules("ich_e2c_r2")
    draft = skeleton(facts(), region=region)
    mah = [s for s in rules.sections_for(region) if s.mah_data]
    assert mah
    for s in mah:
        assert MAH_MARKER in draft[s.heading]
    assert draft["6.1. Reference Information"].startswith(MAH_MARKER)


def test_empty_lookup_section_states_the_gap():
    draft = skeleton(facts(empty=("trials", "approval_status")))
    lines = draft[TRIALS_HEADING].splitlines()
    assert lines[:2] == ["Coverage gap: trials_src", "Coverage note: trials note"]
    assert "Coverage gap: approval_status_src" in draft["2. Worldwide Marketing Approval Status"]
    assert all(b.strip() for b in draft.values())


def test_claims_carry_provenance():
    body = skeleton(facts())["2. Worldwide Marketing Approval Status"]
    assert "approval_status fact [approval_status, release r1, k1]" in body


def test_faers_section_keeps_the_public_label():
    for f in (facts(), facts(empty=("faers_counts",))):
        body = skeleton(f)["9. Information from Other Clinical Trials and Sources"]
        assert "US public spontaneous reports (FAERS)" in body


def test_gate_accepts_the_skeleton():
    assert gate(skeleton(facts())) == []
    all_names = tuple(n for v in SECTION_SOURCES.values() for n in v)
    assert gate(skeleton(facts(empty=all_names))) == []
    assert gate(skeleton(facts(), region="eu"), region="eu") == []


def test_eu_region_requires_regional_sections():
    ids = {f.rule_id for f in gate(skeleton(facts()), region="eu")}
    assert "A6.3" in ids


def test_gate_rejects_a_draft_missing_a_section():
    draft = skeleton(facts())
    del draft["4. Changes to Reference Safety Information"]
    assert [f.rule_id for f in gate(draft)] == ["4"]


def test_gate_rejects_missing_marker():
    draft = skeleton(facts())
    draft["6.1. Reference Information"] = "Some text"
    assert [f.rule_id for f in gate(draft)] == ["6.1"]


def test_gate_rejects_marker_with_other_content():
    draft = skeleton(facts())
    draft["6.1. Reference Information"] = f"{MAH_MARKER}\nThe CCSI says X."
    findings = gate(draft)
    assert [f.rule_id for f in findings] == ["6.1"]
    assert "plus other content" in findings[0].message


def test_gate_rejects_marker_with_gap_looking_text():
    draft = skeleton(facts())
    draft["6.1. Reference Information"] = f"{MAH_MARKER}\nCoverage gap: invented"
    assert [f.rule_id for f in gate(draft)] == ["6.1"]


def test_unresolved_substance_states_the_gap_and_calls_nothing():
    calls: list = []
    f = assemble_facts(
        make_lookup(calls=calls),
        LookupResult((), Coverage(0, missing=("substance",))),
        START,
        END,
        tenant="t",
        caller="c",
    )
    assert calls == []
    draft = skeleton(f)
    assert pbrer.GAP_PREFIX + "substance" in draft["2. Worldwide Marketing Approval Status"]
    assert gate(draft) == []


def test_notes_are_not_labelled_gaps():
    body = skeleton(facts(empty=("trials",)))[TRIALS_HEADING]
    assert "Coverage gap: trials_src" in body
    assert "Coverage note: trials note" in body
    assert "Coverage gap: trials note" not in body


def test_placeholders_are_marked_and_listed():
    draft = skeleton(facts())
    un = pbrer.unfilled_sections(draft)
    assert "19. Conclusions and Actions" in un
    assert "10. Non-Clinical Data" in un
    assert "2. Worldwide Marketing Approval Status" not in un
    assert gate(draft) == []
    draft["19. Conclusions and Actions"] = "Written prose."
    assert "19. Conclusions and Actions" not in pbrer.unfilled_sections(draft)


def test_faers_label_follows_the_mapping(monkeypatch):
    monkeypatch.setattr(pbrer, "SECTION_SOURCES", {**SECTION_SOURCES, "10": ("faers_counts",)})
    monkeypatch.setitem(pbrer.SECTION_SOURCES, "9", ("trials",))
    draft = skeleton(
        assemble_facts(make_lookup(), substance_result(), START, END, tenant="t", caller="c")
    )
    assert "(FAERS)" in draft["10. Non-Clinical Data"]
    assert "(FAERS)" not in draft["9. Information from Other Clinical Trials and Sources"]


def test_trials_and_literature_carry_the_interval_note():
    draft = skeleton(facts())
    assert "Coverage note: " + pbrer.INTERVAL_NOTES["trials"] in draft[TRIALS_HEADING]
    assert "not filtered to the reporting interval" in pbrer.INTERVAL_NOTES["literature"]
    assert "AACT lists all sponsors" in pbrer.INTERVAL_NOTES["trials"]
    lit = draft["11. Literature"]
    assert "not filtered to the reporting interval" in lit


def test_title_page_shows_substance_and_interval():
    body = skeleton(facts())["Title Page"]
    assert "Examplinib" in body and "2025-01-01" in body and "2025-12-31" in body


# --- label_changes in section 4 ---------------------------------------------------------
SEC4 = "4. Changes to Reference Safety Information"


def _change(text, loinc, jur="US", flags=()):
    key = f"dailymed:S#{loinc}#t#1" if loinc else "EMEA/H/C/1"
    return Claim(
        text=text,
        value="section_changed",
        method="computed",
        provenance=Provenance("dailymed_sections", "2026-06-30", None, key, jur),
        confidence=1.0,
        confidence_basis="rule",
        flags=tuple(flags),
    )


def _lookup4(changes: LookupResult, calls=None):
    base = make_lookup()

    def lookup(name, kwargs):
        if name == "label_changes":
            if calls is not None:
                calls.append(kwargs)
            return changes
        if name == "current_label":
            return LookupResult(
                (_claim("label section", "dailymed"),), Coverage(1, notes=(LABEL_GAP,))
            )
        return base(name, kwargs)

    return lookup


LABEL_GAP = "change history not determinable"


def _sec4(changes, calls=None):
    f = assemble_facts(
        _lookup4(changes, calls), substance_result(), START, END, tenant="t", caller="c"
    )
    return skeleton(f)[SEC4]


def test_pbrer_section4_uses_label_changes():
    calls: list = []
    body = _sec4(LookupResult((_change("US change", "34066-1"),), Coverage(1)), calls)
    assert calls[0]["from_date"] == START and calls[0]["to_date"] == END
    assert "US change [dailymed_sections, release 2026-06-30" in body


def test_pbrer_section4_lists_safety_first():
    other = _change("OTHER", "34068-7")
    # A W&P subsection coded 42229-5: safety by the flag of the row, not by its code.
    safety = _change("SAFETY", "42229-5", flags=("safety_section",))
    early = _change("EARLY", "34066-1", flags=("safety_section", "effective_before_period"))
    eu = _change("EUREV", None, "EU", flags=("effective_before_period",))
    notes = ("changes between release 2025-12-31 and 2026-06-30; rule", "a note")
    body = _sec4(LookupResult((eu, early, other, safety), Coverage(4, notes=notes)))
    lines = body.splitlines()
    idx = {
        k: next(i for i, ln in enumerate(lines) if ln.startswith(k))
        for k in (
            "SAFETY",
            "OTHER",
            pbrer.EARLY_HEADING,
            "EARLY",
            "EUREV",
            "label section",
            "changes between",
            "Coverage note: a note",
        )
    }
    assert idx["SAFETY"] < idx["OTHER"] < idx[pbrer.EARLY_HEADING] < idx["EARLY"]
    assert idx["EARLY"] < idx["EUREV"] < idx["label section"]
    assert idx["label section"] < idx["changes between"] < idx["Coverage note: a note"]


def test_pbrer_section4_no_early_heading_without_early_rows():
    body = _sec4(LookupResult((_change("X", "34066-1", flags=("safety_section",)),), Coverage(1)))
    assert pbrer.EARLY_HEADING not in body


def test_pbrer_section4_gap_note_only_without_history():
    with_hist = LookupResult((_change("X", "34066-1"),), Coverage(1))
    assert LABEL_GAP not in _sec4(with_hist)
    starts_later = LookupResult(
        (),
        Coverage(0, notes=("history starts 2026-03-31; changes before it are not determinable",)),
    )
    assert LABEL_GAP in _sec4(starts_later)
    starts_ok = LookupResult(
        (),
        Coverage(0, notes=("history starts 2025-02-01; changes before it are not determinable",)),
    )
    assert LABEL_GAP not in _sec4(starts_ok)
    none_kept = LookupResult((), Coverage(0, missing=("dailymed_sections",)))
    assert LABEL_GAP in _sec4(none_kept)
    # A lookup that did not run (time budget) shows no history: the gap note stays.
    not_run = LookupResult(
        (), Coverage(0, notes=("not run: time budget of 1 ms spent; no partial result",))
    )
    body = _sec4(not_run)
    assert LABEL_GAP in body and "not run: time budget" in body
