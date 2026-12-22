-- Migration 0024 -- ontology term search (round 2, part A): onto_term and onto_term_vec
-- tables, then the term functions (Task 5).
-- Idempotent. Apply after 0023, as episteme_sys_admin (owner). One transaction.
-- Design: docs/superpowers/specs/ (SFT round 2, meaning-based ontology search).
--
-- This file grows task by task. Part 1 (below) adds the two tables. Part 2 (Task 5) adds
-- the functions (find_terms) and seeds the limit family 'terms'. Like 0018, the tables and
-- functions are not in schema.sql: this file needs pgvector, and schema.sql runs without
-- it. The owner SELECT grants for the new tables are in grants/0015_api_tables.sql; after
-- this file run the roles file and `python -m episteme.reference.api_settings sync`.
-- text_norm is filled with the Python twin of episteme_api_internal.term_norm (0018):
-- episteme.reference.term_norm.term_norm.

BEGIN;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector') THEN
        RAISE EXCEPTION '0024 needs the vector extension (scripts/data/db/install_extensions.sh)';
    END IF;
END
$$;

-- ---------------------------------------------------------------------------
-- Part 1: tables.
-- ---------------------------------------------------------------------------

-- Ontology terms: one row per label or synonym of an ontology element.
CREATE TABLE IF NOT EXISTS episteme.onto_term (
    element_id  text NOT NULL,
    system      text NOT NULL CHECK (system IN ('mondo', 'hpo', 'go', 'reactome')),
    label       text NOT NULL,
    text        text NOT NULL,
    text_norm   text NOT NULL,
    text_kind   text NOT NULL,
    definition  text,
    is_obsolete boolean NOT NULL DEFAULT false,
    replaced_by text,
    release     text NOT NULL,
    source_file text NOT NULL
);
CREATE INDEX IF NOT EXISTS onto_term_text_norm_idx ON episteme.onto_term (text_norm);
CREATE INDEX IF NOT EXISTS onto_term_system_element_idx
    ON episteme.onto_term (system, element_id);

-- Ontology term vectors (768 dimensions, inner product, as mesh_term_vec).
CREATE TABLE IF NOT EXISTS episteme.onto_term_vec (
    element_id     text NOT NULL,
    system         text NOT NULL CHECK (system IN ('mondo', 'hpo', 'go', 'reactome')),
    text_kind      text NOT NULL,
    text           text NOT NULL,
    embedding      halfvec(768) NOT NULL,
    model          text NOT NULL,
    model_revision text NOT NULL,
    release        text NOT NULL
);
CREATE INDEX IF NOT EXISTS onto_term_vec_hnsw_idx
    ON episteme.onto_term_vec USING hnsw (embedding halfvec_ip_ops);
CREATE INDEX IF NOT EXISTS onto_term_vec_system_element_idx
    ON episteme.onto_term_vec (system, element_id);
CREATE INDEX IF NOT EXISTS onto_term_vec_revision_idx
    ON episteme.onto_term_vec (model_revision);

-- ---------------------------------------------------------------------------
-- Part 2: functions (Task 5 appends here, before COMMIT).
-- ---------------------------------------------------------------------------

-- The release guard of find_terms reads min and max of release per system.
CREATE INDEX IF NOT EXISTS onto_term_system_release_idx ON episteme.onto_term (system, release);
CREATE INDEX IF NOT EXISTS onto_term_vec_system_release_idx
    ON episteme.onto_term_vec (system, release);

-- Seed value equals config.API_RESULT_LIMITS["terms"] (a test compares them).
INSERT INTO episteme_api_internal.result_limit (family, default_limit, max_limit)
VALUES ('terms', 10, 50)
ON CONFLICT (family) DO NOTHING;

