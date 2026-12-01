"""label_changes (migration 0020): the label changes between two kept DailyMed releases
(section fingerprints) and the EU revision dates (EMA medicines), as one jsonb envelope
(pg: episteme_test only).

Fixture: two kept releases of ``dailymed_sections``, R1 2026-01-31 and R2 2026-03-31 (each
with its label_section_release and label_release partition), for the metformin family
(substance 1; set B lists the salt UNII) and one aspirin label. The labels are found by the
UNIIs of each release's label_release rows: no DailyMed label_substance row is seeded, as in
production after a load dropped a label.

* setA: the boxed warning changes (safety) and a section is added, effective 2026-03-10.
* setB: the adverse reactions change (safety), effective 2026-01-20: before the period.
* setC: in R1 only (label removed; it has no current label_substance row).
* setD: a new SPL version with no section text change (version only).
* setE: two 42229-5 sections with no title, and a section inserted between them in R2.
* setF: the warnings and precautions change (safety), and so does its subsection
  5.3 Hepatotoxicity (coded 42229-5; safety by its W&P ancestor, safety_loinc 43685-7);
  no effective date in either release.
* setG: in R2 only (label added).
* setX: aspirin, changed: never in a metformin answer.

Two ``ema_medicines`` releases, 2026-01 and 2026-03: 000001 (name match) is revised, 000002
is not, 000003 (EPAR match, no name match) is not revised but was last updated in the
period, 000009 is aspirin, 000010 is avacopan (substance 4, added by one test only).
"""

from __future__ import annotations

import os
import secrets
from datetime import date

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from episteme.config import LABEL_SAFETY_LOINC
from episteme.data.dailymed import snapshot
from episteme.reference import api_settings

from ._pbrer_db import DB_DIR, add_release, grant_owner

pytestmark = pytest.mark.pg

R1, R2 = "2026-01-31", "2026-03-31"
FROM, TO = date(2026, 2, 1), date(2026, 3, 31)
NET = "net changes between two releases; a change made and undone between them is not visible"
EU_NOTE = "EU: revision date only; no section-level history"
EARLY = "effective before the period"

_BW = ("34066-1", "BOXED WARNING", "boxed warning")
_IND = ("34067-9", "INDICATIONS AND USAGE", "indications and usage")
_AR = ("34084-4", "ADVERSE REACTIONS", "adverse reactions")
_WP = ("43685-7", "WARNINGS AND PRECAUTIONS", "warnings and precautions")
_PI = ("34076-0", "PATIENT INFORMATION", "patient information")
_UNC = ("42229-5", "", "")
# A W&P subsection: its own code is not a safety code; its W&P ancestor is.
_HEP = ("42229-5", "5.3 Hepatotoxicity", "hepatotoxicity")
PROCESSING = "SPL version unchanged: processing change"


def _sec(set_id, version, eff, code, occurrence, text_hash, safety=None):
    """A label_section_release row. ``safety``: the stored safety_loinc (default: the
    row's own code when it is a safety code, as snapshot.fingerprint gives it)."""
    loinc, title, title_norm = code
    if safety is None and loinc in LABEL_SAFETY_LOINC:
        safety = loinc
    return (set_id, version, eff, loinc, title, title_norm, occurrence, text_hash, 10, safety)


