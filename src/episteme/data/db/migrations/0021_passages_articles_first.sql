-- Migration 0021 -- passage search, articles first: the result_limit family
-- candidate_articles and the helper passage_candidates (the qualifying articles of one
-- tier: MeSH route OR text route per descriptor, AND across descriptors, newest first,
-- capped; PubMed walked in year bands).
-- Idempotent. Apply after 0019, as episteme_sys_admin (owner). One transaction.
-- Design: docs/superpowers/specs/2026-12-01-passage-search-mesh-first-design.md
-- (sections 2 and 2b).
--
-- Needs the pg_textsearch extension (as 0019). The indexes that the text routes read are
-- NOT created here: the operator builds them with `python -m episteme.data.db.fts_index
-- build` (CREATE INDEX CONCURRENTLY):
--   episteme.article_body_pmc_fts_idx      (--partition article_body_pmc)
--   episteme.article_body_pubmed_fts_idx   (--partition article_body_pubmed)
--   episteme.article_body_pubmed_year_idx  (--partition article_body_pubmed --kind year)
-- Until an index exists, its text route is not run and passage_candidates lists the
-- index in 'missing' (never a sequential scan).
-- After this file, run the grants file grants/0015_api_roles.sql, then
-- `python -m episteme.reference.api_settings sync` (the limits).

BEGIN;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'pg_textsearch') THEN
        RAISE EXCEPTION '0021 needs the pg_textsearch extension';
    END IF;
    IF pg_catalog.to_regclass('episteme.article_passage') IS NULL
       OR pg_catalog.to_regprocedure('episteme_api.search_passages(text[], boolean)') IS NULL THEN
        RAISE EXCEPTION '0021 needs 0019 (article_passage, search_passages)';
    END IF;
END
$$;

-- Seed values equal config.API_RESULT_LIMITS (a test compares them).
INSERT INTO episteme_api_internal.result_limit (family, default_limit, max_limit)
VALUES ('candidate_articles', 500, 5000)
ON CONFLICT (family) DO NOTHING;

-- passage_candidates: the qualifying articles of one tier of search_passages (spec 2,
-- 2b). Returns {articles, capped, not_run, missing, bands}.
--   * p_tier 'full_text' (PMC articles with at least one article_passage row) or
--     'abstract' (PubMed records); anything else is an error.
--   * p_q_uis[i] is searched descriptor i, p_qs[i] its tsquery (already OR-extended with
--     the added narrower descriptors), p_groups {UI: [UI, narrower UI, ...]} (a UI with
--     no entry: the UI alone).
--   * Per descriptor i, S_i = MeSH-route set UNION text-route set; an article qualifies
--     when it is in every S_i (article-level AND, before the cap; no LIMIT on any S_i).
--     basis {UI: 'mesh' | 'text' | 'mesh+text'}, one key per searched descriptor.
--   * full_text: MeSH route articles.pmid IN article_mesh rows of the group UIs; text
--     route fts_doc(...) @@ p_qs[i] on article_body source 'pmc' (index
--     article_body_pmc_fts_idx). No year bands (bands = 0).
--   * abstract: MeSH route articles source 'pubmed' with mesh && the 'name' terms of the
--     group UIs; text route fts_doc(...) @@ p_qs[i] on article_body source 'pubmed'
--     (indexes article_body_pubmed_fts_idx and article_body_pubmed_year_idx). Year bands
--     newest first, Y = the current year: year >= Y; [Y-1, Y); then width 2^(k-2) below
--     the previous band; a band whose lower bound would be < 1000 is year < <its upper
--     bound> (the last ranged band); then year IS NULL. The walk stops after the first
--     band in which the running total of qualifying records reaches p_cap. The MeSH route
--     bands on articles.year, the text route on article_body.year (the same value).
--   * articles: the newest p_cap qualifying articles (year DESC NULLS LAST, article_id
--     COLLATE "C"), with source, pmid and pmcid (article_meta) and year as stored.
--     capped: more than p_cap qualifying articles were collected, or exactly p_cap
--     and the walk stopped before the last band (older records may qualify; never an
--     under-report). An article already collected in a newer band is not added again
--     (its two year columns can differ: the newest band wins).
--   * A missing or invalid text index: its name in missing, the text route not run.
--   * p_deadline: checked before each route query; late: not_run true, articles empty,
--     capped false.
-- The abstract band queries are dynamic SQL with the band bounds and the query values as
-- literals (partition pruning on the year partitions, the year index on the band).
CREATE OR REPLACE FUNCTION episteme_api_internal.passage_candidates(
    p_tier text, p_q_uis text[], p_qs tsquery[], p_groups jsonb, p_cap int,
    p_deadline timestamptz)