-- Row type of find_terms (CREATE TYPE has no IF NOT EXISTS).
-- kind 'term' (one element) or 'note' (text in `note`). element_id: the MeSH descriptor UI
-- or the ontology id. system: mesh, mondo, hpo, go or reactome. matched_text: the stored
-- text that matched (the label, a synonym or a MeSH entry term). match: 'exact' or
-- 'vector'. score: inner product (vector only; NULL for exact). release and source_file:
-- where the row comes from. licence: '<licence> (<subset>)' of the system.
DO $$
BEGIN
    IF to_regtype('episteme_api_internal.onto_row') IS NULL THEN
        CREATE TYPE episteme_api_internal.onto_row AS (
            kind         text,
            element_id   text,
            system       text,
            label        text,
            matched_text text,
            "match"      text,
            score        real,
            release      text,
            source_file  text,
            licence      text,
            note         text
        );
    END IF;
END
$$;

-- Licence of a system, as serialize_ontologies records it: GO and MONDO CC BY
-- (commercial), HPO unknown (open_metadata), Reactome CC0 (commercial), MeSH
-- public_domain (governance override; commercial). NULL for an unknown system.
CREATE OR REPLACE FUNCTION episteme_api_internal.onto_licence(p_system text)
RETURNS text
LANGUAGE sql IMMUTABLE PARALLEL SAFE
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT CASE p_system
        WHEN 'go'       THEN 'CC BY (commercial)'
        WHEN 'mondo'    THEN 'CC BY (commercial)'
        WHEN 'hpo'      THEN 'unknown (open_metadata)'
        WHEN 'reactome' THEN 'CC0 (commercial)'
        WHEN 'mesh'     THEN 'public_domain (commercial)'
    END
$$;

