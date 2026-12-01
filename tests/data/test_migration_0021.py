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
    # Text route: the exact indexed expression. Full text: full set and probe; abstract:
    # one statement, the probe filter added for a further descriptor.
    assert body.count(f"{_FTS_EXPR} @@") == 3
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
    # An article collected in a newer band is not added again (its year columns differ):
    # an anti-join on the qualifying ids of the band, after the AND (no per-hit ANY).
    assert "u.article_id = ANY (v_q_ids)" not in body
    assert body.index("HAVING pg_catalog.count(*) = v_n) q") < body.index(
        "WHERE NOT EXISTS (SELECT 1 FROM pg_catalog.unnest(v_q_ids) AS e(article_id)"
    )
    for key in ("'articles'", "'capped'", "'not_run'", "'missing'", "'bands'"):
        assert key in body, key


def test_passage_candidates_is_in_schema_sql():
    """schema.sql carries passage_candidates once. 0022 replaces its body: schema.sql
    carries the 0022 body (checked in test_migration_0022)."""
    later = _functions(_MIGRATIONS / "0022_passages_probe_fence.sql")
    assert _HELPER in later
    schema_text = (_DB_DIR / "schema.sql").read_text(encoding="utf-8")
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


def test_passage_candidates_rarest_first_and_probes():
    """Finding 1: the descriptors are ordered rarest first (article_mesh rows of the group,
    ties in input order); the first reads its full set, each further descriptor probes the
    running intersection by key, with the band predicate; an empty intersection ends the
    band."""
    body = _body(_functions(_MIGRATION)[_HELPER])
    assert "SELECT pg_catalog.count(*) INTO v_cnt" in body
    assert "FROM pg_catalog.unnest(v_est) WITH ORDINALITY AS o(cnt, k)" in body
    assert "ORDER BY o.cnt, o.k);" in body
    assert "v_i := v_ord[v_j];" in body
    # The estimate runs after the deadline check, inside the descriptor loop.
    est = body.index("SELECT pg_catalog.count(*) INTO v_cnt")
    assert body.rfind("pg_catalog.clock_timestamp() >= p_deadline", 0, est) > body.index(
        "IF v_n > 1 THEN"
    )
    # Probes: abstract by $1 with the band, full text by v_s.
    assert "v_in_a := CASE WHEN v_j = 1 THEN '' ELSE ' AND a.id = ANY ($1)' END;" in body
    assert "v_in_b := CASE WHEN v_j = 1 THEN '' ELSE ' AND b.article_id = ANY ($1)' END;" in body
    assert "v_band_a, v_in_a, v_names[v_i])" in body
    assert "v_band_b, v_in_b, v_q::text)" in body
    assert body.count("USING v_s;") == 2
    assert "AND a.id = ANY (v_s)" in body
    assert "AND b.article_id = ANY (v_s)" in body
    assert "WHERE m.pmid = a.pmid AND m.descriptor_ui = ANY (v_grp)" in body
    # The running intersection and the early end of the band.
    assert "v_s := ARRAY(SELECT DISTINCT d.id FROM pg_catalog.unnest(v_d_ids) AS d(id));" in body
    assert "EXIT WHEN pg_catalog.cardinality(v_s) = 0;" in body
    # Hits keep the input index of the descriptor (basis keys, queries).
    assert "v_q := p_qs[v_i];" in body
    assert "pg_catalog.array_fill(v_i, ARRAY[pg_catalog.cardinality(v_r_ids)])" in body


def test_passage_candidates_variables_do_not_shadow_sql_names():
    body = _body(_functions(_MIGRATION)[_HELPER])
    words = {"ON", "WHERE", "ORDER", "GROUP", "LIMIT", "CROSS", "LEFT", "JOIN", "OFFSET"}
    words |= {"WITH", "THEN", "ELSE", "END", "AND", "OR", "LOOP", "INTO", "FROM", "IS"}
    words |= {"true", "false", "text", "int", "tsquery", "jsonb", "boolean", "HAVING"}
    clash = (_declared(body) & _sql_names(body)) - words
    assert clash == set(), sorted(clash)


_SEARCH = "episteme_api.search_passages"
_SEARCH_0019 = _MIGRATIONS / "0019_passages.sql"


def test_search_passages_header():
    text = _functions(_MIGRATION)[_SEARCH]
    header = _header(text)
    assert "p_descriptor_uis text[], p_include_narrower boolean DEFAULT false)" in header
    assert "RETURNS jsonb" in header
    assert "LANGUAGE plpgsql STABLE SECURITY DEFINER" in header
    assert "SET search_path = pg_catalog, pg_temp" in header
    assert "SET default_text_search_config = 'pg_catalog.english'" in header
    assert "SET enable_seqscan = off" in header