_R1_ROWS = [
    _sec("setA", 1, date(2025, 12, 1), _BW, 1, "a-bw-1"),
    _sec("setA", 1, date(2025, 12, 1), _IND, 1, "a-ind"),
    _sec("setB", 3, date(2025, 11, 1), _AR, 1, "b-ar-1"),
    _sec("setC", 5, date(2025, 10, 1), _IND, 1, "c-ind"),
    _sec("setD", 1, date(2025, 9, 1), _IND, 1, "d-ind"),
    _sec("setE", 1, date(2025, 8, 1), _UNC, 1, "e-u1"),
    _sec("setE", 1, date(2025, 8, 1), _UNC, 2, "e-u2"),
    _sec("setF", 1, None, _WP, 1, "f-wp-1"),
    _sec("setF", 1, None, _HEP, 1, "f-hep-1", safety="43685-7"),
    _sec("setX", 1, date(2025, 7, 1), _AR, 1, "x-ar-1"),
]
_R2_ROWS = [
    _sec("setA", 2, date(2026, 3, 10), _BW, 1, "a-bw-2"),
    _sec("setA", 2, date(2026, 3, 10), _IND, 1, "a-ind"),
    _sec("setA", 2, date(2026, 3, 10), _PI, 1, "a-pi"),
    _sec("setB", 4, date(2026, 1, 20), _AR, 1, "b-ar-2"),
    _sec("setD", 2, date(2026, 3, 1), _IND, 1, "d-ind"),
    _sec("setE", 2, date(2026, 2, 20), _UNC, 1, "e-u1"),
    _sec("setE", 2, date(2026, 2, 20), _IND, 1, "e-ind"),
    _sec("setE", 2, date(2026, 2, 20), _UNC, 2, "e-u2"),
    _sec("setF", 2, None, _WP, 1, "f-wp-2"),
    _sec("setF", 2, None, _HEP, 1, "f-hep-2", safety="43685-7"),
    _sec("setG", 1, date(2026, 3, 5), _IND, 1, "g-ind"),
    _sec("setX", 2, date(2026, 3, 1), _AR, 1, "x-ar-2"),
]

# (set_id, loinc_code, title, change, safety_section, spl_version_before,
#  spl_version_after, effective_date, effective_before_period), in answer order.
_US_EXPECTED = [
    ("setA", "34066-1", "BOXED WARNING", "section_changed", True, 1, 2, "2026-03-10", False),
    ("setB", "34084-4", "ADVERSE REACTIONS", "section_changed", True, 3, 4, "2026-01-20", True),
    ("setF", "42229-5", "5.3 Hepatotoxicity", "section_changed", True, 1, 2, None, False),
    ("setF", "43685-7", "WARNINGS AND PRECAUTIONS", "section_changed", True, 1, 2, None, False),
    ("setA", "34076-0", "PATIENT INFORMATION", "section_added", False, 1, 2, "2026-03-10", False),
    ("setC", None, None, "label_removed", False, 5, None, None, False),
    ("setD", None, None, "version_only", False, 1, 2, "2026-03-01", False),
    ("setE", "34067-9", "INDICATIONS AND USAGE", "section_added", False, 1, 2, "2026-02-20", False),
    ("setG", None, None, "label_added", False, None, 1, "2026-03-05", False),
]
_US_KEYS = (
    "set_id",
    "loinc_code",
    "title",
    "change",
    "safety_section",
    "spl_version_before",
    "spl_version_after",
    "effective_date",
    "effective_before_period",
)


def _medicine(number, name, names, revision, updated):
    return {
        "record_key": f"EMEA/H/C/{number}",
        "jurisdiction": "EU",
        "substance_names": names,
        "payload": {
            "category": "Human",
            "name_of_medicine": name,
            "ema_product_number": f"EMEA/H/C/{number}",
            "revision_number": revision,
            "last_updated_date": updated,
        },
    }


_EU_BASE = [
    _medicine("000001", "Metforminum EU", ["metformin"], "5", "10/01/2026"),
    _medicine("000002", "Metformin Same", ["metformin hydrochloride"], "2", "01/06/2025"),
    _medicine("000003", "Glucophage EU", ["other name"], "4", "20/02/2026"),
    _medicine("000009", "Aspirin EU", ["aspirin"], "1", "01/12/2025"),
    _medicine("000010", "Tavneos", ["avacopan"], "7", "01/12/2025"),
]
_EU_END = [
    _medicine("000001", "Metforminum EU", ["metformin"], "6", "15/03/2026"),
    _medicine("000002", "Metformin Same", ["metformin hydrochloride"], "2", "01/06/2025"),
    _medicine("000003", "Glucophage EU", ["other name"], "4", "20/02/2026"),
    _medicine("000009", "Aspirin EU", ["aspirin"], "2", "01/03/2026"),
    _medicine("000010", "Tavneos", ["avacopan"], "8", "02/03/2026"),
]


