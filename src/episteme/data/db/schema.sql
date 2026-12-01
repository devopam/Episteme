-- =============================================================================
-- episteme storage core -- PostgreSQL DDL (partitioned data model per ADR-0002)
-- =============================================================================
--
-- Apply while connected to the target database (episteme or episteme_test) as
-- role `episteme_sys_admin`. Every object below is therefore owned by that role
-- automatically. This file contains NO `CREATE ROLE` / `CREATE DATABASE`
-- statements -- roles and databases are provisioned out of band.
--
-- Order of application:  extensions.sql  ->  schema.sql  ->  migrations/0001.
-- Consumed by scripts/data/db/init_database.sh (Task 5) and every `pg` test.
--
-- Partitioning summary (ADR-0002):
--   articles          LIST (source) -> RANGE (year)          hot narrow table
--   article_body      LIST (source)                          text, TOAST-compressed
--   article_cites     HASH (src_pmid)          8 buckets     citation graph edges
--   article_mesh      HASH (pmid)              8 buckets      MeSH graph edges
--   chunks            HASH (article_id)        8 buckets      Phase 1 RAG scaffold
--   _audit            RANGE (recorded_at)      monthly        append-only trail
--   id_map, _runs, _lineage                    unpartitioned  small / append-only
-- =============================================================================

CREATE SCHEMA IF NOT EXISTS episteme;


-- -----------------------------------------------------------------------------
-- episteme.articles -- narrow hot table, LIST (source) -> RANGE (year)
--   Columns mirror article_schema.ARTICLE_COLUMNS MINUS the text columns
--   (title, abstract, body_text, text_override, virtual text) which live in episteme.article_body.
--   No PRIMARY KEY: a unique constraint on a partitioned table must include
--   every partition-key column -> (id, source, year); the brief neither asks
--   for that nor for a unique index on id, so it is intentionally omitted.
-- -----------------------------------------------------------------------------
CREATE TABLE episteme.articles (
    id                 text,
    source             text NOT NULL,
    source_file        text,
    source_record_id   text,
    pmid               text,
    pmcid              text,
    doi                text,
    authors            text[],
    journal            text,
    year               int,
    mesh               text[],
    publication_types  text[],
    language           text,
    license            text,
    license_url        text,
    license_raw        text,
    subset             text,
    is_retracted       boolean,
    extract_status     text,
    extract_notes      text,
    retrieved_at       timestamptz,
    content_hash       text,
    pmc_version        text,
    is_manuscript      boolean,
    is_historical_ocr  boolean,
    pdf_url            text,
    container_id       text,   -- SP2: parent container (book) id for bookshelf part rows; also in migration 0002
    book_meta          jsonb   -- SP2: book-level metadata blob (see article_schema.BOOK_META_KEYS)
) PARTITION BY LIST (source);

-- pmc list-partition, sub-partitioned by publication year.
CREATE TABLE episteme.articles_pmc
    PARTITION OF episteme.articles
    FOR VALUES IN ('pmc')
    PARTITION BY RANGE (year);

-- Year ladder for `pmc`. year=0 is the unknown/sentinel bucket: finalize_row
-- leaves year NULL and the loader maps NULL -> 0 before insert.
CREATE TABLE episteme.articles_pmc_y0
    PARTITION OF episteme.articles_pmc FOR VALUES FROM (0) TO (1);
CREATE TABLE episteme.articles_pmc_pre1990
    PARTITION OF episteme.articles_pmc FOR VALUES FROM (1) TO (1990);
CREATE TABLE episteme.articles_pmc_1990_1995
    PARTITION OF episteme.articles_pmc FOR VALUES FROM (1990) TO (1995);
CREATE TABLE episteme.articles_pmc_1995_2000
    PARTITION OF episteme.articles_pmc FOR VALUES FROM (1995) TO (2000);
CREATE TABLE episteme.articles_pmc_2000_2005
    PARTITION OF episteme.articles_pmc FOR VALUES FROM (2000) TO (2005);
CREATE TABLE episteme.articles_pmc_2005_2010
    PARTITION OF episteme.articles_pmc FOR VALUES FROM (2005) TO (2010);
CREATE TABLE episteme.articles_pmc_2010_2015
    PARTITION OF episteme.articles_pmc FOR VALUES FROM (2010) TO (2015);
CREATE TABLE episteme.articles_pmc_2015_2020
    PARTITION OF episteme.articles_pmc FOR VALUES FROM (2015) TO (2020);
CREATE TABLE episteme.articles_pmc_2020_2025
    PARTITION OF episteme.articles_pmc FOR VALUES FROM (2020) TO (2025);
CREATE TABLE episteme.articles_pmc_2025_2030
    PARTITION OF episteme.articles_pmc FOR VALUES FROM (2025) TO (2030);
CREATE TABLE episteme.articles_pmc_future
    PARTITION OF episteme.articles_pmc FOR VALUES FROM (2030) TO (10000);

-- Catch-all for any source whose list-partition has not been created yet.
CREATE TABLE episteme.articles_default
    PARTITION OF episteme.articles DEFAULT;

-- Indexes (ADR-0002). On a partitioned parent these cascade to all partitions.
CREATE INDEX articles_pmid_idx   ON episteme.articles (pmid)  WHERE pmid  IS NOT NULL;
CREATE INDEX articles_pmcid_idx  ON episteme.articles (pmcid) WHERE pmcid IS NOT NULL;
CREATE INDEX articles_doi_idx    ON episteme.articles (doi)   WHERE doi   IS NOT NULL;
CREATE INDEX articles_retrieved_at_brin ON episteme.articles USING brin (retrieved_at);
CREATE INDEX articles_mesh_gin              ON episteme.articles USING gin (mesh);
CREATE INDEX articles_authors_gin           ON episteme.articles USING gin (authors);
CREATE INDEX articles_publication_types_gin ON episteme.articles USING gin (publication_types);


-- -----------------------------------------------------------------------------
-- episteme.article_body -- bulky text columns, LIST (source), TOAST-compressed.
--   Mirrors articles' LIST (source) split for partition-wise joins; no year
--   sub-partitioning (a single `pmc` partition is enough for the text table).
--   PRIMARY KEY is (article_id, source): a partitioned table's PK must contain
--   the partition key, so the brief's bare `article_id PRIMARY KEY` is widened
--   by the partition column.
-- -----------------------------------------------------------------------------
CREATE TABLE episteme.article_body (
    article_id  text NOT NULL,
    source      text NOT NULL,
    year        int,
    title       text,
    abstract    text,
    body_text   text,
    text_override text,
    -- text (migration 0014): text_override where set ('' means NULL), else the
    -- join of the non-blank parts (article_schema.TEXT_JOIN_SQL, verbatim). A
    -- virtual column has no storage: the duplicate of title + abstract + body is
    -- not stored.
    text        text GENERATED ALWAYS AS (CASE WHEN text_override = '' THEN NULL ELSE coalesce(text_override, nullif((CASE WHEN coalesce(btrim(title, E' \t\r\n'), '') = '' THEN '' ELSE title END || CASE WHEN coalesce(btrim(abstract, E' \t\r\n'), '') = '' THEN '' ELSE CASE WHEN coalesce(btrim(title, E' \t\r\n'), '') = '' THEN '' ELSE E'\n\n' END || abstract END || CASE WHEN coalesce(btrim(body_text, E' \t\r\n'), '') = '' THEN '' ELSE CASE WHEN coalesce(btrim(title, E' \t\r\n'), '') = '' AND coalesce(btrim(abstract, E' \t\r\n'), '') = '' THEN '' ELSE E'\n\n' END || body_text END), '')) END) VIRTUAL,
    PRIMARY KEY (article_id, source)
) PARTITION BY LIST (source);

-- ADR-0002 asks for zstd TOAST compression on body_text / text_override (the
-- stored text; the virtual text column has no storage). The PG19beta3
-- build here rejects `zstd` (SQLSTATE 22023, invalid compression method), so
-- fall back to lz4 and record the deviation. Compression set on the parent is
-- inherited by partitions created afterwards.
DO $$ BEGIN
    EXECUTE 'ALTER TABLE episteme.article_body ALTER COLUMN body_text SET COMPRESSION zstd';
    EXECUTE 'ALTER TABLE episteme.article_body ALTER COLUMN text_override SET COMPRESSION zstd';
    RAISE NOTICE 'article_body.body_text/text_override: zstd TOAST compression (ADR-0002)';
EXCEPTION WHEN invalid_parameter_value OR feature_not_supported THEN
    EXECUTE 'ALTER TABLE episteme.article_body ALTER COLUMN body_text SET COMPRESSION lz4';
    EXECUTE 'ALTER TABLE episteme.article_body ALTER COLUMN text_override SET COMPRESSION lz4';
    RAISE NOTICE 'zstd unavailable on this build - article_body.body_text/text_override fell back to lz4 (ADR-0002 specifies zstd)';
END $$;

CREATE TABLE episteme.article_body_pmc
    PARTITION OF episteme.article_body FOR VALUES IN ('pmc');
CREATE TABLE episteme.article_body_default
    PARTITION OF episteme.article_body DEFAULT;


-- -----------------------------------------------------------------------------
-- episteme.id_map -- cross-file identifier enrichment (not a text source).
-- -----------------------------------------------------------------------------
CREATE TABLE episteme.id_map (
    pmid          text,
    pmcid         text,
    doi           text,
    source_file   text,
    retrieved_at  timestamptz
);

CREATE UNIQUE INDEX id_map_ids_uq
    ON episteme.id_map (coalesce(pmid, ''), coalesce(pmcid, ''), coalesce(doi, ''));


-- -----------------------------------------------------------------------------
-- episteme.article_cites -- citation graph edges, HASH (src_pmid), 8 buckets.
-- -----------------------------------------------------------------------------
CREATE TABLE episteme.article_cites (
    src_pmid     text NOT NULL,
    dst_pmid     text NOT NULL,
    source_file  text
) PARTITION BY HASH (src_pmid);

CREATE TABLE episteme.article_cites_h0 PARTITION OF episteme.article_cites FOR VALUES WITH (MODULUS 8, REMAINDER 0);
CREATE TABLE episteme.article_cites_h1 PARTITION OF episteme.article_cites FOR VALUES WITH (MODULUS 8, REMAINDER 1);
CREATE TABLE episteme.article_cites_h2 PARTITION OF episteme.article_cites FOR VALUES WITH (MODULUS 8, REMAINDER 2);
CREATE TABLE episteme.article_cites_h3 PARTITION OF episteme.article_cites FOR VALUES WITH (MODULUS 8, REMAINDER 3);
CREATE TABLE episteme.article_cites_h4 PARTITION OF episteme.article_cites FOR VALUES WITH (MODULUS 8, REMAINDER 4);
CREATE TABLE episteme.article_cites_h5 PARTITION OF episteme.article_cites FOR VALUES WITH (MODULUS 8, REMAINDER 5);
CREATE TABLE episteme.article_cites_h6 PARTITION OF episteme.article_cites FOR VALUES WITH (MODULUS 8, REMAINDER 6);
CREATE TABLE episteme.article_cites_h7 PARTITION OF episteme.article_cites FOR VALUES WITH (MODULUS 8, REMAINDER 7);


-- -----------------------------------------------------------------------------
-- episteme.article_mesh -- MeSH graph edges, HASH (pmid), 8 buckets.
-- -----------------------------------------------------------------------------
CREATE TABLE episteme.article_mesh (
    pmid             text NOT NULL,
    descriptor_ui    text,
    descriptor_name  text,
    major_topic      boolean,
    qualifiers       text[],
    source_file      text
) PARTITION BY HASH (pmid);

CREATE TABLE episteme.article_mesh_h0 PARTITION OF episteme.article_mesh FOR VALUES WITH (MODULUS 8, REMAINDER 0);
CREATE TABLE episteme.article_mesh_h1 PARTITION OF episteme.article_mesh FOR VALUES WITH (MODULUS 8, REMAINDER 1);
CREATE TABLE episteme.article_mesh_h2 PARTITION OF episteme.article_mesh FOR VALUES WITH (MODULUS 8, REMAINDER 2);
CREATE TABLE episteme.article_mesh_h3 PARTITION OF episteme.article_mesh FOR VALUES WITH (MODULUS 8, REMAINDER 3);
CREATE TABLE episteme.article_mesh_h4 PARTITION OF episteme.article_mesh FOR VALUES WITH (MODULUS 8, REMAINDER 4);
CREATE TABLE episteme.article_mesh_h5 PARTITION OF episteme.article_mesh FOR VALUES WITH (MODULUS 8, REMAINDER 5);
CREATE TABLE episteme.article_mesh_h6 PARTITION OF episteme.article_mesh FOR VALUES WITH (MODULUS 8, REMAINDER 6);
CREATE TABLE episteme.article_mesh_h7 PARTITION OF episteme.article_mesh FOR VALUES WITH (MODULUS 8, REMAINDER 7);


-- -----------------------------------------------------------------------------
-- episteme.chunks -- Phase 1 RAG scaffold, HASH (article_id), 8 buckets.
--   embedding vector(768) + chunk_tsv tsvector are added by migrations/0001
--   once pgvector / pg_search are installed on the server.
-- -----------------------------------------------------------------------------
CREATE TABLE episteme.chunks (
    article_id  text NOT NULL,
    chunk_no    int  NOT NULL,
    chunk_text  text
) PARTITION BY HASH (article_id);

CREATE TABLE episteme.chunks_h0 PARTITION OF episteme.chunks FOR VALUES WITH (MODULUS 8, REMAINDER 0);
CREATE TABLE episteme.chunks_h1 PARTITION OF episteme.chunks FOR VALUES WITH (MODULUS 8, REMAINDER 1);
CREATE TABLE episteme.chunks_h2 PARTITION OF episteme.chunks FOR VALUES WITH (MODULUS 8, REMAINDER 2);
CREATE TABLE episteme.chunks_h3 PARTITION OF episteme.chunks FOR VALUES WITH (MODULUS 8, REMAINDER 3);
CREATE TABLE episteme.chunks_h4 PARTITION OF episteme.chunks FOR VALUES WITH (MODULUS 8, REMAINDER 4);
CREATE TABLE episteme.chunks_h5 PARTITION OF episteme.chunks FOR VALUES WITH (MODULUS 8, REMAINDER 5);
CREATE TABLE episteme.chunks_h6 PARTITION OF episteme.chunks FOR VALUES WITH (MODULUS 8, REMAINDER 6);
CREATE TABLE episteme.chunks_h7 PARTITION OF episteme.chunks FOR VALUES WITH (MODULUS 8, REMAINDER 7);


-- -----------------------------------------------------------------------------
-- episteme._runs -- one row per extraction run. Append-only, fillfactor 100.
-- -----------------------------------------------------------------------------
CREATE TABLE episteme._runs (
    run_id      text PRIMARY KEY,
    source      text,
    config      jsonb,
    totals      jsonb,
    started_at  timestamptz DEFAULT now()
) WITH (fillfactor = 100);


-- -----------------------------------------------------------------------------
-- episteme._lineage -- one row per load stage per source. Append-only, ff 100.
-- -----------------------------------------------------------------------------
CREATE TABLE episteme._lineage (
    source              text,
    source_file         text,
    run_id              text,
    input_content_hash  text,
    rows_inserted       int,
    rows_deleted        int,
    loaded_at           timestamptz DEFAULT now()
) WITH (fillfactor = 100);


-- -----------------------------------------------------------------------------
-- episteme._audit -- append-only hash-chained audit trail, RANGE (recorded_at)
--   with monthly partitions. episteme_app gets INSERT + SELECT only (grants
--   below). ADR-0002 names episteme.create_audit_partition() as the
--   partition-creation mechanism; that was never built as a plpgsql
--   function -- scripts/data/db/ensure_audit_partitions.sh is the actual
--   rotation/partition-creation script (run periodically by an operator or
--   external scheduler, see docs/11 section 8) -- the DEFAULT partition
--   below absorbs inserts for any month that hasn't had its partition
--   created yet (script never run, or run outside its rolling window).
--   The two static partition bounds below carry an explicit '+00' (UTC)
--   offset, not a bare date -- a bare date literal is parsed as midnight in
--   whatever TimeZone the session loading this file happens to have (this
--   dev server's own default is Asia/Calcutta, not UTC), which would give
--   these two partitions a different UTC instant than every later partition
--   ensure_audit_partitions.sh creates (that script pins PGTZ=UTC), leaving
--   a gap or an overlap right at the seam between them. Pinning both to an
--   explicit UTC offset here removes the loading session's TimeZone as a
--   variable entirely.
-- -----------------------------------------------------------------------------
CREATE TABLE episteme._audit (
    seq                 bigserial,
    recorded_at         timestamptz NOT NULL DEFAULT now(),
    actor               text NOT NULL,
    host                text,
    pid                 int,
    run_id              text,
    code_version        text,
    event_type          text NOT NULL,
    object              text,
    input_content_hash  text,
    rows_affected       int,
    old_value           jsonb,
    new_value           jsonb,
    reason              text,
    prev_hash           text NOT NULL,
    record_hash         text NOT NULL,
    PRIMARY KEY (seq, recorded_at)
) PARTITION BY RANGE (recorded_at);

CREATE TABLE episteme._audit_202609 PARTITION OF episteme._audit
    FOR VALUES FROM ('2026-09-01 00:00:00+00') TO ('2026-10-01 00:00:00+00');
CREATE TABLE episteme._audit_202610 PARTITION OF episteme._audit
    FOR VALUES FROM ('2026-10-01 00:00:00+00') TO ('2026-11-01 00:00:00+00');
CREATE TABLE episteme._audit_default PARTITION OF episteme._audit DEFAULT;


-- -----------------------------------------------------------------------------
-- Property graph (SQL/PGQ). CREATE PROPERTY GRAPH exists on this PG19beta3
-- build, but the brief's statement uses schema-qualified names in the
-- REFERENCES clauses, which the current grammar rejects (syntax error). Per
-- SP1-beta Task 3 resolution 3 the statement is kept verbatim and wrapped in a
-- guard; the NOTICE path is acceptable and Task 8 refines the graph. EXECUTE
-- defers parsing to run time so the syntax error is catchable here rather than
-- aborting the whole file.
-- -----------------------------------------------------------------------------
DO $$ BEGIN
    EXECUTE $graph$
    CREATE PROPERTY GRAPH episteme_graph
      VERTEX TABLES (episteme.articles KEY (id))
      EDGE TABLES (
        episteme.article_cites KEY (src_pmid, dst_pmid)
          SOURCE KEY (src_pmid) REFERENCES episteme.articles (pmid)
          DESTINATION KEY (dst_pmid) REFERENCES episteme.articles (pmid),
        episteme.article_mesh KEY (pmid, descriptor_ui)
          SOURCE KEY (pmid) REFERENCES episteme.articles (pmid)
          DESTINATION KEY (descriptor_ui) REFERENCES episteme.articles (pmid),  -- refine in SP1-beta task 8
        episteme.article_parts KEY (container_id, part_id)  -- SP2: book -> part edges (table in migration 0002)
          SOURCE KEY (container_id) REFERENCES episteme.articles (id)
          DESTINATION KEY (part_id) REFERENCES episteme.articles (id)
      )
    $graph$;
    RAISE NOTICE 'episteme_graph property graph created';
EXCEPTION WHEN syntax_error OR feature_not_supported THEN
    RAISE NOTICE 'SQL/PGQ unavailable - graph_builder uses the CTE path';
END $$;


-- -----------------------------------------------------------------------------
-- SQL lookup API (migration 0015): schemas, row types, settings tables, helpers.
-- Roles and grants for it live in the superuser grants file, not here.
-- -----------------------------------------------------------------------------
CREATE SCHEMA IF NOT EXISTS episteme_api;
CREATE SCHEMA IF NOT EXISTS episteme_api_internal;

-- Row types returned by the lookup functions (CREATE TYPE has no IF NOT EXISTS).
DO $$
BEGIN
    IF to_regtype('episteme_api_internal.claim_row') IS NULL THEN
        CREATE TYPE episteme_api_internal.claim_row AS (
            kind              text,
            claim_group       int,
            alt_rank          int,
            text              text,
            value             text,
            method            text,
            confidence        double precision,
            confidence_basis  text,
            source            text,
            release_id        text,
            source_file       text,
            record_key        text,
            jurisdiction      text,
            licence           text
        );
    END IF;
    IF to_regtype('episteme_api_internal.article_row') IS NULL THEN
        CREATE TYPE episteme_api_internal.article_row AS (
            kind        text,
            article_id  text,
            source      text,
            title       text,
            year        int,
            score       real,
            relation    text,
            release_id  text,
            licence     text,
            note        text,
            source_file text
        );
    END IF;
END
$$;

-- article_row had no source_file in the first 0015 draft; a database with that shape
-- gets the attribute (no table column uses this type, so ALTER is safe).
DO $$
BEGIN
    IF to_regtype('episteme_api_internal.article_row') IS NOT NULL
       AND NOT EXISTS (
           SELECT 1 FROM pg_attribute a
            WHERE a.attrelid = 'episteme_api_internal.article_row'::regclass
              AND a.attname = 'source_file' AND NOT a.attisdropped) THEN
        ALTER TYPE episteme_api_internal.article_row ADD ATTRIBUTE source_file text;
    END IF;
END
$$;

-- claim_row.confidence was `real` in the first 0015 draft; a database that has that
-- shape gets double precision (no table column uses this type, so ALTER is safe).
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_attribute a
         WHERE a.attrelid = 'episteme_api_internal.claim_row'::regclass
           AND a.attname = 'confidence' AND NOT a.attisdropped
           AND a.atttypid = 'real'::regtype) THEN
        ALTER TYPE episteme_api_internal.claim_row
            ALTER ATTRIBUTE confidence TYPE double precision;
    END IF;