def test_search_passages_scores_candidate_articles_only():
    """No BM25 scan of the whole table: no chunks, no @@ filter on the indexed column or
    expression; the passages and the abstracts are read by the candidate ids."""
    body = _body(_functions(_MIGRATION)[_SEARCH])
    code = _code(body)
    assert "bm25_chunks" not in code
    assert "descriptor_term_queries" not in code
    assert "p.text @@" not in code
    assert "abstract_doc(b.title, b.abstract) @@" not in code
    assert "abstract_doc(c.title, c.abstract) @@" not in code
    assert "WHERE p.article_id = ANY (%4$L::pg_catalog.text[])" in body
    assert "AND b.article_id = ANY (%4$L::pg_catalog.text[])" in body
    # The candidate rows come from a fenced subquery (no BM25 index order there).
    assert body.count("OFFSET 0) c") == 2
    assert 'ORDER BY score DESC, c.article_id COLLATE "C", c.ord' in body
    assert 'ORDER BY score DESC, c.article_id COLLATE "C"\n' in body
    # A passage is a candidate when it matches any q_i (q_any), outside any index.
    assert (
        "WHERE pg_catalog.to_tsvector(''english''::pg_catalog.regconfig, c.text)\n"
        "                                    @@ %5$L::pg_catalog.tsquery"
    ) in body
    assert "v_ext, v_rank, c_pass_idx, v_c_ids, v_q_any::text, v_cands)" in body
    assert "v_ext, v_rank, c_abs_idx, v_c_ids, v_cands)" in body
    # Both tiers: candidates from the helper.
    assert body.count("episteme_api_internal.passage_candidates(") == 2
    assert "'full_text', v_q_uis, v_qs, v_added, v_cap, v_deadline);" in body
    assert "'abstract', v_q_uis, v_qs, v_added, v_cap, v_deadline);" in body
    assert "v_cap       int := episteme_api_internal.limit_for('candidate_articles');" in body
    # The 0019 every-descriptor checks are gone (the helper qualifies the articles).
    assert "covered" not in code and "cardinality(m.matched)" not in code


def test_search_passages_notes_and_provenance():
    body = _body(_functions(_MIGRATION)[_SEARCH])
    code = _code(body)
    for piece in (
        "'capped: %s newest articles of full_text'",
        "'capped: %s newest articles of abstract'",
        "'no searchable terms: '",
        "'not run: time budget; search with fewer terms'",
        "'missing index: '",
        "'capped: narrower descriptors, first %s added'",
        "'unknown descriptor: '",
        "'at most %s descriptors per search'",
        "'no descriptors given'",
        "'terms used: %s%s; query: %s'",
        "'narrower added to %s: %s'",
        "'limit: an article that matches only in its body text is not found'",
    ):
        assert piece in body, piece
    assert "'capped: first %s passages by BM25'" not in code
    assert "'capped: first %s abstracts by BM25'" not in code
    assert "'not searched: a term of %s has more than 64 words'" not in code
    # Provenance and settings.
    assert "'candidate_articles', pg_catalog.jsonb_build_object('full_text', v_n_ft," in body
    assert "'year_bands', v_bands," in body
    assert "v_bands := (v_cand ->> 'bands')::int;" in body
    assert "'index_chunks'" not in code
    assert "'passage_scan'" not in code and "v_scan" not in code
    assert "'candidate_articles', v_cap," in body
    # Row basis on both tiers; missing text indexes noted once per name.
    assert "'basis', v_basis -> m.article_id," in body
    assert "'basis', v_basis -> r.article_id," in body
    assert body.count("IF NOT (('missing index: ' || v_missing) = ANY (v_notes)) THEN") == 2
    # A not-run helper call empties both tiers.
    assert body.count("IF (v_cand ->> 'not_run')::boolean THEN") == 2


def test_search_passages_limit_note_on_searched_results_only():
    """Finding 5: the limit note comes after the 'no query' exit (not on refusals or on
    results without descriptors) and before the first candidate step."""
    body = _body(_functions(_MIGRATION)[_SEARCH])
    note = body.index("v_notes := v_notes || c_limit_note;")
    assert body.index("IF pg_catalog.cardinality(v_qs) = 0 THEN") < note
    assert note < body.index("episteme_api_internal.passage_candidates(")
    assert body.count("c_limit_note") == 2


def test_search_passages_not_run_resets_partial_work():
    """Finding 8: every late step sets v_late and leaves the block; after it, one place
    empties the rows and the capped notes and resets candidate_articles and year_bands."""
    body = _body(_functions(_MIGRATION)[_SEARCH])
    code = _code(body)
    assert code.count("v_late := true;") == 6
    assert len(re.findall(r"v_late := true;\n\s+EXIT work;", code)) == 6
    assert code.count("'not run: time budget; search with fewer terms'") == 1
    tail = code[code.index("END work;") :]
    block = tail[tail.index("IF v_late THEN") : tail.index("END IF;")]
    for reset in (
        "v_capped := ARRAY[]::text[];",
        "v_ft_rows := '[]'::jsonb;",
        "v_abs_rows := '[]'::jsonb;",
        "v_n_ft := 0;",
        "v_n_abs := 0;",
        "v_bands := 0;",
    ):
        assert reset in block, reset


