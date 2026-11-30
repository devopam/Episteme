-- Migration 0019 -- passage search: the article_passage table, the abstract_doc and
-- descriptor_tsquery helpers (search_terms now calls descriptor_tsquery, same result),
-- article_meta, search_passages and article_passages, and the result_limit families of
-- the passage search.
-- Idempotent. Apply after 0018, as episteme_sys_admin (owner). One transaction.
-- Design: docs/superpowers/specs/2026-11-26-passage-search-design.md (section 6).
--
-- Needs the pg_textsearch extension (in shared_preload_libraries; CREATE EXTENSION as
-- superuser, extensions.sql). The two BM25 indexes are NOT created here: the operator
-- builds them with `python -m episteme.data.db.bm25_index build` (quiet database):
--   episteme.article_passage_bm25_idx
--       ON episteme.article_passage USING bm25 (text) WITH (text_config='english')
--   episteme.article_body_pubmed_abstract_bm25_idx
--       ON episteme.article_body_pubmed USING bm25
--       ((episteme_api_internal.abstract_doc(title, abstract))) WITH (text_config='english')
-- Until an index exists, its tier is empty with the note 'missing index: <name>'.
-- After this file, run the grants file grants/0015_api_roles.sql (the reader gets EXECUTE
-- on the new public functions), then `python -m episteme.reference.api_settings sync`
-- (the limits, and the owner's SELECT on article_passage).

BEGIN;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'pg_textsearch') THEN
        RAISE EXCEPTION '0019 needs the pg_textsearch extension';
    END IF;
END
$$;

-- Seed values equal config.API_RESULT_LIMITS (a test compares them).
INSERT INTO episteme_api_internal.result_limit (family, default_limit, max_limit)
VALUES ('bm25_candidates', 200, 1000),
       ('passage_scan', 2000, 10000),
       ('passages_per_article', 3, 10),
       ('max_articles', 20, 100),
       ('narrower_max', 50, 200)
ON CONFLICT (family) DO NOTHING;

-- Passages of an article, in reading order (the `pmc passages` stage fills it from the
-- JATS XML). section_path: the section titles joined with ' > ' ('Abstract' for the
-- abstract, 'Body' for a body without sections). source_file: input_key of the XML file
-- (a re-extract of one file replaces its passages only).
CREATE TABLE IF NOT EXISTS episteme.article_passage (
    article_id   text NOT NULL,
    source       text NOT NULL,
    ord          int NOT NULL,
    section_path text NOT NULL,
    kind         text NOT NULL CHECK (kind IN ('title', 'abstract', 'paragraph', 'caption', 'table')),
    text         text NOT NULL,
    n_words      int NOT NULL,
    source_file  text NOT NULL,
    loaded_at    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (article_id, ord)
);
CREATE INDEX IF NOT EXISTS article_passage_source_file_idx
    ON episteme.article_passage (source_file);

-- The text of a PubMed record that the abstract BM25 index holds and search_passages
-- matches: title, one space, abstract (NULL parts are empty). The index expression and
-- the query must be this same call.
CREATE OR REPLACE FUNCTION episteme_api_internal.abstract_doc(title text, abstract text)
RETURNS text
LANGUAGE sql IMMUTABLE PARALLEL SAFE
SET search_path = pg_catalog, pg_temp
AS $$ SELECT coalesce(title, '') || ' ' || coalesce(abstract, '') $$;

-- The term queries of one MeSH descriptor (the 0018 search_terms loop, unchanged), n = 1,
-- 2, ... in order: websearch_to_tsquery('english', term) over the name and the entry terms
-- of every concept, in term_norm order, each term cut at 1000 characters; a term that
-- gives an empty query or a query already given is dropped. No row when the descriptor
-- has no term or only stop-word terms.
CREATE OR REPLACE FUNCTION episteme_api_internal.descriptor_term_queries(descriptor_ui text)
RETURNS TABLE (n int, query tsquery)
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_term text;
    v_one  tsquery;
    v_seen text[] := ARRAY[]::text[];
BEGIN
    n := 0;
    FOR v_term IN
        SELECT t.term FROM episteme.mesh_term t
         WHERE t.descriptor_ui = descriptor_term_queries.descriptor_ui
         ORDER BY t.term_norm COLLATE "C", t.term COLLATE "C"
    LOOP
        v_one := pg_catalog.websearch_to_tsquery(
            'english'::pg_catalog.regconfig, pg_catalog.left(v_term, 1000));
        CONTINUE WHEN pg_catalog.numnode(v_one) = 0
                   OR pg_catalog.querytree(v_one) = 'T'
                   OR v_one::text = ANY (v_seen);
        v_seen := v_seen || v_one::text;
        n := n + 1;
        query := v_one;
        RETURN NEXT;
    END LOOP;
END
$$;

-- The query of one MeSH descriptor: the OR of its term queries in order (the 0018
-- search_terms query, unchanged). NULL when there is none.
CREATE OR REPLACE FUNCTION episteme_api_internal.descriptor_tsquery(descriptor_ui text)
RETURNS tsquery
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_one tsquery;
    v_q   tsquery;
BEGIN
    FOR v_one IN
        SELECT d.query
          FROM episteme_api_internal.descriptor_term_queries(descriptor_tsquery.descriptor_ui) AS d
         ORDER BY d.n
    LOOP
        v_q := CASE WHEN v_q IS NULL THEN v_one ELSE v_q || v_one END;
    END LOOP;
    RETURN v_q;
END
$$;

-- The OR-branches of a BM25 Boolean filter, in index-sized chunks. pg_textsearch 1.6.0
-- plans no BM25 index scan for a tsquery with more than 64 exact operands
-- (TP_BOOLEAN_MAX_EXACT_OPERANDS; every lexeme operand counts, repeats included): a
-- larger filter becomes a sequential scan. The OR of the returned chunks matches exactly
-- the rows that the OR of p_branches matches, less the oversized branches.
--   * Branches: the non-empty entries of p_branches; a repeated query text once.
--   * Operands of a branch: its quoted lexemes in the tsquery text, repeats included.
--   * Absorption: a branch B is dropped when another branch A has only '&' operators,
--     every lexeme of A is in B, and B has no '|' or '!' (B then implies A). Of two '&'
--     branches with the same lexemes, the one with the smaller text (COLLATE "C") stays.
--     An absorber has at most 64 operands (it is searched); a branch with a prefix (:*)
--     or weighted lexeme neither absorbs nor is absorbed (websearch_to_tsquery gives
--     none). Such lexemes count as operands here (pg_textsearch does not count them:
--     the chunks are then smaller than needed, never larger).
--   * Chunks: the kept branches in text order (COLLATE "C"), filled up to 64 operands:
--     rows chunk = 1, 2, ..., branch NULL, query the OR of the chunk, operands its count.
--   * A branch with more than 64 operands fits no chunk: one row chunk 0, branch its
--     position in p_branches (1-based), query the branch, operands its count.
CREATE OR REPLACE FUNCTION episteme_api_internal.bm25_chunks(p_branches tsquery[])
RETURNS TABLE (chunk int, branch int, query tsquery, operands int)
LANGUAGE plpgsql IMMUTABLE PARALLEL SAFE
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    c_max  constant int := 64;
    c_lex  constant text := '''(?:[^'']|'''')*''';
    v_cur  tsquery;
    v_ops  int := 0;
    v_n    int := 0;
    r      record;
