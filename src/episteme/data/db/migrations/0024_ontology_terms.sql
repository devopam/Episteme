-- Migration 0024 -- ontology term search (round 2, part A): onto_term and onto_term_vec
-- tables, then the term functions (Task 5).
-- Idempotent. Apply after 0023, as episteme_sys_admin (owner). One transaction.
-- Design: docs/superpowers/specs/ (SFT round 2, meaning-based ontology search).
--
-- This file grows task by task. Part 1 (below) adds the two tables. Part 2 (Task 5) adds
-- the functions. Like 0018, the tables are not in schema.sql: this file needs pgvector,
-- and schema.sql runs without it. The owner SELECT grants for the new tables
-- come with part 2 (a test requires the grant list to equal the tables the functions read).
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

COMMIT;