RETURNS jsonb
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
SET default_text_search_config = 'pg_catalog.english'
-- Never a sequential scan: every route goes through an index.
SET enable_seqscan = off
AS $$
DECLARE
    c_pmc_idx   constant text := 'episteme.article_body_pmc_fts_idx';
    c_pub_idx   constant text := 'episteme.article_body_pubmed_fts_idx';
    c_year_idx  constant text := 'episteme.article_body_pubmed_year_idx';
    v_n         int := coalesce(pg_catalog.cardinality(p_q_uis), 0);
    v_src       text;
    v_missing   text[] := ARRAY[]::text[];
    v_text_ok   boolean;
    v_index     text;
    v_q         tsquery;
    v_bands     int := 0;
    v_grp       text[];
    v_grps      text[] := ARRAY[]::text[];
    v_names     text[] := ARRAY[]::text[];
    v_y         int;
    v_k         int := 0;
    v_lo        int;
    v_hi        int;
    v_ranged    boolean := true;
    v_last      boolean := false;
    v_band_a    text;
    v_band_b    text;
    v_r_ids     text[];
    v_r_years   int[];
    v_h_ids     text[];
    v_h_k       int[];
    v_h_via     text[];
    v_h_years   int[];
    v_b_ids     text[];
    v_b_years   int[];
    v_b_basis   jsonb[];
    v_q_ids     text[] := ARRAY[]::text[];
    v_q_years   int[] := ARRAY[]::int[];
    v_q_basis   jsonb[] := ARRAY[]::jsonb[];
    v_out       jsonb;