END
$$;

-- Licence class of each lookup source (copy of config.LOOKUP_SOURCE_SUBSETS).
CREATE TABLE IF NOT EXISTS episteme_api_internal.source_subset (
    source  text PRIMARY KEY,
    subset  text NOT NULL CHECK (subset IN ('commercial', 'pending', 'open_metadata'))
);

-- Row caps of the public functions (copy of config.api_result_limits()).
CREATE TABLE IF NOT EXISTS episteme_api_internal.result_limit (
    family         text PRIMARY KEY,
    default_limit  int NOT NULL,
    max_limit      int NOT NULL,
    CHECK (0 < default_limit AND default_limit <= max_limit)
);

-- Name key used by every name match: NFKC, then lower case. NULL in, NULL out.
CREATE OR REPLACE FUNCTION episteme_api_internal.norm_name(p text)
RETURNS text
LANGUAGE sql IMMUTABLE PARALLEL SAFE
SET search_path = pg_catalog, pg_temp
AS $$ SELECT lower(normalize(p, NFKC)) $$;

-- Term key used to match question words to MeSH terms (0018): lower case, every
-- character that is not a letter or a digit becomes a space, runs of spaces collapse,
-- trimmed. Python twin: episteme.reference.term_norm.term_norm.
CREATE OR REPLACE FUNCTION episteme_api_internal.term_norm(p text)
RETURNS text
LANGUAGE sql IMMUTABLE PARALLEL SAFE
SET search_path = pg_catalog, pg_temp
AS $$ SELECT btrim(regexp_replace(regexp_replace(lower(p), '[^[:alnum:]]+', ' ', 'g'), ' +', ' ', 'g')) $$;

-- Licence class of a source, or 'unlisted'.
CREATE OR REPLACE FUNCTION episteme_api_internal.licence_for(p_source text)
RETURNS text
LANGUAGE sql STABLE
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT coalesce(
        (SELECT s.subset FROM episteme_api_internal.source_subset s WHERE s.source = p_source),
        'unlisted')
$$;

-- Row cap of a function family. An unknown family is an error: a missing cap must
-- not turn into "no cap".
CREATE OR REPLACE FUNCTION episteme_api_internal.limit_for(p_family text)
RETURNS int
LANGUAGE plpgsql STABLE
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v int;
BEGIN
    SELECT r.default_limit INTO v
      FROM episteme_api_internal.result_limit r
     WHERE r.family = p_family;
    IF v IS NULL THEN
        RAISE EXCEPTION 'no result limit for family %', p_family;
    END IF;
    RETURN v;
END
$$;

-- ---------------------------------------------------------------------------
-- Task 2: the public-wrapper caps, entity resolution and the substance family.
--
-- Row numbering of claim_row (every function): claim_group starts at 1, one group
-- per claim; alt_rank 0 is the claim, alt_rank > 0 its alternatives. note and
-- missing rows have NULL claim_group and alt_rank; a note's text is in `text`,
-- a missing source's name is in `source`.
--
-- Function bodies that read episteme tables are plpgsql: schema.sql runs before
-- migration 0010 creates those tables, and a LANGUAGE sql body is checked at
-- CREATE time.
-- ---------------------------------------------------------------------------

-- Public wrapper rule, claim rows. Keeps the first limit_for(p_family) claim rows
-- in array order and every note/missing row; when claim rows are cut, appends one
-- note row 'truncated: <kept> of <total>'. A public function calls it as
--   SELECT * FROM episteme_api_internal.cap_claims(
--       ARRAY(SELECT r FROM episteme_api_internal.<f>(<args>) AS r), '<family>')
-- p_precapped true: the caller already cut the rows (to limit + 1), so the total is
-- unknown and the note reads 'truncated: <kept> of more than <kept>'.
-- The first 0015 draft had no p_precapped; the old signature is dropped so that a
-- call with two arguments is not ambiguous.
DROP FUNCTION IF EXISTS episteme_api_internal.cap_claims(
    episteme_api_internal.claim_row[], text);
DROP FUNCTION IF EXISTS episteme_api_internal.cap_articles(
    episteme_api_internal.article_row[], text);
CREATE OR REPLACE FUNCTION episteme_api_internal.cap_claims(
    p_rows episteme_api_internal.claim_row[], p_family text, p_precapped boolean DEFAULT false)
RETURNS SETOF episteme_api_internal.claim_row
LANGUAGE plpgsql STABLE
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_limit int := episteme_api_internal.limit_for(p_family);
    v_total int := 0;
    v_kept  int := 0;
    r       episteme_api_internal.claim_row;
    v_note  episteme_api_internal.claim_row;
BEGIN
    FOR i IN 1 .. coalesce(array_length(p_rows, 1), 0) LOOP
        r := p_rows[i];
        IF r.kind = 'claim' THEN
            v_total := v_total + 1;
            IF v_kept < v_limit THEN
                v_kept := v_kept + 1;
                RETURN NEXT r;
            END IF;
        ELSE
            RETURN NEXT r;
        END IF;
    END LOOP;
    IF v_total > v_kept THEN
        v_note.kind := 'note';
        v_note.text := CASE WHEN p_precapped
                            THEN format('truncated: %s of more than %s', v_kept, v_kept)
                            ELSE format('truncated: %s of %s', v_kept, v_total) END;
        RETURN NEXT v_note;
    END IF;
END
$$;

-- Public wrapper rule, article rows: the same rule for kind 'article'; the
-- truncation note is in the `note` column.
CREATE OR REPLACE FUNCTION episteme_api_internal.cap_articles(
    p_rows episteme_api_internal.article_row[], p_family text,
    p_precapped boolean DEFAULT false)
RETURNS SETOF episteme_api_internal.article_row
LANGUAGE plpgsql STABLE
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_limit int := episteme_api_internal.limit_for(p_family);
    v_total int := 0;
    v_kept  int := 0;
    r       episteme_api_internal.article_row;
    v_note  episteme_api_internal.article_row;
BEGIN
    FOR i IN 1 .. coalesce(array_length(p_rows, 1), 0) LOOP
        r := p_rows[i];
        IF r.kind = 'article' THEN
            v_total := v_total + 1;
            IF v_kept < v_limit THEN
                v_kept := v_kept + 1;
                RETURN NEXT r;
            END IF;
        ELSE
            RETURN NEXT r;
        END IF;
    END LOOP;
    IF v_total > v_kept THEN
        v_note.kind := 'note';
        v_note.note := CASE WHEN p_precapped
                            THEN format('truncated: %s of more than %s', v_kept, v_kept)
                            ELSE format('truncated: %s of %s', v_kept, v_total) END;
        RETURN NEXT v_note;
    END IF;
END
$$;

-- The is_latest release of the substance dataset 'fda_substance'
-- (load_substance.DATASET), or NULL (also when reg_release does not exist). The
-- release_id of every substance row (resolve_entity, substance_family).
CREATE OR REPLACE FUNCTION episteme_api_internal.substance_release()
RETURNS text
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v text;
BEGIN
    IF to_regclass('episteme.reg_release') IS NULL THEN
        RETURN NULL;
    END IF;
    SELECT rr.release_id INTO v
      FROM episteme.reg_release rr
     WHERE rr.dataset = 'fda_substance' AND rr.is_latest;
    RETURN v;
END
$$;

-- Entity resolution: a drug name or a UNII to substances (SQL form of the former
-- resolve.py query). The input is trimmed; the UNII form is its upper case, the name
-- key is norm_name with inner white space collapsed (load_substance.resolve_key).
-- A substance matches by its own UNII or a substance_xref row, as UNION arms:
--   * substance.unii = UNII form          (when p_id_type is NULL or 'unii')
--   * xref 'unii' = UNII form             (when p_id_type is NULL)
--   * xref 'name' = name key              (when p_id_type is NULL)
--   * xref p_id_type = UNII form or key   (when p_id_type is given)
-- Order: moieties (moiety_key NULL or own key) first, then the lowest key. The first
-- row is the claim (alt_rank 0), the others its alternatives. One match: 'fetched',
-- confidence 1. n matches: 'mapped', confidence 1/n. No match, empty input or no
-- substance tables: one 'missing' row for source 'substance', never an error.
-- release_id: the is_latest reg_release row of dataset 'fda_substance'
-- (load_substance.DATASET), NULL when there is none.
CREATE OR REPLACE FUNCTION episteme_api_internal.resolve_entity(
    p_text text, p_id_type text DEFAULT NULL)
RETURNS SETOF episteme_api_internal.claim_row
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_raw     text := regexp_replace(coalesce(p_text, ''), '^\s+|\s+$', '', 'g');
    v_key     text;
    v_unii    text;
    v_release text := episteme_api_internal.substance_release();
    v_licence text := episteme_api_internal.licence_for('substance');
    v_missing episteme_api_internal.claim_row;
BEGIN
    v_key := btrim(regexp_replace(episteme_api_internal.norm_name(v_raw), '\s+', ' ', 'g'));
    v_unii := upper(v_raw);
    v_missing.kind := 'missing';
    v_missing.source := 'substance';
    v_missing.licence := v_licence;
    IF v_raw = '' OR v_key = ''
       OR to_regclass('episteme.substance') IS NULL
       OR to_regclass('episteme.substance_xref') IS NULL THEN
        RETURN NEXT v_missing;
        RETURN;
    END IF;
    v_release := episteme_api_internal.substance_release();
    RETURN QUERY
    WITH matched AS (
        SELECT s.substance_key FROM episteme.substance s
         WHERE s.unii = v_unii AND (p_id_type IS NULL OR p_id_type = 'unii')
        UNION
        SELECT x.substance_key FROM episteme.substance_xref x
         WHERE p_id_type IS NULL AND x.id_type = 'unii' AND x.id_value = v_unii
        UNION
        SELECT x.substance_key FROM episteme.substance_xref x
         WHERE p_id_type IS NULL AND x.id_type = 'name' AND x.id_value = v_key
        UNION
        SELECT x.substance_key FROM episteme.substance_xref x
         WHERE x.id_type = p_id_type AND x.id_value IN (v_unii, v_key)
    ), ranked AS (
        SELECT s.substance_key AS skey,
               nullif(s.unii, '') AS unii,
               nullif(s.preferred_name, '') AS pname,
               (row_number() OVER (
                    ORDER BY (s.moiety_key IS NULL OR s.moiety_key = s.substance_key) DESC,
                             s.substance_key) - 1)::int AS rk,
               (count(*) OVER ())::int AS n
          FROM episteme.substance s
          JOIN matched m ON m.substance_key = s.substance_key
    )
    SELECT 'claim'::text,
           1,
           k.rk,
           coalesce(k.pname, k.unii, k.skey::text),
           k.skey::text,
           CASE WHEN k.n = 1 THEN 'fetched' ELSE 'mapped' END,
           1.0::double precision / k.n,
           CASE WHEN k.n = 1 THEN 'exact UNII or normalised name match'
                ELSE k.n || ' substances share this name' END,
           'substance'::text,
           v_release,
           NULL::text,
           CASE WHEN k.unii IS NOT NULL THEN 'unii:' || k.unii END,
           NULL::text,
           v_licence
      FROM ranked k
     ORDER BY k.rk;
    IF NOT FOUND THEN
        RETURN NEXT v_missing;
    END IF;
END
$$;

-- The moiety family of a substance (SQL form of _scope.substance_scope): the moiety
-- M = COALESCE(moiety_key, substance_key) of the input, and every substance whose own
-- COALESCE(moiety_key, substance_key) is M. moiety_key is M on every row. Provenance
-- per row: source 'substance', the substance release, licence_for('substance'). No
-- rows when the substance or the substance table does not exist.
-- The first 0015 draft returned no provenance columns; a return type cannot change
-- in place, so an old shape is dropped (both functions) before the CREATE.
DO $$
BEGIN
    IF to_regprocedure('episteme_api_internal.substance_family(bigint)') IS NOT NULL
       AND pg_get_function_result(
               to_regprocedure('episteme_api_internal.substance_family(bigint)'))
           NOT LIKE '%licence text%' THEN
        DROP FUNCTION IF EXISTS episteme_api.substance_family(bigint);
        DROP FUNCTION episteme_api_internal.substance_family(bigint);
    END IF;
END
$$;

CREATE OR REPLACE FUNCTION episteme_api_internal.substance_family(p_substance_key bigint)
RETURNS TABLE (substance_key bigint, moiety_key bigint, unii text, preferred_name text,
               source text, release_id text, licence text)
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
#variable_conflict use_column
DECLARE
    v_m       bigint;
    v_release text := episteme_api_internal.substance_release();
    v_licence text := episteme_api_internal.licence_for('substance');
BEGIN
    IF to_regclass('episteme.substance') IS NULL THEN
        RETURN;
    END IF;
    SELECT coalesce(s.moiety_key, s.substance_key) INTO v_m
      FROM episteme.substance s
     WHERE s.substance_key = p_substance_key;
    IF v_m IS NULL THEN
        RETURN;
    END IF;
    -- Written so that substance_moiety_key_idx and the primary key serve it.
    RETURN QUERY
    SELECT s.substance_key, v_m, s.unii, s.preferred_name,
           'substance'::text, v_release, v_licence
      FROM episteme.substance s
     WHERE s.moiety_key = v_m OR (s.moiety_key IS NULL AND s.substance_key = v_m)
     ORDER BY s.substance_key;
END
$$;

-- Public, capped functions (family 'resolve').
CREATE OR REPLACE FUNCTION episteme_api.resolve_entity(p_text text, p_id_type text DEFAULT NULL)
RETURNS SETOF episteme_api_internal.claim_row
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT * FROM episteme_api_internal.cap_claims(
        ARRAY(SELECT r FROM episteme_api_internal.resolve_entity(p_text, p_id_type) AS r),
        'resolve')
$$;

-- A family is one moiety and its salts and esters: small, so no cap.
CREATE OR REPLACE FUNCTION episteme_api.substance_family(p_substance_key bigint)
RETURNS TABLE (substance_key bigint, moiety_key bigint, unii text, preferred_name text,
               source text, release_id text, licence text)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT f.substance_key, f.moiety_key, f.unii, f.preferred_name,
           f.source, f.release_id, f.licence
      FROM episteme_api_internal.substance_family(p_substance_key) AS f
$$;

-- ---------------------------------------------------------------------------
-- Task 3: approval_status and safety_actions (SQL form of the former
-- lookups._reg_lookup, _reg_claim and _get). Family 'regulatory'.
-- ---------------------------------------------------------------------------

-- A note row (the note in `text`) and a missing row (the source in `source`, with
-- its licence). claim_group and alt_rank stay NULL.
CREATE OR REPLACE FUNCTION episteme_api_internal.note_row(p_text text)
RETURNS episteme_api_internal.claim_row
LANGUAGE sql STABLE
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT ROW('note', NULL, NULL, p_text, NULL, NULL, NULL, NULL, NULL, NULL, NULL,
               NULL, NULL, NULL)::episteme_api_internal.claim_row
$$;

CREATE OR REPLACE FUNCTION episteme_api_internal.missing_row(p_source text)
RETURNS episteme_api_internal.claim_row
LANGUAGE sql STABLE
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT ROW('missing', NULL, NULL, NULL, NULL, NULL, NULL, NULL, p_source, NULL, NULL,
               NULL, NULL, episteme_api_internal.licence_for(p_source))
           ::episteme_api_internal.claim_row
$$;

-- Scalar values at a dotted path of a jsonb document (the former lookups._get).
-- At each step one level of array is walked and only objects are read; a missing
-- key and a JSON null are skipped. The values found are flattened one level. A
-- string is its text; a JSON null inside a final array is 'None' and a boolean is
-- 'True' or 'False' (as Python str()); any other value is its jsonb text. Each
-- value is stripped of outer white space; empty values and repeats are dropped,
-- first-seen order kept. Never NULL.
CREATE OR REPLACE FUNCTION episteme_api_internal.json_values(p_doc jsonb, p_path text)
RETURNS text[]
LANGUAGE plpgsql IMMUTABLE PARALLEL SAFE
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_vals jsonb[] := ARRAY[p_doc];
    v_next jsonb[];
    v_part text;
    v_val  jsonb;
    v_item jsonb;
    v_s    text;
    v_out  text[] := '{}';
BEGIN
    IF p_doc IS NULL OR p_path IS NULL THEN
        RETURN v_out;
    END IF;
    FOREACH v_part IN ARRAY string_to_array(p_path, '.') LOOP
        v_next := '{}';
        FOREACH v_val IN ARRAY v_vals LOOP
            FOR v_item IN
                SELECT e FROM jsonb_array_elements(
                    CASE WHEN jsonb_typeof(v_val) = 'array' THEN v_val
                         ELSE jsonb_build_array(v_val) END) AS e
            LOOP
                IF jsonb_typeof(v_item) = 'object'
                   AND (v_item -> v_part) IS NOT NULL
                   AND jsonb_typeof(v_item -> v_part) <> 'null' THEN
                    v_next := array_append(v_next, v_item -> v_part);
                END IF;
            END LOOP;
        END LOOP;
        v_vals := v_next;
    END LOOP;
    FOREACH v_val IN ARRAY v_vals LOOP
        FOR v_item IN
            SELECT e FROM jsonb_array_elements(
                CASE WHEN jsonb_typeof(v_val) = 'array' THEN v_val
                     ELSE jsonb_build_array(v_val) END) AS e
        LOOP
            v_s := CASE jsonb_typeof(v_item)
                       WHEN 'string' THEN v_item #>> '{}'
                       WHEN 'null' THEN 'None'
                       WHEN 'boolean' THEN CASE WHEN v_item = 'true'::jsonb
                                                THEN 'True' ELSE 'False' END
                       ELSE v_item::text
                   END;
            v_s := regexp_replace(v_s, '^\s+|\s+$', '', 'g');
            IF v_s <> '' AND NOT (v_s = ANY (v_out)) THEN
                v_out := array_append(v_out, v_s);
            END IF;
        END LOOP;
    END LOOP;
    RETURN v_out;
END
$$;

-- Payload fields of a reg_record claim, per dataset (the former lookups
-- _STATUS_FIELDS, _DETAIL_FIELDS and _NO_STATUS_FIELD). The first status field with
-- a value gives the claim value. status_note: whether a claim with no status value
-- adds '<dataset>: status field not found' (an Article 57 entry is itself the fact,
-- so it has no status field). Article 57 names are checked in
-- parsers.ARTICLE57_COLUMNS. The EMA keys were checked against the loaded 2026-11
-- releases (2026-11-10); the FDA keys are not checked against a downloaded file.
-- The arrays are never NULL.
CREATE OR REPLACE FUNCTION episteme_api_internal.reg_fields(
    p_dataset text,
    OUT status_fields text[], OUT detail_fields text[], OUT status_note boolean)
LANGUAGE sql IMMUTABLE PARALLEL SAFE
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT coalesce(v.s, '{}'::text[]), coalesce(v.d, '{}'::text[]),
           p_dataset IS DISTINCT FROM 'ema_article57'
      FROM (SELECT 1) AS one
      LEFT JOIN (VALUES
          ('fda_drugsfda', ARRAY['products.marketing_status'],
                           ARRAY['sponsor_name', 'products.brand_name']),
          ('ema_medicines', ARRAY['medicine_status'],
                            ARRAY['name_of_medicine',
                                  'marketing_authorisation_developer_applicant_holder']),
          ('ema_article57', '{}'::text[],
                            ARRAY['product_name', 'product_authorisation_country',
                                  'marketing_authorisation_holder']),
          ('ema_outside_eu', ARRAY['ema_opinion_status'], ARRAY['name_of_medicine']),
          ('fda_enforcement', ARRAY['classification', 'status'],
                              ARRAY['recall_number', 'reason_for_recall']),
          ('ema_referrals', ARRAY['current_status'],
                            ARRAY['referral_name', 'reference_number']),
          ('ema_dhpc', ARRAY['dhpc_type', 'regulatory_outcome'],
                       ARRAY['name_of_medicine', 'dhpc_type']),
          ('ema_psusa', ARRAY['regulatory_outcome'], ARRAY['procedure_number'])
      ) AS v(ds, s, d) ON v.ds = p_dataset
$$;

-- reg_record claims of a substance's moiety family, one dataset after the other in
-- p_datasets order (the former lookups._reg_lookup).
--   * No substance tables, or an unknown substance: the note 'substance <key> not
--     found' and every dataset as a 'missing' row.
--   * A dataset is a 'missing' row when reg_record or reg_release does not exist or
--     the dataset has no is_latest release (no fallback to an older release).
--   * Names: the family's preferred names (norm_name, inner white space collapsed,
--     as reg_record.substance_names) and the family's 'name' xref rows. With no name,
--     no claims and the note 'substance <key> has no name to match' (last row).
--   * Claims: the records of the latest release whose substance_names overlap the
--     names, ordered by event_date DESC NULLS LAST, record_key. With p_interval, only
--     event_date BETWEEN p_from AND p_to, after the note '<dataset>: <n> records with
--     no date not checked' (n > 0).
--   * A dataset with a claim that has no status value adds the note '<dataset>:
--     status field not found' after its claims (see reg_fields).
-- Dataset and release are SQL literals in the reg_record queries, so that the plan
-- prunes to one leaf partition (migration 0010).
CREATE OR REPLACE FUNCTION episteme_api_internal.reg_lookup(
    p_datasets text[], p_substance_key bigint, p_interval boolean,
    p_from date, p_to date)