# The UNIIs that each label lists (label_release.uniis).
_UNIIS = {
    "setA": ["UNIIMET01"],
    "setB": ["UNIIMET02"],
    "setC": ["UNIIMET01"],
    "setD": ["UNIIMET01"],
    "setE": ["UNIIMET01"],
    "setF": ["UNIIMET01"],
    "setG": ["UNIIMET01"],
    "setX": ["UNIIASP03"],
}


def _labels_of(rows: list[tuple]) -> list[tuple]:
    """The label_release rows (set_id, spl_version, effective_date, uniis) of section rows."""
    seen: dict[str, tuple] = {}
    for set_id_, version, eff, *_ in rows:
        seen.setdefault(set_id_, (set_id_, version, eff, _UNIIS[set_id_]))
    return list(seen.values())


def _release(
    conn, release_id: str, rows: list[tuple], *, latest: bool, labels: list[tuple] | None = None
) -> None:
    """A kept snapshot release: both partitions (the snapshot's DDL), their rows and the
    reg_release row. ``labels`` defaults to the labels of ``rows``."""
    with conn.cursor() as cur:
        for parent, part in (
            ("label_section_release", snapshot.partition_name(release_id)),
            ("label_release", snapshot.label_partition_name(release_id)),
        ):
            cur.execute(
                sql.SQL("CREATE TABLE {} PARTITION OF {} FOR VALUES IN ({})").format(
                    sql.Identifier("episteme", part),
                    sql.Identifier("episteme", parent),
                    sql.Literal(release_id),
                )
            )
        cur.executemany(
            "INSERT INTO episteme.label_release (release_id, set_id, spl_version, "
            "effective_date, uniis) VALUES (%s, %s, %s, %s, %s)",
            [(release_id, *lab) for lab in (_labels_of(rows) if labels is None else labels)],
        )
        cur.executemany(
            "INSERT INTO episteme.label_section_release (release_id, set_id, spl_version, "
            "effective_date, loinc_code, title, title_norm, occurrence, text_hash, n_chars, "
            "safety_loinc) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            [(release_id, *r) for r in rows],
        )
        cur.execute(
            "INSERT INTO episteme.reg_release (dataset, release_id, rows, status, is_latest) "
            "VALUES (%s, %s, %s, 'loaded', %s)",
            (snapshot.DATASET, release_id, len(rows), latest),
        )
    conn.commit()


def _seed(conn) -> None:
    _release(conn, R1, _R1_ROWS, latest=False)
    _release(conn, R2, _R2_ROWS, latest=True)
    with conn.cursor() as cur:
        # Only the EU label link (the EPAR route); the DailyMed labels are found through
        # label_release.
        cur.execute(
            "INSERT INTO episteme.label_substance (article_id, unii) VALUES "
            "('ema_epar:doc3', 'UNIIMET02')"
        )
        cur.execute(
            "INSERT INTO episteme.article_body (article_id, source, title, body_text) VALUES "
            "('dailymed:setA', 'dailymed', 'Metformin A tablets', 'x')"
        )
        cur.execute(
            "INSERT INTO episteme.articles (id, source, source_file, source_record_id, year) "
            "VALUES ('ema_epar:doc3', 'ema_epar', 'ema_epar/part-1.parquet', "
            "'EMEA/H/C/000003', 2024)"
        )
    conn.commit()
    add_release(conn, "ema_medicines", "2026-01", _EU_BASE, latest=False)
    add_release(conn, "ema_medicines", "2026-03", _EU_END, latest=True)


