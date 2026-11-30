"""Migration 0020 (label_section_release, the fingerprint table of the label change
history): text checks (non-pg) and an idempotent apply (pg: episteme_test only)."""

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


def test_0020_gate_marker():
    assert gate_migrations.MIGRATION_MARKERS["0020_label_history.sql"] == [
        "table:episteme.label_section_release",
        "index:episteme.label_section_release_set_id_idx",
        "function:episteme_api.label_changes(bigint, date, date)",
    ]


def test_schema_sql_carries_the_0020_table():
    schema = (_DB_DIR / "schema.sql").read_text(encoding="utf-8")
    text = _MIGRATION.read_text(encoding="utf-8")
    for pattern in (_TABLE_RE, _INDEX_RE):
        assert pattern.search(text).group(0) in schema
    assert schema.count("CREATE TABLE IF NOT EXISTS episteme.label_section_release (") == 1


def _functions(path: Path) -> dict[str, str]:
    return {m.group(1): m.group(0) for m in _FUNCTION.finditer(path.read_text(encoding="utf-8"))}


def _header(text: str) -> str:
    return text.split("$$", 1)[0]


def _body(text: str) -> str:
    """The function body without its -- comments."""
    return "\n".join(ln.split("--", 1)[0] for ln in text.split("$$", 1)[1].splitlines())


def test_label_changes_is_security_definer_with_search_path():
    fns = _functions(_MIGRATION)
    assert set(fns) == {"episteme_api.label_changes", "episteme_api_internal.dmy_date"}
    head = _header(fns["episteme_api.label_changes"])
    assert "p_substance_key bigint, p_from date, p_to date" in head
    assert "RETURNS jsonb" in head
    assert "LANGUAGE plpgsql STABLE SECURITY DEFINER" in head
    assert "\nSET search_path = pg_catalog, pg_temp\n" in head
    helper = _header(fns["episteme_api_internal.dmy_date"])
    assert "\nSET search_path = pg_catalog, pg_temp\n" in helper
    assert "SECURITY DEFINER" not in helper  # it reads no table


def test_label_changes_states_the_rule_and_the_notes():
    body = _body(_functions(_MIGRATION)["episteme_api.label_changes"])
    assert f"'{snapshot.CHANGE_RULE}'" in body
    for note in (
        "'history starts %s; changes before it are not determinable'",
        "'one release only in the period'",
        "'history ends %s'",
        "'effective before the period'",
        "'EU: revision date only; no section-level history'",
        "'net changes between two releases; a change made and undone between them is not visible'",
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
    ):
        assert f"'{change}'" in body, change
    # Kept releases of the snapshot dataset; the time budget and the row cap.
    assert f"'{snapshot.DATASET}'" in body
    assert "episteme_api_internal.limit_for('label_changes')" in body
    assert "episteme_api_internal.limit_for('time_budget_ms')" in body
    # Partition pruning: the release ids are literals in the dynamic SQL.
    assert "r.release_id = %L" in body


def test_label_changes_safety_codes_equal_config():
    body = _body(_functions(_MIGRATION)["episteme_api.label_changes"])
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
    pg_conn.rollback()