RETURNS SETOF episteme_api_internal.claim_row
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_ds        text;
    v_release   text;
    v_names     text[];
    v_keys      bigint[];
    v_has_reg   boolean;
    v_undated   bigint;
    v_sfields   text[];
    v_dfields   text[];
    v_snote     boolean;
    v_no_status boolean;
    v_group     int := 0;
    v_field     text;
    v_vals      text[];
    v_status    text[];
    v_parts     text[];
    v_where     text;
    v_rec       record;
    v_row       episteme_api_internal.claim_row;
BEGIN
    IF to_regclass('episteme.substance') IS NOT NULL
       AND to_regclass('episteme.substance_xref') IS NOT NULL THEN
        SELECT array_agg(f.substance_key ORDER BY f.substance_key) INTO v_keys
          FROM episteme_api_internal.substance_family(p_substance_key) AS f;
    END IF;
    IF v_keys IS NULL THEN
        RETURN NEXT episteme_api_internal.note_row(
            format('substance %s not found', p_substance_key));
        FOREACH v_ds IN ARRAY p_datasets LOOP
            RETURN NEXT episteme_api_internal.missing_row(v_ds);
        END LOOP;
        RETURN;
    END IF;
    SELECT coalesce(array_agg(DISTINCT n.nm), '{}'::text[]) INTO v_names
      FROM (SELECT btrim(regexp_replace(episteme_api_internal.norm_name(f.preferred_name),
                                        '\s+', ' ', 'g')) AS nm
              FROM episteme_api_internal.substance_family(p_substance_key) AS f
            UNION ALL
            SELECT x.id_value
              FROM episteme.substance_xref x
             WHERE x.substance_key = ANY (v_keys) AND x.id_type = 'name') AS n
     WHERE n.nm IS NOT NULL AND n.nm <> '';
    v_has_reg := to_regclass('episteme.reg_record') IS NOT NULL
                 AND to_regclass('episteme.reg_release') IS NOT NULL;
    FOREACH v_ds IN ARRAY p_datasets LOOP
        v_release := NULL;
        IF v_has_reg THEN
            SELECT rr.release_id INTO v_release
              FROM episteme.reg_release rr
             WHERE rr.dataset = v_ds AND rr.is_latest;
        END IF;
        IF v_release IS NULL THEN
            RETURN NEXT episteme_api_internal.missing_row(v_ds);
            CONTINUE;
        END IF;
        IF cardinality(v_names) = 0 THEN
            CONTINUE;
        END IF;
        v_where := format(
            'rr.dataset = %L AND rr.release_id = %L AND rr.substance_names && $1',
            v_ds, v_release);
        IF p_interval THEN
            EXECUTE 'SELECT count(*) FROM episteme.reg_record rr WHERE ' || v_where
                    || ' AND rr.event_date IS NULL'
               INTO v_undated USING v_names;
            IF v_undated > 0 THEN
                RETURN NEXT episteme_api_internal.note_row(
                    format('%s: %s records with no date not checked', v_ds, v_undated));
            END IF;
            v_where := v_where || ' AND rr.event_date BETWEEN $2 AND $3';
        END IF;
        SELECT f.status_fields, f.detail_fields, f.status_note
          INTO v_sfields, v_dfields, v_snote
          FROM episteme_api_internal.reg_fields(v_ds) AS f;
        v_no_status := false;
        FOR v_rec IN EXECUTE
            'SELECT rr.record_key, rr.jurisdiction, rr.event_date, rr.payload, rr.source_file '
            || 'FROM episteme.reg_record rr WHERE ' || v_where
            || ' ORDER BY rr.event_date DESC NULLS LAST, rr.record_key'
            USING v_names, p_from, p_to
        LOOP
            v_status := '{}';
            FOREACH v_field IN ARRAY v_sfields LOOP
                v_vals := episteme_api_internal.json_values(v_rec.payload, v_field);
                IF cardinality(v_vals) > 0 THEN
                    v_status := v_vals;
                    EXIT;
                END IF;
            END LOOP;
            v_parts := ARRAY[v_ds || ' ' || v_rec.record_key];
            FOREACH v_field IN ARRAY v_dfields LOOP
                v_vals := episteme_api_internal.json_values(v_rec.payload, v_field);
                IF cardinality(v_vals) > 0 THEN
                    v_parts := array_append(v_parts, split_part(v_field, '.', -1) || ': '
                                                     || array_to_string(v_vals, '; '));
                END IF;
            END LOOP;
            IF cardinality(v_status) > 0 THEN
                v_parts := array_append(v_parts, 'status: ' || array_to_string(v_status, '; '));
            ELSE
                v_no_status := true;
            END IF;
            IF v_rec.event_date IS NOT NULL THEN
                v_parts := array_append(v_parts,
                                        'date: ' || to_char(v_rec.event_date, 'YYYY-MM-DD'));
            END IF;
            IF coalesce(v_rec.jurisdiction, '') <> '' THEN
                v_parts := array_append(v_parts, 'jurisdiction: ' || v_rec.jurisdiction);
            END IF;
            v_group := v_group + 1;
            v_row := ROW('claim', v_group, 0,
                         array_to_string(v_parts, ', '),
                         CASE WHEN cardinality(v_status) > 0
                              THEN array_to_string(v_status, '; ') END,
                         'fetched', 1.0::double precision,
                         'exact normalised substance name in the latest release',
                         v_ds, v_release, v_rec.source_file, v_rec.record_key,
                         v_rec.jurisdiction, episteme_api_internal.licence_for(v_ds));
            RETURN NEXT v_row;
        END LOOP;
        IF v_snote AND v_no_status THEN
            RETURN NEXT episteme_api_internal.note_row(
                format('%s: status field not found', v_ds));
        END IF;
    END LOOP;
    IF cardinality(v_names) = 0 THEN
        RETURN NEXT episteme_api_internal.note_row(
            format('substance %s has no name to match', p_substance_key));
    END IF;
END
$$;

-- Marketing records per jurisdiction: Drugs@FDA, EMA medicines, Article 57 and EMA
-- opinions outside the EU (lookups.APPROVAL_DATASETS), latest release of each.
CREATE OR REPLACE FUNCTION episteme_api_internal.approval_status(p_substance_key bigint)
RETURNS SETOF episteme_api_internal.claim_row
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT * FROM episteme_api_internal.reg_lookup(
        ARRAY['fda_drugsfda', 'ema_medicines', 'ema_article57', 'ema_outside_eu'],
        p_substance_key, false, NULL::date, NULL::date)
$$;

-- FDA recalls, EMA referrals, DHPCs and PSUSA outcomes (lookups.SAFETY_DATASETS)
-- whose event_date is in [p_from, p_to]; records with no date are counted in a note.
CREATE OR REPLACE FUNCTION episteme_api_internal.safety_actions(
    p_substance_key bigint, p_from date, p_to date)
RETURNS SETOF episteme_api_internal.claim_row
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT * FROM episteme_api_internal.reg_lookup(
        ARRAY['fda_enforcement', 'ema_referrals', 'ema_dhpc', 'ema_psusa'],
        p_substance_key, true, p_from, p_to)
$$;

-- Public, capped functions (family 'regulatory').
CREATE OR REPLACE FUNCTION episteme_api.approval_status(p_substance_key bigint)
RETURNS SETOF episteme_api_internal.claim_row
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT * FROM episteme_api_internal.cap_claims(
        ARRAY(SELECT r FROM episteme_api_internal.approval_status(p_substance_key) AS r),
        'regulatory')
$$;

CREATE OR REPLACE FUNCTION episteme_api.safety_actions(
    p_substance_key bigint, p_from date, p_to date)
RETURNS SETOF episteme_api_internal.claim_row
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT * FROM episteme_api_internal.cap_claims(
        ARRAY(SELECT r FROM episteme_api_internal.safety_actions(p_substance_key, p_from, p_to)
              AS r),
        'regulatory')
$$;

-- ---------------------------------------------------------------------------
-- Task 4: current_label, label_section_text (family 'label') and trials (family
-- 'trials'). SQL form of the former lookups.current_label and lookups.trials.
-- ---------------------------------------------------------------------------

-- The label source of an article id: 'dailymed' or 'ema_epar' by the id prefix
-- (extract_dailymed and extract_epar write '<source>:<id>'), NULL for another id.
CREATE OR REPLACE FUNCTION episteme_api_internal.label_source(p_article_id text)
RETURNS text
LANGUAGE sql IMMUTABLE PARALLEL SAFE
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT CASE WHEN starts_with(p_article_id, 'dailymed:') THEN 'dailymed'
                WHEN starts_with(p_article_id, 'ema_epar:') THEN 'ema_epar' END
$$;

-- The sections of the current labels (DailyMed and the EU labels of ema_epar) whose
-- label_substance.unii is the UNII of a member of the substance's moiety family.
--   * No substance tables, or an unknown substance: the note 'substance <key> not
--     found' and a 'missing' row for 'dailymed'.
--   * label_section, label_substance or articles does not exist, or label_section
--     holds no row: a 'missing' row for 'dailymed'.
--   * Claims: one per section, ordered by article_id, start_offset, loinc_code. The
--     value is the section title. The source is the article-id prefix (label_source;
--     'dailymed' for another id). release_id: the SPL version (book_meta 'version')
--     for DailyMed, the document's last update date (book_meta 'last_updated_date')
--     for ema_epar. record_key '<article_id>#<loinc_code>', plus '#<ordinal>' when the
--     section has an ordinal (ema_epar: one row per section per product).
--   * Every answer except the unknown substance ends with the note 'change history
--     not determinable': the extract keeps only the newest version of each label.
CREATE OR REPLACE FUNCTION episteme_api_internal.current_label(p_substance_key bigint)
RETURNS SETOF episteme_api_internal.claim_row
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_members bigint := 0;
    v_uniis   text[];
    v_ready   boolean;
BEGIN
    IF to_regclass('episteme.substance') IS NOT NULL
       AND to_regclass('episteme.substance_xref') IS NOT NULL THEN
        SELECT count(*), array_agg(f.unii ORDER BY f.substance_key)
                         FILTER (WHERE coalesce(f.unii, '') <> '')
          INTO v_members, v_uniis
          FROM episteme_api_internal.substance_family(p_substance_key) AS f;
    END IF;
    IF v_members = 0 THEN
        RETURN NEXT episteme_api_internal.note_row(
            format('substance %s not found', p_substance_key));
        RETURN NEXT episteme_api_internal.missing_row('dailymed');
        RETURN;
    END IF;
    v_ready := to_regclass('episteme.label_section') IS NOT NULL
               AND to_regclass('episteme.label_substance') IS NOT NULL
               AND to_regclass('episteme.articles') IS NOT NULL;
    IF v_ready THEN
        v_ready := EXISTS (SELECT 1 FROM episteme.label_section);
    END IF;
    IF NOT v_ready THEN
        RETURN NEXT episteme_api_internal.missing_row('dailymed');
    ELSIF coalesce(cardinality(v_uniis), 0) > 0 THEN
        RETURN QUERY
        WITH l AS (
            SELECT DISTINCT ls.article_id
              FROM episteme.label_substance ls
             WHERE ls.unii = ANY (v_uniis)
        ), s AS (
            SELECT sec.article_id, sec.loinc_code, sec.title, sec.start_offset,
                   sec.ordinal,
                   coalesce(episteme_api_internal.label_source(sec.article_id),
                            'dailymed') AS src,
                   coalesce(ad.book_meta, ae.book_meta) AS meta,
                   nullif(coalesce(ad.year, ae.year), 0) AS yr,
                   coalesce(ad.source_file, ae.source_file) AS sf
              FROM l
              JOIN episteme.label_section sec ON sec.article_id = l.article_id
              LEFT JOIN episteme.articles ad
                     ON ad.source = 'dailymed' AND ad.id = l.article_id
              LEFT JOIN episteme.articles ae
                     ON ae.source = 'ema_epar' AND ae.id = l.article_id
        ), k AS (
            SELECT s.*,
                   CASE WHEN s.src = 'ema_epar' THEN s.meta ->> 'last_updated_date'
                        ELSE s.meta ->> 'version' END AS rel,
                   (row_number() OVER (
                        ORDER BY s.article_id, s.start_offset, s.loinc_code,
                                 s.ordinal, s.title))::int AS grp
              FROM s
        )
        SELECT 'claim'::text,
               k.grp,
               0,
               k.article_id || ' section ' || k.loinc_code || ' '
                   || coalesce(nullif(k.title, ''), '(no title)')
                   || CASE WHEN k.src = 'ema_epar' THEN ', EPAR document updated '
                           ELSE ', SPL version ' END
                   || coalesce(nullif(k.rel, ''), 'unknown')
                   || ', effective year ' || coalesce(k.yr::text, 'unknown'),
               k.title,
               'fetched'::text,
               1.0::double precision,
               'exact UNII match in the label''s active ingredients'::text,
               k.src,
               k.rel,
               k.sf,
               k.article_id || '#' || k.loinc_code || coalesce('#' || k.ordinal::text, ''),
               CASE WHEN k.src = 'ema_epar' THEN 'EU' ELSE 'US' END,
               episteme_api_internal.licence_for(k.src)
          FROM k
         ORDER BY k.grp;
    END IF;
    RETURN NEXT episteme_api_internal.note_row('change history not determinable');
END
$$;

-- The text of one section of one label: p_section is the LOINC code (DailyMed, or
-- 'smpc:<n>' for an EU section) or the section title, case-insensitive. One claim
-- per matching section, ordered by start_offset, loinc_code, ordinal. The value is
-- substr(body_text, start_offset + 1, end_offset - start_offset): the producers
-- (spl.py, smpc.py) store the offsets into the stored article_body.body_text, not
-- into the virtual article_body.text (that one starts with the title).
--   * label_section, articles or article_body does not exist: a 'missing' row for
--     the label source.
--   * An id that is not a label id, or a label with no section row: the note
--     'label <id> not found'.
--   * No section matches: the note 'label <id> has no section <p_section>'.
--   * No article_body row: the note 'label <id> has no stored text'.
-- Provenance as in current_label. The source is a SQL literal in the article and
-- article_body queries, so that the plan prunes to one partition.
CREATE OR REPLACE FUNCTION episteme_api_internal.label_section_text(
    p_article_id text, p_section text)
RETURNS SETOF episteme_api_internal.claim_row
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_src      text := episteme_api_internal.label_source(p_article_id);
    v_sec      text := regexp_replace(coalesce(p_section, ''), '^\s+|\s+$', '', 'g');
    v_body     text;
    v_has_body boolean;
    v_meta     jsonb;
    v_year     int;
    v_sf       text;
    v_rel      text;
    v_group    int := 0;
    r          record;
    v_row      episteme_api_internal.claim_row;
BEGIN
    IF to_regclass('episteme.label_section') IS NULL
       OR to_regclass('episteme.articles') IS NULL
       OR to_regclass('episteme.article_body') IS NULL THEN
        RETURN NEXT episteme_api_internal.missing_row(coalesce(v_src, 'dailymed'));
        RETURN;
    END IF;
    IF v_src IS NULL OR NOT EXISTS (
            SELECT 1 FROM episteme.label_section s WHERE s.article_id = p_article_id) THEN
        RETURN NEXT episteme_api_internal.note_row(format('label %s not found', p_article_id));
        RETURN;
    END IF;
    IF NOT EXISTS (
            SELECT 1 FROM episteme.label_section s
             WHERE s.article_id = p_article_id
               AND (s.loinc_code = v_sec OR lower(s.title) = lower(v_sec))) THEN
        RETURN NEXT episteme_api_internal.note_row(
            format('label %s has no section %s', p_article_id, v_sec));
        RETURN;
    END IF;
    EXECUTE format(
        'SELECT b.body_text, true FROM episteme.article_body b '
        'WHERE b.source = %L AND b.article_id = $1', v_src)
       INTO v_body, v_has_body USING p_article_id;
    IF v_has_body IS NULL THEN
        RETURN NEXT episteme_api_internal.note_row(
            format('label %s has no stored text', p_article_id));
        RETURN;
    END IF;
    EXECUTE format(
        'SELECT a.book_meta, nullif(a.year, 0), a.source_file FROM episteme.articles a '
        'WHERE a.source = %L AND a.id = $1 LIMIT 1', v_src)
       INTO v_meta, v_year, v_sf USING p_article_id;
    v_rel := CASE WHEN v_src = 'ema_epar' THEN v_meta ->> 'last_updated_date'
                  ELSE v_meta ->> 'version' END;
    FOR r IN
        SELECT s.loinc_code, s.title, s.start_offset, s.end_offset, s.ordinal
          FROM episteme.label_section s
         WHERE s.article_id = p_article_id
           AND (s.loinc_code = v_sec OR lower(s.title) = lower(v_sec))
         ORDER BY s.start_offset, s.loinc_code, s.ordinal, s.title
    LOOP
        v_group := v_group + 1;
        v_row := ROW(
            'claim', v_group, 0,
            format('%s section %s %s, characters %s to %s', p_article_id, r.loinc_code,
                   coalesce(nullif(r.title, ''), '(no title)'),
                   r.start_offset, r.end_offset),
            substr(v_body, r.start_offset + 1, r.end_offset - r.start_offset),
            'fetched', 1.0::double precision,
            'section offsets stored with the label text',
            v_src, v_rel, v_sf,
            p_article_id || '#' || r.loinc_code || coalesce('#' || r.ordinal::text, ''),
            CASE WHEN v_src = 'ema_epar' THEN 'EU' ELSE 'US' END,
            episteme_api_internal.licence_for(v_src));
        RETURN NEXT v_row;
    END LOOP;
END
$$;

-- AACT studies with an intervention matched to a member of the substance's moiety
-- family (intervention_substance.substance_key), with status, phase and whether
-- results are posted (studies.results_first_posted_date).
--   * No substance tables, or an unknown substance: the note 'substance <key> not
--     found' and a 'missing' row for 'aact'.
--   * The tables are read from the release schema 'aact_r<release_id>'
--     (load_aact.schema_name) of the is_latest 'aact' release in reg_release; the
--     'aact' view schema points at the same tables. No is_latest release, a release
--     id that is not YYYYMMDD, or a schema without studies or intervention_substance:
--     a 'missing' row for 'aact' (no fallback to an older release).
--   * source_file: the zip's input_key from <schema>._load_state, row '_release'
--     (load_aact._switch); NULL when that table or row does not exist.
--   * Claims ordered by nct_id; record_key is the nct_id.
CREATE OR REPLACE FUNCTION episteme_api_internal.trials(p_substance_key bigint)
RETURNS SETOF episteme_api_internal.claim_row
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_keys    bigint[];
    v_release text;
    v_schema  text;
    v_sf      text;
