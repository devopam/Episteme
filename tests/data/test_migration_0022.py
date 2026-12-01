"""Migration 0022 (passage search, probe fence): the probe_chunk limit family and a new
body of passage_candidates. Each text-route probe reads the candidate rows by primary
key in a subquery fenced with OFFSET 0, in chunks of probe_chunk ids with a deadline
check before each chunk, and tests fts_doc outside the fence. Text checks (non-pg) and
an idempotent apply after 0021 (pg: episteme_test only, needs pg_textsearch)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from episteme import config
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
# The variables 0022 adds to the DECLARE block of passage_candidates.
_NEW_VARS = (
    "    v_pchunk    int := GREATEST(episteme_api_internal.limit_for('probe_chunk'), 1);\n"
    "    v_off       int;\n"
    "    v_chunk     text[];\n"
    "    v_sql       text;\n"
    "    v_c_ids     text[];\n"
    "    v_c_years   int[];\n"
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


def _probe_branch(body: str) -> str:
    """The probe branch of the text route: a further descriptor, both tiers."""
    route = _text_route(body)
    return route[route.index("                ELSE\n                    -- Probe") :]


def _probes(body: str) -> list[str]:
    """Each text-route statement that restricts article_body to the running intersection:
    the dynamic abstract one that takes v_in_b (b.article_id = ANY ($1)) and the static
    full-text one (b.article_id = ANY (v_chunk))."""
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
    assert re.findall(r"INSERT INTO [\w.]+", code) == [
        "INSERT INTO episteme_api_internal.result_limit"
    ]


def test_0022_seeded_limit_equals_config():
    text = _MIGRATION.read_text(encoding="utf-8")
    block = re.search(
        r"INSERT INTO episteme_api_internal\.result_limit.*?VALUES(.*?)ON CONFLICT", text, re.S
    )
    assert block, "0022 must seed result_limit"
    seeded = {
        m.group(1): (int(m.group(2)), int(m.group(3)))
        for m in re.finditer(r"\('(\w+)',\s*(\d+),\s*(\d+)\)", block.group(1))
    }
    assert seeded == {"probe_chunk": (2000, 20000)}
    assert config.API_RESULT_LIMITS["probe_chunk"] == (2000, 20000)
    assert "ON CONFLICT (family) DO NOTHING" in text
    # The seed comes before the function that reads it.
    assert text.index("VALUES ('probe_chunk'") < text.index("CREATE OR REPLACE FUNCTION")


def test_0022_header_states_why():
    text = _MIGRATION.read_text(encoding="utf-8")
    header = text.split("BEGIN;", 1)[0]
    for piece in ("OFFSET 0", "104,766", "99,146", "18.6 s", "6,986", "4.1 s", "probe_chunk"):
        assert piece in header, piece
    assert "28 limits" in header
    # The comment block of the function says it too, with the known limit.
    comment = text[text.index("-- passage_candidates: the qualifying") :]
    comment = comment[: comment.index("CREATE OR REPLACE FUNCTION")]
    assert "OFFSET 0" in comment and "18.6 s" in comment and "4.1 s" in comment
    assert "Known limit" in comment and "to_tsvector" in comment
    assert "limit_for('probe_chunk')" in comment and "stored tsvector column" in comment
    assert "each route query and each probe\n--     chunk" in comment


def test_0022_signature_and_settings_as_0021():
    new = _functions(_MIGRATION)[_HELPER]
    old = _functions(_PREVIOUS)[_HELPER]
    assert new.split("$$", 1)[0] == old.split("$$", 1)[0]


def test_0022_changes_only_the_text_route():
    """Outside the text route and the new variables, the 0022 body equals the 0021 body."""
    new = _body(_functions(_MIGRATION)[_HELPER])
    old = _body(_functions(_PREVIOUS)[_HELPER])
    assert new.count(_NEW_VARS) == 1
    new_rest = _TEXT_ROUTE.sub("<text route>", new.replace(_NEW_VARS, ""))
    assert new_rest == _TEXT_ROUTE.sub("<text route>", old)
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
    abstract, full_text = probes
    assert "WHERE b.source = 'pmc'\n" in full_text
    assert "AND b.article_id = ANY (v_chunk)" in full_text
    assert f"{_FTS_S} @@ v_q;" in full_text
    assert "WHERE b.source = ''pubmed'' AND %s%s\n" in abstract
    assert f"{_FTS_S} @@ %L::pg_catalog.tsquery'" in abstract
    assert "v_band_b, v_in_b, v_q::text);" in abstract
    # No probe reads the whole running intersection in one statement.
    route = _code(_text_route(_body(_functions(_MIGRATION)[_HELPER])))
    assert "ANY (v_s)" not in route and "USING v_s" not in route


def test_probes_run_in_chunks_with_deadline_checks():
    """The probe of a further descriptor runs on chunks of v_pchunk ids of S; the deadline
    is checked before each chunk (a late chunk: the not_run result); the chunk results
    are joined into v_r_ids and v_r_years."""
    body = _body(_functions(_MIGRATION)[_HELPER])
    assert _NEW_VARS in body
    # GREATEST is SQL syntax, not a function: no schema prefix (with one, the call fails:
    # "function pg_catalog.greatest(integer, integer) does not exist").
    for text in (body, (_DB_DIR / "schema.sql").read_text(encoding="utf-8")):
        assert "pg_catalog.greatest" not in text.lower()
    branch = _code(_probe_branch(body))
    loop = branch[branch.index("WHILE v_off < pg_catalog.cardinality(v_s) LOOP") :]
    loop = loop[: loop.index("END LOOP;")]
    assert branch.index("v_off := 0;") < branch.index("WHILE v_off")
    assert "v_r_ids := ARRAY[]::text[];" in branch and "v_r_years := ARRAY[]::int[];" in branch
    late = (
        "IF pg_catalog.clock_timestamp() >= p_deadline THEN\n"
        "                            RETURN pg_catalog.jsonb_build_object(\n"
        "                                'articles', '[]'::jsonb, 'capped', false, "
        "'not_run', true,\n"
        "                                'missing', pg_catalog.to_jsonb(v_missing), "
        "'bands', v_bands);"
    )
    assert loop.count(late) == 1
    check = loop.index(late)
    assert check < loop.index("v_chunk := v_s[v_off + 1 : v_off + v_pchunk];")
    assert check < loop.index("SELECT coalesce(pg_catalog.array_agg(s.article_id)")
    assert check < loop.index("EXECUTE v_sql INTO v_c_ids, v_c_years USING v_chunk;")
    assert "INTO v_c_ids, v_c_years\n" in loop
    assert "v_r_ids := v_r_ids || v_c_ids;" in loop
    assert "v_r_years := v_r_years || v_c_years;" in loop
    assert loop.rstrip().endswith("v_off := v_off + v_pchunk;")
    # The abstract statement is built once per descriptor, before the chunks.
    assert branch.index("v_sql := pg_catalog.format(") < branch.index("WHILE v_off")


def test_first_descriptor_text_route_reads_the_index():
    """The full-set text route of the first descriptor has no id restriction and keeps
    fts_doc(b....) @@ directly on article_body (GIN index; abstract: with the year band)."""
    body = _body(_functions(_MIGRATION)[_HELPER])
    route = _text_route(body)
    assert route.count(f"{_FTS_B} @@") == 2
    assert "OFFSET 0" not in route.split("ELSIF v_j = 1 THEN", 1)[0]
    a = route.index("ELSIF v_j = 1 THEN")
    full_set = route[a : route.index("                ELSE\n", a)]
    assert "WHERE b.source = ''pubmed'' AND %s\n" in full_set
    assert f"AND {_FTS_B} @@ %L::pg_catalog.tsquery'" in full_set
    assert "v_band_b, v_q::text)" in full_set
    assert "ANY" not in full_set and "OFFSET" not in full_set and "USING" not in full_set
    pmc = route[: route.index("ELSIF v_j = 1 THEN")]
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
    """0022 replaces a function body: its marker reads the body for a text that only the
    0022 body has."""
    marker = f"function_body:{_SIGNATURE}:limit_for('probe_chunk')"
    assert gate_migrations.MIGRATION_MARKERS["0022_passages_probe_fence.sql"] == [marker]
    text = marker.rsplit("):", 1)[1]
    assert text in _body(_functions(_MIGRATION)[_HELPER])
    assert text not in _body(_functions(_PREVIOUS)[_HELPER])


# ---------------------------------------------------------------------------
# pg
# ---------------------------------------------------------------------------
@pytest.mark.pg
def test_0022_idempotent(pg_conn):
    """0022 applied twice after 0021. Then 0023 again (also on a failure): 0019 and 0021
    replace search_passages, so episteme_test keeps the newest search_passages body."""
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
            cur.execute(_MIGRATION.read_text(encoding="utf-8"))
            cur.execute(_MIGRATION.read_text(encoding="utf-8"))
            cur.execute(
                "SELECT p.prosrc, p.proconfig FROM pg_proc p WHERE p.oid = %s::regprocedure",
                (_SIGNATURE,),
            )
            (src, settings) = cur.fetchone()
            cur.execute(
                "SELECT default_limit, max_limit FROM episteme_api_internal.result_limit "
                "WHERE family = 'probe_chunk'"
            )
            limit = cur.fetchone()
        pg_conn.commit()
    finally:
        pg_conn.rollback()
        with pg_conn.cursor() as cur:
            cur.execute((_MIGRATIONS / "0023_passage_time_budget.sql").read_text(encoding="utf-8"))
        pg_conn.commit()
    assert limit == config.API_RESULT_LIMITS["probe_chunk"]
    assert src.count("OFFSET 0) s") == 2
    assert "limit_for('probe_chunk')" in src
    assert "enable_seqscan=off" in settings
    assert "search_path=pg_catalog, pg_temp" in settings
