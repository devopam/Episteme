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
    ]