BEGIN
    IF to_regclass('episteme.substance') IS NOT NULL
       AND to_regclass('episteme.substance_xref') IS NOT NULL THEN
        SELECT array_agg(f.substance_key ORDER BY f.substance_key) INTO v_keys
          FROM episteme_api_internal.substance_family(p_substance_key) AS f;
    END IF;
    IF v_keys IS NULL THEN
        RETURN NEXT episteme_api_internal.note_row(
            format('substance %s not found', p_substance_key));
        RETURN NEXT episteme_api_internal.missing_row('aact');
        RETURN;
    END IF;
    IF to_regclass('episteme.reg_release') IS NOT NULL THEN
        SELECT rr.release_id INTO v_release
          FROM episteme.reg_release rr
         WHERE rr.dataset = 'aact' AND rr.is_latest;
    END IF;
    IF v_release IS NULL OR v_release !~ '^[0-9]{8}$' THEN
        RETURN NEXT episteme_api_internal.missing_row('aact');
        RETURN;
    END IF;
    v_schema := 'aact_r' || v_release;
    IF to_regclass(format('%I.%I', v_schema, 'studies')) IS NULL
       OR to_regclass(format('%I.%I', v_schema, 'intervention_substance')) IS NULL THEN
        RETURN NEXT episteme_api_internal.missing_row('aact');
        RETURN;
    END IF;
    IF to_regclass(format('%I.%I', v_schema, '_load_state')) IS NOT NULL THEN
        EXECUTE format('SELECT st.source_file FROM %I._load_state st '
                       'WHERE st.table_name = %L', v_schema, '_release')
           INTO v_sf;
    END IF;
    RETURN QUERY EXECUTE format(
        'SELECT ''claim''::text, '
        '       (row_number() OVER (ORDER BY st.nct_id))::int, 0, '
        '       st.nct_id || '' '' || coalesce(nullif(st.brief_title, ''''), ''(no title)'') '
        '         || '': status '' || coalesce(nullif(st.overall_status, ''''), ''unknown'') '
        '         || '', phase '' || coalesce(nullif(st.phase, ''''), ''unknown'') '
        '         || '', results posted: '' '
        '         || CASE WHEN st.results_first_posted_date IS NOT NULL '
        '                 THEN ''yes'' ELSE ''no'' END, '
        '       st.overall_status::text, ''fetched''::text, 1.0::double precision, '
        '       ''intervention name matched to the substance by exact normalised name''::text, '
        '       ''aact''::text, $2, $3, st.nct_id::text, NULL::text, $4 '
        '  FROM (SELECT DISTINCT i.nct_id FROM %I.intervention_substance i '
        '         WHERE i.substance_key = ANY ($1)) i '
        '  JOIN %I.studies st ON st.nct_id = i.nct_id '
        ' ORDER BY st.nct_id',
        v_schema, v_schema)
        USING v_keys, v_release, v_sf, episteme_api_internal.licence_for('aact');
END
$$;

-- Public, capped functions (families 'label' and 'trials').
CREATE OR REPLACE FUNCTION episteme_api.current_label(p_substance_key bigint)
RETURNS SETOF episteme_api_internal.claim_row
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT * FROM episteme_api_internal.cap_claims(
        ARRAY(SELECT r FROM episteme_api_internal.current_label(p_substance_key) AS r),
        'label')
$$;

CREATE OR REPLACE FUNCTION episteme_api.label_section_text(p_article_id text, p_section text)
RETURNS SETOF episteme_api_internal.claim_row
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT * FROM episteme_api_internal.cap_claims(
        ARRAY(SELECT r FROM episteme_api_internal.label_section_text(p_article_id, p_section)
              AS r),
        'label')
$$;

CREATE OR REPLACE FUNCTION episteme_api.trials(p_substance_key bigint)
RETURNS SETOF episteme_api_internal.claim_row
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT * FROM episteme_api_internal.cap_claims(
        ARRAY(SELECT r FROM episteme_api_internal.trials(p_substance_key) AS r),
        'trials')
$$;

-- ---------------------------------------------------------------------------
-- Task 5: the FAERS seriousness/outcome table and faers_counts (family 'faers').
-- SQL form of the former lookups.faers_counts, with the outcome split and the
-- counts per reaction term. Reaction terms are quoted as faers_term stores them
-- (the preferred term as FDA publishes it); no MedDRA coding or hierarchy.
-- ---------------------------------------------------------------------------

-- The FAERS outcome table (faers_moiety_quarter_outcome) is in migration 0015
-- only: it belongs with the FAERS tables of migration 0010, which this file does
-- not hold.

-- FAERS reports of a substance's moiety, for the quarters that overlap
-- [p_from, p_to] (counted whole). Three groups of claims, in this order:
--   * per quarter (faers_moiety_quarter): reports with the moiety as suspect (the
--     value), in any role, and all reports received in the quarter;
--   * the outcome split per quarter (faers_moiety_quarter_outcome), in code order
--     DE, LT, HO, DS, CA, RI, OT, none, then seriousness serious, non_serious,
--     unknown. The text states FDA's seriousness and the outcome apart: a report
--     classed serious can have no outcome flag;
--   * per reaction term (faers_event_quarter, faers_term): reports with the moiety
--     as suspect (the value) and in any role, summed over the quarters (a report
--     has one quarter, so the sum counts each report once); ordered by the suspect
--     count descending, then the any-role count descending, then the term.
-- Notes: the quarter rule, then 'no FAERS data for quarters: ...' (quarters with no
-- faers_quarter_totals row), then the outcome note and the term note, then a note
-- when the outcome table holds no row (not built yet).
--   * No substance tables, or an unknown substance: the note 'substance <key> not
--     found' and a 'missing' row for 'faers'.
--   * faers_moiety_quarter or faers_quarter_totals does not exist, or the totals
--     hold no row: the quarter rule and a 'missing' row for 'faers'.
-- Provenance: source 'openfda_faers'; release_id the is_latest reg_release row of
-- dataset 'openfda_faers' (NULL when there is none); jurisdiction 'US'; licence
-- licence_for('openfda_faers'), on the 'missing' row too.
CREATE OR REPLACE FUNCTION episteme_api_internal.faers_counts(
    p_substance_key bigint, p_from date, p_to date)
RETURNS SETOF episteme_api_internal.claim_row
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_label   constant text := 'US public spontaneous reports (FAERS)';
    v_rule    constant text := 'quarters that overlap the interval are counted whole';
    v_moiety  bigint;
    v_release text;
    v_licence text := episteme_api_internal.licence_for('openfda_faers');
    v_missing episteme_api_internal.claim_row;
    v_q_from  date := date_trunc('quarter', p_from::timestamp)::date;
    v_q_to    date := date_trunc('quarter', p_to::timestamp)::date;
    v_gaps    text;
    v_groups  int := 0;
    v_n       int;
    v_split   boolean := false;
BEGIN
    v_missing := episteme_api_internal.missing_row('faers');
    v_missing.licence := v_licence;
    IF to_regclass('episteme.substance') IS NOT NULL
       AND to_regclass('episteme.substance_xref') IS NOT NULL THEN
        SELECT f.moiety_key INTO v_moiety
          FROM episteme_api_internal.substance_family(p_substance_key) AS f
         LIMIT 1;
    END IF;
    IF v_moiety IS NULL THEN
        RETURN NEXT episteme_api_internal.note_row(
            format('substance %s not found', p_substance_key));
        RETURN NEXT v_missing;
        RETURN;
    END IF;
    -- Nested IFs: a relation is read only after its to_regclass check.
    IF to_regclass('episteme.faers_moiety_quarter') IS NULL
       OR to_regclass('episteme.faers_quarter_totals') IS NULL THEN
        RETURN NEXT episteme_api_internal.note_row(v_rule);
        RETURN NEXT v_missing;
        RETURN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM episteme.faers_quarter_totals) THEN
        RETURN NEXT episteme_api_internal.note_row(v_rule);
        RETURN NEXT v_missing;
        RETURN;
    END IF;
    IF to_regclass('episteme.reg_release') IS NOT NULL THEN
        SELECT rr.release_id INTO v_release
          FROM episteme.reg_release rr
         WHERE rr.dataset = 'openfda_faers' AND rr.is_latest;
    END IF;

    -- Per quarter: the former claims, with the same text.
    RETURN QUERY
    SELECT 'claim'::text,
           (row_number() OVER (ORDER BY m.quarter))::int,
           0,
           format('%s: %s reports name the substance as suspect, %s in any role, %s (%s)',
                  to_char(m.quarter::timestamp, 'YYYY"Q"Q'), m.reports_suspect, m.reports_any,
                  CASE WHEN t.reports IS NOT NULL
                       THEN format('of %s reports received', t.reports)
                       ELSE 'total not available' END,
                  v_label),
           m.reports_suspect::text,
           'computed'::text,
           1.0::double precision,
           'exact count of stored FAERS reports per moiety and quarter'::text,
           'openfda_faers'::text,
           v_release,
           NULL::text,
           format('faers_moiety_quarter:%s:%s', v_moiety,
                  to_char(m.quarter::timestamp, 'YYYY-MM-DD')),
           'US'::text,
           v_licence
      FROM episteme.faers_moiety_quarter m
      LEFT JOIN episteme.faers_quarter_totals t ON t.quarter = m.quarter
     WHERE m.substance_key = v_moiety
       AND m.quarter >= v_q_from AND m.quarter <= p_to
     ORDER BY m.quarter;
    GET DIAGNOSTICS v_n = ROW_COUNT;
    v_groups := v_groups + v_n;

    -- The outcome split per quarter.
    IF to_regclass('episteme.faers_moiety_quarter_outcome') IS NOT NULL THEN
        v_split := EXISTS (SELECT 1 FROM episteme.faers_moiety_quarter_outcome);
    END IF;
    IF v_split THEN
        RETURN QUERY
        SELECT 'claim'::text,
               v_groups + (row_number() OVER (
                   ORDER BY o.quarter,
                            array_position(
                                ARRAY['DE', 'LT', 'HO', 'DS', 'CA', 'RI', 'OT', 'none'],
                                o.outcome),
                            array_position(
                                ARRAY['serious', 'non_serious', 'unknown'],
                                o.seriousness)))::int,
               0,
               format('%s: %s reports name the substance as suspect, %s, %s (%s)',
                      to_char(o.quarter::timestamp, 'YYYY"Q"Q'), o.reports,
                      CASE o.seriousness
                           WHEN 'serious' THEN 'classed serious by the reporter'
                           WHEN 'non_serious' THEN 'classed non-serious by the reporter'
                           ELSE 'seriousness not stated' END,
                      CASE o.outcome
                           WHEN 'DE' THEN 'outcome DE (death)'
                           WHEN 'LT' THEN 'outcome LT (life-threatening)'
                           WHEN 'HO' THEN 'outcome HO (hospitalisation)'
                           WHEN 'DS' THEN 'outcome DS (disability)'
                           WHEN 'CA' THEN 'outcome CA (congenital anomaly)'
                           WHEN 'RI' THEN 'outcome RI (required intervention)'
                           WHEN 'OT' THEN 'outcome OT (other serious outcome)'
                           ELSE 'outcome none stated' END,
                      v_label),
               o.reports::text,
               'computed'::text,
               1.0::double precision,
               ('exact count of stored FAERS reports per moiety, quarter, seriousness '
                'and outcome')::text,
               'openfda_faers'::text,
               v_release,
               NULL::text,
               format('faers_moiety_quarter_outcome:%s:%s:%s:%s', v_moiety,
                      to_char(o.quarter::timestamp, 'YYYY-MM-DD'), o.seriousness,
                      o.outcome),
               'US'::text,
               v_licence
          FROM episteme.faers_moiety_quarter_outcome o
         WHERE o.substance_key = v_moiety
           AND o.quarter >= v_q_from AND o.quarter <= p_to
         ORDER BY 2;
        GET DIAGNOSTICS v_n = ROW_COUNT;
        v_groups := v_groups + v_n;
    END IF;

    -- Per reaction term, as stored (faers_event_quarter holds the lowest term_id of
    -- a case-folded term).
    IF to_regclass('episteme.faers_event_quarter') IS NOT NULL
       AND to_regclass('episteme.faers_term') IS NOT NULL THEN
        RETURN QUERY
        WITH per_term AS (
            SELECT e.term_id,
                   sum(e.reports_suspect) AS suspect,
                   sum(e.reports_any) AS any_role
              FROM episteme.faers_event_quarter e
             WHERE e.substance_key = v_moiety
               AND e.quarter >= v_q_from AND e.quarter <= p_to
             GROUP BY e.term_id
        )
        SELECT 'claim'::text,
               v_groups + (row_number() OVER (
                   ORDER BY p.suspect DESC, p.any_role DESC, ft.term, p.term_id))::int,
               0,
               format('%s: %s reports name the substance as suspect, %s in any role, '
                      '%s to %s (%s)',
                      ft.term, p.suspect, p.any_role,
                      to_char(v_q_from::timestamp, 'YYYY"Q"Q'),
                      to_char(v_q_to::timestamp, 'YYYY"Q"Q'), v_label),
               p.suspect::text,
               'computed'::text,
               1.0::double precision,
               ('exact count of stored FAERS reports per moiety and reaction term, '
                'summed over the quarters')::text,
               'openfda_faers'::text,
               v_release,
               NULL::text,
               format('faers_event_quarter:%s:%s:%s:%s', v_moiety, p.term_id,
                      to_char(v_q_from::timestamp, 'YYYY-MM-DD'),
                      to_char(v_q_to::timestamp, 'YYYY-MM-DD')),
               'US'::text,
               v_licence
          FROM per_term p
          JOIN episteme.faers_term ft ON ft.term_id = p.term_id
         ORDER BY 2;
    END IF;

    RETURN NEXT episteme_api_internal.note_row(v_rule);
    SELECT string_agg(to_char(q, 'YYYY"Q"Q'), ', ' ORDER BY q) INTO v_gaps
      FROM generate_series(date_trunc('quarter', p_from::timestamp), p_to::timestamp,
                           interval '3 months') AS q
     WHERE NOT EXISTS (SELECT 1 FROM episteme.faers_quarter_totals t
                        WHERE t.quarter = q::date);
    IF v_gaps IS NOT NULL THEN
        RETURN NEXT episteme_api_internal.note_row(
            format('no FAERS data for quarters: %s', v_gaps));
    END IF;
    RETURN NEXT episteme_api_internal.note_row(
        'outcome is per report: a report with several outcomes counts once per outcome');
    RETURN NEXT episteme_api_internal.note_row(
        'reaction terms are quoted as FDA publishes them (MedDRA preferred terms), with no term grouping');
    IF NOT v_split THEN
        RETURN NEXT episteme_api_internal.note_row(
            'no FAERS outcome split: faers_moiety_quarter_outcome holds no row');
    END IF;
END
$$;

-- Public, capped function (family 'faers').
CREATE OR REPLACE FUNCTION episteme_api.faers_counts(
    p_substance_key bigint, p_from date, p_to date)
RETURNS SETOF episteme_api_internal.claim_row
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT * FROM episteme_api_internal.cap_claims(
        ARRAY(SELECT r FROM episteme_api_internal.faers_counts(p_substance_key, p_from, p_to)
              AS r),
        'faers')
$$;

-- ---------------------------------------------------------------------------
-- Descending year windows for literature_by_mesh. Bounds: lo_min = coalesce(p_from, 1),
-- hi_max = coalesce(p_to, 2147483647) (no year is above it); no row when lo_min > hi_max. The first window ends
-- at hi_max and starts p_first_width years before least(hi_max, p_now + 1) (at least
-- lo_min). Each next window ends one year below the previous lo, is twice as wide as
-- the previous width, and stops at lo_min. n numbers the windows from 1, newest
-- first. p_now is a parameter (the caller passes the current year), so the function
-- is IMMUTABLE. A width below 1 counts as 1. The arithmetic is bigint, so an extreme
-- bound cannot overflow.
CREATE OR REPLACE FUNCTION episteme_api_internal.year_windows(
    p_from int, p_to int, p_first_width int, p_now int)
RETURNS TABLE (lo int, hi int, n int)
LANGUAGE sql IMMUTABLE
SET search_path = pg_catalog, pg_temp
AS $$
    WITH RECURSIVE b AS (
        SELECT coalesce(p_from, 1)::bigint AS lo_min,
               coalesce(p_to, 2147483647)::bigint AS hi_max,
               greatest(coalesce(p_first_width, 1), 1)::bigint AS width
    ), w (lo, hi, width, n) AS (
        SELECT greatest(b.lo_min, least(b.hi_max, p_now::bigint + 1) - b.width + 1),
               b.hi_max, b.width, 1
          FROM b
         WHERE b.lo_min <= b.hi_max
        UNION ALL
        SELECT greatest(b.lo_min, w.lo - 2 * w.width), w.lo - 1, 2 * w.width, w.n + 1
          FROM w CROSS JOIN b
         WHERE w.lo > b.lo_min
    )
    SELECT w.lo::int, w.hi::int, w.n::int FROM w ORDER BY w.n
$$;

-- ---------------------------------------------------------------------------
-- Qualifier side of a literature_by_mesh topic (0017). Candidates: the rows
-- (p_pmid[i], p_year[i]) of one year window (a NULL year is an unknown year). The rows
-- whose PMID is in p_ok (the descriptor side kept them) are kept without a check. Each
-- other row is kept when one of its article_mesh rows holds a qualifier q with
-- lower(q) = p_topic (p_topic is trimmed and lower case). These rows are checked in
-- chunks of p_chunk PMIDs (at least 1), year descending (unknown last), then PMID; the
-- deadline is checked before each chunk. When it is spent, the function returns the
-- rows kept so far, then one row (NULL, the newest year not checked, true), and stops.
-- Every kept row has stopped = false. The check reads article_mesh heap rows per PMID
-- (qualifiers is in no index), so the chunks keep its cost inside the time budget.
-- plan_cache_mode = force_custom_plan: plpgsql may switch to a generic plan after five
-- executions, and a generic plan has no size for the PMID arrays.
CREATE OR REPLACE FUNCTION episteme_api_internal.literature_topic_keep(
    p_pmid text[], p_year int[], p_ok text[], p_topic text, p_chunk int,
    p_deadline timestamptz)
RETURNS TABLE (pmid text, year int, stopped boolean)
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
SET plan_cache_mode = force_custom_plan
AS $$
DECLARE
    v_chunk  int := greatest(coalesce(p_chunk, 1), 1);
    v_ok     text[] := coalesce(p_ok, ARRAY[]::text[]);
    v_cand_p text[];
    v_cand_y int[];
    v_n      int;
    v_i      int := 1;
BEGIN
    -- The rows the descriptor side kept.
    RETURN QUERY
    SELECT c.cp, c.cy, false
      FROM unnest(p_pmid, p_year) AS c(cp, cy)
     WHERE c.cp IN (SELECT o.op FROM unnest(v_ok) AS o(op));

    -- The other rows, newest first.
    SELECT array_agg(c.cp ORDER BY c.cy DESC NULLS LAST, c.cp),
           array_agg(c.cy ORDER BY c.cy DESC NULLS LAST, c.cp)
      INTO v_cand_p, v_cand_y
      FROM unnest(p_pmid, p_year) AS c(cp, cy)
     WHERE c.cp IS NOT NULL
       AND NOT EXISTS (SELECT 1 FROM unnest(v_ok) AS o(op) WHERE o.op = c.cp);
    v_n := coalesce(cardinality(v_cand_p), 0);

    WHILE v_i <= v_n LOOP
        IF clock_timestamp() >= p_deadline THEN
            RETURN QUERY SELECT NULL::text, v_cand_y[v_i], true;
            RETURN;
        END IF;
        RETURN QUERY
        SELECT c.cp, c.cy, false
          FROM unnest(v_cand_p[v_i:v_i + v_chunk - 1],
                      v_cand_y[v_i:v_i + v_chunk - 1]) AS c(cp, cy)
         WHERE EXISTS (
                   SELECT 1 FROM episteme.article_mesh t
                    WHERE t.pmid = c.cp
                      AND EXISTS (SELECT 1 FROM unnest(t.qualifiers) AS q(qn)
                                   WHERE lower(q.qn) = p_topic));
        v_i := v_i + v_chunk;
    END LOOP;
END
$$;

-- ---------------------------------------------------------------------------
-- literature_by_mesh (family 'literature'). SQL form of the former
-- literature.literature, with topic expansion.
--
-- Substance side (as before): a PubMed record matches when one of its MeSH
-- descriptors has a lower()-name equal to the norm_name of a preferred name of the
-- substance's moiety family, or to a 'name' xref of a family member.
-- Topic side (0017): p_topic (trimmed, lower case) is a descriptor name
-- (lower(descriptor_name)), a MeSH qualifier name (episteme.mesh_qualifier), both
-- (for example 'mortality'), or neither.
--   - Descriptor: the descriptor is expanded to itself and every descriptor below it in
--     mesh_tree (tree numbers that start with one of its tree numbers plus '.'). Without
--     mesh_tree the set is the descriptor alone. The descriptor_ui of a name is read
--     from one article_mesh row (LIMIT 1): a name belongs to one descriptor.
--   - Qualifier: a record with one qualifier named like the topic matches (the v1
--     behaviour, for example 'adverse effects').
--   - A record matches a topic that is both when it matches either side.
--   - When mesh_qualifier is missing or empty, every topic counts as a possible
--     qualifier name (the 0016 behaviour).
--   - A topic that names no descriptor gives a note row and the qualifier match only.
--   - Neither (mesh_qualifier filled): one note row 'topic <t> is not a MeSH descriptor
--     or qualifier name in the indexed records', no article rows and no hit scan.
-- Year: the largest year of the PMID's 'pubmed' rows in articles (0 or a year below 1 =
-- unknown); a year bound applies to that largest year. One 'pubmed' row per
-- PMID is expected (articles.id = 'pubmed:<pmid>'), so in practice it is the PMID's
-- year. The years of other sources are not used (0016: a europepmc_manuscript row
-- carries the deposit year, not the publication year). A year bound drops records with an unknown
-- year. Order: year descending (unknown last), then article_id. article_id is
-- 'pubmed:<pmid>'. release_id: the is_latest reg_release row of dataset 'pubmed', NULL
-- when there is none. relation: the matched descriptor names, comma separated. score
-- is 1.
-- source_file: the smallest source_file of the matched descriptor rows of the PMID.
-- p_limit (NULL = no limit) keeps a caller from building every hit. The public
-- wrapper passes limit_for('literature') + 1 and p_precapped true, so cap_articles
-- still sees one record more than it keeps and writes the note 'truncated: <n> of
-- more than <n>' (the true total is not built).
--
-- Method (0016, topic side and time budget 0017): the result is the same as one sort
-- of every hit, but the function reads years for few hits.
--   1. Hits: the PMIDs of the matched descriptor rows (pmid only).
--   2. Descriptor side of a topic: one fenced read of the PMIDs of the descriptor set
--      (an index-only scan of (descriptor_ui, pmid), at most
--      limit_for('literature_topic_scan') + 1 rows), hash-joined with the hits. At most
--      literature_topic_scan rows: the set is exact. When the topic is no qualifier
--      name, the hits become this intersection, and no window runs a topic check.
--      More rows (a very common topic): the set is not used; each window probes its own
--      rows with descriptor_ui = ANY (set) AND pmid = ANY (window PMIDs).
--   3. Year windows (year_windows; the first window is limit_for('literature_window')
--      years wide, each next window twice as wide), newest first, then one step for
--      the unknown years (no 'pubmed' row, or year 0; only without a year bound). Each
--      window reads the 'pubmed' rows of the hits not seen yet (v_rest) with a year in
--      the window, and keeps max(year) per PMID. A PMID is seen in the newest window
--      that holds one of its 'pubmed' rows, and only there: the window removes it from
--      v_rest (a hash EXCEPT, so a large hit set costs no array scan per row). The
--      topic check of the window's rows: the descriptor side (step 2), then, when the
--      topic can be a qualifier name, literature_topic_keep for the other rows (the
--      article_mesh heap rows per PMID, in chunks of limit_for('literature_topic_chunk')
--      PMIDs, newest first).
--      After a window, the function stops when it holds at least p_limit rows: a later
--      window has only older years, and every tie of the window is present.
--   4. Time budget: the deadline is statement_timestamp() plus
--      limit_for('time_budget_ms'). It is checked at the top of each window after the
--      first (the unknown-year step included) and before each qualifier chunk. When it
--      is spent, the function stops, keeps the rows it holds and returns one note:
--      'partial: time budget of <n> ms spent; years from <y> down not fully searched' (<y> =
--      the newest year not fully searched; rows of older years that the descriptor side
--      already kept may still be returned) or '...; records with an unknown year not
--      searched'.
--   5. Sort, cut at p_limit, then descriptors and source_file for the kept rows only.
-- Note rows come before the article rows.
-- Indexes: lower(descriptor_name) on article_mesh serves the name match; with the
-- covering form (lower(descriptor_name)) INCLUDE (descriptor_name, pmid) the hit step
-- is an index-only scan. (descriptor_ui, pmid) serves step 2 and the window probe as
-- index-only scans. Step 5 is a pmid lookup bounded by p_limit rows: it reads
-- min(m.source_file), which neither covering index holds. articles_pmid_idx (partial, pmid IS NOT NULL;
-- a.pmid = ANY (...) implies it) serves the window probes, and the year bounds prune
-- the RANGE (year) partitions of articles_pubmed. The article_mesh indexes are NOT
-- created here (article_mesh has ~345M rows): they are in bulk_indexes INDEX_GROUPS
-- (group pubmed_graph); see the runbook for the production build.
-- No substance: a note row and a missing row for 'article_mesh'; no article_mesh,
-- articles or article_mesh row: the missing row only.
-- The time budget counts from statement_timestamp(), so it is per SQL statement (one MCP
-- call is one statement). The first window, the hit step and the fenced topic read run
-- without a budget check.
-- plan_cache_mode = force_custom_plan: plpgsql may switch to a generic plan after five
-- executions, and the generic plan has no size for unnest(v_pmids), so the fenced topic
-- read could lose its index-only scan and hash join shape.
CREATE OR REPLACE FUNCTION episteme_api_internal.literature_by_mesh(
    p_substance_key bigint, p_topic text, p_from_year int DEFAULT NULL,
    p_to_year int DEFAULT NULL, p_limit int DEFAULT NULL)
RETURNS SETOF episteme_api_internal.article_row
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
SET plan_cache_mode = force_custom_plan
AS $$
DECLARE
    v_keys     bigint[];
    v_names    text[];
    v_topic    text := lower(btrim(coalesce(p_topic, '')));
    v_ui       text;
    v_uis      text[] := ARRAY[]::text[];
    v_release  text;
    v_licence  text := episteme_api_internal.licence_for('pubmed');
    v_row      episteme_api_internal.article_row;
    v_has      boolean;
    v_pmids    text[];
    v_rest     text[];
    v_pmid     text[] := ARRAY[]::text[];
    v_year     int[] := ARRAY[]::int[];
    v_new_s    text[];
    v_win_y    int[];
    v_new_p    text[];
    v_new_y    int[];
    v_above    text[];
    v_budget   int;
    v_deadline timestamptz;
    v_qual     boolean := false;
    v_scan     int;
    v_chunk    int;
    v_read     bigint;
    v_set      text[];
    v_exact    boolean := false;
    v_check    boolean;
    v_ok       text[];
    v_stopped  boolean;
    v_stop_y   int;
    v_first    boolean := true;
    v_partial  text;
    w          record;
BEGIN
    IF to_regclass('episteme.substance') IS NOT NULL
       AND to_regclass('episteme.substance_xref') IS NOT NULL THEN
        SELECT array_agg(f.substance_key ORDER BY f.substance_key) INTO v_keys
          FROM episteme_api_internal.substance_family(p_substance_key) AS f;
    END IF;
    IF v_keys IS NULL THEN
        v_row.kind := 'note';
        v_row.note := format('substance %s not found', p_substance_key);
        RETURN NEXT v_row;
        RETURN NEXT episteme_api_internal.missing_article('article_mesh', 'pubmed');
        RETURN;
    END IF;
    IF to_regclass('episteme.article_mesh') IS NOT NULL
       AND to_regclass('episteme.articles') IS NOT NULL THEN
        SELECT EXISTS (SELECT 1 FROM episteme.article_mesh) INTO v_has;
    END IF;
    IF NOT coalesce(v_has, false) THEN
        RETURN NEXT episteme_api_internal.missing_article('article_mesh', 'pubmed');
        RETURN;
    END IF;

    SELECT array_agg(DISTINCT s.n) INTO v_names
      FROM (SELECT episteme_api_internal.norm_name(f.preferred_name) AS n
              FROM episteme_api_internal.substance_family(p_substance_key) AS f
             WHERE f.preferred_name IS NOT NULL
            UNION
            SELECT x.id_value
              FROM episteme.substance_xref x
             WHERE x.substance_key = ANY (v_keys) AND x.id_type = 'name') s
     WHERE s.n IS NOT NULL AND s.n <> '';
    IF v_names IS NULL OR coalesce(p_limit, 1) <= 0 THEN
        RETURN;
    END IF;

    v_budget := episteme_api_internal.limit_for('time_budget_ms');
    v_deadline := statement_timestamp() + make_interval(secs => v_budget / 1000.0);

    IF v_topic <> '' THEN
        -- Qualifier name: from the list; without a list (missing or empty) every topic
        -- can be one (0016).
        IF to_regclass('episteme.mesh_qualifier') IS NULL THEN
            v_qual := true;
        ELSE
            SELECT NOT EXISTS (SELECT 1 FROM episteme.mesh_qualifier)
                   OR EXISTS (SELECT 1 FROM episteme.mesh_qualifier mq
                               WHERE lower(mq.qualifier_name) = v_topic)
              INTO v_qual;
        END IF;
        SELECT m.descriptor_ui INTO v_ui
          FROM episteme.article_mesh m
         WHERE lower(m.descriptor_name) = v_topic AND m.descriptor_ui IS NOT NULL
         LIMIT 1;
        IF v_ui IS NULL AND NOT v_qual THEN
            v_row.kind := 'note';
            v_row.note := format('topic %s is not a MeSH descriptor or qualifier name in the indexed records',
                                 btrim(p_topic));
            RETURN NEXT v_row;
            RETURN;
        ELSIF v_ui IS NULL THEN
            v_row.kind := 'note';
            v_row.note := format(
                'topic %s is not a MeSH descriptor name in the indexed records; '
                'matched on qualifier names only', btrim(p_topic));
            RETURN NEXT v_row;
            v_row := NULL;
        ELSE
            v_uis := ARRAY[v_ui];
            IF to_regclass('episteme.mesh_tree') IS NOT NULL THEN
                SELECT array_agg(DISTINCT d.descriptor_ui) INTO v_uis
                  FROM episteme.mesh_tree p
                 CROSS JOIN LATERAL (
                       SELECT t.descriptor_ui FROM episteme.mesh_tree t
                        WHERE t.tree_number = p.tree_number
                           OR (t.tree_number ~>=~ (p.tree_number || '.')
                               AND t.tree_number ~<~ (p.tree_number || '/'))) d
                 WHERE p.descriptor_ui = v_ui;
                v_uis := array_append(coalesce(v_uis, ARRAY[]::text[]), v_ui);
            END IF;
        END IF;
        IF v_qual THEN
            v_chunk := episteme_api_internal.limit_for('literature_topic_chunk');
        END IF;
    END IF;

    IF to_regclass('episteme.reg_release') IS NOT NULL THEN
        SELECT rr.release_id INTO v_release
          FROM episteme.reg_release rr
         WHERE rr.dataset = 'pubmed' AND rr.is_latest;
    END IF;

    -- 1. Hits: pmid only (index-only scan on the covering name index).
    v_pmids := ARRAY(SELECT DISTINCT m.pmid
                       FROM episteme.article_mesh m
                      WHERE lower(m.descriptor_name) = ANY (v_names));

    -- 2. Descriptor side: one fenced read of the set (the LIMIT keeps the planner off
    -- the two-array form), hash-joined with the hits. v_read counts the rows read.
    IF v_ui IS NOT NULL THEN
        v_scan := episteme_api_internal.limit_for('literature_topic_scan');
        SELECT count(*),
               array_agg(DISTINCT d.pmid ORDER BY d.pmid) FILTER (WHERE h.pmid IS NOT NULL)
          INTO v_read, v_set
          FROM (SELECT m.pmid
                  FROM episteme.article_mesh m
                 WHERE m.descriptor_ui = ANY (v_uis)
                 LIMIT v_scan + 1) d
          LEFT JOIN (SELECT DISTINCT u.pmid FROM unnest(v_pmids) AS u(pmid)) h
            ON h.pmid = d.pmid;
        IF v_read <= v_scan THEN
            v_exact := true;
            v_set := coalesce(v_set, ARRAY[]::text[]);
            IF NOT v_qual THEN
                v_pmids := v_set;
            END IF;
        ELSE
            v_set := NULL;
        END IF;
    END IF;
    -- A window runs a topic check unless there is no topic or the hits are the exact
    -- descriptor set of a topic that is no qualifier name.
    v_check := v_topic <> '' AND NOT (v_exact AND NOT v_qual);

    -- 3. Year windows, newest first, then the unknown years (lo and hi NULL; only
    -- without a year bound). v_rest: the hits no window gave yet (with or without the
    -- topic), so no later window or the unknown step takes one again.
    v_rest := v_pmids;
    FOR w IN
        SELECT y.lo, y.hi, y.n
          FROM episteme_api_internal.year_windows(
                   p_from_year, p_to_year,
                   episteme_api_internal.limit_for('literature_window'),
                   extract(year FROM current_date)::int) AS y
        UNION ALL
        SELECT NULL::int, NULL::int, 2147483647
         WHERE p_from_year IS NULL AND p_to_year IS NULL
        ORDER BY 3
    LOOP
        EXIT WHEN cardinality(v_rest) = 0;
        -- 4. Time budget, at the top of each window after the first.
        IF NOT v_first AND clock_timestamp() >= v_deadline THEN
            IF w.lo IS NULL THEN
                v_partial := 'records with an unknown year not searched';
            ELSE
                v_partial := format('years from %s down not fully searched', w.hi);
            END IF;
            EXIT;
        END IF;
        v_first := false;
        IF w.lo IS NULL THEN
            v_new_s := ARRAY(SELECT u.pmid FROM unnest(v_rest) AS u(pmid) ORDER BY u.pmid);
            v_win_y := array_fill(NULL::int, ARRAY[cardinality(v_new_s)]);
            v_rest := ARRAY[]::text[];
        ELSE
            SELECT array_agg(g.pmid ORDER BY g.pmid), array_agg(g.year ORDER BY g.pmid)
              INTO v_new_s, v_win_y
              FROM (SELECT a.pmid, max(a.year) AS year
                      FROM episteme.articles a
                     WHERE a.source = 'pubmed'
                       AND a.year BETWEEN w.lo AND w.hi
                       AND a.year > 0
                       AND a.pmid = ANY (v_rest)
                     GROUP BY a.pmid) g;
            IF v_new_s IS NOT NULL THEN
                v_rest := ARRAY(SELECT unnest(v_rest) EXCEPT SELECT unnest(v_new_s));
            END IF;
        END IF;
        v_new_p := v_new_s;
        v_new_y := v_win_y;
        v_stopped := false;

        -- Topic check of the window's rows.
        IF v_check AND v_new_s IS NOT NULL THEN
            IF v_ui IS NULL THEN
                v_ok := ARRAY[]::text[];
            ELSIF v_exact THEN
                v_ok := ARRAY(SELECT u.pmid FROM unnest(v_new_s) AS u(pmid)
                               WHERE u.pmid IN (SELECT e.pmid FROM unnest(v_set) AS e(pmid)));
            ELSE
                v_ok := ARRAY(SELECT DISTINCT t.pmid
                                FROM episteme.article_mesh t
                               WHERE t.descriptor_ui = ANY (v_uis)
                                 AND t.pmid = ANY (v_new_s));
            END IF;
            IF NOT v_qual THEN
                SELECT array_agg(u.p ORDER BY u.p), array_agg(u.y ORDER BY u.p)
                  INTO v_new_p, v_new_y
                  FROM unnest(v_new_s, v_win_y) AS u(p, y)
                 WHERE u.p IN (SELECT o.pmid FROM unnest(v_ok) AS o(pmid));
            ELSE
                SELECT array_agg(k.pmid ORDER BY k.pmid) FILTER (WHERE NOT k.stopped),
                       array_agg(k.year ORDER BY k.pmid) FILTER (WHERE NOT k.stopped),
                       coalesce(bool_or(k.stopped), false),
                       max(k.year) FILTER (WHERE k.stopped)
                  INTO v_new_p, v_new_y, v_stopped, v_stop_y
                  FROM episteme_api_internal.literature_topic_keep(
                           v_new_s, v_win_y, v_ok, v_topic, v_chunk, v_deadline) AS k;
            END IF;
        END IF;

        -- An upper year bound applies to the largest 'pubmed' year of the PMID (as in
        -- 0015): a PMID with a 'pubmed' row above p_to_year is not kept. One array
        -- probe per window, on the partitions above the bound only.
        IF p_to_year IS NOT NULL AND v_new_p IS NOT NULL THEN
            v_above := ARRAY(SELECT DISTINCT a.pmid
                               FROM episteme.articles a
                              WHERE a.source = 'pubmed'
                                AND a.year > p_to_year
                                AND a.pmid = ANY (v_new_p));
            IF cardinality(v_above) > 0 THEN
                SELECT array_agg(u.p ORDER BY u.p), array_agg(u.y ORDER BY u.p)
                  INTO v_new_p, v_new_y
                  FROM unnest(v_new_p, v_new_y) AS u(p, y)
                 WHERE u.p <> ALL (v_above);
            END IF;
        END IF;
        v_pmid := v_pmid || coalesce(v_new_p, ARRAY[]::text[]);
        v_year := v_year || coalesce(v_new_y, ARRAY[]::int[]);
        -- The qualifier check ran out of time inside the window: stop here.
        IF v_stopped THEN
            IF w.lo IS NULL THEN
                v_partial := 'records with an unknown year not searched';
            ELSE
                v_partial := format('years from %s down not fully searched', v_stop_y);
            END IF;
            EXIT;
        END IF;
        EXIT WHEN p_limit IS NOT NULL AND cardinality(v_pmid) >= p_limit;
    END LOOP;

    IF v_partial IS NOT NULL THEN
        v_row := NULL;
        v_row.kind := 'note';
        v_row.note := format('partial: time budget of %s ms spent; %s', v_budget, v_partial);
        RETURN NEXT v_row;
    END IF;

    -- 5. Sort and cut, then descriptors and source_file for the kept rows only.
    RETURN QUERY
    SELECT 'article'::text, 'pubmed:' || k.pmid, 'pubmed'::text, NULL::text, k.year,
           1.0::real, array_to_string(d.descriptors, ', '), v_release, v_licence,
           NULL::text, d.source_file
      FROM (SELECT u.pmid, u.year
              FROM unnest(v_pmid, v_year) AS u(pmid, year)
             ORDER BY u.year DESC NULLS LAST, 'pubmed:' || u.pmid
             LIMIT p_limit) k
      CROSS JOIN LATERAL (
           SELECT array_agg(DISTINCT m.descriptor_name ORDER BY m.descriptor_name)
                      AS descriptors,
                  min(m.source_file) AS source_file
             FROM episteme.article_mesh m
            WHERE m.pmid = k.pmid AND lower(m.descriptor_name) = ANY (v_names)) d
     ORDER BY k.year DESC NULLS LAST, 'pubmed:' || k.pmid;
END
$$;

-- Public, capped function (family 'literature').
CREATE OR REPLACE FUNCTION episteme_api.literature_by_mesh(
    p_substance_key bigint, p_topic text, p_from_year int DEFAULT NULL,
    p_to_year int DEFAULT NULL)
RETURNS SETOF episteme_api_internal.article_row
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT * FROM episteme_api_internal.cap_articles(
        ARRAY(SELECT r FROM episteme_api_internal.literature_by_mesh(
                  p_substance_key, p_topic, p_from_year, p_to_year,
                  episteme_api_internal.limit_for('literature') + 1) AS r),
        'literature', true)
$$;

-- A missing article_row: the relation or dataset in `source`, the licence of
-- p_licence_source.
CREATE OR REPLACE FUNCTION episteme_api_internal.missing_article(
    p_source text, p_licence_source text)
RETURNS episteme_api_internal.article_row
LANGUAGE sql STABLE
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT ROW('missing', NULL, p_source, NULL, NULL, NULL, NULL, NULL,
               episteme_api_internal.licence_for(p_licence_source), NULL, NULL)
           ::episteme_api_internal.article_row
$$;

-- The first Task 7 draft had a 4th argument (the shared_mesh cap); dropped so that
-- a 2- or 3-argument call is not ambiguous.
DROP FUNCTION IF EXISTS episteme_api_internal.graph_neighbours(text, text, int, int);

-- ---------------------------------------------------------------------------
-- Task 7: graph_neighbours (family 'graph'). One hop from one article, as live joins
-- (no edge table is built). SQL form of the read part of graph_builder.neighbours.
--
-- p_article_id: 'pubmed:<pmid>', 'pmid:<pmid>' or a bare PMID give the PMID directly;
-- any other id is looked up in articles (its pmid). p_kind (trimmed, lower case):
--   * cites     -- article_cites rows with src_pmid = the PMID: the cited PMIDs.
--   * cited_by  -- article_cites rows with dst_pmid = the PMID: the citing PMIDs.
--     Both: article_id 'pubmed:<pmid>', the seed itself left out, source_file the
--     smallest source_file of the edge rows, ordered by article_id.
--   * trial     -- study_references rows with pmid = the PMID in the AACT release
--     schema 'aact_r<release_id>' of the is_latest 'aact' release (as trials()).
--     article_id 'nct:<nct_id>', title studies.brief_title, source_file the zip's
--     input_key from <schema>._load_state; ordered by nct_id. No is_latest release, a
--     release id that is not YYYYMMDD, or no study_references or studies table: a
--     'missing' row for 'aact'.
--   * label     -- the article's article_chemicals names, as name keys (norm_name, inner
--     white space collapsed: the resolve_entity key), match substance_xref 'name' rows;
--     a label matches when a label_substance.unii is the UNII of a member of the moiety
--     family (substance_family) of a matched substance, as in current_label. Source,
--     release_id and source_file as in current_label; ordered by article_id. No
--     article_chemicals row at all: a 'missing' row for 'article_chemicals'; no
--     label_substance row: a 'missing' row for 'dailymed'.
--   * shared_mesh -- articles that carry one of the article's major-topic descriptors
--     (article_mesh.descriptor_ui; the other article's tag may be of any kind). A
--     descriptor is used only when at most limit_for('graph_scan') article_mesh rows
--     carry it (the count stops at that number plus one, so a common descriptor costs
--     no more than a rare one); the others are named in one note. Score: the sum over
--     the shared descriptors of 1 / (distinct PMIDs with that descriptor). Ordered by
--     score descending, then article_id. Rows read: at most the number of the
--     article's major-topic descriptors times limit_for('graph_scan').
-- relation is the kind; score is 1 except for shared_mesh; title is NULL except for
-- trial. year: the largest articles.year of the PMID (0 = unknown), or the label's
-- year. release_id: the is_latest 'pubmed' release for PMIDs.
-- Notes: an unknown kind gives one note naming the allowed kinds; an id with no PMID
-- gives one note. A relation that does not exist or holds no row gives a 'missing'
-- row for it. Ordering ties use COLLATE "C" (the databases use a Windows locale).
-- p_limit (NULL = no limit) keeps a caller from building every hit; the public
-- wrapper passes limit_for('graph') + 1 and p_precapped true.
-- The shared_mesh scan cap is the family 'graph_scan' of result_limit
-- (config.API_RESULT_LIMITS, written by `api_settings sync`), for every caller.
-- The PMID prefix ('pubmed:', 'pmid:') is matched without regard to case.
-- Indexes used: article_cites (src_pmid) and (dst_pmid), article_mesh (pmid) and
-- (descriptor_ui), article_chemicals (pmid) (bulk group pubmed_graph), articles (pmid)
-- and (id), label_substance (unii), the substance_xref primary key, and AACT
-- study_references (pmid): load_aact builds it (EXTRA_INDEXES); on a release loaded
-- before that, the operator creates it once (drift log, 2026-11-17 GraphRAG API layer).
CREATE OR REPLACE FUNCTION episteme_api_internal.graph_neighbours(
    p_article_id text, p_kind text, p_limit int DEFAULT NULL)
RETURNS SETOF episteme_api_internal.article_row
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_kind    text := lower(btrim(coalesce(p_kind, '')));
    v_id      text := btrim(coalesce(p_article_id, ''));
    v_cap     int;
    v_pmid    text;
    v_release text;
    v_licence text;
    v_schema  text;
    v_sf      text;
    v_has     boolean;
    v_uis     text[];
    v_dfs     bigint[];
    v_seed    int;
    v_skipped int;
    v_row     episteme_api_internal.article_row;
BEGIN
    IF v_kind NOT IN ('cites', 'cited_by', 'shared_mesh', 'trial', 'label') THEN
        v_row.kind := 'note';
        v_row.note := format('unknown kind %s; allowed kinds: cites, cited_by, shared_mesh, '
                             'trial, label', coalesce(p_kind, '(none)'));
        RETURN NEXT v_row;
        RETURN;
    END IF;

    IF v_id ~* '^((pubmed|pmid):)?[0-9]+$' THEN
        v_pmid := regexp_replace(v_id, '^(pubmed|pmid):', '', 'i');
    ELSIF v_id <> '' AND to_regclass('episteme.articles') IS NOT NULL THEN
        SELECT min(a.pmid COLLATE "C") INTO v_pmid
          FROM episteme.articles a
         WHERE a.id = v_id AND a.pmid <> '';
    END IF;
    IF v_pmid IS NULL THEN
        v_row.kind := 'note';
        v_row.note := format('article %s has no PMID; kind %s needs one', v_id, v_kind);
        RETURN NEXT v_row;
        RETURN;
    END IF;
    IF coalesce(p_limit, 1) <= 0 THEN
        RETURN;
    END IF;

    IF v_kind IN ('cites', 'cited_by', 'shared_mesh')
       AND to_regclass('episteme.reg_release') IS NOT NULL THEN
        SELECT rr.release_id INTO v_release
          FROM episteme.reg_release rr
         WHERE rr.dataset = 'pubmed' AND rr.is_latest;
    END IF;
    v_licence := episteme_api_internal.licence_for('pubmed');

    IF v_kind IN ('cites', 'cited_by') THEN
        IF to_regclass('episteme.article_cites') IS NOT NULL THEN
            SELECT EXISTS (SELECT 1 FROM episteme.article_cites) INTO v_has;
        END IF;
        IF NOT coalesce(v_has, false) OR to_regclass('episteme.articles') IS NULL THEN
            RETURN NEXT episteme_api_internal.missing_article('article_cites', 'pubmed');
            RETURN;
        END IF;
        RETURN QUERY
        WITH e AS (
            SELECT c.dst_pmid AS pmid, min(c.source_file) AS sf
              FROM episteme.article_cites c
             WHERE v_kind = 'cites' AND c.src_pmid = v_pmid
               AND c.dst_pmid IS NOT NULL AND c.dst_pmid <> v_pmid
             GROUP BY c.dst_pmid
            UNION ALL
            SELECT c.src_pmid, min(c.source_file)
              FROM episteme.article_cites c
             WHERE v_kind = 'cited_by' AND c.dst_pmid = v_pmid
               AND c.src_pmid IS NOT NULL AND c.src_pmid <> v_pmid
             GROUP BY c.src_pmid
        ), top AS (
            SELECT e.pmid, e.sf FROM e
             ORDER BY ('pubmed:' || e.pmid) COLLATE "C"
             LIMIT p_limit
        )
        SELECT 'article'::text, 'pubmed:' || t.pmid, 'pubmed'::text, NULL::text, y.year,
               1.0::real, v_kind, v_release, v_licence, NULL::text, t.sf
          FROM top t
          LEFT JOIN LATERAL (
               SELECT NULLIF(max(a.year), 0) AS year
                 FROM episteme.articles a WHERE a.pmid = t.pmid) y ON true
         ORDER BY ('pubmed:' || t.pmid) COLLATE "C";
        RETURN;
    END IF;

    IF v_kind = 'trial' THEN
        IF to_regclass('episteme.reg_release') IS NOT NULL THEN
            SELECT rr.release_id INTO v_release
              FROM episteme.reg_release rr
             WHERE rr.dataset = 'aact' AND rr.is_latest;
        END IF;
        IF v_release IS NULL OR v_release !~ '^[0-9]{8}$' THEN
            RETURN NEXT episteme_api_internal.missing_article('aact', 'aact');
            RETURN;
        END IF;
        v_schema := 'aact_r' || v_release;
        IF to_regclass(format('%I.%I', v_schema, 'study_references')) IS NULL
           OR to_regclass(format('%I.%I', v_schema, 'studies')) IS NULL THEN
            RETURN NEXT episteme_api_internal.missing_article('aact', 'aact');
            RETURN;
        END IF;
        IF to_regclass(format('%I.%I', v_schema, '_load_state')) IS NOT NULL THEN
            EXECUTE format('SELECT st.source_file FROM %I._load_state st '
                           'WHERE st.table_name = %L', v_schema, '_release')
               INTO v_sf;
        END IF;
        RETURN QUERY EXECUTE format(
            'SELECT ''article''::text, ''nct:'' || r.nct_id, ''aact''::text, '
            '       nullif(st.brief_title, '''')::text, NULL::int, 1.0::real, '
            '       ''trial''::text, $2, $3, NULL::text, $4 '
            '  FROM (SELECT DISTINCT sr.nct_id FROM %I.study_references sr '
            '         WHERE sr.pmid = $1 AND sr.nct_id IS NOT NULL) r '
            '  LEFT JOIN %I.studies st ON st.nct_id = r.nct_id '
            ' ORDER BY r.nct_id COLLATE "C" '
            ' LIMIT $5',
            v_schema, v_schema)
            USING v_pmid, v_release, episteme_api_internal.licence_for('aact'), v_sf,
                  p_limit;
        RETURN;
    END IF;

    IF v_kind = 'label' THEN
        IF to_regclass('episteme.article_chemicals') IS NULL THEN
            RETURN NEXT episteme_api_internal.missing_article('article_chemicals', 'pubmed');
            RETURN;
        END IF;
        IF to_regclass('episteme.substance') IS NULL
           OR to_regclass('episteme.substance_xref') IS NULL
           OR to_regclass('episteme.label_substance') IS NULL
           OR to_regclass('episteme.articles') IS NULL THEN
            RETURN NEXT episteme_api_internal.missing_article('dailymed', 'dailymed');
            RETURN;
        END IF;
        IF NOT EXISTS (SELECT 1 FROM episteme.article_chemicals) THEN
            RETURN NEXT episteme_api_internal.missing_article('article_chemicals', 'pubmed');
            RETURN;
        END IF;
        IF NOT EXISTS (SELECT 1 FROM episteme.label_substance) THEN
            RETURN NEXT episteme_api_internal.missing_article('dailymed', 'dailymed');
            RETURN;
        END IF;
        RETURN QUERY
        WITH names AS (
            SELECT DISTINCT btrim(regexp_replace(
                       episteme_api_internal.norm_name(c.name), '\s+', ' ', 'g')) AS k
              FROM episteme.article_chemicals c
             WHERE c.pmid = v_pmid AND c.name IS NOT NULL
        ), k AS (
            SELECT DISTINCT x.substance_key
              FROM names n
              JOIN episteme.substance_xref x
                ON x.id_type = 'name' AND x.id_value = n.k
             WHERE n.k <> ''
        ), u AS (
            SELECT DISTINCT f.unii
              FROM k
             CROSS JOIN LATERAL episteme_api_internal.substance_family(k.substance_key) f
             WHERE coalesce(f.unii, '') <> ''
        ), l AS (
            SELECT DISTINCT ls.article_id
              FROM episteme.label_substance ls
              JOIN u ON u.unii = ls.unii
        ), top AS (
            SELECT l.article_id,
                   coalesce(episteme_api_internal.label_source(l.article_id), 'dailymed')
                       AS src
              FROM l
             ORDER BY l.article_id COLLATE "C"
             LIMIT p_limit
        )
        SELECT 'article'::text, t.article_id, t.src, NULL::text,
               nullif(coalesce(ad.year, ae.year), 0), 1.0::real, 'label'::text,
               CASE WHEN t.src = 'ema_epar'
                    THEN coalesce(ad.book_meta, ae.book_meta) ->> 'last_updated_date'
                    ELSE coalesce(ad.book_meta, ae.book_meta) ->> 'version' END,
               episteme_api_internal.licence_for(t.src), NULL::text,
               coalesce(ad.source_file, ae.source_file)
          FROM top t
          LEFT JOIN episteme.articles ad
                 ON ad.source = 'dailymed' AND ad.id = t.article_id
          LEFT JOIN episteme.articles ae
                 ON ae.source = 'ema_epar' AND ae.id = t.article_id
         ORDER BY t.article_id COLLATE "C";
        RETURN;
    END IF;

    -- shared_mesh
    v_cap := greatest(episteme_api_internal.limit_for('graph_scan'), 1);
    IF to_regclass('episteme.article_mesh') IS NOT NULL THEN
        SELECT EXISTS (SELECT 1 FROM episteme.article_mesh) INTO v_has;
    END IF;
    IF NOT coalesce(v_has, false) OR to_regclass('episteme.articles') IS NULL THEN
        RETURN NEXT episteme_api_internal.missing_article('article_mesh', 'pubmed');
        RETURN;
    END IF;
    SELECT array_agg(df.ui ORDER BY df.ui) FILTER (WHERE df.n_rows <= v_cap),
           array_agg(df.n_pmids ORDER BY df.ui) FILTER (WHERE df.n_rows <= v_cap),
           count(*)::int,
           (count(*) FILTER (WHERE df.n_rows > v_cap))::int
      INTO v_uis, v_dfs, v_seed, v_skipped
      FROM (SELECT s.ui, z.n_rows, z.n_pmids
              FROM (SELECT DISTINCT m.descriptor_ui AS ui
                      FROM episteme.article_mesh m
                     WHERE m.pmid = v_pmid AND m.major_topic
                       AND m.descriptor_ui IS NOT NULL) s
             CROSS JOIN LATERAL (
                   SELECT count(*) AS n_rows, count(DISTINCT b.pmid) AS n_pmids
                     FROM (SELECT m.pmid FROM episteme.article_mesh m
                            WHERE m.descriptor_ui = s.ui
                            LIMIT v_cap + 1) b) z) df;
    IF v_seed = 0 THEN
        v_row.kind := 'note';
        v_row.note := format('article %s has no major-topic MeSH descriptor', v_id);
        RETURN NEXT v_row;
        RETURN;
    END IF;
    IF v_skipped > 0 THEN
        v_row.kind := 'note';
        v_row.note := format(
            '%s of %s major-topic descriptors not used: each is on more than %s '
            'article_mesh rows', v_skipped, v_seed, v_cap);
        RETURN NEXT v_row;
        v_row := NULL;
    END IF;
    IF v_uis IS NULL THEN
        RETURN;
    END IF;
    RETURN QUERY
    WITH d AS (
        SELECT * FROM unnest(v_uis, v_dfs) AS d(ui, n)
    ), hit AS (
        SELECT m.pmid, d.ui, d.n
          FROM d
          JOIN episteme.article_mesh m ON m.descriptor_ui = d.ui
         WHERE m.pmid <> v_pmid
         GROUP BY m.pmid, d.ui, d.n
    ), sc AS (
        SELECT h.pmid, sum(1.0::double precision / h.n) AS score
          FROM hit h
         GROUP BY h.pmid
    ), top AS (
        SELECT sc.* FROM sc
         ORDER BY sc.score DESC, ('pubmed:' || sc.pmid) COLLATE "C"
         LIMIT p_limit
    )
    SELECT 'article'::text, 'pubmed:' || t.pmid, 'pubmed'::text, NULL::text, y.year,
           t.score::real, 'shared_mesh'::text, v_release, v_licence, NULL::text, s.sf
      FROM top t
      LEFT JOIN LATERAL (
           SELECT min(m.source_file) AS sf
             FROM episteme.article_mesh m
            WHERE m.pmid = t.pmid AND m.descriptor_ui = ANY (v_uis)) s ON true
      LEFT JOIN LATERAL (
           SELECT NULLIF(max(a.year), 0) AS year
             FROM episteme.articles a
            WHERE a.source = 'pubmed' AND a.pmid = t.pmid) y ON true
     ORDER BY t.score DESC, ('pubmed:' || t.pmid) COLLATE "C";
