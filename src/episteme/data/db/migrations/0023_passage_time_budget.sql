-- Migration 0023 -- passage search, relaxed go-live gate (owner decision 2026-12-02):
-- the result_limit family passage_time_budget_ms (45000 ms) and a new body of
-- episteme_api.search_passages that takes its deadline from it. The body is the 0021
-- body with one change: limit_for('time_budget_ms') is now
-- limit_for('passage_time_budget_ms'). The deadline that search_passages passes to
-- passage_candidates follows. provenance settings gains the key passage_time_budget_ms;
-- the key time_budget_ms stays and holds the same value (the budget used).
-- The other lookups keep time_budget_ms (20 s). question_mcp runs the passage search call
-- with statement_timeout 60 s (config passage_statement_timeout_s); the other calls keep
-- the reader role's 30 s.
-- Why (episteme, 2026-12-02; logs D:/episteme/_runlogs/stage41-meshfirst-prod/accept2/):
-- 41/41 completed; 7 not_run (the 20 s budget), 1 cancelled (the reader's 30 s
-- statement_timeout), 4 repeat failures (all among those); p50 16.1 s, p90 25.7 s, max
-- 37.6 s; SQL median 9.1 s, re-rank about 7 s per call. Owner decision: gate p90 under
-- 30 s, max under 60 s.
-- Idempotent. Apply after 0022, as episteme_sys_admin (owner). One transaction. The
-- signature does not change. After it, run the roles file and api_settings sync (the
-- sync writes passage_time_budget_ms; 29 limits).

BEGIN;

DO $$
BEGIN
    IF pg_catalog.to_regprocedure('episteme_api_internal.passage_candidates(text,text[],tsquery[],jsonb,integer,timestamp with time zone)') IS NULL
       OR NOT EXISTS (
           SELECT 1 FROM pg_catalog.pg_proc p
            WHERE p.oid = pg_catalog.to_regprocedure('episteme_api_internal.passage_candidates(text,text[],tsquery[],jsonb,integer,timestamp with time zone)')
              AND pg_catalog.strpos(p.prosrc, 'limit_for(''probe_chunk'')') > 0) THEN
        RAISE EXCEPTION '0023 needs 0022';
    END IF;
END
$$;

-- Seed values equal config.API_RESULT_LIMITS (a test compares them).
INSERT INTO episteme_api_internal.result_limit (family, default_limit, max_limit)
VALUES ('passage_time_budget_ms', 45000, 45000)
ON CONFLICT (family) DO NOTHING;

