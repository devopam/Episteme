"""Migration 0019 (article_passage, abstract_doc, descriptor_tsquery, search_passages,
article_passages, the passage limit families): text checks (non-pg) and an idempotent
apply after 0018 (pg: episteme_test only, needs the pg_textsearch extension)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from episteme import config
from episteme.ops import gate_migrations

_DB_DIR = Path(__file__).resolve().parents[2] / "src/episteme/data/db"
_MIGRATIONS = _DB_DIR / "migrations"
_MIGRATION_0018 = _MIGRATIONS / "0018_question_terms.sql"
_MIGRATION = _MIGRATIONS / "0019_passages.sql"
_NEW_FAMILIES = {
    "bm25_candidates",
    "passage_scan",
    "passages_per_article",
    "max_articles",
    "narrower_max",
}
_FUNCTION = re.compile(
    r"CREATE OR REPLACE FUNCTION (episteme_api(?:_internal)?\.\w+)\((.*?)\$\$(.*?)\$\$;", re.S
)


def _functions(path: Path) -> dict[str, str]:
    return {m.group(1): m.group(0) for m in _FUNCTION.finditer(path.read_text(encoding="utf-8"))}


def _header(text: str) -> str:
    return text.split("$$", 1)[0]


def _body(text: str) -> str:
    return text.split("$$", 1)[1]


# ---------------------------------------------------------------------------
# non-pg
# ---------------------------------------------------------------------------
def test_0019_text_uses_abstract_doc_in_query():
    """The abstract tier filters and ranks on the index expression abstract_doc(title,
    abstract) (the BM25 index of article_body_pubmed is built on it)."""
    fns = _functions(_MIGRATION)
    doc = fns["episteme_api_internal.abstract_doc"]
    assert "IMMUTABLE" in _header(doc) and "SECURITY DEFINER" not in _header(doc)
    assert "coalesce(title, '') || ' ' || coalesce(abstract, '')" in _body(doc)
    body = _body(fns["episteme_api.search_passages"])
    expr = "episteme_api_internal.abstract_doc(b.title, b.abstract)"
    assert body.count(f"{expr} @@") == 1
    # Ranked with the same expression (score and ORDER BY).
    assert body.count(f"{expr} OPERATOR(") == 2
    assert "b.source = ''pubmed''" in body
    assert "episteme.article_body_pubmed_abstract_bm25_idx" in body
    assert "episteme.article_passage_bm25_idx" in body


def test_0019_sets_text_search_config():
    """search_passages filters with @@ through a BM25 index: the function sets the text
    search configuration of the index (pg_textsearch rejects a mismatch)."""
    fns = _functions(_MIGRATION)
    header = _header(fns["episteme_api.search_passages"])
    assert "SET default_text_search_config = 'pg_catalog.english'" in header
    for name, text in fns.items():
        if " @@ " in _body(text) and "episteme.article_passage" in _body(text):
            assert "SET default_text_search_config = 'pg_catalog.english'" in _header(text), name


def test_0019_seeded_limits_equal_config():
    text = _MIGRATION.read_text(encoding="utf-8")
    block = re.search(
        r"INSERT INTO episteme_api_internal\.result_limit.*?VALUES(.*?)ON CONFLICT", text, re.S
    )
    assert block, "0019 must seed result_limit"
    seeded = {
        m.group(1): (int(m.group(2)), int(m.group(3)))
        for m in re.finditer(r"\('(\w+)',\s*(\d+),\s*(\d+)\)", block.group(1))
    }
    assert set(seeded) == _NEW_FAMILIES
    for family, values in seeded.items():
        assert values == config.API_RESULT_LIMITS[family], family
    assert config.API_RESULT_LIMITS["bm25_candidates"] == (200, 1000)
    assert config.API_RESULT_LIMITS["passage_scan"] == (2000, 10000)
    assert config.API_RESULT_LIMITS["passages_per_article"] == (3, 10)
    assert config.API_RESULT_LIMITS["max_articles"] == (20, 100)
    assert config.API_RESULT_LIMITS["narrower_max"] == (50, 200)


def test_0019_is_one_transaction_with_table_and_extension_guard():
    text = _MIGRATION.read_text(encoding="utf-8")
    assert text.count("BEGIN;") == 1 and text.rstrip().endswith("COMMIT;")
    assert "0019 needs the pg_textsearch extension" in text
    assert "CREATE TABLE IF NOT EXISTS episteme.article_passage (" in text
    assert re.search(
        r"kind\s+text NOT NULL CHECK \(kind IN \('title', 'abstract', 'paragraph', "
        r"'caption', 'table'\)\)",
        text,
    )
    assert "PRIMARY KEY (article_id, ord)" in text
    assert "ON episteme.article_passage (source_file)" in text
    # The BM25 indexes are built by an operator tool, never by the migration (the header
    # comment names them).
    code = "\n".join(line.split("--", 1)[0] for line in text.splitlines())
    assert (
        "USING bm25" not in code and "CREATE INDEX IF NOT EXISTS article_passage_bm25" not in code
    )


def test_0019_gate_marker():
    assert gate_migrations.MIGRATION_MARKERS["0019_passages.sql"] == [
        "table:episteme.article_passage",
        "function:episteme_api.search_passages(text[], boolean)",
    ]


def test_schema_sql_carries_the_0019_bodies_and_table():
    new = _functions(_MIGRATION)
    assert {
        "episteme_api_internal.abstract_doc",
        "episteme_api_internal.descriptor_tsquery",
        "episteme_api_internal.article_meta",
        "episteme_api_internal.search_terms",
        "episteme_api.search_passages",
        "episteme_api.article_passages",
    } <= set(new)
    schema_text = (_DB_DIR / "schema.sql").read_text(encoding="utf-8")
    schema = _functions(_DB_DIR / "schema.sql")
    # 0021 replaces search_passages (articles first), then 0023 (passage time budget);
    # schema.sql carries the 0023 body (checked in test_migration_0023).
    later = _functions(_MIGRATIONS / "0021_passages_articles_first.sql")
    assert "episteme_api.search_passages" in later
    for name, text in new.items():
        assert schema_text.count(f"CREATE OR REPLACE FUNCTION {name}(") == 1, name
        if name in later:
            continue
        assert schema.get(name) == text, name
    assert "CREATE TABLE IF NOT EXISTS episteme.article_passage (" in schema_text
    assert "ON episteme.article_passage (source_file)" in schema_text


def test_0019_functions_follow_the_0015_rules():
    """search_path pg_catalog, pg_temp everywhere; a function that reads an episteme table
    is SECURITY DEFINER and STABLE; the pg_textsearch names (<@>, to_bm25query) are
    qualified with the extension schema (search_path holds pg_catalog only)."""
    for name, text in _functions(_MIGRATION).items():
        header, body = _header(text), _body(text)
        assert "SET search_path = pg_catalog, pg_temp" in header, name
        if re.search(r"\bepisteme\.[a-z]", body):
            assert "SECURITY DEFINER" in header and "STABLE" in header, name
        assert len(re.findall(r"<@>", body)) == len(re.findall(r"OPERATOR\(%1\$s\.<@>\)", body))
        assert len(re.findall(r"to_bm25query", body)) == len(
            re.findall(r"%1\$s\.to_bm25query", body)
        )


def test_search_terms_calls_descriptor_tsquery():
    """search_terms builds each descriptor's query with descriptor_tsquery, the OR (in
    order) of descriptor_term_queries; the term helper holds the 0018 loop (term order,
    the 1000-character cut, the empty-query and repeat skips)."""
    fns = _functions(_MIGRATION)
    body = _body(fns["episteme_api_internal.search_terms"])
    assert "v_q := episteme_api_internal.descriptor_tsquery(v_ui);" in body
    assert "websearch_to_tsquery" not in body
    helper = fns["episteme_api_internal.descriptor_tsquery"]
    assert "RETURNS tsquery" in _header(helper)
    fold = _body(helper)
    assert "episteme_api_internal.descriptor_term_queries(" in fold and "ORDER BY d.n" in fold
    assert "v_q := CASE WHEN v_q IS NULL THEN v_one ELSE v_q || v_one END;" in fold
    terms = fns["episteme_api_internal.descriptor_term_queries"]
    assert "RETURNS TABLE (n int, query tsquery)" in _header(terms)
    hbody = _body(terms)
    for piece in (
        'ORDER BY t.term_norm COLLATE "C", t.term COLLATE "C"',
        "pg_catalog.websearch_to_tsquery(",
        "pg_catalog.left(v_term, 1000)",
        "pg_catalog.numnode(v_one) = 0",
        "pg_catalog.querytree(v_one) = 'T'",
        "v_one::text = ANY (v_seen)",
    ):
        assert piece in hbody, piece
    # The rest of the 0018 body is unchanged: the 0018 body without its term loop equals
    # the 0019 body without the helper call.
    old = _body(_functions(_MIGRATION_0018)["episteme_api_internal.search_terms"])
    old_loop = re.search(r"\n        v_q := NULL;\n.*?        END LOOP;\n", old, re.S)
    assert old_loop
    old_rest = old.replace(old_loop.group(0), "\n")
    new_rest = body.replace(
        "\n        v_q := episteme_api_internal.descriptor_tsquery(v_ui);\n", "\n"
    )
    strip = re.compile(r"^    v_(term|one|seen)\s.*\n", re.M)
    # The one change outside the loop: the `terms used` note (no stray space).
    old_note = (
        "pg_catalog.format('terms used: %s %s; query: %s',\n"
        "                                        v_ui, coalesce(v_name, ''), v_q::text);"
    )
    new_note = (
        "pg_catalog.format('terms used: %s%s; query: %s',\n"
        "                                        v_ui,\n"
        "                                        CASE WHEN coalesce(v_name, '') = '' THEN ''\n"
        "                                             ELSE ' ' || v_name END,\n"
        "                                        v_q::text);"
    )
    assert old_note in old_rest and new_note in new_rest
    assert strip.sub("", old_rest).replace(old_note, new_note) == new_rest


def test_bm25_chunks_shape():
    """bm25_chunks: the pg_textsearch limit (64 exact operands), operands counted as the
    quoted lexemes of the tsquery text (repeats included), absorption by an '&'-only
    branch into a branch without '|' or '!', chunks in text order. No table read."""
    text = _functions(_MIGRATION)["episteme_api_internal.bm25_chunks"]
    header, body = _header(text), _body(text)
    assert "IMMUTABLE" in header and "SECURITY DEFINER" not in header
    assert "RETURNS TABLE (chunk int, branch int, query tsquery, operands int)" in header
    assert "c_max  constant int := 64;" in body
    assert "c_lex  constant text := '''(?:[^'']|'''')*''';" in body
    assert "f.rest !~ '[|!<]' AS pure" in body and "f.rest !~ '[|!]' AS conj" in body
    assert "f.rest !~ ':' AS plain" in body
    assert "a.pure AND g.conj AND a.plain AND g.plain AND a.ops <= c_max" in body
    assert "AND a.t <> g.t AND a.lex <@ g.lex" in body
    assert 'ORDER BY g.t COLLATE "C"' in body
    assert "IF r.ops > c_max THEN" in body and "v_ops + r.ops > c_max" in body
    assert not re.search(r"\bepisteme\.[a-z]", body)


def test_search_passages_scans_per_chunk():
    body = _body(_functions(_MIGRATION)["episteme_api.search_passages"])
    assert "episteme_api_internal.bm25_chunks(v_br)" in body
    assert "episteme_api_internal.descriptor_term_queries(v_ui)" in body
    assert "episteme_api_internal.descriptor_term_queries(v_child)" in body
    # Both tiers scan per chunk; the stated query stays q_any.
    assert body.count("v_chunks[ch]::text, v_scan)") == 2
    assert "v_q_any::text, v_scan)" not in body
    assert "'query', v_q_any::text" in body
    assert "'index_chunks', pg_catalog.cardinality(v_chunks)" in body
    assert "'not searched: a term of %s has more than 64 words'" in body
    # The capped note also covers a merged union cut by the merge LIMIT.
    assert body.count("IF v_full_scan OR coalesce(pg_catalog.cardinality(v_ids), 0) >= v_scan") == 2


def _declared(body: str) -> set[str]:
    """The PL/pgSQL variables of a body (its DECLARE block) and its integer FOR loops."""
    names: set[str] = set()
    if "DECLARE" in body:
        block = body.split("DECLARE", 1)[1].split("\nBEGIN", 1)[0]
        names |= set(re.findall(r"^\s+(\w+)\s", block, re.M))
    names |= set(re.findall(r"\bFOR (\w+) IN\b", body))
    return names


def _sql_names(body: str) -> set[str]:
    """CTE names and table or column aliases of the SQL in a body."""
    names = set(re.findall(r"(?:WITH|,)\s+(\w+) AS \(", body))
    names |= set(re.findall(r"\bAS (\w+)\b", body))
    names |= set(re.findall(r"\) (\w+)\b(?! AS)", body))
    names |= set(re.findall(r"\b(?:FROM|JOIN) [\w.]+ (\w+)\b", body))
    return names


_SQL_WORDS = {
    "ON",
    "WHERE",
    "ORDER",
    "GROUP",
    "LIMIT",
    "CROSS",
    "LEFT",
    "JOIN",
    "OFFSET",
    "WITH",
    "THEN",
    "ELSE",
    "END",
    "AND",
    "OR",
    "LOOP",
    "INTO",
    "FROM",
    "IS",
    "true",
    "false",
    "text",
    "int",
    "tsquery",
    "jsonb",
    "boolean",
    "real",
}


def test_0019_variables_do_not_shadow_sql_names():
    """A PL/pgSQL variable named like a CTE or an alias of the SQL in the same body
    captures the qualified references (round-3 failure: the loop record r hid the CTE r:
    'record "r" has no field "article_id"')."""
    for name, text in _functions(_MIGRATION).items():
        body = _body(text)
        if "LANGUAGE plpgsql" not in _header(text):
            continue
        clash = (_declared(body) & _sql_names(body)) - _SQL_WORDS
        assert clash == set(), (name, sorted(clash))


def test_search_passages_note_texts():
    body = _body(_functions(_MIGRATION)["episteme_api.search_passages"])
    for piece in (
        "'no searchable terms: '",
        "'not run: time budget; search with fewer terms'",
        "'missing index: '",
        "'capped: first %s passages by BM25'",
        "'capped: narrower descriptors, first %s added'",
        "'unknown descriptor: '",
        "'at most %s descriptors per search'",
        "'no descriptors given'",
        "'terms used: %s%s; query: %s'",
    ):
        assert piece in body, piece
    # Ties: article_id then ord.
    assert 'p.article_id COLLATE "C", p.ord' in body


def test_search_passages_article_check_and_dedup_shape():
    """The article-level check reads the article's passages through the primary key
    (OFFSET 0 keeps the match out of the scan); the abstract tier drops only the records
    of articles in the returned full-text tier."""
    body = _body(_functions(_MIGRATION)["episteme_api.search_passages"])
    assert "p2.text @@" not in body
    assert "WHERE p2.article_id = g.article_id\n" in body and "OFFSET 0) p3" in body
    assert "jsonb_array_elements(v_ft_rows)" in body
    assert "r.pmid = ANY (v_ft_pmids)" in body and "r.pmcid = ANY (v_ft_pmcids)" in body
    assert "FROM episteme.articles a" not in body


def test_roles_file_lets_the_pipeline_evaluate_abstract_doc():
    text = (_DB_DIR / "grants/0015_api_roles.sql").read_text(encoding="utf-8")
    m = re.search(r"c_app constant text\[\] := ARRAY\[(.*?)\];", text, re.S)
    assert m and "'abstract_doc'" in m.group(1)


def test_grants_read_list_has_article_passage():
    text = (_DB_DIR / "grants/0015_api_tables.sql").read_text(encoding="utf-8")
    assert "'article_passage'" in text
    # pg_textsearch checks SELECT on the indexed partition: the owner reads the two
    # columns of the abstract index expression there, nothing else of the partition.
    m = re.search(r"c_bm25_cols constant text\[\] := ARRAY\[(.*?)\];", text, re.S)
    assert m, "grants file has no c_bm25_cols"
    assert set(re.findall(r"'([a-z_0-9.]+)'", m.group(1))) == {
        "article_body_pubmed.title",
        "article_body_pubmed.abstract",
    }
    assert "GRANT SELECT (%I) ON episteme.%I TO episteme_api_owner" in text


def test_extensions_sql_creates_pg_textsearch():
    text = (_DB_DIR / "extensions.sql").read_text(encoding="utf-8")
    assert "CREATE EXTENSION IF NOT EXISTS pg_textsearch;" in text


# ---------------------------------------------------------------------------
# pg
# ---------------------------------------------------------------------------
@pytest.mark.pg
def test_0019_idempotent(pg_conn):
    """0019 applied twice. Then 0021, 0022 and 0023 again (also on a failure), so
    episteme_test keeps the newest search_passages and passage_candidates bodies."""
    try:
        with pg_conn.cursor() as cur:
            for name in (
                "0015_api_layer.sql",
                "0016_api_perf.sql",
                "0017_api_no_timeouts.sql",
                "0018_question_terms.sql",
            ):
                cur.execute((_MIGRATIONS / name).read_text(encoding="utf-8"))
            cur.execute(_MIGRATION.read_text(encoding="utf-8"))
            cur.execute(_MIGRATION.read_text(encoding="utf-8"))
            cur.execute(
                "SELECT to_regclass('episteme.article_passage') IS NOT NULL, "
                "to_regprocedure('episteme_api.search_passages(text[], boolean)') IS NOT NULL, "
                "to_regprocedure('episteme_api.article_passages(text)') IS NOT NULL"
            )
            assert cur.fetchone() == (True, True, True)
            cur.execute(
                "SELECT family, default_limit, max_limit FROM episteme_api_internal.result_limit "
                "WHERE family = ANY (%s)",
                (sorted(_NEW_FAMILIES),),
            )
            rows = {r[0]: (r[1], r[2]) for r in cur.fetchall()}
            cur.execute(
                "SELECT p.proconfig FROM pg_proc p "
                "WHERE p.oid = 'episteme_api.search_passages(text[], boolean)'::regprocedure"
            )
            (settings,) = cur.fetchone()
        pg_conn.commit()
    finally:
        pg_conn.rollback()
        with pg_conn.cursor() as cur:
            for name in (
                "0021_passages_articles_first.sql",
                "0022_passages_probe_fence.sql",
                "0023_passage_time_budget.sql",
            ):
                cur.execute((_MIGRATIONS / name).read_text(encoding="utf-8"))
        pg_conn.commit()
    for family in _NEW_FAMILIES:
        assert rows[family] == config.API_RESULT_LIMITS[family], family
    assert "default_text_search_config=pg_catalog.english" in settings


def test_terms_used_note_has_no_stray_space():
    """A descriptor without a name row gives `terms used: <UI>; query: ...`, with no space
    before the semicolon (the name part, with its leading space, is dropped)."""
    for name in ("episteme_api_internal.search_terms", "episteme_api.search_passages"):
        body = _functions(_MIGRATION)[name]
        assert "'terms used: %s %s; query: %s'" not in body, name
        assert "'terms used: %s%s; query: %s'" in body, name
        assert "' ' || v_name" in body, name