BEGIN
    FOR r IN
        WITH b AS (
            SELECT u.k::int AS k, u.q, u.q::text AS t
              FROM pg_catalog.unnest(p_branches) WITH ORDINALITY AS u(q, k)
             WHERE u.q IS NOT NULL AND pg_catalog.numnode(u.q) > 0
        ), d AS (
            SELECT DISTINCT ON (b.t) b.k, b.q, b.t
              FROM b
             ORDER BY b.t, b.k
        ), f AS (
            SELECT d.k, d.q, d.t,
                   ARRAY(SELECT DISTINCT m.x[1]
                           FROM pg_catalog.regexp_matches(d.t, c_lex, 'g') AS m(x)
                          ORDER BY 1) AS lex,
                   (SELECT pg_catalog.count(*)
                      FROM pg_catalog.regexp_matches(d.t, c_lex, 'g'))::int AS ops,
                   pg_catalog.regexp_replace(d.t, c_lex, '', 'g') AS rest
              FROM d
        ), g AS (
            SELECT f.k, f.q, f.t, f.lex, f.ops,
                   f.rest !~ '[|!<]' AS pure,
                   f.rest !~ '[|!]' AS conj,
                   f.rest !~ ':' AS plain
              FROM f
        )
        SELECT g.k, g.q, g.t, g.ops
          FROM g
         WHERE NOT EXISTS (
               SELECT 1 FROM g a
                WHERE a.pure AND g.conj AND a.plain AND g.plain AND a.ops <= c_max
                  AND a.t <> g.t AND a.lex <@ g.lex
                  AND (NOT (g.lex <@ a.lex) OR NOT g.pure
                       OR a.t COLLATE "C" < g.t COLLATE "C"))
         ORDER BY g.t COLLATE "C"
    LOOP
        IF r.ops > c_max THEN
            chunk := 0;
            branch := r.k;
            query := r.q;
            operands := r.ops;
            RETURN NEXT;
            CONTINUE;
        END IF;
        IF v_cur IS NOT NULL AND v_ops + r.ops > c_max THEN
            v_n := v_n + 1;
            chunk := v_n;
            branch := NULL;
            query := v_cur;
            operands := v_ops;
            RETURN NEXT;
            v_cur := NULL;
            v_ops := 0;
        END IF;
        v_cur := CASE WHEN v_cur IS NULL THEN r.q ELSE v_cur || r.q END;
        v_ops := v_ops + r.ops;
    END LOOP;
    IF v_cur IS NOT NULL THEN
        v_n := v_n + 1;
        chunk := v_n;
        branch := NULL;
        query := v_cur;
        operands := v_ops;
        RETURN NEXT;
    END IF;
END
$$;

-- search_terms: the 0018 behaviour (see 0018 for the contract); each descriptor's query
-- now comes from descriptor_tsquery.
CREATE OR REPLACE FUNCTION episteme_api_internal.search_terms(
    p_descriptor_uis text[], p_sources text[] DEFAULT NULL, p_limit int DEFAULT NULL)
RETURNS SETOF episteme_api_internal.article_row
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
-- Never a sequential scan of a partition: the match must go through its index.
SET enable_seqscan = off
AS $$
DECLARE
    c_covered constant text[] := ARRAY['pubmed', 'pmc', 'openalex', 'bookshelf', 'dailymed', 'ema_epar'];
    c_max_uis constant int := 20;
    v_uis     text[] := ARRAY[]::text[];
    v_ui      text;
    v_name    text;
    v_q       tsquery;
    v_q_uis   text[] := ARRAY[]::text[];
    v_qs      tsquery[] := ARRAY[]::tsquery[];
    v_want    text[];
    v_ready   text[] := ARRAY[]::text[];
    v_unbuilt text[] := ARRAY[]::text[];
    v_rels    text[] := ARRAY[]::text[];
    v_rel     text;
    v_src     text;
    v_other   text;
    v_scan    int := episteme_api_internal.limit_for('search_scan');
    v_rank_chars int := episteme_api_internal.limit_for('search_rank_chars');
    v_budget  int := episteme_api_internal.limit_for('time_budget_ms');
    v_deadline timestamptz :=
        pg_catalog.statement_timestamp() + pg_catalog.make_interval(secs => v_budget / 1000.0);
    v_old_wm  text;
    v_capped  text[] := ARRAY[]::text[];
    v_n       int;
    v_part    episteme_api_internal.article_row[];
    v_cand    episteme_api_internal.article_row[] := ARRAY[]::episteme_api_internal.article_row[];
    v_row     episteme_api_internal.article_row;