-- search_passages: passages on confirmed MeSH descriptors, articles first, BM25 order,
-- two strict tiers (spec 2026-12-01 section 2; owner decisions Q2 a, Q3). Repeatable,
-- never partial. Returns one jsonb object {rows, notes, provenance}.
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
--   * Every searched result (at least one descriptor with a query; not a refusal and
--     not a result without descriptors) has the note 'limit: an article that matches
--     only in its body text is not found', after the descriptor notes.
--   * q_any = OR of the q_i. rank_text: the distinct lower-case words (term_norm) of
--     every term of the searched and the added descriptors; of the words with one
--     English stem, the first (COLLATE "C"); stop words dropped; space-joined in
--     COLLATE "C" order. The ranking text lists each word once (repeats count extra).
--   * Candidate articles, per tier: passage_candidates(<tier>, the searched UIs, their
--     q_i, the added narrower UIs per searched UI, limit_for('candidate_articles'),
--     the deadline). An article qualifies when each q_i is met by its MeSH indexing or
--     by its title/abstract text (Q2 a: article-level AND); the newest
--     limit_for('candidate_articles') are kept. A full cap gives 'capped: <n> newest
--     articles of full_text' (or 'of abstract'). A text index that passage_candidates
--     lists as missing gives 'missing index: <name>' (once per name). Limit: an article
--     that matches only in its body text is not found (the limit note above).
--   * Full-text tier (PMC candidates): their passages, read through the primary key,
--     that match q_any (to_tsvector('english', text), outside any index; passage-level
--     ANY). Score: -(text <@> to_bm25query(rank_text, article_passage_bm25_idx)), with
--     the corpus statistics of the index and no index scan. A passage's
--     matched_descriptors are the UIs whose q_i it matches. The first
--     limit_for('bm25_candidates') by score are kept.
--   * Abstract tier (PubMed candidates): a record whose PMID or PMCID belongs to an
--     article of the returned full-text tier is dropped first. Each other record is
--     scored on abstract_doc(title, abstract) with the statistics of
--     article_body_pubmed_abstract_bm25_idx (no text filter: a record that qualified by
--     MeSH only can score 0 and match no descriptor). The first
--     limit_for('bm25_candidates') by score are kept. One row per record: ord 0,
--     section_path 'Abstract', kind 'abstract', text the abstract (the title when there
--     is none).
--   * basis: on every row, the article's {UI: 'mesh' | 'text' | 'mesh+text'} from
--     passage_candidates.
--   * A missing or invalid BM25 index, or no pg_textsearch: note 'missing index:
--     <name>' and that tier is empty (never a sequential scan).
--   * Time budget: deadline statement_timestamp() +
--     limit_for('passage_time_budget_ms') (45 s; migration 0023, owner 2026-12-02;
--     the other lookups keep time_budget_ms, 20 s),
--     checked before each candidate step and each scoring query (passage_candidates
--     checks it before each of its route queries). A step that would start late: no
--     rows in either tier, no capped note, the note 'not run: time budget; search with
--     fewer terms', and provenance candidate_articles {full_text: 0, abstract: 0} and
--     year_bands 0 (no counts of partial work).
--   * rows: the full-text tier then the abstract tier, each by bm25_score descending,
--     then article_id (COLLATE "C"), then ord. bm25_score = -(text <@> query); the
--     scores of the two tiers are never compared.
--   * provenance: descriptors (searched, input order), added_narrower {UI: [UI, ...]},
--     query (q_any text), rank_text, indexes, settings (the limits used and
--     include_narrower; time_budget_ms and passage_time_budget_ms both hold the
--     budget used, the passage_time_budget_ms value), releases (the is_latest
--     reg_release of pmc and pubmed),
--     candidate_articles {full_text, abstract} (the qualifying articles kept after the
--     cap; abstract counts them before the PubMed de-duplication), year_bands (the
--     abstract year bands read).
-- The scoring queries are dynamic SQL with the query values and the candidate ids as
-- literals: the pg_textsearch operator and function live in the extension's schema
-- (search_path holds pg_catalog only). The candidate rows come from a subquery with
-- OFFSET 0, so the plan reads them through the primary key and never through a BM25
-- index scan of the whole table.
CREATE OR REPLACE FUNCTION episteme_api.search_passages(
    p_descriptor_uis text[], p_include_narrower boolean DEFAULT false)
