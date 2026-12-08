"""``tool_question_seeds`` on episteme_test (pg).

Reuses the reference fixtures ``ref_schema``/``ref_db`` (tests/reference/conftest.py): the
schema is rebuilt once per module, ``ref_db`` clears the tables and adds three substances
(1 Metformin, 2 Metformin Hydrochloride, 3 Aspirin); ``clean_substance`` clears them after.
"""

from __future__ import annotations

import pytest

from episteme.sft.trajectories import tool_question_seeds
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


def _seed_rows(conn) -> None:
    with conn.cursor() as cur:
        rows = [(k, unii, name) for k, (unii, name) in _LABELLED.items()]
        rows.append(_UNLABELLED)
        cur.executemany(
            "INSERT INTO episteme.substance (substance_key, unii, preferred_name, moiety_key) "
            "VALUES (%s, %s, %s, %s)",
            [(k, unii, name, k) for k, unii, name in rows],
        )
        # Metformin and Metformin Hydrochloride (from ref_db) get labels too; both are
        # excluded below ("metformin" as a whole word).
        labels = [*(unii for unii, _ in _LABELLED.values()), "UNIIMET01", "UNIIMET02"]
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
    assert set(names) <= labelled - {"Warfarin"}
    assert not any("metformin" in n.lower() or "warfarin" in n.lower() for n in names)
    assert "Unlabelled Substance" not in names and "Aspirin" not in names
    assert len({r["id"] for r in rows}) == len(rows)
    assert [r["topic"] for r in lit] == ["A title", "Other"]
    assert all(set(r) == {"id", "kind", "topic"} for r in rows)

    # Deterministic for a fixed seed; the full ordering is md5(preferred_name || seed).
    again = tool_question_seeds(ref_db, 3, ["A title", "Other"], exclude, seed=7)
    assert [r["topic"] for r in again if r["kind"] == "drug_fact"] == names
    every = tool_question_seeds(ref_db, 10, [], exclude, seed=7)
    with ref_db.cursor() as cur:
        cur.execute(
            "SELECT n FROM unnest(%s::text[]) AS n ORDER BY md5(n || '7'), n",
            ([r["topic"] for r in every],),
        )
        expected = [r[0] for r in cur.fetchall()]
    assert [r["topic"] for r in every] == expected
    # 5 labelled + Metformin + Metformin Hydrochloride, minus Warfarin and both Metformins.
    assert len(every) == 4
    assert not any("metformin" in r["topic"].lower() for r in every)