BEGIN
    v_row.kind := 'note';
    IF pg_catalog.cardinality(p_descriptor_uis) > c_max_uis THEN
        v_row.note := pg_catalog.format('at most %s descriptors per search', c_max_uis);
        RETURN NEXT v_row;
        RETURN;
    END IF;
    IF p_descriptor_uis IS NOT NULL THEN
        FOREACH v_ui IN ARRAY p_descriptor_uis LOOP
            IF v_ui <> '' AND NOT (v_ui = ANY (v_uis)) THEN
                v_uis := v_uis || v_ui;
            END IF;
        END LOOP;
    END IF;
    IF pg_catalog.cardinality(v_uis) = 0 THEN
        v_row.note := 'no descriptors given';
        RETURN NEXT v_row;
        RETURN;
    END IF;

    IF p_sources IS NOT NULL AND pg_catalog.cardinality(p_sources) = 0 THEN
        v_row.note := 'no sources requested';
        RETURN NEXT v_row;
        RETURN;
    END IF;
    v_row := NULL;

    v_want := ARRAY(SELECT u.s FROM pg_catalog.unnest(c_covered) WITH ORDINALITY AS u(s, n)
                     WHERE p_sources IS NULL OR u.s = ANY (p_sources)
                     ORDER BY u.n);
    IF p_sources IS NOT NULL THEN
        SELECT pg_catalog.string_agg(d.s, ', ' ORDER BY d.s COLLATE "C") INTO v_other
          FROM (SELECT DISTINCT x.s FROM pg_catalog.unnest(p_sources) AS x(s)
                 WHERE x.s IS NOT NULL AND NOT (x.s = ANY (c_covered))) d;
        IF v_other IS NOT NULL THEN
            v_row.kind := 'note';
            v_row.note := 'not covered by full-text search: ' || pg_catalog.left(v_other, 500);
            RETURN NEXT v_row;
            v_row := NULL;
        END IF;
    END IF;

    FOREACH v_src IN ARRAY v_want LOOP
        IF EXISTS (SELECT 1 FROM pg_catalog.pg_index i
                    WHERE i.indexrelid = pg_catalog.to_regclass(
                              'episteme.article_body_' || v_src || '_fts_idx')
                      AND i.indrelid = pg_catalog.to_regclass('episteme.article_body_' || v_src)
                      AND i.indisvalid) THEN
            v_rel := NULL;
            IF pg_catalog.to_regclass('episteme.reg_release') IS NOT NULL THEN
                SELECT rr.release_id INTO v_rel
                  FROM episteme.reg_release rr
                 WHERE rr.dataset = v_src AND rr.is_latest
                 LIMIT 1;
            END IF;
            v_ready := v_ready || v_src;
            v_rels := v_rels || v_rel;
        ELSE
            v_unbuilt := v_unbuilt || v_src;
        END IF;
    END LOOP;
    IF pg_catalog.cardinality(v_unbuilt) > 0 THEN
        v_row.kind := 'note';
        v_row.note := 'full-text index not built, not searched: '
                      || pg_catalog.array_to_string(v_unbuilt, ', ');
        RETURN NEXT v_row;
        v_row := NULL;
        FOREACH v_src IN ARRAY v_unbuilt LOOP
            RETURN NEXT episteme_api_internal.missing_article(v_src, v_src);
        END LOOP;
    END IF;

    -- One query per known descriptor: the OR of its terms, in term_norm order.
    v_row.kind := 'note';
    FOREACH v_ui IN ARRAY v_uis LOOP
        IF NOT EXISTS (SELECT 1 FROM episteme.mesh_term t WHERE t.descriptor_ui = v_ui) THEN
            v_row.note := 'unknown descriptor: ' || pg_catalog.left(v_ui, 500);
            RETURN NEXT v_row;
            CONTINUE;
        END IF;
        v_name := NULL;
        SELECT t.term INTO v_name
          FROM episteme.mesh_term t
         WHERE t.descriptor_ui = v_ui AND t.term_kind = 'name'
         ORDER BY t.term COLLATE "C"
         LIMIT 1;
        v_q := episteme_api_internal.descriptor_tsquery(v_ui);
        IF v_q IS NULL THEN
            v_row.note := 'no searchable words in the terms of ' || v_ui;
            RETURN NEXT v_row;
            CONTINUE;
        END IF;
        v_row.note := pg_catalog.format('terms used: %s%s; query: %s',
                                        v_ui,
                                        CASE WHEN coalesce(v_name, '') = '' THEN ''
                                             ELSE ' ' || v_name END,
                                        v_q::text);
        RETURN NEXT v_row;
        v_q_uis := v_q_uis || v_ui;
        v_qs := v_qs || v_q;
    END LOOP;
    IF pg_catalog.cardinality(v_ready) = 0 OR pg_catalog.cardinality(v_qs) = 0
       OR coalesce(p_limit, 1) <= 0 THEN
        RETURN;
    END IF;

    -- work_mem for the candidate scans (transaction-local; set back before every return).
    v_old_wm := pg_catalog.current_setting('work_mem');
    PERFORM pg_catalog.set_config('work_mem',
        episteme_api_internal.limit_for('search_work_mem_mb') || 'MB', true);

    -- Candidates per descriptor and source: the first v_scan index matches by article_id,
    -- then ranked. relation holds the descriptor UI.
    FOR k IN 1 .. pg_catalog.cardinality(v_qs) LOOP
        v_q := v_qs[k];
        FOREACH v_src IN ARRAY v_ready LOOP
            IF pg_catalog.clock_timestamp() >= v_deadline THEN
                PERFORM pg_catalog.set_config('work_mem', v_old_wm, true);
                v_row.note := pg_catalog.format(
                    'not run: time budget of %s ms spent before %s / %s finished; '
                    || 'search with fewer terms', v_budget, v_q_uis[k], v_src);
                RETURN NEXT v_row;
                RETURN;
            END IF;
            SELECT pg_catalog.count(*)::int,
                   pg_catalog.array_agg(ROW('article', b.article_id, b.source, b.title, b.year,
                       pg_catalog.ts_rank_cd(
                           CASE WHEN v_src IN ('dailymed', 'ema_epar')
                                THEN episteme_api_internal.fts_doc(b.source, b.title, b.abstract,
                                         pg_catalog.left(b.body_text, v_rank_chars),
                                         pg_catalog.left(b.text_override, v_rank_chars))
                                ELSE episteme_api_internal.fts_doc(b.source, b.title, b.abstract, b.body_text, b.text_override)
                           END,
                           v_q)::real,
                       v_q_uis[k], NULL, NULL, NULL, NULL)::episteme_api_internal.article_row)
              INTO v_n, v_part
              FROM (SELECT b.article_id, b.source, b.title, b.year, b.abstract, b.body_text,
                           b.text_override
                      FROM episteme.article_body b
                     WHERE b.source = v_src
                       AND episteme_api_internal.fts_doc(b.source, b.title, b.abstract, b.body_text, b.text_override) @@ v_q
                     ORDER BY b.article_id COLLATE "C"
                     LIMIT v_scan) b;
            IF v_n >= v_scan THEN
                v_capped := v_capped || pg_catalog.format(
                    'capped: first %s matches by article_id of %s for %s',
                    v_scan, v_src, v_q_uis[k]);
            END IF;
            IF v_n > 0 THEN
                v_cand := v_cand || v_part;
            END IF;
        END LOOP;
    END LOOP;

    PERFORM pg_catalog.set_config('work_mem', v_old_wm, true);
    FOREACH v_other IN ARRAY v_capped LOOP
        v_row.note := v_other;
        RETURN NEXT v_row;
    END LOOP;

    -- One row per article: the first descriptor (input order) keeps the relation and the
    -- score; the others are named in the note, in input order.
    RETURN QUERY
    SELECT 'article'::text, h.article_id, h.source, h.title, h.year, h.score, h.relation,
           v_rels[pg_catalog.array_position(v_ready, h.source)],
           episteme_api_internal.licence_for(h.source),
           'also found by: ' || h.others, a.source_file
      FROM (SELECT f.article_id, f.source, f.title, f.year, f.score, f.relation, f.others
              FROM (SELECT c.article_id, c.source, c.title, c.year, c.score, c.relation,
                           pg_catalog.row_number() OVER w AS rn,
                           pg_catalog.string_agg(c.relation, ', ') OVER (w
                               ROWS BETWEEN 1 FOLLOWING AND UNBOUNDED FOLLOWING) AS others
                      FROM pg_catalog.unnest(v_cand) AS c
                    WINDOW w AS (PARTITION BY c.article_id, c.source
                                 ORDER BY pg_catalog.array_position(v_q_uis, c.relation))) f
             WHERE f.rn = 1
             ORDER BY f.score DESC, f.article_id COLLATE "C"
             LIMIT p_limit) h
      LEFT JOIN LATERAL (
           SELECT ar.source_file FROM episteme.articles ar
            WHERE ar.id = h.article_id AND ar.source = h.source
            ORDER BY ar.source_file COLLATE "C"
            LIMIT 1) a ON true
     ORDER BY h.score DESC, h.article_id COLLATE "C";
END
$$;

-- Public, capped function (family 'search').
CREATE OR REPLACE FUNCTION episteme_api.search_terms(
    p_descriptor_uis text[], p_sources text[] DEFAULT NULL)
RETURNS SETOF episteme_api_internal.article_row
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT * FROM episteme_api_internal.cap_articles(
        ARRAY(SELECT r FROM episteme_api_internal.search_terms(
                  p_descriptor_uis, p_sources,
                  episteme_api_internal.limit_for('search') + 1) AS r),
        'search', true)
$$;

