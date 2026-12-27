"""``tool_question_seeds`` on episteme_test (pg).

Reuses the reference fixtures ``ref_schema``/``ref_db`` (tests/reference/conftest.py): the
schema is rebuilt once per module, ``ref_db`` clears the tables and adds three substances
(1 Metformin, 2 Metformin Hydrochloride, 3 Aspirin); ``clean_substance`` clears them after.
"""

from __future__ import annotations

import pytest

from episteme.sft.trajectories import tool_question_seeds
from reference._pbrer_db import add_release
from reference.conftest import ref_db, ref_schema  # noqa: F401  (pg fixtures)

# Substances with a label row (by UNII), and one without.
_LABELLED = {
    10: ("UNIIT10", "Lisinopril"),
    11: ("UNIIT11", "Warfarin"),
    12: ("UNIIT12", "Tramadol"),
    13: ("UNIIT13", "Ondansetron"),
    14: ("UNIIT14", "Amiodarone"),
}
_UNLABELLED = (15, "UNIIT15", "Unlabelled Substance")
# Labelled, but no marketing record (16), or a record only in a release that is not the
# latest (17): neither is a seed.
_NO_RECORD = (16, "UNIIT16", "Sertraline")
_OLD_RECORD_ONLY = (17, "UNIIT17", "Citalopram")
# Labelled, no record under their own name; found as reg_lookup finds them: by a 'name'
# xref row (18), or by a family member (same moiety_key) that has a record (19 -> 20).
_BY_XREF = (18, "UNIIT18", "Fluoxetine Hydrochloride")
_BY_FAMILY = (19, "UNIIT19", "Bupropion Hydrochloride")
_FAMILY_MOIETY = (20, "UNIIT20", "Bupropion")


def _seed_rows(conn) -> None:
    with conn.cursor() as cur:
        rows = [(k, unii, name) for k, (unii, name) in _LABELLED.items()]
        rows += [_UNLABELLED, _NO_RECORD, _OLD_RECORD_ONLY, _BY_XREF, _BY_FAMILY, _FAMILY_MOIETY]
        cur.executemany(
            "INSERT INTO episteme.substance (substance_key, unii, preferred_name, moiety_key) "
            "VALUES (%s, %s, %s, %s)",
            [(k, unii, name, 20 if k in (19, 20) else k) for k, unii, name in rows],
        )
        cur.execute(
            "INSERT INTO episteme.substance_xref "
            "(substance_key, id_type, id_value, method, confidence, source) "
            "VALUES (18, 'name', 'fluoxetine', 'normalised_name', 1.0, 'fda_substance')"
        )
        # Metformin and Metformin Hydrochloride (from ref_db) get labels too; both are
        # excluded below ("metformin" as a whole word).
        labels = [
            *(unii for unii, _ in _LABELLED.values()),
            "UNIIMET01",
            "UNIIMET02",
            _NO_RECORD[1],
            _OLD_RECORD_ONLY[1],
            _BY_XREF[1],
            _BY_FAMILY[1],
        ]
        cur.executemany(
            "INSERT INTO episteme.label_substance (article_id, unii, ndc_product) "
            "VALUES (%s, %s, NULL)",
            [(f"dailymed:set-{u}", u) for u in labels],
        )
        # Two label rows for one substance: still one seed row.
        cur.execute(
            "INSERT INTO episteme.label_substance (article_id, unii, ndc_product) "
            "VALUES ('dailymed:set-extra', 'UNIIT10', NULL)"
        )
    conn.commit()
    # Marketing records: names as episteme_api_internal.norm_name gives (lower case).
    # The unlabelled substance has a record too: the label row is still required.
    latest = ["lisinopril", "warfarin", "ondansetron", "amiodarone", "unlabelled substance"]
    latest += ["metformin", "metformin hydrochloride", "fluoxetine", "bupropion"]
    add_release(
        conn,
        "fda_drugsfda",
        "r2",
        [{"record_key": f"k{i}", "substance_names": [n]} for i, n in enumerate(latest)],
        latest=True,
    )
    add_release(
        conn,
        "fda_drugsfda",
        "r1",
        [{"record_key": "old", "substance_names": ["citalopram"]}],
        latest=False,
    )
    add_release(
        conn,
        "ema_medicines",
        "r1",
        [{"record_key": "t", "substance_names": ["tramadol"], "jurisdiction": "EU"}],
        latest=True,
    )


@pytest.mark.pg
def test_tool_question_seeds_drug_rows(ref_db):  # noqa: F811
    _seed_rows(ref_db)
    exclude = {"METFORMIN", "warfarin"}
    rows = tool_question_seeds(ref_db, 3, ["A title", "A title", "Other"], exclude, seed=7)
    drug = [r for r in rows if r["kind"] == "drug_fact"]
    lit = [r for r in rows if r["kind"] == "literature"]
    assert len(drug) == 3
    names = [r["topic"] for r in drug]
    assert len(set(names)) == 3
    labelled = {name for _, name in _LABELLED.values()}
    allowed = (labelled - {"Warfarin"}) | {_BY_XREF[2], _BY_FAMILY[2]}
    assert set(names) <= allowed
    assert not any("metformin" in n.lower() or "warfarin" in n.lower() for n in names)
    assert "Unlabelled Substance" not in names and "Aspirin" not in names
    assert "Sertraline" not in names and "Citalopram" not in names
    assert len({r["id"] for r in rows}) == len(rows)
    assert [r["topic"] for r in lit] == ["A title", "Other"]
    assert all(set(r) == {"id", "kind", "topic"} for r in rows)

    # Deterministic for a fixed seed; the full ordering is md5(preferred_name || seed).
    again = tool_question_seeds(ref_db, 3, ["A title", "Other"], exclude, seed=7)
    assert [r["topic"] for r in again if r["kind"] == "drug_fact"] == names
    # Asking for more drug seeds than pass raises (no silent shortfall).
    with pytest.raises(ValueError, match="drug seeds"):
        tool_question_seeds(ref_db, 10, [], exclude, seed=7)
    every = tool_question_seeds(ref_db, 6, [], exclude, seed=7)
    with ref_db.cursor() as cur:
        cur.execute(
            "SELECT n FROM unnest(%s::text[]) AS n ORDER BY md5(n || '7'), n",
            ([r["topic"] for r in every],),
        )
        expected = [r[0] for r in cur.fetchall()]
    assert [r["topic"] for r in every] == expected
    # 5 labelled + Metformin + Metformin Hydrochloride, minus Warfarin and both Metformins.
    # Plus the xref match (Fluoxetine Hydrochloride) and the family match (Bupropion
    # Hydrochloride); Bupropion itself has no label row.
    assert len(every) == 6
    assert {r["topic"] for r in every} == (labelled - {"Warfarin"}) | {
        "Fluoxetine Hydrochloride",
        "Bupropion Hydrochloride",
    }
    assert not any("metformin" in r["topic"].lower() for r in every)
