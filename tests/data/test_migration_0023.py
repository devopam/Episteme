"""Migration 0023 (passage search, relaxed go-live gate; owner decision 2026-12-02): the
passage_time_budget_ms limit family and a new body of search_passages that takes its
deadline from it. Text checks (non-pg) and an idempotent apply after 0022 (pg:
episteme_test only, needs pg_textsearch)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from episteme import config
from episteme.ops import gate_migrations

_DB_DIR = Path(__file__).resolve().parents[2] / "src/episteme/data/db"
_MIGRATIONS = _DB_DIR / "migrations"
_MIGRATION = _MIGRATIONS / "0023_passage_time_budget.sql"
_PREVIOUS = _MIGRATIONS / "0021_passages_articles_first.sql"
_SEARCH = "episteme_api.search_passages"
_SIGNATURE = "episteme_api.search_passages(text[], boolean)"
_FUNCTION = re.compile(
    r"CREATE OR REPLACE FUNCTION (episteme_api(?:_internal)?\.\w+)\((.*?)\$\$(.*?)\$\$;", re.S
)
_OLD_BUDGET = "limit_for('time_budget_ms')"
_NEW_BUDGET = "limit_for('passage_time_budget_ms')"
_SETTINGS_KEY = "        'passage_time_budget_ms', v_budget,\n"


def _functions(path: Path) -> dict[str, str]:
    return {m.group(1): m.group(0) for m in _FUNCTION.finditer(path.read_text(encoding="utf-8"))}


def _body(text: str) -> str:
    return text.split("$$", 1)[1]


def _code(text: str) -> str:
    """The text without -- comments."""
    return "\n".join(line.split("--", 1)[0] for line in text.splitlines())


# ---------------------------------------------------------------------------
# non-pg
# ---------------------------------------------------------------------------
def test_0023_is_one_transaction_with_guard():
    text = _MIGRATION.read_text(encoding="utf-8")
    assert text.count("BEGIN;") == 1 and text.rstrip().endswith("COMMIT;")
    assert "RAISE EXCEPTION '0023 needs 0022';" in text
    # The guard reads the passage_candidates body for the 0022 text.
    guard = text[text.index("DO $$") : text.index("0023 needs 0022")]
    assert "strpos(p.prosrc, 'limit_for(''probe_chunk'')') > 0" in guard
    assert text.index("0023 needs 0022") < text.index(f"CREATE OR REPLACE FUNCTION {_SEARCH}(")


def test_0023_replaces_only_search_passages():
    code = _code(_MIGRATION.read_text(encoding="utf-8"))
    assert list(_functions(_MIGRATION)) == [_SEARCH]
    for word in ("DROP ", "ALTER ", "CREATE TABLE", "CREATE INDEX", "TRUNCATE", "DELETE "):
        assert word not in code, word
    assert re.findall(r"INSERT INTO [\w.]+", code) == [
        "INSERT INTO episteme_api_internal.result_limit"
    ]


def test_0023_seeded_limit_equals_config():
    text = _MIGRATION.read_text(encoding="utf-8")
    block = re.search(
        r"INSERT INTO episteme_api_internal\.result_limit.*?VALUES(.*?)ON CONFLICT", text, re.S
    )
    assert block, "0023 must seed result_limit"
    seeded = {
        m.group(1): (int(m.group(2)), int(m.group(3)))
        for m in re.finditer(r"\('(\w+)',\s*(\d+),\s*(\d+)\)", block.group(1))
    }
    assert seeded == {"passage_time_budget_ms": (45000, 45000)}
    # Owner 2026-12-02: accepted service level up to 120 s. The migration keeps its
    # historical seed (ON CONFLICT DO NOTHING); `api_settings sync` writes the config value.
    assert config.API_RESULT_LIMITS["passage_time_budget_ms"] == (110000, 110000)
    # The other lookups keep their 20 s budget.
    assert config.API_RESULT_LIMITS["time_budget_ms"] == (20000, 20000)
    # 29 at 0023; 0024 adds "terms" (30).
    assert len(config.API_RESULT_LIMITS) == 30
    assert "ON CONFLICT (family) DO NOTHING" in text
    assert text.index("VALUES ('passage_time_budget_ms'") < text.index("CREATE OR REPLACE FUNCTION")


def test_0023_header_states_the_owner_decision():
    header = _MIGRATION.read_text(encoding="utf-8").split("BEGIN;", 1)[0]
    for piece in (
        "owner decision 2026-12-02",
        "45000 ms",
        "60 s",
        "7 not_run",
        "1 cancelled",
        "4 repeat failures",
        "p90 25.7 s",
        "37.6 s",
        "29 limits",
    ):
        assert piece in header, piece


def test_0023_signature_and_settings_as_0021():
    new = _functions(_MIGRATION)[_SEARCH]
    old = _functions(_PREVIOUS)[_SEARCH]
    assert new.split("$$", 1)[0] == old.split("$$", 1)[0]


def test_0023_changes_only_the_budget_family():
    """The 0023 body is the 0021 body with the budget read from passage_time_budget_ms and
    one more settings key. Nothing else changes."""
    new = _body(_functions(_MIGRATION)[_SEARCH])
    old = _body(_functions(_PREVIOUS)[_SEARCH])
    assert old.count(_OLD_BUDGET) == 1 and _NEW_BUDGET not in old
    assert new.count(_NEW_BUDGET) == 1 and _OLD_BUDGET not in new
    assert new.count(_SETTINGS_KEY) == 1
    assert new.replace(_SETTINGS_KEY, "").replace(_NEW_BUDGET, _OLD_BUDGET) == old
    # The settings key time_budget_ms stays and holds the budget used.
    assert "        'time_budget_ms', v_budget,\n" + _SETTINGS_KEY in new
    # The deadline follows the budget; passage_candidates gets the same deadline.
    assert (
        "pg_catalog.statement_timestamp() + pg_catalog.make_interval(secs => v_budget / 1000.0)"
    ) in new
    assert new.count("v_cap, v_deadline);") == 2


def test_search_passages_is_in_schema_sql():
    new = _functions(_MIGRATION)
    schema_text = (_DB_DIR / "schema.sql").read_text(encoding="utf-8")
    schema = _functions(_DB_DIR / "schema.sql")
    assert schema.get(_SEARCH) == new[_SEARCH]
    assert schema_text.count(f"CREATE OR REPLACE FUNCTION {_SEARCH}(") == 1
    # The comment of the function in schema.sql names the passage budget too.
    assert schema_text.count("limit_for('passage_time_budget_ms') (45 s; migration 0023") == 1


def test_0023_gate_marker():
    """0023 replaces a function body: its marker reads the body for a text that only the
    0023 body has."""
    marker = f"function_body:{_SIGNATURE}:{_NEW_BUDGET}"
    assert gate_migrations.MIGRATION_MARKERS["0023_passage_time_budget.sql"] == [marker]
    text = marker.rsplit("):", 1)[1]
    assert text in _body(_functions(_MIGRATION)[_SEARCH])
    assert text not in _body(_functions(_PREVIOUS)[_SEARCH])


# ---------------------------------------------------------------------------
# pg
# ---------------------------------------------------------------------------
@pytest.mark.pg
def test_0023_idempotent(pg_conn):
    with pg_conn.cursor() as cur:
        for name in (
            "0015_api_layer.sql",
            "0016_api_perf.sql",
            "0017_api_no_timeouts.sql",
            "0018_question_terms.sql",
            "0019_passages.sql",
            "0021_passages_articles_first.sql",
            "0022_passages_probe_fence.sql",
        ):
            cur.execute((_MIGRATIONS / name).read_text(encoding="utf-8"))
        cur.execute(_MIGRATION.read_text(encoding="utf-8"))
        cur.execute(_MIGRATION.read_text(encoding="utf-8"))
        cur.execute(
            "SELECT p.prosrc, p.proconfig FROM pg_proc p WHERE p.oid = %s::regprocedure",
            (_SIGNATURE,),
        )
        (src, settings) = cur.fetchone()
        cur.execute(
            "SELECT default_limit, max_limit FROM episteme_api_internal.result_limit "
            "WHERE family = 'passage_time_budget_ms'"
        )
        limit = cur.fetchone()
    pg_conn.commit()
    assert limit == config.API_RESULT_LIMITS["passage_time_budget_ms"]
    assert _NEW_BUDGET in src and _OLD_BUDGET not in src
    assert "enable_seqscan=off" in settings
    assert "search_path=pg_catalog, pg_temp" in settings


@pytest.mark.pg
def test_0023_refuses_without_0022(pg_conn):
    """With the 0021 body of passage_candidates, 0023 stops with '0023 needs 0022'. Then
    0022 and 0023 again, so episteme_test keeps the newest bodies."""
    import psycopg

    try:
        with pg_conn.cursor() as cur:
            for name in (
                "0015_api_layer.sql",
                "0016_api_perf.sql",
                "0017_api_no_timeouts.sql",
                "0018_question_terms.sql",
                "0019_passages.sql",
                "0021_passages_articles_first.sql",
            ):
                cur.execute((_MIGRATIONS / name).read_text(encoding="utf-8"))
        pg_conn.commit()
        with pytest.raises(psycopg.errors.RaiseException, match="0023 needs 0022"):
            with pg_conn.cursor() as cur:
                cur.execute(_MIGRATION.read_text(encoding="utf-8"))
    finally:
        pg_conn.rollback()
        with pg_conn.cursor() as cur:
            cur.execute((_MIGRATIONS / "0022_passages_probe_fence.sql").read_text(encoding="utf-8"))
            cur.execute(_MIGRATION.read_text(encoding="utf-8"))
        pg_conn.commit()
