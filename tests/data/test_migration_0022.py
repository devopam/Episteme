"""Migration 0022 (passage search, probe fence): a new body of passage_candidates. Each
text-route probe reads the candidate rows by primary key in a subquery fenced with
OFFSET 0 and tests fts_doc outside the fence. Text checks (non-pg) and an idempotent
apply after 0021 (pg: episteme_test only, needs the pg_textsearch extension)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from episteme.ops import gate_migrations

_DB_DIR = Path(__file__).resolve().parents[2] / "src/episteme/data/db"
_MIGRATIONS = _DB_DIR / "migrations"
_MIGRATION = _MIGRATIONS / "0022_passages_probe_fence.sql"
_PREVIOUS = _MIGRATIONS / "0021_passages_articles_first.sql"
_HELPER = "episteme_api_internal.passage_candidates"
_SIGNATURE = (
    "episteme_api_internal.passage_candidates"
    "(text, text[], tsquery[], jsonb, integer, timestamp with time zone)"
)
_FUNCTION = re.compile(
    r"CREATE OR REPLACE FUNCTION (episteme_api(?:_internal)?\.\w+)\((.*?)\$\$(.*?)\$\$;", re.S
)
_FTS_B = (
    "episteme_api_internal.fts_doc(b.source, b.title, b.abstract, b.body_text, b.text_override)"
)
_FTS_S = (
    "episteme_api_internal.fts_doc(s.source, s.title, s.abstract, s.body_text, s.text_override)"
)
_FENCE_COLUMNS = (
    "SELECT b.article_id, b.year, b.source, b.title, b.abstract,",
    "b.body_text, b.text_override",
)
# The text route of passage_candidates: from its comment to the hit bookkeeping.
_TEXT_ROUTE = re.compile(
    r"            -- Text route\.\n.*?                v_d_ids := v_d_ids", re.S
)


def _functions(path: Path) -> dict[str, str]:
    return {m.group(1): m.group(0) for m in _FUNCTION.finditer(path.read_text(encoding="utf-8"))}


def _body(text: str) -> str:
    return text.split("$$", 1)[1]


def _code(text: str) -> str:
    """The text without -- comments."""
    return "\n".join(line.split("--", 1)[0] for line in text.splitlines())


def _text_route(body: str) -> str:
    m = _TEXT_ROUTE.search(body)
    assert m, "no text route"
    return m.group(0)


def _probes(body: str) -> list[str]:
    """Each text-route statement that restricts article_body to the running intersection:
    the static full-text one (b.article_id = ANY (v_s)) and every dynamic one that takes
    v_in_b (b.article_id = ANY ($1))."""
    route = _code(_text_route(body))
    statements = re.findall(r"(?:SELECT|EXECUTE).*?;", route, re.S)
    out = [s for s in statements if "b.article_id = ANY" in s or "v_in_b" in s]
    assert out, "no probe found"
    return out


# ---------------------------------------------------------------------------
# non-pg
# ---------------------------------------------------------------------------
def test_0022_is_one_transaction_with_guard():
    text = _MIGRATION.read_text(encoding="utf-8")
    assert text.count("BEGIN;") == 1 and text.rstrip().endswith("COMMIT;")
    assert (
        "IF pg_catalog.to_regprocedure('episteme_api_internal.passage_candidates"
        "(text,text[],tsquery[],jsonb,integer,timestamp with time zone)') IS NULL THEN"
    ) in text
    assert "RAISE EXCEPTION '0022 needs 0021';" in text
    # The guard runs before the function is replaced.
    assert text.index("0022 needs 0021") < text.index(f"CREATE OR REPLACE FUNCTION {_HELPER}(")


def test_0022_replaces_only_passage_candidates():
    code = _code(_MIGRATION.read_text(encoding="utf-8"))
    assert list(_functions(_MIGRATION)) == [_HELPER]
    for word in ("DROP ", "ALTER ", "CREATE TABLE", "CREATE INDEX", "TRUNCATE", "DELETE "):
        assert word not in code, word
    assert "INSERT INTO" not in code


def test_0022_header_states_why():
    text = _MIGRATION.read_text(encoding="utf-8")
    header = text.split("BEGIN;", 1)[0]
    for piece in ("OFFSET 0", "104,766", "99,146", "18.6 s", "6,986", "4.1 s"):
        assert piece in header, piece
    # The comment block of the function says it too.
    comment = text[text.index("-- passage_candidates: the qualifying") :]
    comment = comment[: comment.index("CREATE OR REPLACE FUNCTION")]
    assert "OFFSET 0" in comment and "18.6 s" in comment and "4.1 s" in comment


def test_0022_signature_and_settings_as_0021():
    new = _functions(_MIGRATION)[_HELPER]
    old = _functions(_PREVIOUS)[_HELPER]
    assert new.split("$$", 1)[0] == old.split("$$", 1)[0]


def test_0022_changes_only_the_text_route():
    """Outside the text route, the 0022 body equals the 0021 body."""
    new = _body(_functions(_MIGRATION)[_HELPER])
    old = _body(_functions(_PREVIOUS)[_HELPER])
    assert _TEXT_ROUTE.sub("<text route>", new) == _TEXT_ROUTE.sub("<text route>", old)
    assert _text_route(new) != _text_route(old)


def test_passage_candidates_is_in_schema_sql():
    new = _functions(_MIGRATION)
    schema_text = (_DB_DIR / "schema.sql").read_text(encoding="utf-8")
    schema = _functions(_DB_DIR / "schema.sql")
    assert schema.get(_HELPER) == new[_HELPER]
    assert schema_text.count(f"CREATE OR REPLACE FUNCTION {_HELPER}(") == 1


def test_probes_read_candidates_behind_a_fence():
    """Every probe reads article_body in a subquery that ends with OFFSET 0 (the rows of
    the running intersection by primary key) and tests fts_doc @@ outside it."""
    probes = _probes(_body(_functions(_MIGRATION)[_HELPER]))
    assert len(probes) == 2
    for probe in probes:
        start = probe.index("FROM (SELECT b.article_id")
        end = probe.index("OFFSET 0) s")
        inner = probe[start:end]
        outer = probe[end:]
        for column in _FENCE_COLUMNS:
            assert column in inner, column
        assert "FROM episteme.article_body b" in inner
        assert "b.article_id = ANY" in inner or "v_in_b" in probe
        assert "@@" not in inner
        assert f"WHERE {_FTS_S} @@" in outer
        # The result columns come from the fenced rows.
        assert "pg_catalog.array_agg(s.article_id)" in probe[:start]
        assert "pg_catalog.array_agg(s.year)" in probe[:start]
    full_text, abstract = probes
    assert "WHERE b.source = 'pmc'\n" in full_text and "AND b.article_id = ANY (v_s)" in full_text
    assert f"{_FTS_S} @@ v_q;" in full_text
    assert "WHERE b.source = ''pubmed'' AND %s%s\n" in abstract
    assert f"{_FTS_S} @@ %L::pg_catalog.tsquery'" in abstract
    assert "v_band_b, v_in_b, v_q::text)" in abstract and "USING v_s;" in abstract


def test_first_descriptor_text_route_reads_the_index():
    """The full-set text route of the first descriptor has no id restriction and keeps
    fts_doc(b....) @@ directly on article_body (GIN index; abstract: with the year band)."""
    body = _body(_functions(_MIGRATION)[_HELPER])
    route = _text_route(body)
    assert route.count(f"{_FTS_B} @@") == 2
    assert "OFFSET 0" not in route.split("ELSIF p_tier = 'full_text' THEN", 1)[0]
    a = route.index("ELSIF v_j = 1 THEN")
    full_set = route[a : route.index("                ELSE\n", a)]
    assert "WHERE b.source = ''pubmed'' AND %s\n" in full_set
    assert f"AND {_FTS_B} @@ %L::pg_catalog.tsquery'" in full_set
    assert "v_band_b, v_q::text)" in full_set
    assert "ANY" not in full_set and "OFFSET" not in full_set and "USING" not in full_set
    pmc = route[: route.index("ELSIF p_tier = 'full_text' THEN")]
    assert "IF p_tier = 'full_text' AND v_j = 1 THEN" in pmc
    assert f"AND {_FTS_B} @@ v_q\n" in pmc
    # Probes only for a further descriptor.
    assert "v_in_b := CASE WHEN v_j = 1 THEN '' ELSE ' AND b.article_id = ANY ($1)' END;" in body


def test_mesh_routes_unchanged():
    new = _body(_functions(_MIGRATION)[_HELPER])
    old = _body(_functions(_PREVIOUS)[_HELPER])
    start, end = "            -- MeSH route.\n", "            -- Text route.\n"
    assert new[new.index(start) : new.index(end)] == old[old.index(start) : old.index(end)]


def test_passage_candidates_only_limit_is_the_cap():
    body = _code(_body(_functions(_MIGRATION)[_HELPER]))
    assert re.findall(r"\bLIMIT\b\s*(\w+)", body) == ["p_cap"]


def test_0022_gate_marker():
    """0022 adds no object: it has the 0021 function marker (no marker kind tells the
    two apart)."""
    assert gate_migrations.MIGRATION_MARKERS["0022_passages_probe_fence.sql"] == [
        f"function:{_SIGNATURE}"
    ]


# ---------------------------------------------------------------------------
# pg
# ---------------------------------------------------------------------------
@pytest.mark.pg
def test_0022_idempotent(pg_conn):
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
        cur.execute(_MIGRATION.read_text(encoding="utf-8"))
        cur.execute(_MIGRATION.read_text(encoding="utf-8"))
        cur.execute(
            "SELECT p.prosrc, p.proconfig FROM pg_proc p WHERE p.oid = %s::regprocedure",
            (_SIGNATURE,),
        )
        (src, settings) = cur.fetchone()
    pg_conn.commit()
    assert src.count("OFFSET 0) s") == 2
    assert "enable_seqscan=off" in settings
    assert "search_path=pg_catalog, pg_temp" in settings