def _clear_bodies(conn) -> None:
    with conn.cursor() as cur:
        cur.execute("DELETE FROM episteme.article_body WHERE source = 'dailymed'")
    conn.commit()


@pytest.fixture
def db(ref_db, clean_substance):
    """ref_db (substances 1 metformin, 2 its salt, 3 aspirin), the API settings from
    config, and the fixture releases. ref_db's teardown drops the partitions;
    clean_substance clears the substance rows (also substance 4 of the EU-only test)."""
    api_settings.sync(ref_db)
    _clear_bodies(ref_db)
    _seed(ref_db)
    yield ref_db
    ref_db.rollback()
    _clear_bodies(ref_db)


def _call(conn, key, start, end) -> dict:
    with conn.cursor() as cur:
        cur.execute("SELECT episteme_api.label_changes(%s, %s::date, %s::date)", (key, start, end))
        (out,) = cur.fetchone()
    conn.rollback()
    return out


def _us(out) -> list[tuple]:
    return [tuple(r[k] for k in _US_KEYS) for r in out["rows"] if r["region"] == "us"]


def _eu(out) -> list[dict]:
    return [r for r in out["rows"] if r["region"] == "eu"]


def _set_limit(conn, family: str, value: int) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE episteme_api_internal.result_limit SET default_limit = %s, "
            "max_limit = greatest(max_limit, %s) WHERE family = %s",
            (value, value, family),
        )
    conn.commit()


# ---------------------------------------------------------------------------
# US rows
# ---------------------------------------------------------------------------
def test_label_changes_exact_rows(db):
    out = _call(db, 1, FROM, TO)
    assert _us(out) == _US_EXPECTED
    us = [r for r in out["rows"] if r["region"] == "us"]
    assert {(r["base_release"], r["end_release"]) for r in us} == {(R1, R2)}
    assert us[0]["product"] == "Metformin A tablets"
    # The claim text names the product (the stored label title) and the set id.
    assert us[0]["text"].startswith("Metformin A tablets setA section changed: section 34066-1")
    assert us[1]["text"].startswith("setB section changed")
    assert all(r["product"] is None for r in us if r["set_id"] != "setA")
    assert all(r["source"] == snapshot.DATASET and r["jurisdiction"] == "US" for r in us)
    assert all(r["confidence_basis"] == snapshot.CHANGE_RULE for r in us)
    assert us[0]["record_key"] == "dailymed:setA#34066-1#boxed warning#1"
    assert us[5]["record_key"] == "dailymed:setC"
    # The aspirin label is not in the metformin answer; the salt label (setB) is.
    assert "setX" not in {r["set_id"] for r in us}
    prov = out["provenance"]
    assert prov["change_rule"] == snapshot.CHANGE_RULE
    assert (prov["us"]["base_release"], prov["us"]["end_release"]) == (R1, R2)
    assert (prov["eu"]["base_release"], prov["eu"]["end_release"]) == ("2026-01", "2026-03")
    assert out["notes"] == [NET, EU_NOTE]
    assert out["matched"] == len(out["rows"]) == 11
    assert out["missing"] == []


def test_label_changes_removed_label_found_without_current_link(db):
    """A label linked in the base release and absent from the end release is one
    label_removed row, though today's label_substance has no row for it."""
    with db.cursor() as cur:
        cur.execute(
            "SELECT count(*) FROM episteme.label_substance WHERE article_id LIKE 'dailymed:%'"
        )
        assert cur.fetchone()[0] == 0
    db.rollback()
    rows = [r for r in _call(db, 1, FROM, TO)["rows"] if r["set_id"] == "setC"]
    assert [(r["change"], r["spl_version_before"], r["spl_version_after"]) for r in rows] == [
        ("label_removed", 5, None)
    ]