END
$$;

-- Public, capped function (family 'graph').
CREATE OR REPLACE FUNCTION episteme_api.graph_neighbours(p_article_id text, p_kind text)
RETURNS SETOF episteme_api_internal.article_row
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT * FROM episteme_api_internal.cap_articles(
        ARRAY(SELECT r FROM episteme_api_internal.graph_neighbours(
                  p_article_id, p_kind,
                  episteme_api_internal.limit_for('graph') + 1) AS r),
        'graph', true)
$$;

-- ---------------------------------------------------------------------------
-- Task 8: lookup_code (family 'code'). One code of the current release of a
-- reference list, from the view episteme.code_current (migration 0013). Same claim
-- as the former Python path: text '<system> <code> (<version or release>): <display>.
-- <licence notice>' (', OID <oid>' follows the version inside the parentheses when the
-- system has an OID), value the display (the code when the display is empty), method
-- 'fetched', confidence 1, record_key the code. A code with no current row gives one
-- note (no claim). A database without migration 0013 gives one 'missing' row.
-- The licence column is licence_for(<system>).
-- ---------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION episteme_api_internal.lookup_code(p_system text, p_code text)
RETURNS SETOF episteme_api_internal.claim_row
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_licence text := episteme_api_internal.licence_for(p_system);
    r         record;
    v_shown   text;
    v_row     episteme_api_internal.claim_row;
