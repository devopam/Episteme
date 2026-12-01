"""Migration 0021 (passage search, articles first): the candidate_articles limit family
and the helper passage_candidates. Text checks (non-pg) and an idempotent apply after
0019 (pg: episteme_test only, needs the pg_textsearch extension)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from episteme import config
from episteme.ops import gate_migrations

_DB_DIR = Path(__file__).resolve().parents[2] / "src/episteme/data/db"
_MIGRATIONS = _DB_DIR / "migrations"
_MIGRATION = _MIGRATIONS / "0021_passages_articles_first.sql"
_HELPER = "episteme_api_internal.passage_candidates"
_SIGNATURE = (
    "episteme_api_internal.passage_candidates"
    "(text, text[], tsquery[], jsonb, integer, timestamp with time zone)"
)
_FUNCTION = re.compile(
    r"CREATE OR REPLACE FUNCTION (episteme_api(?:_internal)?\.\w+)\((.*?)\$\$(.*?)\$\$;", re.S
)
_FTS_EXPR = (
    "episteme_api_internal.fts_doc(b.source, b.title, b.abstract, b.body_text, b.text_override)"
)


def _functions(path: Path) -> dict[str, str]:
    return {m.group(1): m.group(0) for m in _FUNCTION.finditer(path.read_text(encoding="utf-8"))}


def _header(text: str) -> str:
    return text.split("$$", 1)[0]


def _body(text: str) -> str:
    return text.split("$$", 1)[1]


def _code(text: str) -> str:
    """The text without -- comments."""
    return "\n".join(line.split("--", 1)[0] for line in text.splitlines())


# ---------------------------------------------------------------------------
# non-pg
# ---------------------------------------------------------------------------
def test_0021_seeded_limit_equals_config():
    text = _MIGRATION.read_text(encoding="utf-8")
    block = re.search(
        r"INSERT INTO episteme_api_internal\.result_limit.*?VALUES(.*?)ON CONFLICT", text, re.S
    )
    assert block, "0021 must seed result_limit"
    seeded = {
        m.group(1): (int(m.group(2)), int(m.group(3)))
        for m in re.finditer(r"\('(\w+)',\s*(\d+),\s*(\d+)\)", block.group(1))
    }
    assert seeded == {"candidate_articles": (500, 5000)}
    assert config.API_RESULT_LIMITS["candidate_articles"] == (500, 5000)
    assert "ON CONFLICT (family) DO NOTHING" in text


def test_0021_is_one_transaction_with_guards():
    text = _MIGRATION.read_text(encoding="utf-8")
    assert text.count("BEGIN;") == 1 and text.rstrip().endswith("COMMIT;")
    assert "0021 needs the pg_textsearch extension" in text
    assert "0021 needs 0019" in text
    assert "to_regclass('episteme.article_passage')" in text
    # No index is built by the migration (operator step: fts_index).
    assert "CREATE INDEX" not in _code(text)


def test_0021_does_not_touch_0019_objects_except_by_replace():
    """0021 only adds (or replaces with CREATE OR REPLACE): no DROP, ALTER or CREATE TABLE
    of a 0019 object."""
    code = _code(_MIGRATION.read_text(encoding="utf-8"))
    for word in ("DROP ", "ALTER ", "CREATE TABLE", "TRUNCATE", "DELETE "):
        assert word not in code, word
    creates = re.findall(r"\bCREATE (?!OR REPLACE FUNCTION)\w+", code)
    assert creates == [], creates


def test_passage_candidates_header():
    text = _functions(_MIGRATION)[_HELPER]
    header = _header(text)
    assert "RETURNS jsonb" in header
    assert "LANGUAGE plpgsql STABLE SECURITY DEFINER" in header
    assert "SET search_path = pg_catalog, pg_temp" in header
    assert "SET default_text_search_config = 'pg_catalog.english'" in header
    assert "SET enable_seqscan = off" in header
    assert re.search(
        r"p_tier text, p_q_uis text\[\], p_qs tsquery\[\], p_groups jsonb, p_cap int,\s+"
        r"p_deadline timestamptz\)",
        header,
    )


def test_passage_candidates_routes_and_indexes():
    body = _body(_functions(_MIGRATION)[_HELPER])
    # MeSH routes: article_mesh (full text), articles.mesh names (abstract).
    assert "FROM episteme.article_mesh m" in body
    assert "m.descriptor_ui = ANY (v_grp)" in body
    assert "FROM episteme.articles a" in body
    assert re.search(r"a\.mesh (?:OPERATOR\(pg_catalog\.&&\)|&&) ", body)
    assert "t.term_kind = 'name'" in body
    # Text route: the exact indexed expression.
    assert body.count(f"{_FTS_EXPR} @@") == 2
    # Full-text candidates have passages.
    assert body.count("FROM episteme.article_passage p WHERE p.article_id = ") == 2
    for idx in (
        "episteme.article_body_pmc_fts_idx",
        "episteme.article_body_pubmed_fts_idx",
        "episteme.article_body_pubmed_year_idx",
    ):
        assert f"'{idx}'" in body, idx
    assert "i.indisvalid" in body


def test_passage_candidates_only_limit_is_the_cap():
    """No LIMIT on any per-descriptor or per-route set: the AND comes before the cap."""
    body = _code(_body(_functions(_MIGRATION)[_HELPER]))
    limits = re.findall(r"\bLIMIT\b\s*(\w+)", body)
    assert limits == ["p_cap"]


def test_passage_candidates_order_bands_and_deadline():
    body = _body(_functions(_MIGRATION)[_HELPER])
    assert 'DESC NULLS LAST, u.article_id COLLATE "C"' in body
    assert 'ORDER BY s.yr DESC NULLS LAST, s.article_id COLLATE "C"' in body
    assert "v_y := extract(year FROM current_date)::int;" in body
    assert "v_lo < 1000" in body and "year IS NULL" in body
    assert "pg_catalog.clock_timestamp() >= p_deadline" in body
    assert "HAVING pg_catalog.count(*) = v_n" in body
    assert "pg_catalog.jsonb_object_agg(p_q_uis[h.k], h.how)" in body
    # Ruling R3: capped never under-reports (exact cap with bands left unread is capped).
    assert "OR (pg_catalog.cardinality(v_q_ids) = p_cap AND NOT v_last)" in body
    # An article collected in a newer band is not added again (its year columns differ).
    assert "WHERE NOT (u.article_id = ANY (v_q_ids))" in body
    for key in ("'articles'", "'capped'", "'not_run'", "'missing'", "'bands'"):
        assert key in body, key


def test_passage_candidates_is_in_schema_sql():
    new = _functions(_MIGRATION)
    schema_text = (_DB_DIR / "schema.sql").read_text(encoding="utf-8")
    schema = _functions(_DB_DIR / "schema.sql")
    assert schema.get(_HELPER) == new[_HELPER]
    assert schema_text.count(f"CREATE OR REPLACE FUNCTION {_HELPER}(") == 1


def test_0021_gate_marker():
    assert gate_migrations.MIGRATION_MARKERS["0021_passages_articles_first.sql"] == [
        f"function:{_SIGNATURE}"
    ]


def _declared(body: str) -> set[str]:
    names: set[str] = set()
    if "DECLARE" in body:
        block = body.split("DECLARE", 1)[1].split("\nBEGIN", 1)[0]
        names |= set(re.findall(r"^\s+(\w+)\s", block, re.M))
    names |= set(re.findall(r"\bFOR (\w+) IN\b", body))
    return names


def _sql_names(body: str) -> set[str]:
    names = set(re.findall(r"(?:WITH|,)\s+(\w+) AS \(", body))
    names |= set(re.findall(r"\bAS (\w+)\b", body))
    names |= set(re.findall(r"\) (\w+)\b(?! AS)", body))
    names |= set(re.findall(r"\b(?:FROM|JOIN) [\w.]+ (\w+)\b", body))
    return names


def test_passage_candidates_variables_do_not_shadow_sql_names():
    body = _body(_functions(_MIGRATION)[_HELPER])
    words = {"ON", "WHERE", "ORDER", "GROUP", "LIMIT", "CROSS", "LEFT", "JOIN", "OFFSET"}
    words |= {"WITH", "THEN", "ELSE", "END", "AND", "OR", "LOOP", "INTO", "FROM", "IS"}
    words |= {"true", "false", "text", "int", "tsquery", "jsonb", "boolean", "HAVING"}
    clash = (_declared(body) & _sql_names(body)) - words
    assert clash == set(), sorted(clash)


# ---------------------------------------------------------------------------
# pg
# ---------------------------------------------------------------------------
@pytest.mark.pg
def test_0021_idempotent(pg_conn):
    with pg_conn.cursor() as cur:
        for name in (
            "0015_api_layer.sql",
            "0016_api_perf.sql",
            "0017_api_no_timeouts.sql",
            "0018_question_terms.sql",
            "0019_passages.sql",
        ):
            cur.execute((_MIGRATIONS / name).read_text(encoding="utf-8"))
        cur.execute(_MIGRATION.read_text(encoding="utf-8"))
        cur.execute(_MIGRATION.read_text(encoding="utf-8"))
        cur.execute("SELECT to_regprocedure(%s) IS NOT NULL", (_SIGNATURE,))
        assert cur.fetchone() == (True,)
        cur.execute(
            "SELECT default_limit, max_limit FROM episteme_api_internal.result_limit "
            "WHERE family = 'candidate_articles'"
        )
        assert cur.fetchone() == config.API_RESULT_LIMITS["candidate_articles"]
        cur.execute(
            "SELECT p.proconfig FROM pg_proc p WHERE p.oid = %s::regprocedure", (_SIGNATURE,)
        )
        (settings,) = cur.fetchone()
    pg_conn.commit()
    assert "enable_seqscan=off" in settings
    assert "search_path=pg_catalog, pg_temp" in settings