-- Identifiers of one article from its articles row: pmid, pmcid, doi, journal, year
-- (0 = NULL), license, source_file (the smallest, if the id repeats). articles has no
-- index on id: an id 'pmcid:<PMCID>' is probed through the pmcid index, 'pmid:<PMID>'
-- through the pmid index; another id form reads by id and source. No row: no result.
CREATE OR REPLACE FUNCTION episteme_api_internal.article_meta(p_article_id text, p_source text)
RETURNS TABLE (pmid text, pmcid text, doi text, journal text, year int, license text,
               source_file text)
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    IF p_article_id LIKE 'pmcid:%' THEN
        RETURN QUERY
        SELECT a.pmid, a.pmcid, a.doi, a.journal, NULLIF(a.year, 0), a.license, a.source_file
          FROM episteme.articles a
         WHERE a.pmcid = pg_catalog.substr(p_article_id, 7)
           AND a.id = p_article_id AND a.source = p_source
         ORDER BY a.source_file COLLATE "C"
         LIMIT 1;
    ELSIF p_article_id LIKE 'pmid:%' THEN
        RETURN QUERY
        SELECT a.pmid, a.pmcid, a.doi, a.journal, NULLIF(a.year, 0), a.license, a.source_file
          FROM episteme.articles a
         WHERE a.pmid = pg_catalog.substr(p_article_id, 6)
           AND a.id = p_article_id AND a.source = p_source
         ORDER BY a.source_file COLLATE "C"
         LIMIT 1;
    ELSE
        RETURN QUERY
        SELECT a.pmid, a.pmcid, a.doi, a.journal, NULLIF(a.year, 0), a.license, a.source_file
          FROM episteme.articles a
         WHERE a.id = p_article_id AND a.source = p_source
         ORDER BY a.source_file COLLATE "C"
         LIMIT 1;
    END IF;
END
$$;

-- search_passages: passages on confirmed MeSH descriptors, BM25 order, two strict tiers
-- (spec 6.3; owner decisions Q2 a, Q3). Repeatable, never partial. Returns one jsonb
-- object {rows, notes, provenance}.
--   * Descriptors: p_descriptor_uis NULL, or with no value that is not NULL or empty:
--     note 'no descriptors given'. More than 20 entries (raw array): note 'at most 20
--     descriptors per search'. Nothing else then. Per descriptor, in input order (repeats
--     dropped): an unknown UI gives 'unknown descriptor: <UI>'; q_i =
--     descriptor_tsquery(UI); an empty q_i gives 'no searchable terms: <UI>' and the
--     descriptor is dropped. With p_include_narrower, q_i is OR-extended with the
--     descriptor_tsquery of each descriptor below it in mesh_tree (UI order; at most
--     limit_for('narrower_max') added in all, input order first; a full cap gives
--     'capped: narrower descriptors, first <n> added'); note 'narrower added to <UI>:
--     <UI>, <UI>'. Then the note 'terms used: <UI> <name>; query: <q_i>'.
--   * q_any = OR of the q_i. rank_text: the distinct lower-case words (term_norm) of
--     every term of the searched and the added descriptors; of the words with one
--     English stem, the first (COLLATE "C"); stop words dropped; space-joined in
--     COLLATE "C" order. The ranking text lists each word once (repeats count extra).
--   * Full-text tier (articles with rows in article_passage): the first
--     limit_for('passage_scan') passages with text @@ q_any by BM25 score (index
--     article_passage_bm25_idx), ties article_id (COLLATE "C"), ord; a full set gives
--     'capped: first <n> passages by BM25'. A passage's matched_descriptors are the UIs
--     whose q_i it matches. Its article must match every q_i in some passage (Q2 a:
--     article-level AND, passage-level ANY). The first limit_for('bm25_candidates')
--     qualified passages are kept.
--   * Abstract tier: the same on article_body source 'pubmed' with
--     abstract_doc(title, abstract) (index article_body_pubmed_abstract_bm25_idx; a full
--     set gives 'capped: first <n> abstracts by BM25'); the abstract must match every
--     q_i. A record whose PMID or PMCID belongs to an article of the returned full-text
--     tier is not shown again. One row per record: ord 0, section_path
--     'Abstract', kind 'abstract', text the abstract (the title when there is none).
--   * A missing or invalid BM25 index, or no pg_textsearch: note 'missing index:
--     <name>' and that tier is empty (never a sequential scan).
--   * Index chunks: pg_textsearch plans a BM25 index scan only for a filter of at most
--     64 operands. The filter is the term queries of the searched and added descriptors,
--     in bm25_chunks (absorbed branches dropped, chunks of at most 64 operands); each
--     tier runs one BM25 scan per chunk and keeps the first limit_for('passage_scan') of
--     their union (same order): the same rows as one scan of q_any. A chunk that returns
--     a full set gives the capped note. A term query with more than 64 operands is not
--     searched: note 'not searched: a term of <UI> has more than 64 words' (once per UI).
--   * Time budget: deadline statement_timestamp() + limit_for('time_budget_ms'),
--     checked before each step (scan, qualification, per tier). A step that would start
--     late: no rows, no capped note, the note 'not run: time budget; search with fewer
--     terms'.
--   * rows: the full-text tier then the abstract tier, each by bm25_score descending,
--     then article_id (COLLATE "C"), then ord. bm25_score = -(text <@> query) > 0; the
--     scores of the two tiers are never compared.
--   * provenance: descriptors (searched, input order), added_narrower {UI: [UI, ...]},
--     query (q_any text), rank_text, indexes, settings (the limits used and
--     include_narrower), releases (the is_latest reg_release of pmc and pubmed),
--     index_chunks (the number of BM25 scans per tier).
-- The BM25 queries are dynamic SQL with the query values inlined as literals: the
-- pg_textsearch ordered fast path needs constant queries, and its operator and function
-- live in the extension's schema (search_path holds pg_catalog only).
CREATE OR REPLACE FUNCTION episteme_api.search_passages(
    p_descriptor_uis text[], p_include_narrower boolean DEFAULT false)
RETURNS jsonb
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
-- The text search configuration of the BM25 indexes (text @@ tsquery parses the text with
-- it; pg_textsearch rejects a Boolean index scan when it differs).
SET default_text_search_config = 'pg_catalog.english'
-- Never a sequential scan of the passages or the abstracts: the match goes through the index.
SET enable_seqscan = off
AS $$
DECLARE
    c_max_uis   constant int := 20;
    c_pass_idx  constant text := 'episteme.article_passage_bm25_idx';
    c_abs_idx   constant text := 'episteme.article_body_pubmed_abstract_bm25_idx';
    v_cands     int := episteme_api_internal.limit_for('bm25_candidates');
    v_scan      int := episteme_api_internal.limit_for('passage_scan');
    v_nmax      int := episteme_api_internal.limit_for('narrower_max');
    v_budget    int := episteme_api_internal.limit_for('time_budget_ms');
    v_deadline  timestamptz :=
        pg_catalog.statement_timestamp() + pg_catalog.make_interval(secs => v_budget / 1000.0);
    v_settings  jsonb;
    v_narrow    boolean := coalesce(p_include_narrower, false);
    v_notes     text[] := ARRAY[]::text[];
    v_capped    text[] := ARRAY[]::text[];
    v_uis       text[] := ARRAY[]::text[];
    v_ui        text;
    v_child     text;
    v_children  text[];
    v_here      text[];
    v_added     jsonb := '{}'::jsonb;
    v_n_added   int := 0;
    v_full      boolean := false;
    v_name      text;
    v_q         tsquery;
    v_qc        tsquery;
    v_q_uis     text[] := ARRAY[]::text[];
    v_qs        tsquery[] := ARRAY[]::tsquery[];
    v_term_uis  text[] := ARRAY[]::text[];
    v_q_any     tsquery;
    v_rank      text;
    v_ext       text;
    v_ft_ok     boolean;
    v_abs_ok    boolean;
    v_ids       text[];
    v_ords      int[];
    v_scores    float8[];
    v_ft_rows   jsonb := '[]'::jsonb;
    v_abs_rows  jsonb := '[]'::jsonb;
    v_releases  jsonb := '{}'::jsonb;
    v_rel       text;
    v_src       text;
    v_ft_pmids  text[];
    v_ft_pmcids text[];
    v_br        tsquery[] := ARRAY[]::tsquery[];
    v_br_ui     text[] := ARRAY[]::text[];
    v_chunks    tsquery[] := ARRAY[]::tsquery[];
    v_big       text[] := ARRAY[]::text[];
    v_c_ids     text[];
    v_c_ords    int[];
    v_c_scores  float8[];
    v_full_scan boolean;
    v_r         record;