BEGIN
    IF p_tier IS NULL OR p_tier NOT IN ('full_text', 'abstract') THEN
        RAISE EXCEPTION 'passage_candidates: unknown tier %', p_tier;
    END IF;
    IF v_n <> coalesce(pg_catalog.cardinality(p_qs), 0) THEN
        RAISE EXCEPTION 'passage_candidates: % descriptors and % queries',
            v_n, coalesce(pg_catalog.cardinality(p_qs), 0);
    END IF;
    IF p_cap IS NULL OR p_cap < 1 THEN
        RAISE EXCEPTION 'passage_candidates: cap must be at least 1, not %', p_cap;
    END IF;
    v_src := CASE WHEN p_tier = 'full_text' THEN 'pmc' ELSE 'pubmed' END;

    -- The text indexes of the tier: missing or invalid, the text route is not run.
    FOR v_idx IN 1 .. CASE WHEN p_tier = 'full_text' THEN 1 ELSE 2 END LOOP
        v_index := CASE WHEN p_tier = 'full_text' THEN c_pmc_idx
                        WHEN v_idx = 1 THEN c_pub_idx ELSE c_year_idx END;
        IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_index i
                        WHERE i.indexrelid = pg_catalog.to_regclass(v_index)
                          AND i.indisvalid) THEN
            v_missing := v_missing || v_index;
        END IF;
    END LOOP;
    v_text_ok := pg_catalog.cardinality(v_missing) = 0;

    -- The group of each descriptor: its p_groups entry, the descriptor itself included.
    FOR v_i IN 1 .. v_n LOOP
        v_grp := ARRAY(SELECT pg_catalog.jsonb_array_elements_text(
                                  coalesce(p_groups -> p_q_uis[v_i], '[]'::jsonb)));
        IF NOT (p_q_uis[v_i] = ANY (v_grp)) THEN
            v_grp := pg_catalog.array_prepend(p_q_uis[v_i], v_grp);
        END IF;
        v_grps := v_grps || v_grp::text;
        IF p_tier = 'abstract' THEN
            v_names := v_names || ARRAY(
                SELECT DISTINCT t.term FROM episteme.mesh_term t
                 WHERE t.descriptor_ui = ANY (v_grp) AND t.term_kind = 'name')::text;
        END IF;
    END LOOP;

    v_y := extract(year FROM current_date)::int;
    <<walk>>
    LOOP
        EXIT walk WHEN v_n = 0;
        -- The band (abstract tier); full_text runs once, without a band.
        IF p_tier = 'abstract' THEN
            v_k := v_k + 1;
            IF v_k = 1 THEN
                v_lo := v_y;
                v_band_a := pg_catalog.format('a.year >= %s', v_lo);
            ELSIF v_ranged THEN
                v_hi := v_lo;
                v_lo := v_hi - (2 ^ (v_k - 2))::int;
                IF v_lo < 1000 THEN
                    v_ranged := false;
                    v_band_a := pg_catalog.format('a.year < %s', v_hi);
                ELSE
                    v_band_a := pg_catalog.format('a.year >= %s AND a.year < %s', v_lo, v_hi);
                END IF;
            ELSE
                v_last := true;
                v_band_a := 'a.year IS NULL';
            END IF;
            v_band_b := pg_catalog.replace(v_band_a, 'a.year', 'b.year');
            v_bands := v_k;
        ELSE
            v_last := true;
        END IF;

        v_h_ids := ARRAY[]::text[];
        v_h_k := ARRAY[]::int[];
        v_h_via := ARRAY[]::text[];
        v_h_years := ARRAY[]::int[];
        FOR v_i IN 1 .. v_n LOOP
            -- MeSH route.
            IF pg_catalog.clock_timestamp() >= p_deadline THEN
                RETURN pg_catalog.jsonb_build_object(
                    'articles', '[]'::jsonb, 'capped', false, 'not_run', true,
                    'missing', pg_catalog.to_jsonb(v_missing), 'bands', v_bands);
            END IF;
            IF p_tier = 'full_text' THEN
                v_grp := v_grps[v_i]::text[];
                SELECT coalesce(pg_catalog.array_agg(a.id), ARRAY[]::text[]),
                       coalesce(pg_catalog.array_agg(a.year), ARRAY[]::int[])
                  INTO v_r_ids, v_r_years
                  FROM episteme.articles a
                 WHERE a.source = 'pmc'
                   AND a.pmid IN (SELECT m.pmid FROM episteme.article_mesh m
                                   WHERE m.descriptor_ui = ANY (v_grp))
                   AND EXISTS (SELECT 1 FROM episteme.article_passage p WHERE p.article_id = a.id);
            ELSIF v_names[v_i] <> '{}' THEN
                EXECUTE pg_catalog.format(
                    'SELECT coalesce(pg_catalog.array_agg(a.id), ARRAY[]::text[]),
                            coalesce(pg_catalog.array_agg(a.year), ARRAY[]::int[])
                       FROM episteme.articles a
                      WHERE a.source = ''pubmed'' AND %s
                        AND a.mesh && %L::text[]',
                    v_band_a, v_names[v_i])
                  INTO v_r_ids, v_r_years;
            ELSE
                v_r_ids := ARRAY[]::text[];
                v_r_years := ARRAY[]::int[];
            END IF;
            v_h_ids := v_h_ids || v_r_ids;
            v_h_years := v_h_years || v_r_years;
            v_h_k := v_h_k || pg_catalog.array_fill(v_i, ARRAY[pg_catalog.cardinality(v_r_ids)]);
            v_h_via := v_h_via || pg_catalog.array_fill('mesh'::text,
                                                         ARRAY[pg_catalog.cardinality(v_r_ids)]);

            -- Text route.
            IF v_text_ok THEN
                v_q := p_qs[v_i];
                IF pg_catalog.clock_timestamp() >= p_deadline THEN
                    RETURN pg_catalog.jsonb_build_object(
                        'articles', '[]'::jsonb, 'capped', false, 'not_run', true,
                        'missing', pg_catalog.to_jsonb(v_missing), 'bands', v_bands);
                END IF;
                IF p_tier = 'full_text' THEN
                    SELECT coalesce(pg_catalog.array_agg(b.article_id), ARRAY[]::text[]),
                           coalesce(pg_catalog.array_agg(b.year), ARRAY[]::int[])
                      INTO v_r_ids, v_r_years
                      FROM episteme.article_body b
                     WHERE b.source = 'pmc'
                       AND episteme_api_internal.fts_doc(b.source, b.title, b.abstract, b.body_text, b.text_override) @@ v_q
                       AND EXISTS (SELECT 1 FROM episteme.article_passage p WHERE p.article_id = b.article_id);
                ELSE
                    EXECUTE pg_catalog.format(
                        'SELECT coalesce(pg_catalog.array_agg(b.article_id), ARRAY[]::text[]),
                                coalesce(pg_catalog.array_agg(b.year), ARRAY[]::int[])
                           FROM episteme.article_body b
                          WHERE b.source = ''pubmed'' AND %s
                            AND episteme_api_internal.fts_doc(b.source, b.title, b.abstract, b.body_text, b.text_override) @@ %L::pg_catalog.tsquery',
                        v_band_b, v_q::text)
                      INTO v_r_ids, v_r_years;
                END IF;
                v_h_ids := v_h_ids || v_r_ids;
                v_h_years := v_h_years || v_r_years;
                v_h_k := v_h_k || pg_catalog.array_fill(v_i, ARRAY[pg_catalog.cardinality(v_r_ids)]);
                v_h_via := v_h_via || pg_catalog.array_fill('text'::text,
                                                             ARRAY[pg_catalog.cardinality(v_r_ids)]);
            END IF;
            -- No article of this band has descriptor i: no article of the band qualifies.
            EXIT WHEN NOT (v_i = ANY (v_h_k));
        END LOOP;

        -- The article-level AND: every descriptor by either route.
        SELECT coalesce(pg_catalog.array_agg(q.article_id), ARRAY[]::text[]),
               coalesce(pg_catalog.array_agg(q.yr), ARRAY[]::int[]),
               coalesce(pg_catalog.array_agg(q.basis), ARRAY[]::jsonb[])
          INTO v_b_ids, v_b_years, v_b_basis
          FROM (SELECT h.article_id, pg_catalog.max(h.yr) AS yr,
                       pg_catalog.jsonb_object_agg(p_q_uis[h.k], h.how) AS basis
                  FROM (SELECT u.article_id, u.k, pg_catalog.max(u.yr) AS yr,
                               CASE WHEN pg_catalog.bool_or(u.via = 'mesh')
                                         AND pg_catalog.bool_or(u.via = 'text') THEN 'mesh+text'
                                    WHEN pg_catalog.bool_or(u.via = 'mesh') THEN 'mesh'
                                    ELSE 'text' END AS how
                          FROM unnest(v_h_ids, v_h_k, v_h_via, v_h_years) AS u(article_id, k, via, yr)
                         WHERE NOT (u.article_id = ANY (v_q_ids))
                         GROUP BY u.article_id, u.k) h
                 GROUP BY h.article_id
                HAVING pg_catalog.count(*) = v_n) q;
        v_q_ids := v_q_ids || v_b_ids;
        v_q_years := v_q_years || v_b_years;
        v_q_basis := v_q_basis || v_b_basis;

        EXIT walk WHEN v_last OR pg_catalog.cardinality(v_q_ids) >= p_cap;
    END LOOP;

    SELECT coalesce(pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
               'article_id', s.article_id, 'source', v_src, 'pmid', am.pmid,
               'pmcid', am.pmcid, 'year', s.yr, 'basis', s.basis)
               ORDER BY s.yr DESC NULLS LAST, s.article_id COLLATE "C"), '[]'::jsonb)
      INTO v_out
      FROM (SELECT u.article_id, u.yr, u.basis
              FROM unnest(v_q_ids, v_q_years, v_q_basis) AS u(article_id, yr, basis)
             ORDER BY u.yr DESC NULLS LAST, u.article_id COLLATE "C"
             LIMIT p_cap) s
      LEFT JOIN LATERAL episteme_api_internal.article_meta(s.article_id, v_src) am ON true;
    RETURN pg_catalog.jsonb_build_object(
        'articles', v_out,
        'capped', pg_catalog.cardinality(v_q_ids) > p_cap
                  OR (pg_catalog.cardinality(v_q_ids) = p_cap AND NOT v_last),
        'not_run', false,
        'missing', pg_catalog.to_jsonb(v_missing),
        'bands', v_bands);
END
$$;

COMMIT;
