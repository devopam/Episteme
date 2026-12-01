-- Migration 0021 -- passage search, articles first: the result_limit family
-- candidate_articles, the helper passage_candidates (the qualifying articles of one
-- tier: MeSH route OR text route per descriptor, AND across descriptors, newest first,
-- capped; PubMed walked in year bands) and a new body of search_passages (it scores
-- only the passages and abstracts of those articles: no BM25 scan of the whole table;
-- rows gain basis). bm25_chunks and the passage_scan family stay, unused here.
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
--   * p_deadline: checked before each estimate query and each route query; late:
--     not_run true, articles empty, capped false.
-- The abstract band queries are dynamic SQL with the band bounds and the query values as
-- literals (partition pruning on the year partitions, the year index on the band). The
-- running intersection S is the parameter $1.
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
                ELSIF p_tier = 'full_text' THEN
                    SELECT coalesce(pg_catalog.array_agg(b.article_id), ARRAY[]::text[]),
                           coalesce(pg_catalog.array_agg(b.year), ARRAY[]::int[])
                      INTO v_r_ids, v_r_years
                      FROM episteme.article_body b
                     WHERE b.source = 'pmc'
                       AND b.article_id = ANY (v_s)
                       AND episteme_api_internal.fts_doc(b.source, b.title, b.abstract, b.body_text, b.text_override) @@ v_q;
                ELSE
                    EXECUTE pg_catalog.format(
                        'SELECT coalesce(pg_catalog.array_agg(b.article_id), ARRAY[]::text[]),
                                coalesce(pg_catalog.array_agg(b.year), ARRAY[]::int[])
                           FROM episteme.article_body b
                          WHERE b.source = ''pubmed'' AND %s%s
                            AND episteme_api_internal.fts_doc(b.source, b.title, b.abstract, b.body_text, b.text_override) @@ %L::pg_catalog.tsquery',
                        v_band_b, v_in_b, v_q::text)
                      INTO v_r_ids, v_r_years
                      USING v_s;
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
--   * Time budget: deadline statement_timestamp() + limit_for('time_budget_ms'),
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
--     include_narrower), releases (the is_latest reg_release of pmc and pubmed),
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
