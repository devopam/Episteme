"""Marker checks that prove a migration was applied (ruling R8).

``episteme._migrations`` is not reliable: migrations were applied by hand, so the
production table is empty and ``episteme_test`` has none. ``missing_markers``
therefore never reads ``_migrations``. It checks the objects each migration
creates, read-only (``to_regclass``, ``information_schema.columns``,
``pg_indexes``).

A marker is ``table:<schema>.<name>``, ``column:<schema>.<table>.<column>``,
``index:<schema>.<name>``, ``virtual:<schema>.<table>.<column>`` (the column is a
VIRTUAL generated column, ``pg_attribute.attgenerated = 'v'``) or
``function:<schema>.<name>(<argument types>)`` (found in ``pg_proc`` by name and exact
argument types, so another overload does not count; catalogs only, because the app role
has no USAGE on ``episteme_api``) or
``function_body:<schema>.<name>(<argument types>):<text>`` (that function exists and its
body, ``pg_proc.prosrc``, contains ``<text>``: it tells a migration that only replaces a
function body from the one before it). Every migration
file needs an entry (a test enforces it). Note: the 0004 indexes are dropped on
purpose during a bulk load, so 0004 can show as missing while a load is in
progress.

Production's ``episteme._migrations`` table is empty because migrations were
applied by hand, which is why the check uses objects.

To add a migration: add its file name to ``MIGRATION_MARKERS`` with 1-3 markers,
or, if production does not have it on purpose, to ``DEFERRED_MIGRATIONS`` with the
reason. A deferred migration is reported on stderr and never counts as missing.
Every ``*.sql`` file needs one of the two (a test enforces it).
"""

from __future__ import annotations

from typing import Any

MIGRATION_MARKERS: dict[str, list[str]] = {
    "0001_add_chunk_vector_columns.sql": [
        "column:episteme.chunks.embedding",
        "column:episteme.chunks.chunk_tsv",
    ],
    "0002_container_and_book_parts.sql": [
        "column:episteme.articles.container_id",
        "table:episteme.articles_bookshelf",
        "table:episteme.article_parts",
    ],
    "0003_mesh_hierarchy.sql": [
        "table:episteme.mesh_hierarchy",
        "index:episteme.mesh_hierarchy_uq",
    ],
    "0004_articles_load_indexes.sql": [
        "index:episteme.articles_source_file_idx",
        "index:episteme.articles_id_idx",
    ],
    "0005_bulk_index_state.sql": ["table:episteme._bulk_index_state"],
    "0006_pubmed_graph.sql": [
        "table:episteme.article_facets",
        "table:episteme._graph_lineage",
        "column:episteme.article_cites.dst_doi",
    ],
    "0007_pubmed_partition.sql": [
        "table:episteme.articles_pubmed",
        "table:episteme.article_body_pubmed",
    ],
    "0008_pmc_bookshelf_default_partition.sql": [
        "table:episteme.articles_pmc_default",
        "table:episteme.articles_bookshelf_default",
    ],
    "0009_apollo_pubchem_partitions.sql": [
        "table:episteme.articles_apollo",
        "table:episteme.articles_pubchem",
    ],
    "0010_regulatory_sources.sql": [
        "table:episteme.reg_record",
        "table:episteme.faers_drug",
        "table:episteme.label_substance",
    ],
    "0011_label_section_ordinal.sql": [
        "column:episteme.label_section.ordinal",
        "column:episteme.label_section.product",
    ],
    "0012_openalex_partitions.sql": [
        "table:episteme.article_body_openalex",
        "index:episteme.articles_pubmed_doi_lower_idx",
        "index:episteme.articles_pmc_doi_lower_idx",
    ],
    "0013_reference_codes.sql": [
        "table:episteme.code_system",
        "table:episteme.code",
        "index:episteme.code_system_one_latest_idx",
    ],
    "0014_article_text_virtual.sql": [
        "column:episteme.article_body.text_override",
        "virtual:episteme.article_body.text",
    ],
    "0015_api_layer.sql": [
        "table:episteme_api_internal.source_subset",
        "table:episteme_api_internal.result_limit",
        "table:episteme.faers_moiety_quarter_outcome",
    ],
    "0016_api_perf.sql": ["function:episteme_api_internal.year_windows(int, int, int, int)"],
    "0017_api_no_timeouts.sql": ["table:episteme.mesh_qualifier"],
    "0018_question_terms.sql": ["table:episteme.mesh_term", "table:episteme.mesh_term_vec"],
    "0019_passages.sql": [
        "table:episteme.article_passage",
        "function:episteme_api.search_passages(text[], boolean)",
    ],
    "0020_label_history.sql": [
        "table:episteme.label_section_release",
        "table:episteme.label_release",
        "function:episteme_api.label_changes(bigint, date, date)",
    ],
    "0021_passages_articles_first.sql": [
        "function:episteme_api_internal.passage_candidates"
        "(text, text[], tsquery[], jsonb, integer, timestamp with time zone)",
    ],
    # 0022 replaces the body of the 0021 function: its marker reads the body.
    "0022_passages_probe_fence.sql": [
        "function_body:episteme_api_internal.passage_candidates"
        "(text, text[], tsquery[], jsonb, integer, timestamp with time zone)"
        ":limit_for('probe_chunk')",
    ],
    # 0023 replaces the body of search_passages (0019, 0021): its marker reads the body.
    "0023_passage_time_budget.sql": [
        "function_body:episteme_api.search_passages(text[], boolean)"
        ":limit_for('passage_time_budget_ms')",
    ],
    "0024_ontology_terms.sql": [
        "table:episteme.onto_term",
        "table:episteme.onto_term_vec",
        "function:episteme_api.find_terms(text,public.halfvec,text,text[],integer)",
    ],
}