def test_label_changes_relinked_label_is_compared_not_removed(db):
    """A label in both releases whose UNII link is only in the base release is compared
    (its sections), not reported as removed or added."""
    with db.cursor() as cur:
        cur.execute(
            "UPDATE episteme.label_release SET uniis = '{}' "
            "WHERE release_id = %s AND set_id = 'setB'",
            (R2,),
        )
    db.commit()
    rows = [r for r in _call(db, 1, FROM, TO)["rows"] if r["set_id"] == "setB"]
    assert [r["change"] for r in rows] == ["section_changed"]


def test_label_changes_safety_first_order(db):
    us = _us(_call(db, 1, FROM, TO))
    flags = [r[4] for r in us]
    assert flags == sorted(flags, reverse=True)
    assert [r[0] for r in us if r[4]] == ["setA", "setB", "setF", "setF"]
    # Only one 'added' row for the label that repeats 42229-5 (identity is stable).
    assert [r for r in us if r[0] == "setE"] == [_US_EXPECTED[7]]


def test_label_changes_subsection_of_a_safety_section_is_safety(db):
    """A change in a W&P subsection coded 42229-5 is a safety change (stored safety_loinc
    of its W&P ancestor), not an 'other' change."""
    rows = [r for r in _call(db, 1, FROM, TO)["rows"] if r["loinc_code"] == "42229-5"]
    assert [(r["set_id"], r["title"], r["safety_section"]) for r in rows] == [
        ("setF", "5.3 Hepatotoxicity", True)
    ]


def test_label_changes_removed_section_takes_the_base_safety_flag(db):
    with db.cursor() as cur:
        cur.execute(
            "DELETE FROM episteme.label_section_release WHERE release_id = %s "
            "AND set_id = 'setF' AND title_norm = 'hepatotoxicity'",
            (R2,),
        )
    db.commit()
    rows = [r for r in _call(db, 1, FROM, TO)["rows"] if r["loinc_code"] == "42229-5"]
    assert [(r["change"], r["safety_section"]) for r in rows] == [("section_removed", True)]


def test_label_changes_same_version_is_a_processing_change(db):
    """A section hash that differs while the SPL version is the same: the label was not
    revised; the fingerprint changed (a parser or normalise change). Reported apart."""
    with db.cursor() as cur:
        for table in ("label_section_release", "label_release"):
            cur.execute(
                sql.SQL(
                    "UPDATE {} SET spl_version = 3 WHERE release_id = %s AND set_id = 'setB'"
                ).format(sql.Identifier("episteme", table)),
                (R2,),
            )
    db.commit()
    out = _call(db, 1, FROM, TO)
    (b,) = [r for r in out["rows"] if r["set_id"] == "setB"]
    assert (b["change"], b["spl_version_before"], b["spl_version_after"]) == (
        "processing_change",
        3,
        3,
    )
    assert PROCESSING in b["notes"]
    assert out["notes"].count(PROCESSING) == 1


def test_label_changes_history_starts_note(db):
    out = _call(db, 1, date(2025, 12, 1), TO)
    assert out["notes"][0] == f"history starts {R1}; changes before it are not determinable"
    assert [r[:4] for r in _us(out)] == [r[:4] for r in _US_EXPECTED]
    assert out["provenance"]["us"]["base_release"] == R1


def test_label_changes_one_release_note(db):
    out = _call(db, 1, FROM, date(2026, 2, 28))
    assert "one release only in the period" in out["notes"]
    assert NET not in out["notes"]
    assert _us(out) == []
    # EU: both bracketing releases are 2026-01; only the update date in the period counts.
    assert [r["product_number"] for r in _eu(out)] == ["EMEA/H/C/000003"]


def test_label_changes_history_ends_note(db):
    out = _call(db, 1, FROM, date(2026, 6, 30))
    assert f"history ends {R2}" in out["notes"]
    assert f"changes after {R2} up to 2026-06-30 are not covered" in out["notes"]
    assert _us(out) == _US_EXPECTED


