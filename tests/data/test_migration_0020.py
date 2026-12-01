"""Migration 0020 (label_section_release and label_release, the tables of the label change
history, and the label_changes lookup): text checks (non-pg) and an idempotent apply (pg:
episteme_test only)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from episteme import config
from episteme.data.dailymed import snapshot
from episteme.ops import gate_migrations

_DB_DIR = Path(__file__).resolve().parents[2] / "src/episteme/data/db"
_MIGRATION = _DB_DIR / "migrations" / "0020_label_history.sql"
_TABLE_RE = re.compile(
    r"CREATE TABLE IF NOT EXISTS episteme\.label_section_release \(.*?\) PARTITION BY LIST "
    r"\(release_id\);",
    re.S,
)
_INDEX_RE = re.compile(r"CREATE INDEX IF NOT EXISTS label_section_release_set_id_idx.*?;", re.S)
_LABEL_TABLE_RE = re.compile(
    r"CREATE TABLE IF NOT EXISTS episteme\.label_release \(.*?\) PARTITION BY LIST "
    r"\(release_id\);",
    re.S,
)
_LABEL_INDEX_RE = re.compile(r"CREATE INDEX IF NOT EXISTS label_release_uniis_idx.*?;", re.S)
_FUNCTION = re.compile(
    r"CREATE OR REPLACE FUNCTION (episteme_api(?:_internal)?\.\w+)\((.*?)\$\$(.*?)\$\$;", re.S
)
_COLUMNS = [
    ("release_id", "text NOT NULL"),
    ("set_id", "text NOT NULL"),
    ("spl_version", "int  NOT NULL"),
    ("effective_date", "date"),
    ("loinc_code", "text NOT NULL"),
    ("title", "text NOT NULL"),
    ("title_norm", "text NOT NULL"),
    ("occurrence", "int  NOT NULL"),
    ("text_hash", "text NOT NULL"),
    ("n_chars", "int  NOT NULL"),
    ("safety_loinc", "text"),
]


def table_ddl() -> str:
    """The table and index statements of 0020 (the pg tests apply them alone)."""
    text = _MIGRATION.read_text(encoding="utf-8")
    table, index = _TABLE_RE.search(text), _INDEX_RE.search(text)
    assert table and index
    return table.group(0) + "\n" + index.group(0)


def test_migration_0020_text():
    text = _MIGRATION.read_text(encoding="utf-8")
    assert text.count("BEGIN;") == 1 and text.rstrip().endswith("COMMIT;")
    ddl = table_ddl()
    assert ") PARTITION BY LIST (release_id);" in ddl
    assert "PRIMARY KEY (release_id, set_id, loinc_code, title_norm, occurrence)" in ddl
    for name, decl in _COLUMNS:
        assert re.search(rf"^\s+{name}\s+{re.escape(decl)},?$", ddl, re.M), name
    assert "ON episteme.label_section_release (set_id);" in ddl


def test_migration_0020_label_release_text():
    text = _MIGRATION.read_text(encoding="utf-8")
    ddl = _LABEL_TABLE_RE.search(text).group(0)
    assert "PRIMARY KEY (release_id, set_id)" in ddl
    for name, decl in (
        ("release_id", "text   NOT NULL"),
        ("set_id", "text   NOT NULL"),
        ("spl_version", "int    NOT NULL"),
        ("effective_date", "date"),
        ("uniis", "text[] NOT NULL"),
    ):
        assert re.search(rf"^\s+{name}\s+{re.escape(decl)},?$", ddl, re.M), name
    assert "ON episteme.label_release USING gin (uniis);" in _LABEL_INDEX_RE.search(text).group(0)


def test_0020_gate_marker():
    assert gate_migrations.MIGRATION_MARKERS["0020_label_history.sql"] == [
        "table:episteme.label_section_release",
        "table:episteme.label_release",
        "function:episteme_api.label_changes(bigint, date, date)",
    ]


def test_schema_sql_carries_the_0020_table():
    schema = (_DB_DIR / "schema.sql").read_text(encoding="utf-8")
    text = _MIGRATION.read_text(encoding="utf-8")
    for pattern in (_TABLE_RE, _INDEX_RE, _LABEL_TABLE_RE, _LABEL_INDEX_RE):
        assert pattern.search(text).group(0) in schema
    assert schema.count("CREATE TABLE IF NOT EXISTS episteme.label_section_release (") == 1
    assert schema.count("CREATE TABLE IF NOT EXISTS episteme.label_release (") == 1


def _functions(path: Path) -> dict[str, str]:
    return {m.group(1): m.group(0) for m in _FUNCTION.finditer(path.read_text(encoding="utf-8"))}


def _header(text: str) -> str:
    return text.split("$$", 1)[0]


def _body(text: str) -> str:
    """The function body without its -- comments."""
    return "\n".join(ln.split("--", 1)[0] for ln in text.split("$$", 1)[1].splitlines())


def test_label_changes_is_security_definer_with_search_path():
    fns = _functions(_MIGRATION)
    assert set(fns) == {
        "episteme_api.label_changes",
        "episteme_api_internal.label_changes",
        "episteme_api_internal.dmy_date",
    }
    for name in ("episteme_api.label_changes", "episteme_api_internal.label_changes"):
        head = _header(fns[name])
        assert "p_substance_key bigint, p_from date, p_to date" in head, name
        assert "RETURNS jsonb" in head, name
        assert "LANGUAGE plpgsql STABLE SECURITY DEFINER" in head, name
        assert "\nSET search_path = pg_catalog, pg_temp\n" in head, name
    helper = _header(fns["episteme_api_internal.dmy_date"])
    assert "\nSET search_path = pg_catalog, pg_temp\n" in helper
    assert "SECURITY DEFINER" not in helper  # it reads no table


def test_public_label_changes_delegates_and_caps():
    body = _body(_functions(_MIGRATION)["episteme_api.label_changes"])
    assert "episteme_api_internal.label_changes(p_substance_key, p_from, p_to)" in body
    assert "episteme_api_internal.limit_for('label_changes')" in body
    assert "'truncated: %s of %s'" in body
    # The logic is in the complete function only.
    assert "episteme." not in body.replace("episteme_api", "")


def test_label_changes_states_the_rule_and_the_notes():
    body = _body(_functions(_MIGRATION)["episteme_api_internal.label_changes"])
    assert f"'{snapshot.CHANGE_RULE}'" in body
    for note in (
        "'history starts %s; changes before it are not determinable'",
        "'one release only in the period'",
        "'history ends %s'",
        "'effective before the period'",
        "'EU: revision date only; no section-level history'",
        "'net changes between two releases; a change made and undone between them is not visible'",
        "'EU history starts %s'",
        "'EU: no release on or before %s'",
        "'US: no release on or before %s'",
        "'changes after %s up to %s are not covered'",
        "'SPL version unchanged: processing change'",
    ):
        assert note in body, note
    for change in (
        "section_changed",
        "section_added",
        "section_removed",
        "label_added",
        "label_removed",
        "version_only",
        "eu_revised",
        "processing_change",
    ):
        assert f"'{change}'" in body, change
    # The safety flag is the stored nearest safety ancestor (snapshot.fingerprint), not the
    # row's own code: a W&P subsection coded 42229-5 is a safety change.
    assert "safety_loinc IS NOT NULL" in body
    assert "loinc_code = ANY" not in body
    # The claim text names the product and, for EU rows, the match basis.
    assert "', matched by '" in body and "k.product" in body
    # Kept releases of the snapshot dataset; the time budget and the row cap.
    assert f"'{snapshot.DATASET}'" in body
    assert "episteme_api_internal.limit_for('time_budget_ms')" in body
    # The complete function has no cap (the public one caps).
    assert "limit_for('label_changes')" not in body
    # Partition pruning: the release ids are literals in the dynamic SQL.
    assert "r.release_id = %L" in body and "l.release_id = %L" in body
    # The labels of each release come from label_release (not today's label_substance).
    assert "FROM episteme.label_release l" in body and "l.uniis && $1" in body
    assert "starts_with(ls.article_id, 'dailymed:')" not in body


def test_label_changes_safety_codes_equal_config():
    body = _body(_functions(_MIGRATION)["episteme_api_internal.label_changes"])
    m = re.search(r"c_safety\s+constant text\[\] := ARRAY\[(.*?)\];", body, re.S)
    assert m, "label_changes needs the c_safety array"
    assert tuple(re.findall(r"'([0-9-]+)'", m.group(1))) == config.LABEL_SAFETY_LOINC


def test_0020_seeds_the_label_changes_limit():
    text = _MIGRATION.read_text(encoding="utf-8")
    block = re.search(
        r"INSERT INTO episteme_api_internal\.result_limit.*?VALUES(.*?)ON CONFLICT", text, re.S
    )
    assert block, "0020 must seed result_limit"
    seeded = {
        m.group(1): (int(m.group(2)), int(m.group(3)))
        for m in re.finditer(r"\('(\w+)',\s*(\d+),\s*(\d+)\)", block.group(1))
    }
    assert seeded == {"label_changes": config.API_RESULT_LIMITS["label_changes"]}
    assert config.API_RESULT_LIMITS["label_changes"] == (200, 2000)


def test_snapshot_names_match_the_migration():
    text = _MIGRATION.read_text(encoding="utf-8")
    assert f"episteme.{snapshot.LABEL_TABLE} (" in text
    assert snapshot.label_partition_name("2026-11-10") == "label_release_20261110"
    assert "label_release_<yyyymmdd>" in text


def test_schema_sql_carries_the_0020_functions():
    schema = _functions(_DB_DIR / "schema.sql")
    for name, text in _functions(_MIGRATION).items():
        assert schema.get(name) == text, name


# ---------------------------------------------------------------------------
# pg (run by the controller)
# ---------------------------------------------------------------------------
@pytest.mark.pg
def test_0020_applies_twice_and_partitions_get_the_index(pg_conn):
    from ._graph_schema import setup_graph_schema

    setup_graph_schema(pg_conn)  # schema.sql already holds the table (the mirror)
    with pg_conn.cursor() as cur:
        cur.execute("DROP TABLE IF EXISTS episteme.label_section_release CASCADE")
        cur.execute("DROP TABLE IF EXISTS episteme.label_release CASCADE")
    pg_conn.commit()
    for _ in range(2):
        with pg_conn.cursor() as cur:
            cur.execute(_MIGRATION.read_text(encoding="utf-8"))
        pg_conn.commit()
    with pg_conn.cursor() as cur:
        cur.execute(
            "SELECT c.relkind FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'episteme' AND c.relname = 'label_section_release'"
        )
        assert cur.fetchone()[0] == "p"
        cur.execute(
            "CREATE TABLE episteme.label_section_release_20261110 PARTITION OF "
            "episteme.label_section_release FOR VALUES IN ('2026-11-10')"
        )
        cur.execute(
            "SELECT count(*) FROM pg_indexes WHERE schemaname = 'episteme' "
            "AND tablename = 'label_section_release_20261110'"
        )
        assert cur.fetchone()[0] == 2  # the primary key and the set_id index
        cur.execute(
            "CREATE TABLE episteme.label_release_20261110 PARTITION OF "
            "episteme.label_release FOR VALUES IN ('2026-11-10')"
        )
        cur.execute(
            "SELECT count(*) FROM pg_indexes WHERE schemaname = 'episteme' "
            "AND tablename = 'label_release_20261110'"
        )
        assert cur.fetchone()[0] == 2  # the primary key and the uniis GIN index
        for name in ("episteme_api.label_changes", "episteme_api_internal.label_changes"):
            cur.execute("SELECT to_regprocedure(%s)", (f"{name}(bigint, date, date)",))
            assert cur.fetchone()[0] is not None, name
    pg_conn.rollback()
