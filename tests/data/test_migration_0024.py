"""Migration 0024 part 1 (onto_term, onto_term_vec): text checks (non-pg)."""

from __future__ import annotations

import re
from pathlib import Path

from episteme.ops import gate_migrations

_DB_DIR = Path(__file__).resolve().parents[2] / "src/episteme/data/db"
_MIGRATION = _DB_DIR / "migrations/0024_ontology_terms.sql"


def test_0024_is_one_transaction_with_vector_guard_and_part_headers():
    text = _MIGRATION.read_text(encoding="utf-8")
    assert text.count("BEGIN;") == 1 and text.rstrip().endswith("COMMIT;")
    assert "0024 needs the vector extension" in text
    assert "Part 1: tables" in text and "Part 2: functions" in text


def test_0024_tables_and_indexes():
    text = _MIGRATION.read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS episteme.onto_term (" in text
    assert "CREATE TABLE IF NOT EXISTS episteme.onto_term_vec (" in text
    assert text.count("CHECK (system IN ('mondo', 'hpo', 'go', 'reactome'))") == 2
    assert re.search(r"embedding\s+halfvec\(768\) NOT NULL", text)
    assert "USING hnsw (embedding halfvec_ip_ops)" in text
    assert "ON episteme.onto_term (text_norm)" in text
    assert text.count("(system, element_id)") == 2
    assert "ON episteme.onto_term_vec (model_revision)" in text


def test_0024_gate_marker():
    assert gate_migrations.MIGRATION_MARKERS["0024_ontology_terms.sql"] == [
        "table:episteme.onto_term",
        "table:episteme.onto_term_vec",
        "function:episteme_api.find_terms(text,public.halfvec,text,text[],integer)",
    ]


# ---------------------------------------------------------------------------
# Part 2: find_terms (text checks)
# ---------------------------------------------------------------------------
def test_0024_seeds_the_terms_limit_like_config():
    from episteme import config

    text = _MIGRATION.read_text(encoding="utf-8")
    block = re.search(
        r"INSERT INTO episteme_api_internal\.result_limit.*?VALUES(.*?)ON CONFLICT", text, re.S
    )
    assert block, "0024 must seed result_limit"
    seeded = {
        m.group(1): (int(m.group(2)), int(m.group(3)))
        for m in re.finditer(r"\('(\w+)',\s*(\d+),\s*(\d+)\)", block.group(1))
    }
    assert seeded == {"terms": config.API_RESULT_LIMITS["terms"]} == {"terms": (10, 50)}


def test_0024_find_terms_functions_and_licences():
    text = _MIGRATION.read_text(encoding="utf-8")
    assert "CREATE OR REPLACE FUNCTION episteme_api_internal.find_terms(" in text
    assert "CREATE OR REPLACE FUNCTION episteme_api.find_terms(" in text
    assert text.count("SECURITY DEFINER") == 2
    assert "'several elements match exactly: '" in text
    for system, licence in (
        ("go", "CC BY (commercial)"),
        ("mondo", "CC BY (commercial)"),
        ("hpo", "unknown (open_metadata)"),
        ("reactome", "CC0 (commercial)"),
        ("mesh", "public_domain (commercial)"),
    ):
        assert re.search(rf"WHEN '{system}'\s+THEN '{re.escape(licence)}'", text), system


def test_0024_function_bodies_read_only_the_listed_tables():
    code = "\n".join(
        ln.split("--", 1)[0] for ln in _MIGRATION.read_text(encoding="utf-8").splitlines()
    )
    read = set(re.findall(r"\b(?:FROM|JOIN)\s+episteme\.([a-z_0-9]+)", code))
    assert read == {"onto_term", "onto_term_vec", "mesh_term", "mesh_term_vec"}
