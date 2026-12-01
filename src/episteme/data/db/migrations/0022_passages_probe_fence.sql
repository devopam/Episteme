-- Migration 0022 -- passage search, probe fence: a new body of the helper
-- episteme_api_internal.passage_candidates (0021). Each text-route probe (a further
-- descriptor, restricted to the running intersection by article_id) reads the candidate
-- rows by primary key in a subquery fenced with OFFSET 0 and tests fts_doc(...) @@ q
-- outside the fence. The full-set text route of the first descriptor and the MeSH routes
-- do not change. The result does not change.
-- Why (episteme, 2026-12-01; logs D:/episteme/_runlogs/stage41-meshfirst-prod/): the
-- probe of the second descriptor of passage_candidates('abstract', [D058186, D014640])
-- took 18.6 s (34.6 s in all, past the 30 s reader timeout). The planner read
-- article_body_pubmed_fts_idx (estimate 6,573 rows, actual 104,766; 99,146 heap blocks)
-- and filtered the 7,628 ids after it. Fenced, the same probe read
-- article_body_pubmed_pkey: 6,986 blocks, 4.1 s.
-- Each probe runs in chunks of the running intersection (limit family probe_chunk, seeded
-- here: 2000, max 20000), with a deadline check before each chunk. The fenced probe
-- computes to_tsvector for each candidate id (about 2 s per 7,600 ids): one chunk bounds
-- the work that the deadline cannot stop.
-- Idempotent. Apply after 0021, as episteme_sys_admin (owner). One transaction. The
-- signature does not change. After it, run the roles file and api_settings sync (the
-- sync writes probe_chunk; 28 limits).

BEGIN;

DO $$
BEGIN
    IF pg_catalog.to_regprocedure('episteme_api_internal.passage_candidates(text,text[],tsquery[],jsonb,integer,timestamp with time zone)') IS NULL THEN
        RAISE EXCEPTION '0022 needs 0021';
    END IF;
END
$$;