def test_label_changes_uncovered_tail_note(db):
    # One release in the period, earlier than its end: the tail is named.
    out = _call(db, 1, FROM, date(2026, 2, 28))
    assert f"changes after {R1} up to 2026-02-28 are not covered" in out["notes"]
    # The end release is the period end: no such note.
    assert not any("are not covered" in n for n in _call(db, 1, FROM, TO)["notes"])
    assert PROCESSING not in _call(db, 1, FROM, TO)["notes"]


def test_label_changes_us_period_before_first_release(db):
    out = _call(db, 1, date(2025, 6, 1), date(2025, 12, 15))
    assert "US: no release on or before 2025-12-15" in out["notes"]
    assert _us(out) == []


def test_label_changes_effective_before_period_flag(db):
    us = [r for r in _call(db, 1, FROM, TO)["rows"] if r["region"] == "us"]
    early = [r for r in us if r["effective_before_period"]]
    assert [(r["set_id"], r["effective_date"]) for r in early] == [("setB", "2026-01-20")]
    assert early[0]["notes"] == [EARLY]
    assert all(r["notes"] == [] for r in us if not r["effective_before_period"])
    # A period that starts earlier keeps the row and drops the flag.
    later = _call(db, 1, date(2026, 1, 1), TO)
    assert not any(r["effective_before_period"] for r in later["rows"] if r["region"] == "us")


def test_label_changes_unknown_effective_date(db):
    us = [r for r in _call(db, 1, FROM, TO)["rows"] if r["region"] == "us"]
    (f,) = [r for r in us if r["set_id"] == "setF" and r["loinc_code"] == "43685-7"]
    assert f["effective_date"] is None
    assert f["effective_before_period"] is False
    assert f["notes"] == []
    assert "effective unknown" in f["text"]


# ---------------------------------------------------------------------------
# EU rows
# ---------------------------------------------------------------------------
def test_label_changes_eu_rows_and_note(db):
    out = _call(db, 1, FROM, TO)
    eu = _eu(out)
    assert [
        (
            r["product_number"],
            r["product"],
            r["change"],
            r["revision_number"],
            r["last_updated_date"],
            r["match_basis"],
            r["base_release"],
            r["end_release"],
        )
        for r in eu
    ] == [
        (
            "EMEA/H/C/000001",
            "Metforminum EU",
            "eu_revised",
            "6",
            "2026-03-15",
            "name",
            "2026-01",
            "2026-03",
        ),
        (
            "EMEA/H/C/000003",
            "Glucophage EU",
            "eu_revised",
            "4",
            "2026-02-20",
            "epar",
            "2026-01",
            "2026-03",
        ),
    ]
    assert all(r["notes"] == [EU_NOTE] for r in eu)
    assert all(r["set_id"] is None and r["loinc_code"] is None for r in eu)
    assert all(r["jurisdiction"] == "EU" and r["source"] == "ema_medicines" for r in eu)
    assert eu[0]["text"].startswith("EU product information revised on 2026-03-15")
    assert "revision 6" in eu[0]["text"]
    # The text states which match found the product (spec 6.4).
    assert eu[0]["text"].endswith("matched by name")
    assert eu[1]["text"].endswith("matched by EPAR")
    # The US rows come first, the EU rows last.
    assert [r["region"] for r in out["rows"]][-2:] == ["eu", "eu"]


def test_label_changes_eu_history_starts_note(db):
    """No EMA medicines release on or before the period start: the first one is the base,
    and a note says so (no silent fallback)."""
    out = _call(db, 1, date(2025, 12, 1), TO)
    assert "EU history starts 2026-01" in out["notes"]
    assert out["provenance"]["eu"]["base_release"] == "2026-01"