BEGIN
    v_settings := pg_catalog.jsonb_build_object(
        'bm25_candidates', v_cands,
        'passage_scan', v_scan,
        'passages_per_article', episteme_api_internal.limit_for('passages_per_article'),
        'max_articles', episteme_api_internal.limit_for('max_articles'),
        'narrower_max', v_nmax,
        'time_budget_ms', v_budget,
        'include_narrower', v_narrow);
    IF pg_catalog.to_regclass('episteme.reg_release') IS NOT NULL THEN
        FOREACH v_src IN ARRAY ARRAY['pmc', 'pubmed'] LOOP
            v_rel := NULL;
            SELECT rr.release_id INTO v_rel
              FROM episteme.reg_release rr
             WHERE rr.dataset = v_src AND rr.is_latest
             ORDER BY rr.release_id COLLATE "C"
             LIMIT 1;
            v_releases := v_releases || pg_catalog.jsonb_build_object(v_src, v_rel);
        END LOOP;
    END IF;

    <<work>>
    BEGIN
        IF pg_catalog.cardinality(p_descriptor_uis) > c_max_uis THEN
            v_notes := v_notes || pg_catalog.format('at most %s descriptors per search', c_max_uis);
            EXIT work;
        END IF;
        IF p_descriptor_uis IS NOT NULL THEN
            FOREACH v_ui IN ARRAY p_descriptor_uis LOOP
                IF v_ui <> '' AND NOT (v_ui = ANY (v_uis)) THEN
                    v_uis := v_uis || v_ui;
                END IF;
            END LOOP;
        END IF;
        IF pg_catalog.cardinality(v_uis) = 0 THEN
            v_notes := v_notes || 'no descriptors given'::text;
            EXIT work;
        END IF;

        -- One query per known descriptor, OR-extended with its narrower descriptors.
        FOREACH v_ui IN ARRAY v_uis LOOP
            IF NOT EXISTS (SELECT 1 FROM episteme.mesh_term t WHERE t.descriptor_ui = v_ui) THEN
                v_notes := v_notes || ('unknown descriptor: ' || pg_catalog.left(v_ui, 500));
                CONTINUE;
            END IF;
            v_q := episteme_api_internal.descriptor_tsquery(v_ui);
            IF v_q IS NULL THEN
                v_notes := v_notes || ('no searchable terms: ' || v_ui);
                CONTINUE;
            END IF;
            IF NOT (v_ui = ANY (v_term_uis)) THEN
                v_term_uis := v_term_uis || v_ui;
            END IF;
            -- The OR-branches of the BM25 filter: the term queries of the descriptor.
            FOR v_r IN
                SELECT d.query
                  FROM episteme_api_internal.descriptor_term_queries(v_ui) AS d
                 ORDER BY d.n
            LOOP
                v_br := v_br || v_r.query;
                v_br_ui := v_br_ui || v_ui;
            END LOOP;
            v_here := ARRAY[]::text[];
            IF v_narrow AND pg_catalog.to_regclass('episteme.mesh_tree') IS NOT NULL THEN
                SELECT pg_catalog.array_agg(d.ui ORDER BY d.ui) INTO v_children
                  FROM (SELECT DISTINCT t.descriptor_ui COLLATE "C" AS ui
                          FROM episteme.mesh_tree p
                          JOIN episteme.mesh_tree t
                            ON t.tree_number ~>=~ (p.tree_number || '.')
                           AND t.tree_number ~<~ (p.tree_number || '/')
                         WHERE p.descriptor_ui = v_ui AND t.descriptor_ui <> v_ui
                         ORDER BY 1
                         LIMIT v_nmax + 1) d;
                FOREACH v_child IN ARRAY coalesce(v_children, ARRAY[]::text[]) LOOP
                    IF v_n_added >= v_nmax THEN
                        v_full := true;
                        EXIT;
                    END IF;
                    v_qc := episteme_api_internal.descriptor_tsquery(v_child);
                    CONTINUE WHEN v_qc IS NULL;
                    v_q := v_q || v_qc;
                    FOR v_r IN
                        SELECT d.query
                          FROM episteme_api_internal.descriptor_term_queries(v_child) AS d
                         ORDER BY d.n
                    LOOP
                        v_br := v_br || v_r.query;
                        v_br_ui := v_br_ui || v_child;
                    END LOOP;
                    v_n_added := v_n_added + 1;
                    v_here := v_here || v_child;
                    IF NOT (v_child = ANY (v_term_uis)) THEN
                        v_term_uis := v_term_uis || v_child;
                    END IF;
                END LOOP;
            END IF;
            v_name := NULL;
            SELECT t.term INTO v_name
              FROM episteme.mesh_term t
             WHERE t.descriptor_ui = v_ui AND t.term_kind = 'name'
             ORDER BY t.term COLLATE "C"
             LIMIT 1;
            v_notes := v_notes || pg_catalog.format('terms used: %s%s; query: %s',
                                                    v_ui,
                                                    CASE WHEN coalesce(v_name, '') = '' THEN ''
                                                         ELSE ' ' || v_name END,
                                                    v_q::text);
            IF pg_catalog.cardinality(v_here) > 0 THEN
                v_added := v_added || pg_catalog.jsonb_build_object(v_ui, pg_catalog.to_jsonb(v_here));
                v_notes := v_notes || pg_catalog.format('narrower added to %s: %s',
                                                        v_ui, pg_catalog.array_to_string(v_here, ', '));
            END IF;
            v_q_uis := v_q_uis || v_ui;
            v_qs := v_qs || v_q;
        END LOOP;
        IF v_full THEN
            v_notes := v_notes || pg_catalog.format('capped: narrower descriptors, first %s added',
                                                    v_nmax);
        END IF;
        IF pg_catalog.cardinality(v_qs) = 0 THEN
            EXIT work;
        END IF;

        FOR qn IN 1 .. pg_catalog.cardinality(v_qs) LOOP
            v_q_any := CASE WHEN v_q_any IS NULL THEN v_qs[qn] ELSE v_q_any || v_qs[qn] END;
        END LOOP;
        SELECT pg_catalog.string_agg(w.word, ' ' ORDER BY w.word COLLATE "C") INTO v_rank
          FROM (SELECT pg_catalog.min(x.word COLLATE "C") AS word
                  FROM (SELECT DISTINCT y.word
                          FROM episteme.mesh_term t
                         CROSS JOIN LATERAL pg_catalog.unnest(pg_catalog.string_to_array(
                               episteme_api_internal.term_norm(t.term), ' ')) AS y(word)
                         WHERE t.descriptor_ui = ANY (v_term_uis) AND y.word <> '') x
                 CROSS JOIN LATERAL (
                       SELECT pg_catalog.to_tsvector('english'::pg_catalog.regconfig,
                                                     x.word)::text AS stem) s
                 WHERE s.stem <> ''
                 GROUP BY s.stem) w;

        -- The BM25 filter runs per chunk of at most 64 operands (bm25_chunks): a larger
        -- tsquery gets no BM25 index scan. The chunks match what q_any matches, less a
        -- term query that alone has more than 64 operands (not searched, noted). Each
        -- chunk gives its first passage_scan rows by the same ranking; the first
        -- passage_scan of their union are the first passage_scan of the whole filter.
        FOR v_r IN
            SELECT c.chunk, c.branch, c.query
              FROM episteme_api_internal.bm25_chunks(v_br) AS c
             ORDER BY c.chunk, c.branch
        LOOP
            IF v_r.chunk = 0 THEN
                IF NOT (v_br_ui[v_r.branch] = ANY (v_big)) THEN
                    v_big := v_big || v_br_ui[v_r.branch];
                    v_notes := v_notes || pg_catalog.format(
                        'not searched: a term of %s has more than 64 words', v_br_ui[v_r.branch]);
                END IF;
            ELSE
                v_chunks := v_chunks || v_r.query;
            END IF;
        END LOOP;

        SELECT pg_catalog.quote_ident(n.nspname) INTO v_ext
          FROM pg_catalog.pg_extension e
          JOIN pg_catalog.pg_namespace n ON n.oid = e.extnamespace
         WHERE e.extname = 'pg_textsearch';
        v_ft_ok := v_ext IS NOT NULL AND EXISTS (
            SELECT 1 FROM pg_catalog.pg_index i
             WHERE i.indexrelid = pg_catalog.to_regclass(c_pass_idx) AND i.indisvalid);
        v_abs_ok := v_ext IS NOT NULL AND EXISTS (
            SELECT 1 FROM pg_catalog.pg_index i
             WHERE i.indexrelid = pg_catalog.to_regclass(c_abs_idx) AND i.indisvalid);
        IF NOT v_ft_ok THEN
            v_notes := v_notes || ('missing index: ' || c_pass_idx);
        END IF;
        IF NOT v_abs_ok THEN
            v_notes := v_notes || ('missing index: ' || c_abs_idx);
        END IF;

        -- Full-text tier: scan, then the article-level AND.
        IF v_ft_ok THEN
            IF pg_catalog.clock_timestamp() >= v_deadline THEN
                v_notes := v_notes || 'not run: time budget; search with fewer terms'::text;
                v_capped := ARRAY[]::text[];
                v_ft_rows := '[]'::jsonb;
                EXIT work;
            END IF;
            v_ids := ARRAY[]::text[];
            v_ords := ARRAY[]::int[];
            v_scores := ARRAY[]::float8[];
            v_full_scan := false;
            FOR ch IN 1 .. pg_catalog.cardinality(v_chunks) LOOP
                IF ch > 1 AND pg_catalog.clock_timestamp() >= v_deadline THEN
                    v_notes := v_notes || 'not run: time budget; search with fewer terms'::text;
                    v_capped := ARRAY[]::text[];
                    v_ft_rows := '[]'::jsonb;
                    EXIT work;
                END IF;
                EXECUTE pg_catalog.format(
                    'SELECT pg_catalog.array_agg(s.article_id ORDER BY s.score DESC, s.article_id COLLATE "C", s.ord),
                            pg_catalog.array_agg(s.ord ORDER BY s.score DESC, s.article_id COLLATE "C", s.ord),
                            pg_catalog.array_agg(s.score ORDER BY s.score DESC, s.article_id COLLATE "C", s.ord)
                       FROM (SELECT p.article_id, p.ord,
                                    -(p.text OPERATOR(%1$s.<@>) %1$s.to_bm25query(%2$L, %3$L)) AS score
                               FROM episteme.article_passage p
                              WHERE p.text @@ %4$L::pg_catalog.tsquery
                              ORDER BY p.text OPERATOR(%1$s.<@>) %1$s.to_bm25query(%2$L, %3$L),
                                       p.article_id COLLATE "C", p.ord
                              LIMIT %5$s) s',
                    v_ext, v_rank, c_pass_idx, v_chunks[ch]::text, v_scan)
                  INTO v_c_ids, v_c_ords, v_c_scores;
                IF coalesce(pg_catalog.cardinality(v_c_ids), 0) >= v_scan THEN
                    v_full_scan := true;
                END IF;
                v_ids := v_ids || coalesce(v_c_ids, ARRAY[]::text[]);
                v_ords := v_ords || coalesce(v_c_ords, ARRAY[]::int[]);
                v_scores := v_scores || coalesce(v_c_scores, ARRAY[]::float8[]);
            END LOOP;
            IF pg_catalog.cardinality(v_chunks) > 1 THEN
                SELECT pg_catalog.array_agg(s.a ORDER BY s.sc DESC, s.a COLLATE "C", s.o),
                       pg_catalog.array_agg(s.o ORDER BY s.sc DESC, s.a COLLATE "C", s.o),
                       pg_catalog.array_agg(s.sc ORDER BY s.sc DESC, s.a COLLATE "C", s.o)
                  INTO v_ids, v_ords, v_scores
                  FROM (SELECT u.a, u.o, pg_catalog.max(u.sc) AS sc
                          FROM unnest(v_ids, v_ords, v_scores) AS u(a, o, sc)
                         GROUP BY u.a, u.o
                         ORDER BY pg_catalog.max(u.sc) DESC, u.a COLLATE "C", u.o
                         LIMIT v_scan) s;
            END IF;
            -- A full chunk, or a merged union that the merge LIMIT cut: one scan of q_any
            -- would have returned a full set.
            IF v_full_scan OR coalesce(pg_catalog.cardinality(v_ids), 0) >= v_scan THEN
                v_capped := v_capped || pg_catalog.format('capped: first %s passages by BM25', v_scan);
            END IF;
            IF coalesce(pg_catalog.cardinality(v_ids), 0) > 0 THEN
                IF pg_catalog.clock_timestamp() >= v_deadline THEN
                    v_notes := v_notes || 'not run: time budget; search with fewer terms'::text;
                    v_capped := ARRAY[]::text[];
                    v_ft_rows := '[]'::jsonb;
                    EXIT work;
                END IF;
                WITH c AS (
                    SELECT u.article_id, u.ord, u.score
                      FROM unnest(v_ids, v_ords, v_scores) AS u(article_id, ord, score)
                ), m AS (
                    SELECT c.article_id, c.ord, c.score, p.source, p.section_path, p.kind,
                           p.text, p.source_file,
                           ARRAY(SELECT q.ui
                                   FROM unnest(v_q_uis, v_qs) WITH ORDINALITY AS q(ui, tq, k)
                                  WHERE v.doc @@ q.tq
                                  ORDER BY q.k) AS matched
                      FROM c
                      JOIN episteme.article_passage p
                        ON p.article_id = c.article_id AND p.ord = c.ord
                     CROSS JOIN LATERAL (
                           SELECT pg_catalog.to_tsvector('english'::pg_catalog.regconfig,
                                                         p.text) AS doc
                           OFFSET 0) v
                ), g AS (
                    SELECT m.article_id, pg_catalog.array_agg(DISTINCT x.ui) AS covered
                      FROM m CROSS JOIN LATERAL pg_catalog.unnest(m.matched) AS x(ui)
                     GROUP BY m.article_id
                ), ok AS (
                    SELECT g.article_id
                      FROM g
                     WHERE NOT EXISTS (
                           SELECT 1 FROM unnest(v_q_uis, v_qs) AS q(ui, tq)
                            WHERE NOT (q.ui = ANY (g.covered))
                              AND NOT EXISTS (
                                  -- The article's passages through the primary key (OFFSET 0
                                  -- keeps the match out of the scan: no BM25 Boolean scan of
                                  -- every passage that matches q_i).
                                  SELECT 1
                                    FROM (SELECT p2.text FROM episteme.article_passage p2
                                           WHERE p2.article_id = g.article_id
                                          OFFSET 0) p3
                                   WHERE pg_catalog.to_tsvector('english'::pg_catalog.regconfig,
                                                                p3.text) @@ q.tq))
                ), r AS (
                    SELECT m.*
                      FROM m JOIN ok ON ok.article_id = m.article_id
                     ORDER BY m.score DESC, m.article_id COLLATE "C", m.ord
                     LIMIT v_cands
                )
                SELECT coalesce(pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
                           'tier', 'full_text', 'article_id', r.article_id, 'source', r.source,
                           'pmid', am.pmid, 'pmcid', am.pmcid, 'doi', am.doi,
                           'title', bt.title, 'journal', am.journal, 'year', am.year,
                           'license', am.license, 'ord', r.ord,
                           'section_path', r.section_path, 'kind', r.kind, 'text', r.text,
                           'bm25_score', r.score, 'matched_descriptors', pg_catalog.to_jsonb(r.matched),
                           'source_file', r.source_file)
                           ORDER BY r.score DESC, r.article_id COLLATE "C", r.ord), '[]'::jsonb)
                  INTO v_ft_rows
                  FROM r
                  LEFT JOIN LATERAL episteme_api_internal.article_meta(r.article_id, r.source) am
                    ON true
                  LEFT JOIN LATERAL (
                       SELECT b.title FROM episteme.article_body b
                        WHERE b.article_id = r.article_id AND b.source = r.source) bt ON true;
            END IF;
        END IF;

        -- Abstract tier: scan, then every q_i in the same abstract, without the PubMed
        -- records of the articles in the returned full-text tier.
        SELECT pg_catalog.array_agg(DISTINCT x.e ->> 'pmid')
                   FILTER (WHERE x.e ->> 'pmid' IS NOT NULL),
               pg_catalog.array_agg(DISTINCT coalesce(x.e ->> 'pmcid',
                   CASE WHEN x.e ->> 'article_id' LIKE 'pmcid:%'
                        THEN pg_catalog.substr(x.e ->> 'article_id', 7) END))
                   FILTER (WHERE coalesce(x.e ->> 'pmcid', x.e ->> 'article_id') IS NOT NULL)
          INTO v_ft_pmids, v_ft_pmcids
          FROM pg_catalog.jsonb_array_elements(v_ft_rows) AS x(e);
        v_ft_pmids := coalesce(v_ft_pmids, ARRAY[]::text[]);
        v_ft_pmcids := coalesce(v_ft_pmcids, ARRAY[]::text[]);
        IF v_abs_ok THEN
            IF pg_catalog.clock_timestamp() >= v_deadline THEN
                v_notes := v_notes || 'not run: time budget; search with fewer terms'::text;
                v_capped := ARRAY[]::text[];
                v_ft_rows := '[]'::jsonb;
                EXIT work;
            END IF;
            v_ids := ARRAY[]::text[];
            v_scores := ARRAY[]::float8[];
            v_full_scan := false;
            FOR ch IN 1 .. pg_catalog.cardinality(v_chunks) LOOP
                IF ch > 1 AND pg_catalog.clock_timestamp() >= v_deadline THEN
                    v_notes := v_notes || 'not run: time budget; search with fewer terms'::text;
                    v_capped := ARRAY[]::text[];
                    v_ft_rows := '[]'::jsonb;
                    EXIT work;
                END IF;
                EXECUTE pg_catalog.format(
                    'SELECT pg_catalog.array_agg(s.article_id ORDER BY s.score DESC, s.article_id COLLATE "C"),
                            pg_catalog.array_agg(s.score ORDER BY s.score DESC, s.article_id COLLATE "C")
                       FROM (SELECT b.article_id,
                                    -(episteme_api_internal.abstract_doc(b.title, b.abstract) OPERATOR(%1$s.<@>) %1$s.to_bm25query(%2$L, %3$L)) AS score
                               FROM episteme.article_body b
                              WHERE b.source = ''pubmed''
                                AND episteme_api_internal.abstract_doc(b.title, b.abstract) @@ %4$L::pg_catalog.tsquery
                              ORDER BY episteme_api_internal.abstract_doc(b.title, b.abstract) OPERATOR(%1$s.<@>) %1$s.to_bm25query(%2$L, %3$L),
                                       b.article_id COLLATE "C"
                              LIMIT %5$s) s',
                    v_ext, v_rank, c_abs_idx, v_chunks[ch]::text, v_scan)
                  INTO v_c_ids, v_c_scores;
                IF coalesce(pg_catalog.cardinality(v_c_ids), 0) >= v_scan THEN
                    v_full_scan := true;
                END IF;
                v_ids := v_ids || coalesce(v_c_ids, ARRAY[]::text[]);
                v_scores := v_scores || coalesce(v_c_scores, ARRAY[]::float8[]);
            END LOOP;
            IF pg_catalog.cardinality(v_chunks) > 1 THEN
                SELECT pg_catalog.array_agg(s.a ORDER BY s.sc DESC, s.a COLLATE "C"),
                       pg_catalog.array_agg(s.sc ORDER BY s.sc DESC, s.a COLLATE "C")
                  INTO v_ids, v_scores
                  FROM (SELECT u.a, pg_catalog.max(u.sc) AS sc
                          FROM unnest(v_ids, v_scores) AS u(a, sc)
                         GROUP BY u.a
                         ORDER BY pg_catalog.max(u.sc) DESC, u.a COLLATE "C"
                         LIMIT v_scan) s;
            END IF;
            IF v_full_scan OR coalesce(pg_catalog.cardinality(v_ids), 0) >= v_scan THEN
                v_capped := v_capped || pg_catalog.format('capped: first %s abstracts by BM25', v_scan);
            END IF;
            IF coalesce(pg_catalog.cardinality(v_ids), 0) > 0 THEN
                IF pg_catalog.clock_timestamp() >= v_deadline THEN
                    v_notes := v_notes || 'not run: time budget; search with fewer terms'::text;
                    v_capped := ARRAY[]::text[];
                    v_ft_rows := '[]'::jsonb;
                    EXIT work;
                END IF;
                WITH c AS (
                    SELECT u.article_id, u.score
                      FROM unnest(v_ids, v_scores) AS u(article_id, score)
                ), m AS (
                    SELECT c.article_id, c.score, b.title,
                           coalesce(NULLIF(b.abstract, ''), b.title) AS text,
                           ARRAY(SELECT q.ui
                                   FROM unnest(v_q_uis, v_qs) WITH ORDINALITY AS q(ui, tq, k)
                                  WHERE v.doc @@ q.tq
                                  ORDER BY q.k) AS matched
                      FROM c
                      JOIN episteme.article_body b
                        ON b.article_id = c.article_id AND b.source = 'pubmed'
                     CROSS JOIN LATERAL (
                           SELECT pg_catalog.to_tsvector('english'::pg_catalog.regconfig,
                                      episteme_api_internal.abstract_doc(b.title, b.abstract)) AS doc
                           OFFSET 0) v
                ), r AS (
                    SELECT m.article_id, m.score, m.title, m.text, m.matched,
                           coalesce(am.pmid, CASE WHEN m.article_id LIKE 'pmid:%'
                                                  THEN pg_catalog.substr(m.article_id, 6) END) AS pmid,
                           am.pmcid, am.doi, am.journal, am.year, am.license, am.source_file
                      FROM m
                      LEFT JOIN LATERAL episteme_api_internal.article_meta(m.article_id, 'pubmed') am
                        ON true
                     WHERE pg_catalog.cardinality(m.matched) = pg_catalog.cardinality(v_q_uis)
                ), k AS (
                    SELECT r.*
                      FROM r
                     WHERE NOT coalesce(r.pmid = ANY (v_ft_pmids), false)
                       AND NOT coalesce(r.pmcid = ANY (v_ft_pmcids), false)
                     ORDER BY r.score DESC, r.article_id COLLATE "C"
                     LIMIT v_cands
                )
                SELECT coalesce(pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
                           'tier', 'abstract', 'article_id', k.article_id, 'source', 'pubmed',
                           'pmid', k.pmid, 'pmcid', k.pmcid, 'doi', k.doi,
                           'title', k.title, 'journal', k.journal, 'year', k.year,
                           'license', k.license, 'ord', 0,
                           'section_path', 'Abstract', 'kind', 'abstract', 'text', k.text,
                           'bm25_score', k.score, 'matched_descriptors', pg_catalog.to_jsonb(k.matched),
                           'source_file', k.source_file)
                           ORDER BY k.score DESC, k.article_id COLLATE "C"), '[]'::jsonb)
                  INTO v_abs_rows
                  FROM k;
            END IF;
        END IF;
    END work;

    RETURN pg_catalog.jsonb_build_object(
        'rows', v_ft_rows || v_abs_rows,
        'notes', pg_catalog.to_jsonb(v_notes || v_capped),
        'provenance', pg_catalog.jsonb_build_object(
            'descriptors', pg_catalog.to_jsonb(v_q_uis),
            'added_narrower', v_added,
            'query', v_q_any::text,
            'rank_text', v_rank,
            'indexes', pg_catalog.jsonb_build_object('full_text', c_pass_idx,
                                                     'abstract', c_abs_idx),
            'index_chunks', pg_catalog.cardinality(v_chunks),
            'settings', v_settings,
            'releases', v_releases));