-- Seed values equal config.API_RESULT_LIMITS (a test compares them).
INSERT INTO episteme_api_internal.result_limit (family, default_limit, max_limit)
VALUES ('probe_chunk', 2000, 20000)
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
--   * Rarest descriptor first: with more than one descriptor, the descriptors are
--     ordered by the count of article_mesh rows of their group UIs (an index-only
--     estimate), ties in input order. The first descriptor's two routes read its full
--     set (in the band); the two routes of each further descriptor only probe the
--     running intersection S by key (articles.id, article_body.article_id), with the
--     same band predicate. An empty S ends the band. The order changes the work, not
--     the result.
--   * full_text: MeSH route articles.pmid IN article_mesh rows of the group UIs; text
--     route fts_doc(...) @@ p_qs[i] on article_body source 'pmc' (index
--     article_body_pmc_fts_idx). No year bands (bands = 0).
--   * abstract: MeSH route articles source 'pubmed' with mesh && the 'name' terms of the
--     group UIs; text route fts_doc(...) @@ p_qs[i] on article_body source 'pubmed'
--     (indexes article_body_pubmed_fts_idx and article_body_pubmed_year_idx). Year bands
--     newest first, Y = the current year: year >= Y (future years included); [Y-1, Y);
--     then width 2^(k-2) below the previous band; a band whose lower bound would be
--     < 1000 is year < <its upper bound> (the last ranged band); then year IS NULL. The
--     loaders store year 0 for a record without a year: year 0 is in the last ranged
--     band and the IS NULL band is empty in production. The walk stops after the first
--     band in which the running total of qualifying records reaches p_cap. The MeSH
--     route bands on articles.year, the text route on article_body.year. The loaders
--     write the same year to both; enrich_from_lite updates articles.year only.
--   * articles: the newest p_cap qualifying articles (year DESC NULLS LAST, article_id
--     COLLATE "C"), with source, pmid and pmcid (article_meta) and year as stored.
--     capped: more than p_cap qualifying articles were collected, or exactly p_cap
--     and the walk stopped before the last band (older records may qualify; never an
--     under-report). An article already collected in a newer band is not added again
--     (its two year columns can differ: the newest band wins). This anti-join runs on
--     the qualifying ids of the band, after the AND.
--   * A missing or invalid text index: its name in missing, the text route not run.
--   * p_deadline: checked before each estimate query, each route query and each probe
--     chunk; late: not_run true, articles empty, capped false.
-- The abstract band queries are dynamic SQL with the band bounds and the query values as
-- literals (partition pruning on the year partitions, the year index on the band). The
-- running intersection S is the parameter $1.
-- A text-route probe (a further descriptor: article_id = ANY S) reads the rows of S by
-- primary key in a subquery fenced with OFFSET 0 and tests fts_doc(...) @@ q outside
-- the fence. Why (migration 0022, episteme 2026-12-01): unfenced, the planner read the
-- GIN index (104,766 rows, 99,146 heap blocks, 18.6 s); fenced: 6,986 blocks, 4.1 s.
-- Known limit: the fenced probe computes to_tsvector for each candidate id (about 2 s
-- per 7,600 ids). The probe runs in chunks of limit_for('probe_chunk') ids of S, with a
-- deadline check before each chunk; the chunk results are joined (the same result as
-- one statement). A stored tsvector column (a schema change) is the open follow-up.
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
    v_est       bigint[] := ARRAY[]::bigint[];
    v_cnt       bigint;
    v_ord       int[];
    v_i         int;
    v_s         text[];
    v_in_a      text;
    v_in_b      text;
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
    v_d_ids     text[];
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
    v_pchunk    int := pg_catalog.greatest(episteme_api_internal.limit_for('probe_chunk'), 1);
    v_off       int;
    v_chunk     text[];
    v_sql       text;
    v_c_ids     text[];
    v_c_years   int[];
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
    FOR v_j IN 1 .. v_n LOOP
        v_grp := ARRAY(SELECT pg_catalog.jsonb_array_elements_text(
                                  coalesce(p_groups -> p_q_uis[v_j], '[]'::jsonb)));
        IF NOT (p_q_uis[v_j] = ANY (v_grp)) THEN
            v_grp := pg_catalog.array_prepend(p_q_uis[v_j], v_grp);
        END IF;
        v_grps := v_grps || v_grp::text;
        IF p_tier = 'abstract' THEN
            v_names := v_names || ARRAY(
                SELECT DISTINCT t.term FROM episteme.mesh_term t
                 WHERE t.descriptor_ui = ANY (v_grp) AND t.term_kind = 'name')::text;
        END IF;
    END LOOP;

    -- Rarest descriptor first: the article_mesh rows of its group (index only), ties in
    -- input order. One descriptor: no estimate.
    v_ord := ARRAY[1];
    IF v_n > 1 THEN
        FOR v_j IN 1 .. v_n LOOP
            IF pg_catalog.clock_timestamp() >= p_deadline THEN
                RETURN pg_catalog.jsonb_build_object(
                    'articles', '[]'::jsonb, 'capped', false, 'not_run', true,
                    'missing', pg_catalog.to_jsonb(v_missing), 'bands', v_bands);
            END IF;
            v_grp := v_grps[v_j]::text[];
            SELECT pg_catalog.count(*) INTO v_cnt
              FROM episteme.article_mesh m
             WHERE m.descriptor_ui = ANY (v_grp);
            v_est := v_est || v_cnt;
        END LOOP;
        v_ord := ARRAY(SELECT o.k::int
                         FROM pg_catalog.unnest(v_est) WITH ORDINALITY AS o(cnt, k)
                        ORDER BY o.cnt, o.k);
    END IF;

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
        v_s := NULL;
        FOR v_j IN 1 .. v_n LOOP
            -- Descriptor v_i: the first (rarest) reads its full set; a further one probes
            -- the running intersection v_s by key.
            v_i := v_ord[v_j];
            v_in_a := CASE WHEN v_j = 1 THEN '' ELSE ' AND a.id = ANY ($1)' END;
            v_in_b := CASE WHEN v_j = 1 THEN '' ELSE ' AND b.article_id = ANY ($1)' END;
            v_d_ids := ARRAY[]::text[];

            -- MeSH route.
            IF pg_catalog.clock_timestamp() >= p_deadline THEN
                RETURN pg_catalog.jsonb_build_object(
                    'articles', '[]'::jsonb, 'capped', false, 'not_run', true,
                    'missing', pg_catalog.to_jsonb(v_missing), 'bands', v_bands);
            END IF;
            IF p_tier = 'full_text' AND v_j = 1 THEN
                v_grp := v_grps[v_i]::text[];
                SELECT coalesce(pg_catalog.array_agg(a.id), ARRAY[]::text[]),
                       coalesce(pg_catalog.array_agg(a.year), ARRAY[]::int[])
                  INTO v_r_ids, v_r_years
                  FROM episteme.articles a
                 WHERE a.source = 'pmc'
                   AND a.pmid IN (SELECT m.pmid FROM episteme.article_mesh m
                                   WHERE m.descriptor_ui = ANY (v_grp))
                   AND EXISTS (SELECT 1 FROM episteme.article_passage p WHERE p.article_id = a.id);
            ELSIF p_tier = 'full_text' THEN
                v_grp := v_grps[v_i]::text[];
                SELECT coalesce(pg_catalog.array_agg(a.id), ARRAY[]::text[]),
                       coalesce(pg_catalog.array_agg(a.year), ARRAY[]::int[])
                  INTO v_r_ids, v_r_years
                  FROM episteme.articles a
                 WHERE a.source = 'pmc'
                   AND a.id = ANY (v_s)
                   AND EXISTS (SELECT 1 FROM episteme.article_mesh m
                                WHERE m.pmid = a.pmid AND m.descriptor_ui = ANY (v_grp));
            ELSIF v_names[v_i] <> '{}' THEN
                EXECUTE pg_catalog.format(
                    'SELECT coalesce(pg_catalog.array_agg(a.id), ARRAY[]::text[]),
                            coalesce(pg_catalog.array_agg(a.year), ARRAY[]::int[])
                       FROM episteme.articles a
                      WHERE a.source = ''pubmed'' AND %s%s
                        AND a.mesh && %L::text[]',
                    v_band_a, v_in_a, v_names[v_i])
                  INTO v_r_ids, v_r_years
                  USING v_s;
            ELSE
                v_r_ids := ARRAY[]::text[];
                v_r_years := ARRAY[]::int[];
            END IF;
            v_d_ids := v_d_ids || v_r_ids;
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
                IF p_tier = 'full_text' AND v_j = 1 THEN
                    SELECT coalesce(pg_catalog.array_agg(b.article_id), ARRAY[]::text[]),
                           coalesce(pg_catalog.array_agg(b.year), ARRAY[]::int[])
                      INTO v_r_ids, v_r_years
                      FROM episteme.article_body b
                     WHERE b.source = 'pmc'
                       AND episteme_api_internal.fts_doc(b.source, b.title, b.abstract, b.body_text, b.text_override) @@ v_q
                       AND EXISTS (SELECT 1 FROM episteme.article_passage p WHERE p.article_id = b.article_id);
                ELSIF v_j = 1 THEN
                    EXECUTE pg_catalog.format(
                        'SELECT coalesce(pg_catalog.array_agg(b.article_id), ARRAY[]::text[]),
                                coalesce(pg_catalog.array_agg(b.year), ARRAY[]::int[])
                           FROM episteme.article_body b
                          WHERE b.source = ''pubmed'' AND %s
                            AND episteme_api_internal.fts_doc(b.source, b.title, b.abstract, b.body_text, b.text_override) @@ %L::pg_catalog.tsquery',
                        v_band_b, v_q::text)
                      INTO v_r_ids, v_r_years;
                ELSE
                    -- Probe: the rows of S by primary key (fence), then the text test, in
                    -- chunks of v_pchunk ids, with a deadline check before each chunk.
                    IF p_tier = 'abstract' THEN
                        v_sql := pg_catalog.format(
                            'SELECT coalesce(pg_catalog.array_agg(s.article_id), ARRAY[]::text[]),
                                    coalesce(pg_catalog.array_agg(s.year), ARRAY[]::int[])
                               FROM (SELECT b.article_id, b.year, b.source, b.title, b.abstract,
                                            b.body_text, b.text_override
                                       FROM episteme.article_body b
                                      WHERE b.source = ''pubmed'' AND %s%s
                                     OFFSET 0) s
                              WHERE episteme_api_internal.fts_doc(s.source, s.title, s.abstract, s.body_text, s.text_override) @@ %L::pg_catalog.tsquery',
                            v_band_b, v_in_b, v_q::text);
                    END IF;
                    v_r_ids := ARRAY[]::text[];
                    v_r_years := ARRAY[]::int[];
                    v_off := 0;
                    WHILE v_off < pg_catalog.cardinality(v_s) LOOP
                        IF pg_catalog.clock_timestamp() >= p_deadline THEN
                            RETURN pg_catalog.jsonb_build_object(
                                'articles', '[]'::jsonb, 'capped', false, 'not_run', true,
                                'missing', pg_catalog.to_jsonb(v_missing), 'bands', v_bands);
                        END IF;
                        v_chunk := v_s[v_off + 1 : v_off + v_pchunk];
                        IF p_tier = 'full_text' THEN
                            SELECT coalesce(pg_catalog.array_agg(s.article_id), ARRAY[]::text[]),
                                   coalesce(pg_catalog.array_agg(s.year), ARRAY[]::int[])
                              INTO v_c_ids, v_c_years
                              FROM (SELECT b.article_id, b.year, b.source, b.title, b.abstract,
                                           b.body_text, b.text_override
                                      FROM episteme.article_body b
                                     WHERE b.source = 'pmc'
                                       AND b.article_id = ANY (v_chunk)
                                    OFFSET 0) s
                             WHERE episteme_api_internal.fts_doc(s.source, s.title, s.abstract, s.body_text, s.text_override) @@ v_q;
                        ELSE
                            EXECUTE v_sql INTO v_c_ids, v_c_years USING v_chunk;
                        END IF;
                        v_r_ids := v_r_ids || v_c_ids;
                        v_r_years := v_r_years || v_c_years;
                        v_off := v_off + v_pchunk;
                    END LOOP;
                END IF;
                v_d_ids := v_d_ids || v_r_ids;
                v_h_ids := v_h_ids || v_r_ids;
                v_h_years := v_h_years || v_r_years;
                v_h_k := v_h_k || pg_catalog.array_fill(v_i, ARRAY[pg_catalog.cardinality(v_r_ids)]);
                v_h_via := v_h_via || pg_catalog.array_fill('text'::text,
                                                             ARRAY[pg_catalog.cardinality(v_r_ids)]);
            END IF;
            -- The running intersection: the articles of S that descriptor v_i has. Empty:
            -- no article of this band qualifies.
            v_s := ARRAY(SELECT DISTINCT d.id FROM pg_catalog.unnest(v_d_ids) AS d(id));
            EXIT WHEN pg_catalog.cardinality(v_s) = 0;
        END LOOP;

        -- The article-level AND: every descriptor by either route. Then the anti-join: an
        -- article already collected in a newer band is not added again.
        v_b_ids := ARRAY[]::text[];
        v_b_years := ARRAY[]::int[];
        v_b_basis := ARRAY[]::jsonb[];
        IF pg_catalog.cardinality(v_s) > 0 THEN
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
                             GROUP BY u.article_id, u.k) h
                     GROUP BY h.article_id
                    HAVING pg_catalog.count(*) = v_n) q
             WHERE NOT EXISTS (SELECT 1 FROM pg_catalog.unnest(v_q_ids) AS e(article_id)
                                WHERE e.article_id = q.article_id);
        END IF;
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