def test_label_changes_eu_no_release_before_period_end(db):
    """No EMA medicines release on or before the period end: no EU comparison, a note."""
    out = _call(db, 1, date(2025, 6, 1), date(2025, 12, 15))
    assert _eu(out) == []
    assert "EU: no release on or before 2025-12-15" in out["notes"]
    assert EU_NOTE not in out["notes"]


def test_label_changes_eu_only(db):
    """A substance with EU products and no DailyMed label: only EU rows, no error."""
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO episteme.substance (substance_key, unii, preferred_name, moiety_key) "
            "VALUES (4, 'UNIIAVA04', 'Avacopan', 4)"
        )
        cur.execute(
            "INSERT INTO episteme.substance_xref "
            "(substance_key, id_type, id_value, method, confidence, source) VALUES "
            "(4, 'name', 'avacopan', 'normalised_name', 1.0, 'fda_substance')"
        )
    db.commit()
    out = _call(db, 4, FROM, TO)
    assert [r["region"] for r in out["rows"]] == ["eu"]
    assert out["rows"][0]["product_number"] == "EMEA/H/C/000010"
    assert out["rows"][0]["match_basis"] == "name"
    assert out["notes"] == [NET, EU_NOTE]
    assert out["missing"] == []


# ---------------------------------------------------------------------------
# Refusals, caps, budget, repeatability
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("start", "end"),
    [(date(2026, 3, 1), date(2026, 2, 1)), (None, TO), (FROM, None), (None, None)],
)
def test_label_changes_bad_period(db, start, end):
    out = _call(db, 1, start, end)
    assert out["rows"] == []
    assert len(out["notes"]) == 1
    assert out["notes"][0].startswith("period not valid: ")
    assert out["matched"] == 0


def test_label_changes_unknown_substance(db):
    out = _call(db, 999, FROM, TO)
    assert out["rows"] == [] and out["notes"] == ["substance 999 not found"]


def test_label_changes_truncates(db):
    _set_limit(db, "label_changes", 3)
    try:
        out = _call(db, 1, FROM, TO)
    finally:
        api_settings.sync(db)
    assert [tuple(r[k] for k in _US_KEYS) for r in out["rows"]] == _US_EXPECTED[:3]
    assert out["notes"][-1] == "truncated: 3 of 11"
    assert out["matched"] == 3


def test_internal_label_changes_is_complete(db):
    """The complete function (the Python lookup) has no cap; the public one cuts."""
    _set_limit(db, "label_changes", 3)
    try:
        with db.cursor() as cur:
            cur.execute(
                "SELECT episteme_api_internal.label_changes(%s, %s::date, %s::date)", (1, FROM, TO)
            )
            (full,) = cur.fetchone()
        db.rollback()
        capped = _call(db, 1, FROM, TO)
    finally:
        api_settings.sync(db)
    assert len(full["rows"]) == full["matched"] == 11
    assert not any(n.startswith("truncated:") for n in full["notes"])
    assert capped["rows"] == full["rows"][:3]
    assert capped["notes"] == [*full["notes"], "truncated: 3 of 11"]
    assert {k: v for k, v in capped.items() if k not in ("rows", "notes", "matched")} == {
        k: v for k, v in full.items() if k not in ("rows", "notes", "matched")
    }


def test_label_changes_budget_spent_gives_no_rows(db):
    _set_limit(db, "time_budget_ms", 1)
    try:
        with db.cursor() as cur:
            cur.execute(
                "SELECT episteme_api.label_changes("
                "CASE WHEN s.z IS NOT NULL THEN 1 END, %s::date, %s::date) "
                "FROM (SELECT pg_sleep(0.05) IS NULL) AS s(z)",
                (FROM, TO),
            )
            (out,) = cur.fetchone()
        db.rollback()
    finally:
        api_settings.sync(db)
    assert out["rows"] == []
    assert out["notes"] == ["not run: time budget of 1 ms spent; no partial result"]