END
$$;

-- article_passages: the whole article in reading order. Returns one jsonb object
-- {article, rows, notes, provenance}. article: article_id, source, pmid, pmcid, doi,
-- title, journal, year, license. rows: every passage (ord, section_path, kind, text,
-- n_words) in ord order. An article without passages that is a PubMed record reads as
-- one passage (ord 0, 'Abstract', kind 'abstract', the abstract, else the title). No
-- passage and no record: article NULL, no rows, the note 'article not found: <id>'.
-- provenance: article_id, source_file (of the passages or the record), release (the
-- is_latest reg_release of the source).
CREATE OR REPLACE FUNCTION episteme_api.article_passages(p_article_id text)
RETURNS jsonb
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_source  text;
    v_file    text;
    v_title   text;
    v_rows    jsonb;
    v_article jsonb;
    v_release text;
BEGIN
    SELECT p.source, p.source_file INTO v_source, v_file
      FROM episteme.article_passage p
     WHERE p.article_id = p_article_id
     ORDER BY p.ord
     LIMIT 1;
    IF v_source IS NOT NULL THEN
        SELECT coalesce(pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
                   'ord', p.ord, 'section_path', p.section_path, 'kind', p.kind,
                   'text', p.text, 'n_words', p.n_words) ORDER BY p.ord), '[]'::jsonb)
          INTO v_rows
          FROM episteme.article_passage p
         WHERE p.article_id = p_article_id;
        SELECT b.title INTO v_title
          FROM episteme.article_body b
         WHERE b.article_id = p_article_id AND b.source = v_source;
    ELSE
        SELECT 'pubmed', b.title,
               pg_catalog.jsonb_build_array(pg_catalog.jsonb_build_object(
                   'ord', 0, 'section_path', 'Abstract', 'kind', 'abstract',
                   'text', coalesce(NULLIF(b.abstract, ''), b.title),
                   'n_words', pg_catalog.cardinality(pg_catalog.regexp_split_to_array(
                       pg_catalog.btrim(coalesce(NULLIF(b.abstract, ''), b.title, '')), '\s+'))))
          INTO v_source, v_title, v_rows
          FROM episteme.article_body b
         WHERE b.article_id = p_article_id AND b.source = 'pubmed';
    END IF;
    IF v_source IS NULL THEN
        RETURN pg_catalog.jsonb_build_object(
            'article', NULL,
            'rows', '[]'::jsonb,
            'notes', pg_catalog.jsonb_build_array(
                'article not found: ' || pg_catalog.left(coalesce(p_article_id, ''), 500)),
            'provenance', pg_catalog.jsonb_build_object('article_id', p_article_id));
    END IF;
    SELECT pg_catalog.jsonb_build_object(
               'article_id', p_article_id, 'source', v_source, 'pmid', am.pmid,
               'pmcid', am.pmcid, 'doi', am.doi, 'title', v_title, 'journal', am.journal,
               'year', am.year, 'license', am.license),
           coalesce(v_file, am.source_file)
      INTO v_article, v_file
      FROM (SELECT 1) one
      LEFT JOIN LATERAL episteme_api_internal.article_meta(p_article_id, v_source) am ON true;
    IF pg_catalog.to_regclass('episteme.reg_release') IS NOT NULL THEN
        SELECT rr.release_id INTO v_release
          FROM episteme.reg_release rr
         WHERE rr.dataset = v_source AND rr.is_latest
         ORDER BY rr.release_id COLLATE "C"
         LIMIT 1;
    END IF;
    RETURN pg_catalog.jsonb_build_object(
        'article', v_article,
        'rows', v_rows,
        'notes', '[]'::jsonb,
        'provenance', pg_catalog.jsonb_build_object(
            'article_id', p_article_id, 'source_file', v_file, 'release', v_release));
END
$$;

COMMIT;