RETURNS jsonb
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
-- The text search configuration of the BM25 indexes and of the passage match.
SET default_text_search_config = 'pg_catalog.english'
-- Never a sequential scan of the passages or the abstracts: they are read by key.
SET enable_seqscan = off
AS $$
DECLARE
    c_max_uis   constant int := 20;
    c_pass_idx  constant text := 'episteme.article_passage_bm25_idx';
    c_abs_idx   constant text := 'episteme.article_body_pubmed_abstract_bm25_idx';
    c_limit_note constant text :=
        'limit: an article that matches only in its body text is not found';
    v_cands     int := episteme_api_internal.limit_for('bm25_candidates');
    v_cap       int := episteme_api_internal.limit_for('candidate_articles');
    v_nmax      int := episteme_api_internal.limit_for('narrower_max');
    v_budget    int := episteme_api_internal.limit_for('passage_time_budget_ms');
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
    v_late      boolean := false;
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
    v_cand      jsonb;
    v_missing   text;
    v_c_ids     text[];
    v_basis     jsonb;
    v_n_ft      int := 0;
    v_n_abs     int := 0;
    v_bands     int := 0;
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
BEGIN
    v_settings := pg_catalog.jsonb_build_object(
        'bm25_candidates', v_cands,
        'candidate_articles', v_cap,
        'passages_per_article', episteme_api_internal.limit_for('passages_per_article'),
        'max_articles', episteme_api_internal.limit_for('max_articles'),
        'narrower_max', v_nmax,
        'time_budget_ms', v_budget,
        'passage_time_budget_ms', v_budget,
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
        -- The stated limit (spec 3), on every searched result.
        v_notes := v_notes || c_limit_note;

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

        -- Full-text tier: the candidate articles, then their passages that match q_any.
        IF v_ft_ok THEN
            IF pg_catalog.clock_timestamp() >= v_deadline THEN
                v_late := true;
                EXIT work;
            END IF;
            v_cand := episteme_api_internal.passage_candidates(
                'full_text', v_q_uis, v_qs, v_added, v_cap, v_deadline);
            FOR v_missing IN
                SELECT pg_catalog.jsonb_array_elements_text(v_cand -> 'missing')
            LOOP
                IF NOT (('missing index: ' || v_missing) = ANY (v_notes)) THEN
                    v_notes := v_notes || ('missing index: ' || v_missing);
                END IF;
            END LOOP;
            IF (v_cand ->> 'not_run')::boolean THEN
                v_late := true;
                EXIT work;
            END IF;
            v_n_ft := pg_catalog.jsonb_array_length(v_cand -> 'articles');
            IF (v_cand ->> 'capped')::boolean THEN
                v_capped := v_capped || pg_catalog.format('capped: %s newest articles of full_text', v_cap);
            END IF;
            IF v_n_ft > 0 THEN
                IF pg_catalog.clock_timestamp() >= v_deadline THEN
                    v_late := true;
                    EXIT work;
                END IF;
                SELECT pg_catalog.array_agg(x.e ->> 'article_id'),
                       pg_catalog.jsonb_object_agg(x.e ->> 'article_id', x.e -> 'basis')
                  INTO v_c_ids, v_basis
                  FROM pg_catalog.jsonb_array_elements(v_cand -> 'articles') AS x(e);
                EXECUTE pg_catalog.format(
                    'SELECT pg_catalog.array_agg(s.article_id ORDER BY s.score DESC, s.article_id COLLATE "C", s.ord),
                            pg_catalog.array_agg(s.ord ORDER BY s.score DESC, s.article_id COLLATE "C", s.ord),
                            pg_catalog.array_agg(s.score ORDER BY s.score DESC, s.article_id COLLATE "C", s.ord)
                       FROM (SELECT c.article_id, c.ord,
                                    -(c.text OPERATOR(%1$s.<@>) %1$s.to_bm25query(%2$L, %3$L)) AS score
                               FROM (SELECT p.article_id, p.ord, p.text
                                       FROM episteme.article_passage p
                                      WHERE p.article_id = ANY (%4$L::pg_catalog.text[])
                                     OFFSET 0) c
                              WHERE pg_catalog.to_tsvector(''english''::pg_catalog.regconfig, c.text)
                                    @@ %5$L::pg_catalog.tsquery
                              ORDER BY score DESC, c.article_id COLLATE "C", c.ord
                              LIMIT %6$s) s',
                    v_ext, v_rank, c_pass_idx, v_c_ids, v_q_any::text, v_cands)
                  INTO v_ids, v_ords, v_scores;
            END IF;
            IF coalesce(pg_catalog.cardinality(v_ids), 0) > 0 THEN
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
                )
                SELECT coalesce(pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
                           'tier', 'full_text', 'article_id', m.article_id, 'source', m.source,
                           'pmid', am.pmid, 'pmcid', am.pmcid, 'doi', am.doi,
                           'title', bt.title, 'journal', am.journal, 'year', am.year,
                           'license', am.license, 'ord', m.ord,
                           'section_path', m.section_path, 'kind', m.kind, 'text', m.text,
                           'bm25_score', m.score, 'matched_descriptors', pg_catalog.to_jsonb(m.matched),
                           'basis', v_basis -> m.article_id,
                           'source_file', m.source_file)
                           ORDER BY m.score DESC, m.article_id COLLATE "C", m.ord), '[]'::jsonb)
                  INTO v_ft_rows
                  FROM m
                  LEFT JOIN LATERAL episteme_api_internal.article_meta(m.article_id, m.source) am
                    ON true
                  LEFT JOIN LATERAL (
                       SELECT b.title FROM episteme.article_body b
                        WHERE b.article_id = m.article_id AND b.source = m.source) bt ON true;
            END IF;
        END IF;

        -- Abstract tier: the candidate records, without the PubMed records of the
        -- articles in the returned full-text tier, then their abstracts.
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
                v_late := true;
                EXIT work;
            END IF;
            v_cand := episteme_api_internal.passage_candidates(
                'abstract', v_q_uis, v_qs, v_added, v_cap, v_deadline);
            FOR v_missing IN
                SELECT pg_catalog.jsonb_array_elements_text(v_cand -> 'missing')
            LOOP
                IF NOT (('missing index: ' || v_missing) = ANY (v_notes)) THEN
                    v_notes := v_notes || ('missing index: ' || v_missing);
                END IF;
            END LOOP;
            IF (v_cand ->> 'not_run')::boolean THEN
                v_late := true;
                EXIT work;
            END IF;
            v_n_abs := pg_catalog.jsonb_array_length(v_cand -> 'articles');
            v_bands := (v_cand ->> 'bands')::int;
            IF (v_cand ->> 'capped')::boolean THEN
                v_capped := v_capped || pg_catalog.format('capped: %s newest articles of abstract', v_cap);
            END IF;
            -- PubMed de-duplication, before the bm25_candidates cut.
            SELECT pg_catalog.array_agg(x.e ->> 'article_id'),
                   pg_catalog.jsonb_object_agg(x.e ->> 'article_id', x.e -> 'basis')
              INTO v_c_ids, v_basis
              FROM pg_catalog.jsonb_array_elements(v_cand -> 'articles') AS x(e)
             WHERE NOT coalesce(coalesce(x.e ->> 'pmid',
                                         CASE WHEN x.e ->> 'article_id' LIKE 'pmid:%'
                                              THEN pg_catalog.substr(x.e ->> 'article_id', 6) END)
                                = ANY (v_ft_pmids), false)
               AND NOT coalesce(x.e ->> 'pmcid' = ANY (v_ft_pmcids), false);
            IF coalesce(pg_catalog.cardinality(v_c_ids), 0) > 0 THEN
                IF pg_catalog.clock_timestamp() >= v_deadline THEN
                    v_late := true;
                    EXIT work;
                END IF;
                EXECUTE pg_catalog.format(
                    'SELECT pg_catalog.array_agg(s.article_id ORDER BY s.score DESC, s.article_id COLLATE "C"),
                            pg_catalog.array_agg(s.score ORDER BY s.score DESC, s.article_id COLLATE "C")
                       FROM (SELECT c.article_id,
                                    -(episteme_api_internal.abstract_doc(c.title, c.abstract) OPERATOR(%1$s.<@>) %1$s.to_bm25query(%2$L, %3$L)) AS score
                               FROM (SELECT b.article_id, b.title, b.abstract
                                       FROM episteme.article_body b
                                      WHERE b.source = ''pubmed''
                                        AND b.article_id = ANY (%4$L::pg_catalog.text[])
                                     OFFSET 0) c
                              ORDER BY score DESC, c.article_id COLLATE "C"
                              LIMIT %5$s) s',
                    v_ext, v_rank, c_abs_idx, v_c_ids, v_cands)
                  INTO v_ids, v_scores;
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
                )
                SELECT coalesce(pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
                           'tier', 'abstract', 'article_id', r.article_id, 'source', 'pubmed',
                           'pmid', r.pmid, 'pmcid', r.pmcid, 'doi', r.doi,
                           'title', r.title, 'journal', r.journal, 'year', r.year,
                           'license', r.license, 'ord', 0,
                           'section_path', 'Abstract', 'kind', 'abstract', 'text', r.text,
                           'bm25_score', r.score, 'matched_descriptors', pg_catalog.to_jsonb(r.matched),
                           'basis', v_basis -> r.article_id,
                           'source_file', r.source_file)
                           ORDER BY r.score DESC, r.article_id COLLATE "C"), '[]'::jsonb)
                  INTO v_abs_rows
                  FROM r;
            END IF;
        END IF;
    END work;

    -- A step that would start late: no rows, no capped note, no partial counts.
    IF v_late THEN
        v_notes := v_notes || 'not run: time budget; search with fewer terms'::text;
        v_capped := ARRAY[]::text[];
        v_ft_rows := '[]'::jsonb;
        v_abs_rows := '[]'::jsonb;
        v_n_ft := 0;
        v_n_abs := 0;
        v_bands := 0;
    END IF;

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
            'candidate_articles', pg_catalog.jsonb_build_object('full_text', v_n_ft,
                                                                'abstract', v_n_abs),
            'year_bands', v_bands,
            'settings', v_settings,
            'releases', v_releases));
END
$$;

COMMIT;