BEGIN
    IF pg_catalog.to_regclass('episteme.code_current') IS NULL THEN
        RETURN NEXT episteme_api_internal.missing_row(p_system);
        RETURN;
    END IF;
    SELECT c.release_id, c.version, c.oid, c.licence_notice, c.display, c.status,
           c.source_file
      INTO r
      FROM episteme.code_current c
     WHERE c.system_key = p_system AND c.code = p_code
     LIMIT 1;
    IF NOT FOUND THEN
        RETURN NEXT episteme_api_internal.note_row(
            'no current code ''' || coalesce(p_code, '') || ''' in ' || coalesce(p_system, ''));
        RETURN;
    END IF;
    v_shown := coalesce(nullif(r.display, ''), p_code);
    v_row := ROW('claim', 1, 0,
                 p_system || ' ' || p_code || ' (' || coalesce(nullif(r.version, ''), r.release_id)
                     || coalesce(', OID ' || r.oid, '') || '): ' || v_shown || '. ' || r.licence_notice,
                 v_shown, 'fetched', 1.0::double precision,
                 'episteme.code_current; status=' || coalesce(nullif(r.status, ''), 'unset'),
                 p_system, r.release_id, r.source_file, p_code, NULL, v_licence
                )::episteme_api_internal.claim_row;
    RETURN NEXT v_row;
END
$$;

-- Public, capped function (family 'code').
CREATE OR REPLACE FUNCTION episteme_api.lookup_code(p_system text, p_code text)
RETURNS SETOF episteme_api_internal.claim_row
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT * FROM episteme_api_internal.cap_claims(
        ARRAY(SELECT r FROM episteme_api_internal.lookup_code(p_system, p_code) AS r),
        'code')
$$;


-- ---------------------------------------------------------------------------
-- Task 9: full-text search (family 'search').
--
-- fts_doc is the document of one article_body row, as an 'english' tsvector:
--   * dailymed and ema_epar (the labels): title, abstract, body_text, and
--     text_override when it is set (not NULL and not '');
--   * every other source: title and abstract.
-- article_body.text is a VIRTUAL column (migration 0014) and cannot be indexed, so
-- the function reads the stored columns. No tsvector is stored (spec section 5).
--
-- The GIN expression indexes '<partition>_fts_idx' on
--   episteme_api_internal.fts_doc(source, title, abstract, body_text, text_override)
-- are NOT created here (openalex 93.5M rows, pubmed 40M): they are an operator step,
-- one partition at a time, CREATE INDEX CONCURRENTLY
-- (`python -m episteme.data.db.fts_index build --partition article_body_X --yes`).
-- Covered partitions: pubmed, pmc, openalex, bookshelf, dailymed, ema_epar. The
-- preprints (europepmc_preprint) are in article_body_default with the structured
-- sources and are not covered.
-- Any change to fts_doc (body, signature, text search configuration) changes the
-- indexed values: drop and rebuild every '<partition>_fts_idx' (fts_index build), or
-- the indexes return wrong matches.
-- ---------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION episteme_api_internal.fts_doc(
    p_source text, p_title text, p_abstract text, p_body_text text, p_text_override text)
RETURNS tsvector
LANGUAGE sql IMMUTABLE PARALLEL SAFE
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT pg_catalog.to_tsvector('english'::pg_catalog.regconfig,
        coalesce(p_title, '') || ' ' || coalesce(p_abstract, '')
        || CASE WHEN p_source IN ('dailymed', 'ema_epar')
                THEN ' ' || coalesce(p_body_text, '')
                     || CASE WHEN coalesce(p_text_override, '') <> ''
                             THEN ' ' || p_text_override ELSE '' END
                ELSE '' END)
$$;

-- search_text: articles whose fts_doc matches websearch_to_tsquery('english',
-- left(p_query, 1000)). Raw to_tsquery input is never used.
--   * An empty query, one of stop words only, or one that cannot be parsed: one note
--     row. A query with only negated words ('-word') cannot use the index: one note.
--   * Sources searched: the covered sources (c_covered), or those of p_sources that
--     are covered. p_sources = '{}': one note 'no sources requested'. Requested
--     sources that are not covered are named in one note. A
--     covered source whose partition has no VALID '<partition>_fts_idx' is not
--     searched (that would read the whole partition): one note names them, plus a
--     'missing' row per source.
--   * Rows: kind 'article', score ts_rank_cd, relation 'search', title and year from
--     article_body, source_file from articles (id, source), release_id the is_latest
--     reg_release of the source's dataset, licence licence_for(source). Ordered by
--     score descending, then article_id (COLLATE "C"); p_limit (NULL = no limit).
--   * Bounded work: per source, only the first limit_for('search_scan') index matches
--     (no ORDER BY: whichever the index returns first) are ranked. When a source
--     gives that many, a note says 'ranked within the first <N> matches of <source>'.
-- The match uses the index expression exactly (fts_index.fts_expression, a test checks
-- the text), so the planner uses the index of each partition.
-- Rank input (0016, spec decision 6): for the label sources (dailymed, ema_epar) the
-- rank reads only the first limit_for('search_rank_chars') characters of body_text and
-- of text_override, so a long label is not detoasted whole for each candidate. A label
-- whose query word is only after that point still matches, with score 0. Every other
-- source ranks on the full fts_doc, as in 0015: fts_doc reads body_text and
-- text_override only for the label sources, so the raw columns are passed and not
-- detoasted. Contract change in 0017: scores of long labels move (the limit is 2000
-- characters, was 10000).
-- Exact bitmap (0017): work_mem is raised to limit_for('search_work_mem_mb') MB for the
-- candidate scans, so a bitmap heap scan for a common word stays exact (not lossy
-- per page); the old value is set back before every return after the change.
-- Time budget (0017): the deadline is statement_timestamp() + limit_for('time_budget_ms').
-- It is checked before each source of the candidate loop. When it is spent, the sources
-- not yet searched are named in one note 'partial: time budget of <n> ms spent; not
-- searched: <sources>' (returned before the article rows), and the rows found so far
-- are ranked and returned as usual.
CREATE OR REPLACE FUNCTION episteme_api_internal.search_text(
    p_query text, p_sources text[] DEFAULT NULL, p_limit int DEFAULT NULL)
RETURNS SETOF episteme_api_internal.article_row
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
-- Never a sequential scan of a partition: the match must go through its index.
SET enable_seqscan = off
AS $$
DECLARE
    c_covered constant text[] := ARRAY['pubmed', 'pmc', 'openalex', 'bookshelf', 'dailymed', 'ema_epar'];
    v_q       tsquery;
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
    v_i       int := 0;
    v_skipped text[];
    v_n       int;
    v_part    episteme_api_internal.article_row[];
    v_cand    episteme_api_internal.article_row[] := ARRAY[]::episteme_api_internal.article_row[];
    v_row     episteme_api_internal.article_row;
BEGIN
    BEGIN
        v_q := pg_catalog.websearch_to_tsquery(
            'english'::pg_catalog.regconfig, pg_catalog.left(coalesce(p_query, ''), 1000));
    EXCEPTION WHEN syntax_error OR program_limit_exceeded THEN
        v_q := NULL;
    END;
    IF v_q IS NULL OR pg_catalog.numnode(v_q) = 0 THEN
        v_row.kind := 'note';
        v_row.note := 'query has no searchable words (empty, stop words only, or not parsed)';
        RETURN NEXT v_row;
        RETURN;
    END IF;
    IF pg_catalog.querytree(v_q) = 'T' THEN
        v_row.kind := 'note';
        v_row.note := 'query needs at least one word that is not negated';
        RETURN NEXT v_row;
        RETURN;
    END IF;

    IF p_sources IS NOT NULL AND pg_catalog.cardinality(p_sources) = 0 THEN
        v_row.kind := 'note';
        v_row.note := 'no sources requested';
        RETURN NEXT v_row;
        RETURN;
    END IF;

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
    IF pg_catalog.cardinality(v_ready) = 0 OR coalesce(p_limit, 1) <= 0 THEN
        RETURN;
    END IF;

    -- work_mem for the candidate scans (transaction-local; set back before the final return).
    v_old_wm := pg_catalog.current_setting('work_mem');
    PERFORM pg_catalog.set_config('work_mem',
        episteme_api_internal.limit_for('search_work_mem_mb') || 'MB', true);

    -- Candidates per source: at most v_scan index matches, then ranked.
    FOREACH v_src IN ARRAY v_ready LOOP
        v_i := v_i + 1;
        IF pg_catalog.clock_timestamp() >= v_deadline THEN
            v_skipped := v_ready[v_i:pg_catalog.cardinality(v_ready)];
            EXIT;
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
                   'search', NULL, NULL, NULL, NULL)::episteme_api_internal.article_row)
          INTO v_n, v_part
          FROM (SELECT b.article_id, b.source, b.title, b.year, b.abstract, b.body_text,
                       b.text_override
                  FROM episteme.article_body b
                 WHERE b.source = v_src
                   AND episteme_api_internal.fts_doc(b.source, b.title, b.abstract, b.body_text, b.text_override) @@ v_q
                 LIMIT v_scan) b;
        IF v_n >= v_scan THEN
            v_row.kind := 'note';
            v_row.note := format('ranked within the first %s matches of %s', v_scan, v_src);
            RETURN NEXT v_row;
            v_row := NULL;
        END IF;
        IF v_n > 0 THEN
            v_cand := v_cand || v_part;
        END IF;
    END LOOP;

    IF v_skipped IS NOT NULL THEN
        v_row := NULL;
        v_row.kind := 'note';
        v_row.note := pg_catalog.format('partial: time budget of %s ms spent; not searched: %s',
                                        v_budget, pg_catalog.array_to_string(v_skipped, ', '));
        RETURN NEXT v_row;
    END IF;

    PERFORM pg_catalog.set_config('work_mem', v_old_wm, true);
    RETURN QUERY
    SELECT 'article'::text, h.article_id, h.source, h.title, h.year, h.score,
           'search'::text, v_rels[pg_catalog.array_position(v_ready, h.source)],
           episteme_api_internal.licence_for(h.source), NULL::text, a.source_file
      FROM (SELECT c.article_id, c.source, c.title, c.year, c.score
              FROM pg_catalog.unnest(v_cand) AS c
             ORDER BY c.score DESC, c.article_id COLLATE "C"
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
CREATE OR REPLACE FUNCTION episteme_api.search_text(p_query text, p_sources text[] DEFAULT NULL)
RETURNS SETOF episteme_api_internal.article_row
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT * FROM episteme_api_internal.cap_articles(
        ARRAY(SELECT r FROM episteme_api_internal.search_text(
                  p_query, p_sources, episteme_api_internal.limit_for('search') + 1) AS r),
        'search', true)
$$;

-- -----------------------------------------------------------------------------
-- Question to MeSH terms (migration 0018): term_row, cap_terms, match_terms,
-- search_terms. The tables and suggest_terms need pgvector and live in migration
-- 0018 only.
-- -----------------------------------------------------------------------------
-- Row type of match_terms and suggest_terms (CREATE TYPE has no IF NOT EXISTS).
-- kind 'term' (one MeSH descriptor) or 'note' (text in `note`). matched_text: the
-- normalized question words; matched_term: the MeSH term (exact) or the vector text
-- (medcpt); basis 'exact' or 'medcpt'; score: inner product (medcpt only).
DO $$
BEGIN
    IF to_regtype('episteme_api_internal.term_row') IS NULL THEN
        CREATE TYPE episteme_api_internal.term_row AS (
            kind              text,
            descriptor_ui     text,
            descriptor_name   text,
            matched_text      text,
            matched_term      text,
            term_kind         text,
            concept_relation  text,
            basis             text,
            score             real,
            mesh_release      text,
            note              text
        );
    END IF;
END
$$;

-- Public wrapper rule, term rows: the 0015 rule (cap_articles) for kind 'term'; the
-- truncation note is in the `note` column.
CREATE OR REPLACE FUNCTION episteme_api_internal.cap_terms(
    p_rows episteme_api_internal.term_row[], p_family text, p_precapped boolean DEFAULT false)
RETURNS SETOF episteme_api_internal.term_row
LANGUAGE plpgsql STABLE
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_limit int := episteme_api_internal.limit_for(p_family);
    v_total int := 0;
    v_kept  int := 0;
    r       episteme_api_internal.term_row;
    v_note  episteme_api_internal.term_row;
BEGIN
    FOR i IN 1 .. coalesce(pg_catalog.array_length(p_rows, 1), 0) LOOP
        r := p_rows[i];
        IF r.kind = 'term' THEN
            v_total := v_total + 1;
            IF v_kept < v_limit THEN
                v_kept := v_kept + 1;
                RETURN NEXT r;
            END IF;
        ELSE
            RETURN NEXT r;
        END IF;
    END LOOP;
    IF v_total > v_kept THEN
        v_note.kind := 'note';
        v_note.note := CASE WHEN p_precapped
                            THEN pg_catalog.format('truncated: %s of more than %s', v_kept, v_kept)
                            ELSE pg_catalog.format('truncated: %s of %s', v_kept, v_total) END;
        RETURN NEXT v_note;
    END IF;
END
$$;

-- Exact step: question words to MeSH descriptors.
-- The question (its first 1000 characters) is normalized with term_norm and split into
-- words. One query reads every mesh_term row whose term_norm is an n-gram of the words
-- (n from 1 to limit_for('match_ngram_max')). Then, for n from the largest down to 1 and
-- left to right, a run of n unused words equal to a term_norm is a match: its words
-- become used. Each descriptor of that term_norm gets a match (two descriptors that
-- share a term both appear). One row per descriptor: the first match gives
-- matched_term, term_kind and concept_relation (name before entry, preferred first,
-- then term); the other phrases of the descriptor are appended to matched_text with
-- '; ', in question order. Rows in the order of their first word, then descriptor_ui.
-- A one-word run that is an English stop word is never a candidate.
-- Last, one note 'unmatched: <words>' for the unused words that are not English stop
-- words (to_tsvector('english', word) is empty). A question with no word, or with stop
-- words only, gives the one note 'question has no searchable words'.
CREATE OR REPLACE FUNCTION episteme_api_internal.match_terms(p_question text)
RETURNS SETOF episteme_api_internal.term_row
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_max    int := episteme_api_internal.limit_for('match_ngram_max');
    v_norm   text := episteme_api_internal.term_norm(pg_catalog.left(p_question, 1000));
    v_words  text[];
    v_nw     int;
    v_top    int;
    v_used   boolean[];
    v_grams  text[] := '{}';
    v_cands  episteme_api_internal.term_row[];
    v_keys   text[];
    v_gram   text;
    v_free   boolean;
    v_seen   text[];
    v_uis    text[] := '{}';
    v_rows   episteme_api_internal.term_row[] := '{}';
    v_first  int[] := '{}';
    v_m_ui   text[] := '{}';
    v_m_pos  int[] := '{}';
    v_m_text text[] := '{}';
    v_left   text[] := '{}';
    v_search boolean := false;
    v_k      int;
    c        episteme_api_internal.term_row;
    r        episteme_api_internal.term_row;
BEGIN
    IF v_norm IS NOT NULL AND v_norm <> '' THEN
        v_words := pg_catalog.string_to_array(v_norm, ' ');
    END IF;
    v_nw := coalesce(pg_catalog.cardinality(v_words), 0);
    FOR i IN 1 .. v_nw LOOP
        IF pg_catalog.length(pg_catalog.to_tsvector('english'::pg_catalog.regconfig,
                                                     v_words[i])) > 0 THEN
            v_search := true;
            EXIT;
        END IF;
    END LOOP;
    IF NOT v_search THEN
        r.kind := 'note';
        r.note := 'question has no searchable words';
        RETURN NEXT r;
        RETURN;
    END IF;

    -- A single stop word ("in", "as", "no") is never a candidate; a longer run may hold
    -- stop words.
    v_top := LEAST(v_max, v_nw);
    FOR n IN 1 .. v_top LOOP
        FOR i IN 1 .. v_nw - n + 1 LOOP
            CONTINUE WHEN n = 1 AND pg_catalog.length(pg_catalog.to_tsvector(
                'english'::pg_catalog.regconfig, v_words[i])) = 0;
            v_grams := v_grams || pg_catalog.array_to_string(v_words[i:i + n - 1], ' ');
        END LOOP;
    END LOOP;

    -- Candidates: matched_text holds the term_norm until the words are assigned.
    SELECT pg_catalog.array_agg(ROW('term', t.descriptor_ui, nm.term, t.term_norm, t.term,
               t.term_kind, t.concept_relation, 'exact', NULL, t.mesh_release, NULL)
               ::episteme_api_internal.term_row
               ORDER BY t.term_norm COLLATE "C", t.descriptor_ui COLLATE "C",
                        (t.term_kind = 'name') DESC, t.is_preferred DESC,
                        t.term COLLATE "C")
      INTO v_cands
      FROM episteme.mesh_term t
      LEFT JOIN LATERAL (
           SELECT d.term FROM episteme.mesh_term d
            WHERE d.descriptor_ui = t.descriptor_ui AND d.term_kind = 'name'
            ORDER BY d.term COLLATE "C"
            LIMIT 1) nm ON true
     WHERE t.term_norm = ANY (v_grams);
    SELECT pg_catalog.array_agg(DISTINCT x.matched_text)
      INTO v_keys
      FROM pg_catalog.unnest(v_cands) AS x;

    v_used := pg_catalog.array_fill(false, ARRAY[v_nw]);
    IF v_keys IS NOT NULL THEN
        FOR n IN REVERSE v_top .. 1 LOOP
            FOR i IN 1 .. v_nw - n + 1 LOOP
                v_free := true;
                FOR j IN i .. i + n - 1 LOOP
                    IF v_used[j] THEN
                        v_free := false;
                        EXIT;
                    END IF;
                END LOOP;
                CONTINUE WHEN NOT v_free;
                v_gram := pg_catalog.array_to_string(v_words[i:i + n - 1], ' ');
                CONTINUE WHEN NOT (v_gram = ANY (v_keys));
                FOR j IN i .. i + n - 1 LOOP
                    v_used[j] := true;
                END LOOP;
                v_seen := '{}';
                FOREACH c IN ARRAY v_cands LOOP
                    CONTINUE WHEN c.matched_text <> v_gram OR c.descriptor_ui = ANY (v_seen);
                    v_seen := v_seen || c.descriptor_ui;
                    v_m_ui := v_m_ui || c.descriptor_ui;
                    v_m_pos := v_m_pos || i;
                    v_m_text := v_m_text || v_gram;
                    v_k := pg_catalog.array_position(v_uis, c.descriptor_ui);
                    IF v_k IS NULL THEN
                        v_uis := v_uis || c.descriptor_ui;
                        v_rows := v_rows || c;
                        v_first := v_first || i;
                    ELSIF i < v_first[v_k] THEN
                        v_first[v_k] := i;
                    END IF;
                END LOOP;
            END LOOP;
        END LOOP;
    END IF;

    -- matched_text: the distinct phrases of each descriptor, in question order. unnest of
    -- several arrays is unqualified: only that spelling is the multi-array form (it
    -- resolves in pg_catalog, first on search_path).
    FOR k IN 1 .. pg_catalog.cardinality(v_uis) LOOP
        r := v_rows[k];
        SELECT pg_catalog.string_agg(s.t, '; ' ORDER BY s.p)
          INTO r.matched_text
          FROM (SELECT m.t, pg_catalog.min(m.p) AS p
                  FROM unnest(v_m_ui, v_m_pos, v_m_text) AS m(u, p, t)
                 WHERE m.u = v_uis[k]
                 GROUP BY m.t) s;
        v_rows[k] := r;
    END LOOP;

    RETURN QUERY
    SELECT x.kind, x.descriptor_ui, x.descriptor_name, x.matched_text, x.matched_term,
           x.term_kind, x.concept_relation, x.basis, x.score, x.mesh_release, x.note
      FROM pg_catalog.unnest(v_rows) WITH ORDINALITY
           AS x(kind, descriptor_ui, descriptor_name, matched_text, matched_term, term_kind,
                concept_relation, basis, score, mesh_release, note, ord)
     ORDER BY v_first[x.ord::int], x.descriptor_ui COLLATE "C";

    FOR i IN 1 .. v_nw LOOP
        IF NOT v_used[i]
           AND pg_catalog.length(pg_catalog.to_tsvector('english'::pg_catalog.regconfig,
                                                        v_words[i])) > 0 THEN
            v_left := v_left || v_words[i];
        END IF;
    END LOOP;
    IF pg_catalog.cardinality(v_left) > 0 THEN
        r := NULL;
        r.kind := 'note';
        r.note := 'unmatched: ' || pg_catalog.array_to_string(v_left, ' ');
        RETURN NEXT r;
    END IF;
END
$$;

-- Public, capped function (family 'resolve').
CREATE OR REPLACE FUNCTION episteme_api.match_terms(p_question text)
RETURNS SETOF episteme_api_internal.term_row
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT * FROM episteme_api_internal.cap_terms(
        ARRAY(SELECT r FROM episteme_api_internal.match_terms(p_question) AS r),
        'resolve')
$$;

-- search_terms: articles on confirmed MeSH descriptors. Repeatable, never partial (spec
-- 5.2, owner decision 2a). search_text keeps its 0017 behaviour.
--   * p_descriptor_uis NULL, or with no value that is not NULL or empty: one note 'no
--     descriptors given'. More than 20 entries (counted on the raw array, repeats
--     included): one note 'at most 20 descriptors per search'. Nothing else is returned.
--   * Sources: as search_text (p_sources = '{}': one note 'no sources requested'; the
--     sources that are not covered in one note; a covered source without a VALID
--     '<partition>_fts_idx' is not searched: one note and a 'missing' row per source).
--   * Per descriptor, in input order (repeats dropped): an unknown UI gives the note
--     'unknown descriptor: <UI>'. Else the query is the OR of
--     websearch_to_tsquery('english', term) over the name and the entry terms of every
--     concept, in term_norm order; a term that gives a query already in the OR is
--     dropped. One note 'terms used: <UI> <name>; query: <tsquery text>'. A descriptor
--     whose terms are all stop words gives the note 'no searchable words in the terms of
--     <UI>' and is not searched. websearch_to_tsquery reads operator words in a MeSH
--     term (a standalone "or", a leading "-", quotes): they change the sub-query of that
--     term. This is inherent to websearch_to_tsquery and accepted.
--   * Per descriptor and searched source (descriptors outer, sources in c_covered
--     order): the candidates are the first limit_for('search_scan') matches by
--     article_id (COLLATE "C": the primary key cannot give that order, so the planner
--     reads the full-text index), then ranked with ts_rank_cd as search_text (the label
--     rank input rule of 0016). A full candidate set gives the note 'capped: first <n>
--     matches by article_id of <source> for <UI>'.
--   * One row per article: the first descriptor in input order that found it is the
--     relation, and its rank under that descriptor is the score (scores are not
--     comparable across descriptors); the other descriptors are named in the note
--     'also found by: <UI>, <UI>'. release_id, licence and source_file as search_text.
--     Ordered by score descending, then article_id (COLLATE "C"); p_limit (NULL = no
--     limit).
--   * Time budget: the deadline is statement_timestamp() + limit_for('time_budget_ms'),
--     checked before each descriptor and source step. When it is spent, no article row
--     and no capped note is returned: only the source notes, the terms used notes and
--     one note 'not run: time budget of <n> ms spent before <UI> / <source> finished;
--     search with fewer terms'. The budget only stops a new step from starting: when
--     the last step finishes after the deadline, the result is complete and
--     repeatable, so it is returned.
--   * work_mem is raised as search_text for the candidate scans and set back before
--     every return after the change.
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

-- -----------------------------------------------------------------------------
-- Passage search (migration 0019): article_passage, abstract_doc, descriptor_tsquery,
-- descriptor_term_queries, bm25_chunks, article_meta, search_passages, article_passages
-- (search_terms above carries the 0019 body; search_passages here carries the 0023
-- body). The BM25 indexes need pg_textsearch and are built by the operator (bm25_index);
-- without them search_passages notes 'missing index: <name>'.
-- -----------------------------------------------------------------------------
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

-- -----------------------------------------------------------------------------
-- Label change history (migration 0020): label_section_release and label_release, one
-- partition each per kept DailyMed release (label_section_release_<yyyymmdd>,
-- label_release_<yyyymmdd>), written by the `dailymed snapshot` stage with its
-- reg_release row (dataset 'dailymed_sections').
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS episteme.label_section_release (
    release_id     text NOT NULL,
    set_id         text NOT NULL,
    spl_version    int  NOT NULL,
    effective_date date,
    loinc_code     text NOT NULL,
    title          text NOT NULL,
    title_norm     text NOT NULL,
    occurrence     int  NOT NULL,
    text_hash      text NOT NULL,
    n_chars        int  NOT NULL,
    safety_loinc   text,
    PRIMARY KEY (release_id, set_id, loinc_code, title_norm, occurrence)
) PARTITION BY LIST (release_id);
-- A partitioned index: every partition the snapshot creates gets its own.
CREATE INDEX IF NOT EXISTS label_section_release_set_id_idx
    ON episteme.label_section_release (set_id);

CREATE TABLE IF NOT EXISTS episteme.label_release (
    release_id     text   NOT NULL,
    set_id         text   NOT NULL,
    spl_version    int    NOT NULL,
    effective_date date,
    uniis          text[] NOT NULL,
    PRIMARY KEY (release_id, set_id)
) PARTITION BY LIST (release_id);
-- A partitioned index (every partition gets its own): the labels of a set of UNIIs.
CREATE INDEX IF NOT EXISTS label_release_uniis_idx
    ON episteme.label_release USING gin (uniis);

-- The label_changes lookup (migration 0020; the same function text as the migration). The
-- result limit family label_changes is seeded by the migration and by `api_settings sync`.
-- A DD/MM/YYYY date of the EMA feeds (the EMA medicines dates), or NULL: an empty value,
-- another shape or an impossible date (31/02/2026) gives NULL, never an error.
CREATE OR REPLACE FUNCTION episteme_api_internal.dmy_date(p text)
RETURNS date
LANGUAGE plpgsql IMMUTABLE PARALLEL SAFE
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    IF p IS NULL OR p !~ '^\d{2}/\d{2}/\d{4}$' THEN
        RETURN NULL;
    END IF;
    RETURN make_date(substr(p, 7, 4)::int, substr(p, 4, 2)::int, substr(p, 1, 2)::int);
EXCEPTION WHEN datetime_field_overflow OR invalid_datetime_format THEN
    RETURN NULL;
END
$$;

-- label_changes (complete; the Python lookup calls it): the label changes of a
-- substance's moiety family between two kept releases. Returns one jsonb object {rows,
-- notes, provenance, matched, missing}.
--   * Period: p_from and p_to are needed and p_from <= p_to; else no rows and the one note
--     'period not valid: ...'. An unknown substance: the note 'substance <key> not found'.
--   * Kept DailyMed releases: the reg_release rows of dataset 'dailymed_sections' with
--     status 'loaded', a YYYY-MM-DD release_id and both partitions
--     label_section_release_<yyyymmdd> and label_release_<yyyymmdd>. None:
--     'dailymed_sections' in missing.
--   * Base = the newest kept release on or before p_from; with none, the first kept
--     release and the note 'history starts <first>; changes before it are not
--     determinable'. End = the newest kept release on or before p_to (none: no US
--     comparison). The newest kept release older than p_to: the note 'history ends
--     <newest>'. Base = end: the note 'one release only in the period' and no US rows.
--     Otherwise the note 'net changes between two releases; a change made and undone
--     between them is not visible'.
--   * Labels: the set ids whose label_release row in the base or in the end release lists
--     a UNII of a member of the family (uniis && the family UNIIs). A label is present in
--     a release when it has a label_release row there: a label of the base release only is
--     found even after its current label_substance rows are gone.
--   * US rows, by section identity (set_id, loinc_code, title_norm, occurrence): a
--     different text_hash is 'section_changed', a section of the end release only
--     'section_added', of the base release only 'section_removed'; a label of one
--     release only is 'label_added' or 'label_removed' (one row, no section); a label
--     with a new spl_version and no section row is 'version_only'. Change rule (in
--     provenance and in each row's confidence_basis): 'changed = different sha256 of the
--     whitespace-normalised section text'. safety_section: the LOINC code is in c_safety
--     (equal to config.LABEL_SAFETY_LOINC; a test compares them). effective_date: of the
--     label in the end release (NULL for a removed label or an unknown date);
--     effective_before_period when it is before p_from (the row note 'effective before the
--     period'). product: the stored label title (article_body). Order: safety sections
--     first, then set_id, loinc_code, title_norm, occurrence (COLLATE "C", a label row
--     before its sections).
--   * EU rows: the products of the two 'ema_medicines' releases that bracket the
--     period: base = the newest loaded release on or before p_from (else the first),
--     end = the newest on or before p_to (else the first). A product is matched by the
--     EPAR route (an ema_epar label of the family in label_substance; its articles
--     source_record_id is the product number) or by name (substance_names overlap the
--     family names, as approval_status); match_basis 'epar' wins over 'name'. A product of
--     the end release is a row ('eu_revised') when its revision_number or
--     last_updated_date differs from the base release (or it is not in the base release),
--     or its last_updated_date (DD/MM/YYYY) is in the period. Each EU row has the note
--     'EU: revision date only; no section-level history', also once in notes. Order:
--     product number. EU rows follow the US rows. A product that is new in the end
--     release counts as 'eu_revised' (it has no revision in the base release).
--   * No cap (the public function caps). matched: the number of rows.
--   * Time budget: deadline statement_timestamp() + limit_for('time_budget_ms'), checked
--     before the US step and before the EU step (a step that has started finishes). Spent
--     before a step: no rows at all and only the note 'not run: time budget of <n> ms
--     spent; no partial result'.
-- Dataset and release ids are SQL literals in the reg_record, label_release and
-- label_section_release queries, so that the plan prunes to one partition per release.
CREATE OR REPLACE FUNCTION episteme_api_internal.label_changes(
    p_substance_key bigint, p_from date, p_to date)
RETURNS jsonb
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    c_dataset   constant text := 'dailymed_sections';
    c_eu        constant text := 'ema_medicines';
    c_rule      constant text :=
        'changed = different sha256 of the whitespace-normalised section text, its own heading number left out';
    c_safety    constant text[] := ARRAY['34066-1', '34070-3', '43685-7', '34071-1',
                                         '42232-9', '34084-4', '34073-7', '43684-0'];
    c_early     constant text := 'effective before the period';
    c_proc      constant text := 'SPL version unchanged: processing change';
    c_eu_note   constant text := 'EU: revision date only; no section-level history';
    c_net       constant text :=
        'net changes between two releases; a change made and undone between them is not visible';
    c_eu_basis  constant text :=
        'revision_number or last_updated_date differs between the EMA medicines releases, '
        'or last_updated_date is in the period';
    v_budget    int := episteme_api_internal.limit_for('time_budget_ms');
    v_deadline  timestamptz :=
        statement_timestamp() + make_interval(secs => v_budget / 1000.0);
    v_notes     text[] := ARRAY[]::text[];
    v_missing   text[] := ARRAY[]::text[];
    v_members   bigint := 0;
    v_keys      bigint[];
    v_uniis     text[];
    v_names     text[];
    v_epar      text[];
    v_kept      text[];
    v_first     text;
    v_newest    text;
    v_base      text;
    v_end       text;
    v_eu_kept   text[];
    v_eu_base   text;
    v_eu_end    text;
    v_us_rows   jsonb := '[]'::jsonb;
    v_eu_rows   jsonb := '[]'::jsonb;
    v_rows      jsonb;
    v_spent     boolean := false;
    v_lu        date;
    v_basis     text;
    r           record;
BEGIN
    <<work>>
    BEGIN
        IF p_from IS NULL OR p_to IS NULL OR p_from > p_to THEN
            v_notes := v_notes || format(
                'period not valid: p_from and p_to are needed and p_from must not be after '
                'p_to (got %s to %s)',
                coalesce(to_char(p_from, 'YYYY-MM-DD'), 'NULL'),
                coalesce(to_char(p_to, 'YYYY-MM-DD'), 'NULL'));
            EXIT work;
        END IF;
        IF to_regclass('episteme.substance') IS NOT NULL
           AND to_regclass('episteme.substance_xref') IS NOT NULL THEN
            SELECT count(*), array_agg(f.substance_key ORDER BY f.substance_key),
                   array_agg(f.unii ORDER BY f.substance_key)
                       FILTER (WHERE coalesce(f.unii, '') <> '')
              INTO v_members, v_keys, v_uniis
              FROM episteme_api_internal.substance_family(p_substance_key) AS f;
        END IF;
        IF v_members = 0 THEN
            v_notes := v_notes || format('substance %s not found', p_substance_key);
            EXIT work;
        END IF;
        v_uniis := coalesce(v_uniis, ARRAY[]::text[]);
        -- The family's names, as reg_lookup (approval_status) matches them.
        SELECT coalesce(array_agg(DISTINCT n.nm), ARRAY[]::text[]) INTO v_names
          FROM (SELECT btrim(regexp_replace(episteme_api_internal.norm_name(f.preferred_name),
                                            '\s+', ' ', 'g')) AS nm
                  FROM episteme_api_internal.substance_family(p_substance_key) AS f
                UNION ALL
                SELECT x.id_value
                  FROM episteme.substance_xref x
                 WHERE x.substance_key = ANY (v_keys) AND x.id_type = 'name') AS n
         WHERE n.nm IS NOT NULL AND n.nm <> '';

        -- US: the kept DailyMed releases.
        IF to_regclass('episteme.label_section_release') IS NOT NULL
           AND to_regclass('episteme.label_release') IS NOT NULL
           AND to_regclass('episteme.reg_release') IS NOT NULL THEN
            SELECT array_agg(rr.release_id ORDER BY rr.release_id COLLATE "C") INTO v_kept
              FROM episteme.reg_release rr
             WHERE rr.dataset = c_dataset AND rr.status = 'loaded'
               AND rr.release_id ~ '^\d{4}-\d{2}-\d{2}$'
               AND to_regclass('episteme.label_section_release_'
                               || replace(rr.release_id, '-', '')) IS NOT NULL
               AND to_regclass('episteme.label_release_'
                               || replace(rr.release_id, '-', '')) IS NOT NULL;
        END IF;
        IF coalesce(cardinality(v_kept), 0) = 0 THEN
            v_missing := v_missing || c_dataset;
        ELSE
            v_first := v_kept[1];
            v_newest := v_kept[cardinality(v_kept)];
            SELECT max(k COLLATE "C") INTO v_base
              FROM unnest(v_kept) AS t(k) WHERE to_date(k, 'YYYY-MM-DD') <= p_from;
            SELECT max(k COLLATE "C") INTO v_end
              FROM unnest(v_kept) AS t(k) WHERE to_date(k, 'YYYY-MM-DD') <= p_to;
            IF v_base IS NULL THEN
                v_base := v_first;
                v_notes := v_notes || format(
                    'history starts %s; changes before it are not determinable', v_first);
            END IF;
            IF to_date(v_newest, 'YYYY-MM-DD') < p_to THEN
                v_notes := v_notes || format('history ends %s', v_newest);
            END IF;
            IF v_end IS NULL THEN
                v_notes := v_notes || format('US: no release on or before %s',
                                             to_char(p_to, 'YYYY-MM-DD'));
            ELSIF to_date(v_end, 'YYYY-MM-DD') < p_to THEN
                v_notes := v_notes || format('changes after %s up to %s are not covered',
                                             v_end, to_char(p_to, 'YYYY-MM-DD'));
            END IF;
            IF v_end = v_base THEN
                v_notes := v_notes || 'one release only in the period'::text;
            ELSIF v_end IS NOT NULL THEN
                v_notes := v_notes || c_net;
                IF clock_timestamp() >= v_deadline THEN
                    v_spent := true;
                    EXIT work;
                END IF;
                EXECUTE format($q$
                    WITH lab AS (
                        SELECT l.set_id FROM episteme.label_release l
                         WHERE l.release_id = %L AND l.uniis && $1
                        UNION
                        SELECT l.set_id FROM episteme.label_release l
                         WHERE l.release_id = %L AND l.uniis && $1
                    ), bl AS (
                        SELECT l.set_id, l.spl_version AS v
                          FROM episteme.label_release l
                         WHERE l.release_id = %L AND l.set_id IN (SELECT lab.set_id FROM lab)
                    ), el AS (
                        SELECT l.set_id, l.spl_version AS v, l.effective_date AS eff
                          FROM episteme.label_release l
                         WHERE l.release_id = %L AND l.set_id IN (SELECT lab.set_id FROM lab)
                    ), b AS (
                        SELECT r.set_id, r.spl_version, r.loinc_code, r.title, r.title_norm,
                               r.occurrence, r.text_hash, r.safety_loinc
                          FROM episteme.label_section_release r
                         WHERE r.release_id = %L AND r.set_id IN (SELECT lab.set_id FROM lab)
                    ), e AS (
                        SELECT r.set_id, r.spl_version, r.effective_date, r.loinc_code,
                               r.title, r.title_norm, r.occurrence, r.text_hash,
                               r.safety_loinc
                          FROM episteme.label_section_release r
                         WHERE r.release_id = %L AND r.set_id IN (SELECT lab.set_id FROM lab)
                    ), both_l AS (
                        SELECT bl.set_id, bl.v AS vb, el.v AS ve, el.eff
                          FROM bl JOIN el ON el.set_id = bl.set_id
                    ), bs AS (
                        SELECT b.* FROM b WHERE b.set_id IN (SELECT set_id FROM both_l)
                    ), es AS (
                        SELECT e.* FROM e WHERE e.set_id IN (SELECT set_id FROM both_l)
                    ), sec AS (
                        SELECT coalesce(es.set_id, bs.set_id) AS set_id,
                               coalesce(es.loinc_code, bs.loinc_code) AS loinc_code,
                               coalesce(es.title_norm, bs.title_norm) AS title_norm,
                               coalesce(es.occurrence, bs.occurrence) AS occurrence,
                               coalesce(es.title, bs.title) AS title,
                               CASE WHEN es.set_id IS NULL THEN bs.safety_loinc
                                    ELSE es.safety_loinc END AS safety_loinc,
                               CASE WHEN bs.set_id IS NULL THEN 'section_added'
                                    WHEN es.set_id IS NULL THEN 'section_removed'
                                    ELSE 'section_changed' END AS change
                          FROM bs
                          FULL JOIN es
                            ON es.set_id = bs.set_id AND es.loinc_code = bs.loinc_code
                           AND es.title_norm = bs.title_norm AND es.occurrence = bs.occurrence
                         WHERE bs.set_id IS NULL OR es.set_id IS NULL
                            OR bs.text_hash <> es.text_hash
                    ), c AS (
                        SELECT s.set_id, s.loinc_code, s.title_norm, s.occurrence, s.title,
                               s.safety_loinc,
                               CASE WHEN s.change = 'section_changed' AND l.vb = l.ve
                                    THEN 'processing_change' ELSE s.change END AS change,
                               l.vb, l.ve, l.eff
                          FROM sec s JOIN both_l l ON l.set_id = s.set_id
                        UNION ALL
                        SELECT l.set_id, NULL, NULL, NULL, NULL, NULL, 'version_only', l.vb,
                               l.ve, l.eff
                          FROM both_l l
                         WHERE l.vb <> l.ve
                           AND NOT EXISTS (SELECT 1 FROM sec s WHERE s.set_id = l.set_id)
                        UNION ALL
                        SELECT bl.set_id, NULL, NULL, NULL, NULL, NULL, 'label_removed', bl.v,
                               NULL, NULL
                          FROM bl
                         WHERE NOT EXISTS (SELECT 1 FROM el WHERE el.set_id = bl.set_id)
                        UNION ALL
                        SELECT el.set_id, NULL, NULL, NULL, NULL, NULL, 'label_added', NULL,
                               el.v, el.eff
                          FROM el
                         WHERE NOT EXISTS (SELECT 1 FROM bl WHERE bl.set_id = el.set_id)
                    ), k AS (
                        SELECT c.*, c.safety_loinc IS NOT NULL AS safety,
                               coalesce(c.eff < $2, false) AS early,
                               (SELECT ab.title FROM episteme.article_body ab
                                 WHERE ab.source = 'dailymed'
                                   AND ab.article_id = 'dailymed:' || c.set_id
                                 LIMIT 1) AS product
                          FROM c
                    )
                    SELECT coalesce(jsonb_agg(jsonb_build_object(
                               'region', 'us',
                               'set_id', k.set_id,
                               'product', k.product,
                               'loinc_code', k.loinc_code,
                               'title', k.title,
                               'change', k.change,
                               'safety_section', k.safety,
                               'spl_version_before', k.vb,
                               'spl_version_after', k.ve,
                               'effective_date', to_char(k.eff, 'YYYY-MM-DD'),
                               'effective_before_period', k.early,
                               'base_release', %L,
                               'end_release', %L,
                               'notes', CASE WHEN k.early THEN jsonb_build_array($3)
                                             ELSE '[]'::jsonb END
                                        || CASE WHEN k.change = 'processing_change'
                                                THEN jsonb_build_array($5)
                                                ELSE '[]'::jsonb END,
                               'text', coalesce(k.product || ' ', '') || k.set_id || ' '
                                   || replace(k.change, '_', ' ')
                                   || CASE WHEN k.loinc_code IS NULL THEN ''
                                           ELSE ': section ' || k.loinc_code || ' '
                                                || coalesce(nullif(k.title, ''), '(no title)')
                                      END
                                   || ', SPL version ' || coalesce(k.vb::text, 'none')
                                   || ' to ' || coalesce(k.ve::text, 'none')
                                   || ', effective '
                                   || coalesce(to_char(k.eff, 'YYYY-MM-DD'), 'unknown'),
                               'method', 'computed',
                               'confidence', 1.0,
                               'confidence_basis', $4,
                               'source', %L,
                               'release_id', %L,
                               'source_file', NULL,
                               'record_key', 'dailymed:' || k.set_id
                                   || coalesce('#' || k.loinc_code || '#' || k.title_norm
                                               || '#' || k.occurrence::text, ''),
                               'jurisdiction', 'US',
                               'licence', episteme_api_internal.licence_for('dailymed'))
                           ORDER BY k.safety DESC, k.set_id COLLATE "C",
                                    k.loinc_code COLLATE "C" NULLS FIRST,
                                    k.title_norm COLLATE "C" NULLS FIRST,
                                    k.occurrence NULLS FIRST), '[]'::jsonb)
                      FROM k
                    $q$, v_base, v_end, v_base, v_end, v_base, v_end, v_base, v_end,
                       c_dataset, v_end)
                   INTO v_us_rows
                  USING v_uniis, p_from, c_early, c_rule, c_proc;
                IF v_us_rows @> jsonb_build_array(
                       jsonb_build_object('change', 'processing_change')) THEN
                    v_notes := v_notes || c_proc;
                END IF;
            END IF;
        END IF;

        -- EU: the EMA medicines releases that bracket the period.
        IF clock_timestamp() >= v_deadline THEN
            v_spent := true;
            EXIT work;
        END IF;
        IF to_regclass('episteme.reg_record') IS NOT NULL
           AND to_regclass('episteme.reg_release') IS NOT NULL THEN
            SELECT array_agg(rr.release_id ORDER BY rr.release_id COLLATE "C") INTO v_eu_kept
              FROM episteme.reg_release rr
             WHERE rr.dataset = c_eu AND rr.status = 'loaded';
        END IF;
        IF coalesce(cardinality(v_eu_kept), 0) = 0 THEN
            v_missing := v_missing || c_eu;
            EXIT work;
        END IF;
        -- A monthly id (YYYY-MM) sorts before every day of its month (COLLATE "C").
        SELECT max(k COLLATE "C") INTO v_eu_end
          FROM unnest(v_eu_kept) AS t(k) WHERE k <= to_char(p_to, 'YYYY-MM-DD') COLLATE "C";
        IF v_eu_end IS NULL THEN
            v_notes := v_notes || format('EU: no release on or before %s',
                                         to_char(p_to, 'YYYY-MM-DD'));
            EXIT work;
        END IF;
        SELECT max(k COLLATE "C") INTO v_eu_base
          FROM unnest(v_eu_kept) AS t(k) WHERE k <= to_char(p_from, 'YYYY-MM-DD') COLLATE "C";
        IF v_eu_base IS NULL THEN
            v_eu_base := v_eu_kept[1];
            v_notes := v_notes || format('EU history starts %s', v_eu_base);
        END IF;
        v_epar := ARRAY[]::text[];
        IF cardinality(v_uniis) > 0
           AND to_regclass('episteme.label_substance') IS NOT NULL
           AND to_regclass('episteme.articles') IS NOT NULL THEN
            SELECT coalesce(array_agg(DISTINCT a.source_record_id), ARRAY[]::text[]) INTO v_epar
              FROM episteme.label_substance ls
              JOIN episteme.articles a ON a.source = 'ema_epar' AND a.id = ls.article_id
             WHERE ls.unii = ANY (v_uniis) AND starts_with(ls.article_id, 'ema_epar:')
               AND coalesce(a.source_record_id, '') <> '';
        END IF;
        FOR r IN EXECUTE format($q$
            SELECT e.record_key, e.payload, e.source_file, b.payload AS pb
              FROM episteme.reg_record e
              LEFT JOIN episteme.reg_record b
                     ON b.dataset = %L AND b.release_id = %L AND b.record_key = e.record_key
             WHERE e.dataset = %L AND e.release_id = %L
               AND (e.substance_names && $1 OR e.record_key = ANY ($2))
             ORDER BY e.record_key COLLATE "C"
            $q$, c_eu, v_eu_base, c_eu, v_eu_end)
            USING v_names, v_epar
        LOOP
            v_lu := episteme_api_internal.dmy_date(r.payload ->> 'last_updated_date');
            IF NOT (r.pb IS NULL
                    OR (r.payload ->> 'revision_number') IS DISTINCT FROM
                       (r.pb ->> 'revision_number')
                    OR (r.payload ->> 'last_updated_date') IS DISTINCT FROM
                       (r.pb ->> 'last_updated_date')
                    OR coalesce(v_lu BETWEEN p_from AND p_to, false)) THEN
                CONTINUE;
            END IF;
            v_basis := CASE WHEN r.record_key = ANY (v_epar) THEN 'epar' ELSE 'name' END;
            v_eu_rows := v_eu_rows || jsonb_build_array(jsonb_build_object(
                'region', 'eu',
                'set_id', NULL,
                'product', r.payload ->> 'name_of_medicine',
                'loinc_code', NULL,
                'title', NULL,
                'change', 'eu_revised',
                'safety_section', false,
                'spl_version_before', NULL,
                'spl_version_after', NULL,
                'effective_date', to_char(v_lu, 'YYYY-MM-DD'),
                'effective_before_period', coalesce(v_lu < p_from, false),
                'base_release', v_eu_base,
                'end_release', v_eu_end,
                'product_number', r.record_key,
                'revision_number', r.payload ->> 'revision_number',
                'revision_number_before', r.pb ->> 'revision_number',
                'last_updated_date', to_char(v_lu, 'YYYY-MM-DD'),
                'match_basis', v_basis,
                'notes', CASE WHEN coalesce(v_lu < p_from, false)
                              THEN jsonb_build_array(c_eu_note, c_early)
                              ELSE jsonb_build_array(c_eu_note) END,
                'text', 'EU product information revised on '
                        || coalesce(to_char(v_lu, 'YYYY-MM-DD'), 'unknown date')
                        || ' (revision ' || coalesce(nullif(r.payload ->> 'revision_number', ''),
                                                     'unknown')
                        || '), ' || coalesce(r.payload ->> 'name_of_medicine', '(no name)')
                        || ' ' || r.record_key || ', matched by '
                        || CASE v_basis WHEN 'epar' THEN 'EPAR' ELSE 'name' END,
                'method', 'computed',
                'confidence', 1.0,
                'confidence_basis', c_eu_basis,
                'source', c_eu,
                'release_id', v_eu_end,
                'source_file', r.source_file,
                'record_key', r.record_key,
                'jurisdiction', 'EU',
                'licence', episteme_api_internal.licence_for(c_eu)));
        END LOOP;
        IF jsonb_array_length(v_eu_rows) > 0 THEN
            v_notes := v_notes || c_eu_note;
        END IF;
    END work;

    IF v_spent THEN
        v_us_rows := '[]'::jsonb;
        v_eu_rows := '[]'::jsonb;
        v_notes := ARRAY[format('not run: time budget of %s ms spent; no partial result',
                                v_budget)];
    END IF;
    v_rows := v_us_rows || v_eu_rows;
    RETURN jsonb_build_object(
        'rows', v_rows,
        'notes', to_jsonb(v_notes),
        'matched', jsonb_array_length(v_rows),
        'missing', to_jsonb(v_missing),
        'provenance', jsonb_build_object(
            'change_rule', c_rule,
            'period', jsonb_build_object('from', to_char(p_from, 'YYYY-MM-DD'),
                                         'to', to_char(p_to, 'YYYY-MM-DD')),
            'us', jsonb_build_object('dataset', c_dataset, 'base_release', v_base,
                                     'end_release', v_end,
                                     'kept_releases', to_jsonb(coalesce(v_kept,
                                                                        ARRAY[]::text[]))),
            'eu', jsonb_build_object('dataset', c_eu, 'base_release', v_eu_base,
                                     'end_release', v_eu_end),
            'safety_loinc', to_jsonb(c_safety),
            'settings', jsonb_build_object('time_budget_ms', v_budget)));
END
$$;

-- Public, capped (family 'label_changes'): the result of the complete function with the
-- first limit_for('label_changes') rows, then the note 'truncated: <kept> of <total>';
-- matched is the number of rows returned.
CREATE OR REPLACE FUNCTION episteme_api.label_changes(
    p_substance_key bigint, p_from date, p_to date)
RETURNS jsonb
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_out   jsonb := episteme_api_internal.label_changes(p_substance_key, p_from, p_to);
    v_limit int := episteme_api_internal.limit_for('label_changes');
    v_total int := jsonb_array_length(v_out -> 'rows');
BEGIN
    IF v_total > v_limit THEN
        v_out := jsonb_set(v_out, '{rows}',
                           (SELECT jsonb_agg(t.x ORDER BY t.i)
                              FROM jsonb_array_elements(v_out -> 'rows') WITH ORDINALITY
                                   AS t(x, i)
                             WHERE t.i <= v_limit));
        v_out := jsonb_set(v_out, '{notes}',
                           (v_out -> 'notes')
                           || to_jsonb(format('truncated: %s of %s', v_limit, v_total)));
        v_out := jsonb_set(v_out, '{matched}', to_jsonb(v_limit));
    END IF;
    RETURN v_out;
END
$$;

-- Passage search, articles first (migration 0021; the body of 0022): passage_candidates.
-- Its text routes read the operator indexes article_body_pmc_fts_idx,
-- article_body_pubmed_fts_idx and article_body_pubmed_year_idx (fts_index); without them
-- the route is not run.
-- -----------------------------------------------------------------------------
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
    v_pchunk    int := GREATEST(episteme_api_internal.limit_for('probe_chunk'), 1);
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

-- -----------------------------------------------------------------------------
-- Ownership + grants
--   Ownership follows from running this file as episteme_sys_admin. The runtime
--   role episteme_app gets full DML on every table, then UPDATE/DELETE is
--   revoked on _audit and each of its partitions so the audit trail is
--   append-only (INSERT + SELECT) for the application.
-- -----------------------------------------------------------------------------
GRANT USAGE ON SCHEMA episteme TO episteme_app;

GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA episteme TO episteme_app;
ALTER DEFAULT PRIVILEGES FOR ROLE episteme_sys_admin IN SCHEMA episteme
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO episteme_app;

GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA episteme TO episteme_app;
ALTER DEFAULT PRIVILEGES FOR ROLE episteme_sys_admin IN SCHEMA episteme
    GRANT USAGE, SELECT ON SEQUENCES TO episteme_app;

REVOKE UPDATE, DELETE ON episteme._audit           FROM episteme_app;
REVOKE UPDATE, DELETE ON episteme._audit_202609    FROM episteme_app;
REVOKE UPDATE, DELETE ON episteme._audit_202610    FROM episteme_app;
REVOKE UPDATE, DELETE ON episteme._audit_default   FROM episteme_app;