-- find_terms: a text (and, optionally, its query vector) to ontology elements.
--   * p_systems: NULL means all of mesh, mondo, hpo, go, reactome. An unknown system
--     gives one note 'unknown system: <name>' and is not searched. No system left: no rows.
--   * Exact step: term_norm(p_text) equals onto_term.text_norm (mondo, hpo, go, reactome) or
--     mesh_term.term_norm (mesh). One row per element (the first matching text, by
--     text COLLATE "C"), ordered mesh, mondo, hpo, go, reactome, then element_id. When
--     one text matches more than one element, all are returned, followed by the one note
--     'several elements match exactly: <normalized text>'.
--   * Vector step, only when p_vector is not NULL: the nearest vectors by inner product
--     in onto_term_vec and mesh_term_vec, the best vector per element, score
--     = -(embedding <#> p_vector), ordered by score descending, then system, then
--     element_id. An element already found exactly is not repeated. Refusals (one note,
--     no vector rows; the exact rows stay): p_model_revision NULL: 'model revision is
--     required with a vector'; not 768 dimensions: 'vector must have 768 dimensions, got
--     <n>'; the stored model_revision values of a searched table are not exactly
--     {p_model_revision}: 'model revision <r> does not match the stored vectors of <table>
--     (<stored, comma list>)'. An empty vector table gives no vector rows and no note.
--   * An obsolete element (onto_term.is_obsolete) is never returned. mesh_term has no
--     obsolete flag: every MeSH descriptor in it is current.
--   * At most p_limit term rows (NULL: limit_for('terms')); exact rows come first.
CREATE OR REPLACE FUNCTION episteme_api_internal.find_terms(
    p_text text, p_vector public.halfvec(768), p_model_revision text, p_systems text[],
    p_limit int DEFAULT NULL)
RETURNS SETOF episteme_api_internal.onto_row
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    c_all     constant text[] := ARRAY['mesh', 'mondo', 'hpo', 'go', 'reactome'];
    v_limit   int := coalesce(p_limit, episteme_api_internal.limit_for('terms'));
    v_norm    text := episteme_api_internal.term_norm(pg_catalog.left(p_text, 1000));
    v_sys     text[];
    v_bad     text;
    v_rows    episteme_api_internal.onto_row[] := '{}';
    v_n_exact int := 0;
    v_multi   boolean := false;
    v_vector  boolean := p_vector IS NOT NULL;
    v_rev_min text;
    v_rev_max text;
    v_old_ef  text;
    v_old_it  text;
    v_osys    text[];
    v_mesh    boolean := false;
    v_s       text;
    v_vmin    text;
    v_vmax    text;
    v_tmin    text;
    v_tmax    text;
    r         episteme_api_internal.onto_row;
BEGIN
    IF p_systems IS NULL THEN
        v_sys := c_all;
    ELSE
        v_sys := ARRAY(SELECT a.s FROM pg_catalog.unnest(c_all) WITH ORDINALITY AS a(s, n)
                        WHERE a.s = ANY (p_systems) ORDER BY a.n);
        SELECT pg_catalog.string_agg(DISTINCT x.s COLLATE "C", ', ' ORDER BY x.s COLLATE "C") INTO v_bad
          FROM pg_catalog.unnest(p_systems) AS x(s)
         WHERE x.s IS NOT NULL AND NOT (x.s = ANY (c_all));
        IF v_bad IS NOT NULL THEN
            r.kind := 'note';
            r.note := 'unknown system: ' || pg_catalog.left(v_bad, 500);
            RETURN NEXT r;
            r := NULL;
        END IF;
    END IF;
    IF pg_catalog.cardinality(v_sys) = 0 OR v_limit <= 0 THEN
        RETURN;
    END IF;

    -- Exact step: one row per element, ordered by system and element_id.
    IF v_norm IS NOT NULL AND v_norm <> '' THEN
        SELECT coalesce(pg_catalog.array_agg(ROW('term', e.element_id, e.system, e.label,
                   e.text, 'exact', NULL, e.release, e.source_file,
                   episteme_api_internal.onto_licence(e.system), NULL)
                   ::episteme_api_internal.onto_row
                   ORDER BY pg_catalog.array_position(c_all, e.system), e.element_id COLLATE "C"),
                   '{}')
          INTO v_rows
          FROM (SELECT DISTINCT ON (t.system, t.element_id)
                       t.element_id, t.system, t.label, t.text, t.release, t.source_file
                  FROM episteme.onto_term t
                 WHERE t.text_norm = v_norm AND t.system = ANY (v_sys)
                   AND NOT EXISTS (SELECT 1 FROM episteme.onto_term o
                                    WHERE o.system = t.system AND o.element_id = t.element_id
                                      AND o.is_obsolete)
                 ORDER BY t.system, t.element_id, t.text COLLATE "C") e;
        IF 'mesh' = ANY (v_sys) THEN
            SELECT v_rows || coalesce(pg_catalog.array_agg(ROW('term', m.descriptor_ui, 'mesh',
                       nm.term, m.term, 'exact', NULL, m.mesh_release, m.source_file,
                       episteme_api_internal.onto_licence('mesh'), NULL)
                       ::episteme_api_internal.onto_row
                       ORDER BY m.descriptor_ui COLLATE "C"), '{}')
              INTO v_rows
              FROM (SELECT DISTINCT ON (t.descriptor_ui COLLATE "C")
                           t.descriptor_ui, t.term, t.mesh_release, t.source_file
                      FROM episteme.mesh_term t
                     WHERE t.term_norm = v_norm
                     ORDER BY t.descriptor_ui COLLATE "C", t.term COLLATE "C") m
              LEFT JOIN LATERAL (
                   SELECT d.term FROM episteme.mesh_term d
                    WHERE d.descriptor_ui = m.descriptor_ui AND d.term_kind = 'name'
                    ORDER BY d.term COLLATE "C"
                    LIMIT 1) nm ON true;
        END IF;
        -- Keep the order mesh, mondo, hpo, go, reactome across both sources.
        SELECT coalesce(pg_catalog.array_agg(x ORDER BY pg_catalog.array_position(c_all, x.system),
                                              x.element_id COLLATE "C"), '{}')
          INTO v_rows
          FROM pg_catalog.unnest(v_rows) AS x;
        v_n_exact := pg_catalog.cardinality(v_rows);
        -- Ambiguity is inside one vocabulary: the same text on two elements of one system.
        -- The same label in two systems (MeSH and MONDO) is a normal cross-mapping.
        v_multi := EXISTS (SELECT 1 FROM pg_catalog.unnest(v_rows) AS x
                            GROUP BY x.system HAVING pg_catalog.count(*) > 1);
    END IF;

    -- Exact rows, at most the limit, then the note about several elements.
    FOR i IN 1 .. LEAST(v_n_exact, v_limit) LOOP
        RETURN NEXT v_rows[i];
    END LOOP;
    IF v_multi THEN
        r := NULL;
        r.kind := 'note';
        r.note := 'several elements match exactly: ' || v_norm;
        RETURN NEXT r;
    END IF;
    IF NOT v_vector OR v_n_exact >= v_limit THEN
        RETURN;
    END IF;

    -- Vector step: refusals first (one note; the exact rows are already returned).
    r := NULL;
    r.kind := 'note';
    IF p_model_revision IS NULL THEN
        r.note := 'model revision is required with a vector';
        RETURN NEXT r;
        RETURN;
    END IF;
    IF public.vector_dims(p_vector) <> 768 THEN
        r.note := pg_catalog.format('vector must have 768 dimensions, got %s',
                                    public.vector_dims(p_vector));
        RETURN NEXT r;
        RETURN;
    END IF;
    IF v_sys && ARRAY['mondo', 'hpo', 'go', 'reactome'] THEN
        SELECT pg_catalog.min(v.model_revision), pg_catalog.max(v.model_revision)
          INTO v_rev_min, v_rev_max
          FROM episteme.onto_term_vec v
         WHERE v.system = ANY (v_sys);
        IF v_rev_min IS NOT NULL
           AND (v_rev_min <> v_rev_max OR v_rev_min <> p_model_revision) THEN
            r.note := pg_catalog.format(
                'model revision %s does not match the stored vectors of onto_term_vec (%s)',
                p_model_revision,
                CASE WHEN v_rev_min = v_rev_max THEN v_rev_min
                     ELSE v_rev_min || ', ' || v_rev_max END);
            RETURN NEXT r;
            RETURN;
        END IF;
    END IF;
    IF 'mesh' = ANY (v_sys) THEN
        SELECT pg_catalog.min(v.model_revision), pg_catalog.max(v.model_revision)
          INTO v_rev_min, v_rev_max
          FROM episteme.mesh_term_vec v;
        IF v_rev_min IS NOT NULL
           AND (v_rev_min <> v_rev_max OR v_rev_min <> p_model_revision) THEN
            r.note := pg_catalog.format(
                'model revision %s does not match the stored vectors of mesh_term_vec (%s)',
                p_model_revision,
                CASE WHEN v_rev_min = v_rev_max THEN v_rev_min
                     ELSE v_rev_min || ', ' || v_rev_max END);
            RETURN NEXT r;
            RETURN;
        END IF;
    END IF;

    -- Release guard, per system: vectors from another release than the terms are stale
    -- (an element may be gone from the terms). That system is not searched by vector; the
    -- other systems are. One note per skipped system.
    v_osys := '{}';
    FOREACH v_s IN ARRAY v_sys LOOP
        CONTINUE WHEN v_s = 'mesh';
        SELECT pg_catalog.min(v.release), pg_catalog.max(v.release) INTO v_vmin, v_vmax
          FROM episteme.onto_term_vec v WHERE v.system = v_s;
        CONTINUE WHEN v_vmin IS NULL;
        SELECT pg_catalog.min(t.release), pg_catalog.max(t.release) INTO v_tmin, v_tmax
          FROM episteme.onto_term t WHERE t.system = v_s;
        IF v_vmin <> v_vmax OR v_tmin IS DISTINCT FROM v_tmax
           OR v_tmin IS DISTINCT FROM v_vmin THEN
            r := NULL;
            r.kind := 'note';
            r.note := pg_catalog.format(
                'vectors of %s are from %s, terms are from %s; run the ontology embed', v_s,
                CASE WHEN v_vmin = v_vmax THEN v_vmin ELSE v_vmin || ', ' || v_vmax END,
                CASE WHEN v_tmin IS NULL THEN 'none'
                     WHEN v_tmin = v_tmax THEN v_tmin
                     ELSE v_tmin || ', ' || v_tmax END);
            RETURN NEXT r;
        ELSE
            v_osys := v_osys || v_s;
        END IF;
    END LOOP;
    IF 'mesh' = ANY (v_sys) THEN
        SELECT pg_catalog.min(v.mesh_release), pg_catalog.max(v.mesh_release)
          INTO v_vmin, v_vmax FROM episteme.mesh_term_vec v;
        IF v_vmin IS NOT NULL THEN
            SELECT pg_catalog.min(t.mesh_release), pg_catalog.max(t.mesh_release)
              INTO v_tmin, v_tmax FROM episteme.mesh_term t;
            IF v_vmin <> v_vmax OR v_tmin IS DISTINCT FROM v_tmax
               OR v_tmin IS DISTINCT FROM v_vmin THEN
                r := NULL;
                r.kind := 'note';
                r.note := pg_catalog.format(
                    'vocabulary vectors are from MeSH %s, terms are from MeSH %s; run mesh embed',
                    CASE WHEN v_vmin = v_vmax THEN v_vmin ELSE v_vmin || ', ' || v_vmax END,
                    CASE WHEN v_tmin IS NULL THEN 'none'
                         WHEN v_tmin = v_tmax THEN v_tmin
                         ELSE v_tmin || ', ' || v_tmax END);
                RETURN NEXT r;
            ELSE
                v_mesh := true;
            END IF;
        END IF;
    END IF;
    IF pg_catalog.cardinality(v_osys) = 0 AND NOT v_mesh THEN
        RETURN;
    END IF;

    -- ef_search is at most 1000 (pgvector). Iterative scan: the system filter is applied
    -- after the index scan, so a narrow system must not return nothing (set back below).
    v_old_ef := pg_catalog.current_setting('hnsw.ef_search', true);
    v_old_it := pg_catalog.current_setting('hnsw.iterative_scan', true);
    PERFORM pg_catalog.set_config('hnsw.ef_search',
        LEAST(1000, GREATEST(episteme_api_internal.limit_for('suggest_ef_search'),
                             4 * v_limit))::text, true);
    PERFORM pg_catalog.set_config('hnsw.iterative_scan', 'relaxed_order', true);
    RETURN QUERY
    SELECT u.* FROM (
    SELECT 'term'::text AS kind, b.element_id, b.system, b.label, b.text, 'vector'::text AS m,
           b.score, b.release, b.source_file,
           episteme_api_internal.onto_licence(b.system), NULL::text
      FROM (SELECT DISTINCT ON (h.system, h.element_id)
                   h.system, h.element_id, h.text, h.release, h.score, l.label, l.source_file
              FROM (SELECT v.system, v.element_id, v.text, v.release,
                           (-(v.embedding OPERATOR(public.<#>) p_vector))::real AS score
                      FROM episteme.onto_term_vec v
                     WHERE v.system = ANY (v_osys)
                     ORDER BY v.embedding OPERATOR(public.<#>) p_vector
                     LIMIT 4 * v_limit) h
              JOIN LATERAL (
                   SELECT t.label, t.source_file FROM episteme.onto_term t
                    WHERE t.system = h.system AND t.element_id = h.element_id
                      AND NOT t.is_obsolete
                    ORDER BY t.text COLLATE "C"
                    LIMIT 1) l ON true
             WHERE NOT EXISTS (SELECT 1 FROM episteme.onto_term o
                                WHERE o.system = h.system AND o.element_id = h.element_id
                                  AND o.is_obsolete)
               AND NOT EXISTS (SELECT 1 FROM pg_catalog.unnest(v_rows) AS x
                                WHERE x.system = h.system AND x.element_id = h.element_id)
             ORDER BY h.system, h.element_id, h.score DESC, h.text COLLATE "C"
           ) b
    UNION ALL
    SELECT 'term'::text, b.element_id, 'mesh'::text, nm.term, b.text, 'vector'::text,
           b.score, b.release, ms.source_file,
           episteme_api_internal.onto_licence('mesh'), NULL::text
      FROM (SELECT DISTINCT ON (h.descriptor_ui COLLATE "C")
                   h.descriptor_ui AS element_id, h.text, h.mesh_release AS release, h.score
              FROM (SELECT v.descriptor_ui, v.text, v.mesh_release,
                           (-(v.embedding OPERATOR(public.<#>) p_vector))::real AS score
                      FROM episteme.mesh_term_vec v
                     WHERE v_mesh
                     ORDER BY v.embedding OPERATOR(public.<#>) p_vector
                     LIMIT 4 * v_limit) h
             WHERE NOT EXISTS (SELECT 1 FROM pg_catalog.unnest(v_rows) AS x
                                WHERE x.system = 'mesh' AND x.element_id = h.descriptor_ui)
             ORDER BY h.descriptor_ui COLLATE "C", h.score DESC, h.text COLLATE "C") b
      JOIN LATERAL (
           SELECT t.term FROM episteme.mesh_term t
            WHERE t.descriptor_ui = b.element_id AND t.term_kind = 'name'
            ORDER BY t.term COLLATE "C"
            LIMIT 1) nm ON true
      JOIN LATERAL (
           SELECT t.source_file FROM episteme.mesh_term t
            WHERE t.descriptor_ui = b.element_id
            ORDER BY t.source_file COLLATE "C"
            LIMIT 1) ms ON true
    ) u(kind, element_id, system, label, matched_text, m, score, release, source_file,
        licence, note)
     ORDER BY u.score DESC, u.system COLLATE "C", u.element_id COLLATE "C"
     LIMIT v_limit - v_n_exact;
    IF v_old_ef IS NOT NULL THEN
        PERFORM pg_catalog.set_config('hnsw.ef_search', v_old_ef, true);
    END IF;
    PERFORM pg_catalog.set_config('hnsw.iterative_scan', coalesce(v_old_it, 'off'), true);
END
$$;

-- Public wrapper rule, ontology rows: the cap_terms rule (p_limit, default and maximum of
-- family 'terms'); the internal call asks for one row more, so a longer result gives the
-- note 'truncated: <kept> of more than <kept>'. Notes are never counted or dropped.
-- A p_limit of 0 or less returns no rows.
-- This removes a pre-release overload without p_limit (a new argument is a new overload).
DROP FUNCTION IF EXISTS episteme_api.find_terms(text, public.halfvec, text, text[]);

CREATE OR REPLACE FUNCTION episteme_api.find_terms(
    p_text text, p_vector public.halfvec(768), p_model_revision text, p_systems text[] DEFAULT NULL,
    p_limit int DEFAULT NULL)
RETURNS SETOF episteme_api_internal.onto_row
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    -- p_limit NULL: the family default; a larger p_limit is cut to the family maximum.
    v_limit int := LEAST(
        coalesce(p_limit, episteme_api_internal.limit_for('terms')),
        (SELECT rl.max_limit FROM episteme_api_internal.result_limit rl WHERE rl.family = 'terms'));
    v_kept  int := 0;
    v_more  boolean := false;
    r       episteme_api_internal.onto_row;
BEGIN
    IF v_limit <= 0 THEN
        RETURN;
    END IF;
    FOR r IN SELECT * FROM episteme_api_internal.find_terms(
                 p_text, p_vector, p_model_revision, p_systems, v_limit + 1)
    LOOP
        IF r.kind = 'term' THEN
            IF v_kept < v_limit THEN
                v_kept := v_kept + 1;
                RETURN NEXT r;
            ELSE
                v_more := true;
            END IF;
        ELSE
            RETURN NEXT r;
        END IF;
    END LOOP;
    IF v_more THEN
        r := NULL;
        r.kind := 'note';
        r.note := pg_catalog.format('truncated: %s of more than %s', v_kept, v_kept);
        RETURN NEXT r;
    END IF;
END
$$;

COMMIT;