def _piece(text: str, start: str, end: str) -> str:
    a = text.index(start)
    return text[a : text.index(end, a)]


def test_search_passages_keeps_the_0019_pieces():
    """Descriptor validation, narrower expansion, q_any, rank_text, release and extension
    lookups, index validity, PubMed de-duplication and the row text: as 0019."""
    old = _body(_functions(_SEARCH_0019)[_SEARCH])
    new = _body(_functions(_MIGRATION)[_SEARCH])
    for start, end in (
        ("    <<work>>\n", "        -- One query per known descriptor"),
        ("        FOR qn IN 1 ..", "        -- The BM25 filter runs per chunk"),
        ("        SELECT pg_catalog.quote_ident(n.nspname) INTO v_ext", "        -- Full-text"),
        ("    IF pg_catalog.to_regclass('episteme.reg_release')", "    <<work>>"),
        ("        SELECT pg_catalog.array_agg(DISTINCT x.e ->> 'pmid')", "        IF v_abs_ok"),
    ):
        assert _piece(old, start, end) in new, start
    # The narrower loop is the 0019 loop without the BM25 branch lists.
    loop = _piece(old, "            v_here := ARRAY[]::text[];", "            v_q_uis := v_q_uis")
    loop = re.sub(r"\n +FOR v_r IN\n.*?END LOOP;", "", loop, flags=re.S)
    assert "v_br" not in loop and loop in new
    # The rows: the 0019 matched_descriptors and the abstract text.
    for kept in (
        "ARRAY(SELECT q.ui\n"
        + " " * 35
        + "FROM unnest(v_q_uis, v_qs) WITH ORDINALITY AS q(ui, tq, k)",
        "coalesce(NULLIF(b.abstract, ''), b.title) AS text",
        "'section_path', 'Abstract', 'kind', 'abstract', 'text', r.text,",
        "LEFT JOIN LATERAL episteme_api_internal.article_meta(m.article_id, m.source) am",
    ):
        assert kept in new, kept
    # PubMed de-duplication: on the candidate ids, before the bm25_candidates cut.
    assert "= ANY (v_ft_pmids), false)" in new
    assert "AND NOT coalesce(x.e ->> 'pmcid' = ANY (v_ft_pmcids), false);" in new
    assert new.index("= ANY (v_ft_pmids), false)") < new.index("v_ext, v_rank, c_abs_idx")


def test_search_passages_names_are_qualified():
    """The pg_textsearch names carry the extension schema (search_path holds pg_catalog
    only)."""
    body = _body(_functions(_MIGRATION)[_SEARCH])
    assert len(re.findall(r"<@>", body)) == 2
    assert len(re.findall(r"OPERATOR\(%1\$s\.<@>\)", body)) == 2
    assert len(re.findall(r"to_bm25query", body)) == 2
    assert len(re.findall(r"%1\$s\.to_bm25query", body)) == 2


def test_search_passages_is_in_schema_sql():
    """schema.sql carries search_passages once. 0023 replaces its body: schema.sql
    carries the 0023 body (checked in test_migration_0023)."""
    later = _functions(_MIGRATIONS / "0023_passage_time_budget.sql")
    assert _SEARCH in later
    schema_text = (_DB_DIR / "schema.sql").read_text(encoding="utf-8")
    assert schema_text.count(f"CREATE OR REPLACE FUNCTION {_SEARCH}(") == 1


def test_search_passages_variables_do_not_shadow_sql_names():
    body = _body(_functions(_MIGRATION)[_SEARCH])
    words = {"ON", "WHERE", "ORDER", "GROUP", "LIMIT", "CROSS", "LEFT", "JOIN", "OFFSET"}
    words |= {"WITH", "THEN", "ELSE", "END", "AND", "OR", "LOOP", "INTO", "FROM", "IS"}
    words |= {"true", "false", "text", "int", "tsquery", "jsonb", "boolean", "real"}
    clash = (_declared(body) & _sql_names(body)) - words
    assert clash == set(), sorted(clash)


# ---------------------------------------------------------------------------
# pg
# ---------------------------------------------------------------------------
@pytest.mark.pg
def test_0021_idempotent(pg_conn):
    """0021 applied twice. Then 0022 and 0023 again (also on a failure), so episteme_test
    keeps the newest passage_candidates and search_passages bodies."""
    try:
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
    finally:
        pg_conn.rollback()
        with pg_conn.cursor() as cur:
            cur.execute((_MIGRATIONS / "0022_passages_probe_fence.sql").read_text(encoding="utf-8"))
            cur.execute((_MIGRATIONS / "0023_passage_time_budget.sql").read_text(encoding="utf-8"))
        pg_conn.commit()
    assert "enable_seqscan=off" in settings
    assert "search_path=pg_catalog, pg_temp" in settings