def test_label_changes_repeatable(db):
    assert _call(db, 1, FROM, TO) == _call(db, 1, FROM, TO)
    # The salt gives the same family, so the same answer.
    assert _call(db, 2, FROM, TO) == _call(db, 1, FROM, TO)


# ---------------------------------------------------------------------------
# The reader role (as test_api_passages: a throwaway LOGIN member of episteme_api_reader)
# ---------------------------------------------------------------------------
def _su_dsn() -> str:
    parts = conninfo_to_dict(os.environ["TEST_PG_DSN"])
    with psycopg.connect(make_conninfo(**parts)) as conn:
        if conn.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user").fetchone()[0]:
            return make_conninfo(**parts)
    pw = os.environ.get("POSTGRES_SUPERUSER_PASSWORD")
    if not pw:
        pytest.skip("POSTGRES_SUPERUSER_PASSWORD not set: the grants file needs a superuser")
    parts["user"] = os.environ.get("POSTGRES_SUPERUSER") or "postgres"
    parts["password"] = pw
    return make_conninfo(**parts)


def test_pipeline_role_calls_internal_label_changes(db):
    """episteme_app (the Python lookups) executes the complete function, not the public one."""
    su_dsn = _su_dsn()
    with psycopg.connect(su_dsn, autocommit=False) as su:
        su.execute((DB_DIR / "grants" / "0015_api_roles.sql").read_text(encoding="utf-8"))
        su.commit()
    grant_owner(db)
    with psycopg.connect(su_dsn, autocommit=False) as su:
        if su.execute("SELECT to_regrole('episteme_app') IS NULL").fetchone()[0]:
            pytest.skip("role episteme_app does not exist")
        su.execute("SET ROLE episteme_app")
        (out,) = su.execute(
            "SELECT episteme_api_internal.label_changes(%s, %s::date, %s::date)", (1, FROM, TO)
        ).fetchone()
        assert _us(out) == _US_EXPECTED
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            su.execute("SELECT episteme_api.label_changes(%s, %s::date, %s::date)", (1, FROM, TO))
        su.rollback()


def test_reader_can_call_label_changes(db):
    su_dsn = _su_dsn()
    with psycopg.connect(su_dsn, autocommit=False) as su:
        su.execute((DB_DIR / "grants" / "0015_api_roles.sql").read_text(encoding="utf-8"))
        su.commit()
    grant_owner(db)
    role = f"episteme_api_reader_t_{secrets.token_hex(4)}"
    password = secrets.token_urlsafe(24)
    with psycopg.connect(su_dsn, autocommit=True) as su:
        su.execute(
            sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                sql.Identifier(role), sql.Literal(password)
            )
        )
        su.execute(sql.SQL("GRANT episteme_api_reader TO {}").format(sql.Identifier(role)))
    parts = conninfo_to_dict(os.environ["TEST_PG_DSN"])
    parts.update(user=role, password=password)
    try:
        with psycopg.connect(make_conninfo(**parts), autocommit=False) as reader:
            as_reader = _call(reader, 1, FROM, TO)
            # The reader reads no table itself and cannot call the complete function.
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                reader.execute("SELECT count(*) FROM episteme.label_section_release")
            reader.rollback()
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                reader.execute(
                    "SELECT episteme_api_internal.label_changes(%s, %s::date, %s::date)",
                    (1, FROM, TO),
                )
            reader.rollback()
    finally:
        with psycopg.connect(su_dsn, autocommit=True) as su:
            su.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
            su.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))
    assert as_reader == _call(db, 1, FROM, TO)
    assert _us(as_reader) == _US_EXPECTED
    with db.cursor() as cur:
        cur.execute(
            "SELECT has_table_privilege('episteme_api_owner', t, 'SELECT') "
            "FROM unnest(ARRAY['episteme.label_section_release', 'episteme.label_release']) AS t"
        )
        owner_reads = [r[0] for r in cur.fetchall()]
    db.rollback()
    assert owner_reads == [True, True]