DEFERRED_MIGRATIONS: dict[str, str] = {
    "0001_add_chunk_vector_columns.sql": (
        "needs pgvector and pg_search, which the server does not have; "
        "not applied in production (checked 2026-10-21)"
    ),
}


# Catalog lookup of a function by exact argument types. It needs no USAGE on the
# function's schema (``to_regprocedure`` does, and ``episteme_app`` has none on
# ``episteme_api``). A type that ``to_regtype`` cannot resolve gives a NULL element,
# which never equals the stored ``proargtypes``.
_FUNCTION_FROM = (
    "SELECT 1 FROM pg_catalog.pg_proc p "
    "JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace "
    "WHERE n.nspname = %s AND p.proname = %s "
    "AND p.proargtypes::pg_catalog.oid[] = ARRAY("
    "SELECT pg_catalog.to_regtype(u.t)::pg_catalog.oid "
    "FROM pg_catalog.unnest(%s::pg_catalog.text[]) WITH ORDINALITY AS u(t, o) ORDER BY u.o)"
)


def _split_signature(ref: str, marker: str) -> tuple[str, str, list[str]]:
    """``schema.name(type, type)`` -> (schema, name, [types]). Splits the types on
    top-level commas (a comma inside parentheses, as in ``numeric(10,2)``, stays)."""
    head, paren, rest = ref.partition("(")
    if not paren or not rest.endswith(")") or "." not in head:
        raise ValueError(f"function marker needs <schema>.<name>(<argument types>): {marker}")
    schema, _, name = head.partition(".")
    types: list[str] = []
    depth, start = 0, 0
    body = rest[:-1]
    for i, ch in enumerate(body):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "," and depth == 0:
            types.append(body[start:i].strip())
            start = i + 1
    if body.strip():
        types.append(body[start:].strip())
    return schema, name, types


def _present(cur: Any, marker: str) -> bool:
    kind, _, ref = marker.partition(":")
    if kind == "table":
        cur.execute("SELECT to_regclass(%s) IS NOT NULL", (ref,))
    elif kind == "column":
        schema, table, column = ref.split(".")
        cur.execute(
            "SELECT EXISTS (SELECT 1 FROM information_schema.columns "
            "WHERE table_schema = %s AND table_name = %s AND column_name = %s)",
            (schema, table, column),
        )
    elif kind == "index":
        schema, name = ref.split(".")
        cur.execute(
            "SELECT EXISTS (SELECT 1 FROM pg_indexes WHERE schemaname = %s AND indexname = %s)",
            (schema, name),
        )
    elif kind == "virtual":
        schema, table, column = ref.split(".")
        cur.execute(
            "SELECT EXISTS (SELECT 1 FROM pg_attribute a "
            "JOIN pg_class c ON c.oid = a.attrelid "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = %s AND c.relname = %s AND a.attname = %s "
            "AND a.attgenerated = 'v' AND NOT a.attisdropped)",
            (schema, table, column),
        )
    elif kind == "function":
        schema, name, types = _split_signature(ref, marker)
        cur.execute(
            "SELECT EXISTS (" + _FUNCTION_FROM + ")",
            (schema, name, types),
        )
    elif kind == "function_body":
        signature, sep, text = ref.partition("):")
        if not sep or "(" not in signature or not text:
            raise ValueError(f"function_body marker needs <signature>:<text>: {marker}")
        schema, name, types = _split_signature(signature + ")", marker)
        cur.execute(
            "SELECT EXISTS (" + _FUNCTION_FROM + " AND pg_catalog.strpos(p.prosrc, %s) > 0)",
            (schema, name, types, text),
        )
    else:
        raise ValueError(f"unknown migration marker: {marker}")
    return bool(cur.fetchone()[0])


def missing_markers(conn: Any, names: list[str]) -> dict[str, list[str]]:
    """For each migration in ``names`` with a missing object: the missing markers.
    A name with no entry in ``MIGRATION_MARKERS`` reports ``["no markers defined"]``."""
    out: dict[str, list[str]] = {}
    with conn.cursor() as cur:
        for name in names:
            markers = MIGRATION_MARKERS.get(name)
            if markers is None:
                out[name] = ["no markers defined"]
                continue
            gone = [m for m in markers if not _present(cur, m)]
            if gone:
                out[name] = gone
    return out
