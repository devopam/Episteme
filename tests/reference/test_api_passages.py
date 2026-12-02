"""search_passages (migration 0021 body: articles first; 0023: the passage time budget)
and article_passages (0019) on fixture passages, PubMed abstracts and MeSH terms, with
small BM25 indexes built here (pg: episteme_test only, needs the pg_textsearch
extension). The descriptor UIs D92xxxxx and the words are fixture values.

Since 0021 an article qualifies at article level (MeSH indexing in article_mesh, or its
title/abstract text) before its passages are scored: PMC1 names A in its title and is
indexed with B; PMC3 names C (below A) in its title and B in its abstract."""

from __future__ import annotations

import os
import re
import secrets

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.types.json import Jsonb

from episteme.data.db import fts_index
from episteme.reference import api_settings

from ._pbrer_db import DB_DIR, MIGRATIONS, grant_owner

pytestmark = pytest.mark.pg

_A = "D9200001"  # Zymoquartz Syndrome
_B = "D9200002"  # Flurbinex
_C = "D9200003"  # Velmorian Fever, below _A in the tree
_STOP = "D9200004"  # stop words only
_BIG = "D9200005"  # 40 two-word terms: 80 operands, more than one BM25 chunk
# passage_candidates (migration 0021): descriptors and words of their own, so the shared
# rows above match none of them.
_P = "D9200011"  # Quellaric Disease
_Q = "D9200012"  # Brontavex
_P1 = "D9200013"  # Quellaric Palsy, narrower than _P
_RELEASE = "2026"
_SRC = "mesh/desc2026.gz"

_PASS_IDX = "episteme.article_passage_bm25_idx"
_ABS_IDX = "episteme.article_body_pubmed_abstract_bm25_idx"
_YEAR_IDX = "episteme.article_body_pubmed_year_idx"
# The stated limit (spec 3): on every searched result.
_LIMIT_NOTE = "limit: an article that matches only in its body text is not found"
# The text indexes of passage_candidates (operator indexes, not in schema.sql).
_FTS_PARTS = ("article_body_pmc", "article_body_pubmed")
_CREATE_YEAR_IDX = (
    "CREATE INDEX IF NOT EXISTS article_body_pubmed_year_idx "
    "ON episteme.article_body_pubmed USING btree (year)"
)

# (descriptor_ui, term, term_kind, is_preferred, concept_relation)
_TERMS = [
    (_A, "Zymoquartz Syndrome", "name", True, None),
    (_A, "Zymoquartz Syndromes", "entry", False, None),
    (_B, "Flurbinex", "name", True, None),
    (_C, "Velmorian Fever", "name", True, None),
    (_STOP, "The", "name", True, None),
    (_STOP, "AS", "entry", True, None),
    (_BIG, "Velq00 Morandite", "name", True, None),
    *[(_BIG, f"Velq{i:02d} Morandite", "entry", False, None) for i in range(1, 40)],
    (_P, "Quellaric Disease", "name", True, None),
    (_Q, "Brontavex", "name", True, None),
    (_P1, "Quellaric Palsy", "name", True, None),
]
_TREE = [(_A, "C99.100"), (_C, "C99.100.200"), (_B, "D99.100")]

# (article_id, ord, section_path, kind, text)
_PASSAGES = [
    ("pmcid:PMC1", 0, "Title", "title", "Zymoquartz syndrome in adults"),
    ("pmcid:PMC1", 1, "Abstract", "abstract", "Adults with zymoquartz syndrome were enrolled."),
    ("pmcid:PMC1", 2, "Methods > Drugs", "paragraph", "Flurbinex was given twice daily."),
    ("pmcid:PMC1", 3, "Methods > Sites", "paragraph", "Three hospitals took part in the study."),
    ("pmcid:PMC2", 0, "Body", "paragraph", "A case report of zymoquartz syndrome in a child."),
    ("pmcid:PMC3", 0, "Body", "paragraph", "An outbreak of velmorian fever was described."),
    ("pmcid:PMC3", 1, "Results", "paragraph", "Flurbinex shortened the velmorian fever."),
    # _BIG: terms from the first and the second chunk, a lone word, an unrelated text.
    ("pmcid:PMC9", 0, "Body", "paragraph", "Velq03 morandite was found in two samples."),
    ("pmcid:PMC9", 1, "Body", "paragraph", "Velq37 morandite and velq38 morandite again."),
    ("pmcid:PMC9", 2, "Body", "paragraph", "Morandite alone, without the prefix word."),
    ("pmcid:PMC9", 3, "Body", "paragraph", "Velq21 is named here without the other word."),
    ("pmcid:PMC9", 4, "Body", "paragraph", "Flurbinex was not used in these samples."),
    ("pmcid:PMC8", 0, "Body", "paragraph", "A velq39 morandite case."),
]
# (pmcid, pmid, title, abstract)
_PMC = [
    ("PMC1", "12", "Zymoquartz syndrome in adults", None),
    ("PMC2", "14", "Zymoquartz syndrome in a child", None),
    ("PMC3", None, "Velmorian fever outbreak", "Flurbinex shortened the fever."),
    ("PMC8", None, "Velq case", None),
    ("PMC9", None, "Morandite samples", None),
]
# (pmid, descriptor_ui): the MeSH indexing of PubMed records (article_mesh). PMC1's
# record (12) is indexed with B: PMC1 qualifies for [A, B] (A by title, B by MeSH).
_MESH = [("12", _B)]
# (pmid, pmcid, title, abstract)
_PUBMED = [
    ("11", None, "Abstract only", "Zymoquartz syndrome treated with flurbinex."),
    ("12", "PMC1", "Zymoquartz syndrome in adults", "Zymoquartz syndrome and flurbinex."),
    ("13", None, "One term only", "Zymoquartz syndrome without the drug."),
    # PMC2's PubMed record: PMC2's passages name A only (not in the [A, B] full-text
    # result), its abstract names A and B.
    ("14", "PMC2", "Zymoquartz syndrome in a child", "Zymoquartz syndrome and flurbinex."),
]


@pytest.fixture(scope="module")
def passages_schema(ref_schema):
    """0007 (the pubmed partitions; schema.sql has none) on the rebuilt schema (ref_schema
    has applied 0019 and 0021), then the text indexes of passage_candidates: the full-text
    GIN indexes of pmc and pubmed and the PubMed year index."""
    conn = psycopg.connect(os.environ["TEST_PG_DSN"], autocommit=False)
    try:
        with conn.cursor() as cur:
            cur.execute((MIGRATIONS / "0007_pubmed_partition.sql").read_text("utf-8"))
        conn.commit()
        grant_owner(conn)
    finally:
        conn.close()
    conn = psycopg.connect(os.environ["TEST_PG_DSN"], autocommit=True)
    try:
        with conn.cursor() as cur:
            for part in _FTS_PARTS:
                cur.execute(fts_index.build_sql(part))
            cur.execute(_CREATE_YEAR_IDX)
        yield
        with conn.cursor() as cur:
            for part in _FTS_PARTS:
                cur.execute(
                    f"DROP INDEX CONCURRENTLY IF EXISTS episteme.{fts_index.index_name(part)}"
                )
            cur.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {_YEAR_IDX}")
    finally:
        conn.close()


def _drop_indexes(conn) -> None:
    with conn.cursor() as cur:
        cur.execute(f"DROP INDEX IF EXISTS {_PASS_IDX}")
        cur.execute(f"DROP INDEX IF EXISTS {_ABS_IDX}")
    conn.commit()


def _clear(conn) -> None:
    _drop_indexes(conn)
    with conn.cursor() as cur:
        cur.execute("DELETE FROM episteme.article_passage")
        cur.execute("DELETE FROM episteme.article_body WHERE source IN ('pmc', 'pubmed')")
        cur.execute("DELETE FROM episteme.articles WHERE source IN ('pmc', 'pubmed')")
        cur.execute("DELETE FROM episteme.article_mesh")
        cur.execute("DELETE FROM episteme.mesh_term")
        cur.execute("DELETE FROM episteme.mesh_tree")
    conn.commit()


def _seed(conn) -> None:
    with conn.cursor() as cur:
        for ui, term, kind, pref, rel in _TERMS:
            cur.execute(
                "INSERT INTO episteme.mesh_term (descriptor_ui, term, term_norm, term_kind, "
                "is_preferred, concept_ui, concept_relation, mesh_release, source_file) "
                "VALUES (%s, %s, episteme_api_internal.term_norm(%s), %s, %s, %s, %s, %s, %s)",
                (ui, term, term, kind, pref, "M" + ui[1:], rel, _RELEASE, _SRC),
            )
        cur.executemany(
            "INSERT INTO episteme.mesh_tree (descriptor_ui, tree_number, source_file) "
            "VALUES (%s, %s, 'mesh/desc2026.gz')",
            _TREE,
        )
        for article_id, ord_, path, kind, text in _PASSAGES:
            cur.execute(
                "INSERT INTO episteme.article_passage (article_id, source, ord, section_path, "
                "kind, text, n_words, source_file) VALUES (%s, 'pmc', %s, %s, %s, %s, %s, %s)",
                (article_id, ord_, path, kind, text, len(text.split()), f"oa/{article_id}.xml"),
            )
        for pmcid, pmid, title, abstract in _PMC:
            cur.execute(
                "INSERT INTO episteme.articles (id, source, source_file, pmid, pmcid, doi, "
                "journal, year, license) VALUES (%s, 'pmc', %s, %s, %s, %s, 'J Test', 2020, "
                "'cc-by')",
                (f"pmcid:{pmcid}", f"oa/{pmcid}.xml", pmid, pmcid, f"10.1/{pmcid.lower()}"),
            )
            cur.execute(
                "INSERT INTO episteme.article_body (article_id, source, year, title, abstract) "
                "VALUES (%s, 'pmc', 2020, %s, %s)",
                (f"pmcid:{pmcid}", title, abstract),
            )
        for pmid, pmcid, title, abstract in _PUBMED:
            cur.execute(
                "INSERT INTO episteme.articles (id, source, source_file, pmid, pmcid, journal, "
                "year, license) VALUES (%s, 'pubmed', 'pubmed/b1.xml', %s, %s, 'J Abs', 2019, "
                "'unknown')",
                (f"pmid:{pmid}", pmid, pmcid),
            )
            cur.execute(
                "INSERT INTO episteme.article_body (article_id, source, year, title, abstract) "
                "VALUES (%s, 'pubmed', 2019, %s, %s)",
                (f"pmid:{pmid}", title, abstract),
            )
        for pmid, ui in _MESH:
            cur.execute(
                "INSERT INTO episteme.article_mesh (pmid, descriptor_ui, descriptor_name, "
                "major_topic, source_file) VALUES (%s, %s, 'x', false, 'pubmed/b1.xml')",
                (pmid, ui),
            )
    conn.commit()


def _build_indexes(conn, *, abstract: bool = True) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "CREATE INDEX article_passage_bm25_idx ON episteme.article_passage "
            "USING bm25 (text) WITH (text_config='english')"
        )
        if abstract:
            cur.execute(
                "CREATE INDEX article_body_pubmed_abstract_bm25_idx "
                "ON episteme.article_body_pubmed USING bm25 "
                "((episteme_api_internal.abstract_doc(title, abstract))) "
                "WITH (text_config='english')"
            )
    conn.commit()


@pytest.fixture
def seeded(passages_schema, ref_db):
    """Fixture rows, no BM25 index yet."""
    api_settings.sync(ref_db)
    _clear(ref_db)
    _seed(ref_db)
    yield ref_db
    ref_db.rollback()
    _clear(ref_db)


@pytest.fixture
def db(seeded):
    _build_indexes(seeded)
    return seeded


def _call(conn, uis, include_narrower=False) -> dict:
    with conn.cursor() as cur:
        cur.execute("SELECT episteme_api.search_passages(%s::text[], %s)", (uis, include_narrower))
        (out,) = cur.fetchone()
    conn.rollback()
    return out


def _ids(out, tier=None) -> list[str]:
    seen: list[str] = []
    for r in out["rows"]:
        if (tier is None or r["tier"] == tier) and r["article_id"] not in seen:
            seen.append(r["article_id"])
    return seen


def _set_limit(conn, family: str, value: int) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE episteme_api_internal.result_limit SET default_limit = %s, "
            "max_limit = greatest(max_limit, %s) WHERE family = %s",
            (value, value, family),
        )
    conn.commit()


def test_search_passages_article_level_and(db):
    """PMC1 has A (title) and B (MeSH): returned. PMC2 has A only: not."""
    out = _call(db, [_A, _B])
    assert _ids(out, "full_text") == ["pmcid:PMC1"]
    assert "pmcid:PMC2" not in _ids(out)
    assert out["provenance"]["descriptors"] == [_A, _B]


def test_search_passages_passage_any(db):
    """Every PMC1 passage that matches A or B is a candidate, with the descriptors it
    matches; the passage that matches neither is not."""
    out = _call(db, [_A, _B])
    rows = {r["ord"]: r for r in out["rows"] if r["article_id"] == "pmcid:PMC1"}
    assert sorted(rows) == [0, 1, 2]
    assert rows[1]["matched_descriptors"] == [_A]
    assert rows[2]["matched_descriptors"] == [_B]
    assert rows[2]["section_path"] == "Methods > Drugs" and rows[2]["kind"] == "paragraph"
    r = rows[1]
    assert (r["pmid"], r["pmcid"], r["doi"], r["journal"], r["year"], r["license"]) == (
        "12",
        "PMC1",
        "10.1/pmc1",
        "J Test",
        2020,
        "cc-by",
    )
    assert r["title"] == "Zymoquartz syndrome in adults"
    assert all(x["bm25_score"] > 0 for x in out["rows"])


def test_search_passages_tiers_full_text_first(db):
    out = _call(db, [_A, _B])
    tiers = [r["tier"] for r in out["rows"]]
    assert tiers == sorted(tiers, key=lambda t: t != "full_text")
    assert sorted(_ids(out, "abstract")) == ["pmid:11", "pmid:14"]
    abstract = [r for r in out["rows"] if r["article_id"] == "pmid:11"][0]
    assert abstract["section_path"] == "Abstract" and abstract["kind"] == "abstract"
    assert abstract["text"] == "Zymoquartz syndrome treated with flurbinex."
    assert abstract["matched_descriptors"] == [_A, _B]
    # Inside a tier: score descending, then article_id, then ord.
    for tier in ("full_text", "abstract"):
        keys = [
            (-r["bm25_score"], r["article_id"], r["ord"]) for r in out["rows"] if r["tier"] == tier
        ]
        assert keys == sorted(keys)


def test_search_passages_pubmed_dedup(db):
    """pmid:12 is PMC1's PubMed record and PMC1 is in the full-text tier: pmid:12 is not
    shown again. pmid:14 is PMC2's record; PMC2 has passages but is not in the [A, B]
    full-text result (A only, not a candidate), so pmid:14 is shown in the abstract
    tier."""
    out = _call(db, [_A, _B])
    assert "pmid:12" not in _ids(out)
    assert "pmcid:PMC1" in _ids(out, "full_text")
    assert "pmcid:PMC2" not in _ids(out)
    assert "pmid:14" in _ids(out, "abstract")
    # pmid:13 matches A only: not a candidate (every descriptor, article level).
    assert "pmid:13" not in _ids(out)
    # With [A] alone PMC2 is in the full-text result: pmid:14 (and pmid:12) are dropped.
    only_a = _call(db, [_A])
    assert {"pmcid:PMC1", "pmcid:PMC2"} <= set(_ids(only_a, "full_text"))
    assert not {"pmid:12", "pmid:14"} & set(_ids(only_a))
    assert {"pmid:11", "pmid:13"} <= set(_ids(only_a, "abstract"))


def test_search_passages_empty_tsquery_descriptor(db):
    out = _call(db, [_A, _STOP, _B])
    assert f"no searchable terms: {_STOP}" in out["notes"]
    assert out["provenance"]["descriptors"] == [_A, _B]
    assert out["rows"] == _call(db, [_A, _B])["rows"]
    only = _call(db, [_STOP])
    assert only["rows"] == []
    assert f"no searchable terms: {_STOP}" in only["notes"]
    assert only["provenance"]["query"] is None


def test_search_passages_include_narrower_adds_child(db):
    """PMC3 names the child descriptor C (below A) and B: found only with narrower terms."""
    assert "pmcid:PMC3" not in _ids(_call(db, [_A, _B]))
    out = _call(db, [_A, _B], include_narrower=True)
    assert "pmcid:PMC3" in _ids(out, "full_text")
    assert f"narrower added to {_A}: {_C}" in out["notes"]
    assert out["provenance"]["added_narrower"] == {_A: [_C]}
    assert out["provenance"]["settings"]["narrower_max"] >= 1
    rows = [r for r in out["rows"] if r["article_id"] == "pmcid:PMC3"]
    assert {tuple(r["matched_descriptors"]) for r in rows} >= {(_A, _B)}


def test_search_passages_narrower_cap(db):
    _set_limit(db, "narrower_max", 1)
    try:
        with db.cursor() as cur:
            cur.execute(
                "INSERT INTO episteme.mesh_tree (descriptor_ui, tree_number, source_file) "
                "VALUES (%s, 'C99.100.300', 'mesh/desc2026.gz')",
                (_B,),
            )
        db.commit()
        out = _call(db, [_A], include_narrower=True)
    finally:
        api_settings.sync(db)
    assert out["provenance"]["added_narrower"] == {_A: [_B]}
    assert "capped: narrower descriptors, first 1 added" in out["notes"]


def test_search_passages_missing_index_note(seeded):
    _build_indexes(seeded, abstract=False)
    out = _call(seeded, [_A, _B])
    assert f"missing index: {_ABS_IDX}" in out["notes"]
    assert _ids(out, "abstract") == []
    assert _ids(out, "full_text") == ["pmcid:PMC1"]
    _drop_indexes(seeded)
    none = _call(seeded, [_A, _B])
    assert none["rows"] == []
    assert f"missing index: {_PASS_IDX}" in none["notes"]
    assert f"missing index: {_ABS_IDX}" in none["notes"]
    assert _LIMIT_NOTE in none["notes"]


def test_search_passages_repeatable(db):
    first = _call(db, [_A, _B], include_narrower=True)
    second = _call(db, [_A, _B], include_narrower=True)
    assert first == second
    assert first["rows"]


def test_search_passages_rank_text_distinct(db):
    """Each word once; words with the same stem once (Syndrome, Syndromes)."""
    out = _call(db, [_A, _B])
    words = out["provenance"]["rank_text"].split(" ")
    assert len(words) == len(set(words))
    assert out["provenance"]["rank_text"] == "flurbinex syndrome zymoquartz"
    assert out["provenance"]["indexes"] == {"full_text": _PASS_IDX, "abstract": _ABS_IDX}
    assert f"terms used: {_A} Zymoquartz Syndrome; query: " in out["notes"][0]


def test_search_passages_capped_candidates(db):
    """[A]: two full-text candidates (PMC1, PMC2, same year) and four PubMed records (all
    2019). Cap 1: the newest by article_id of each tier, and the capped notes."""
    y = _year_now(db)
    roomy = _call(db, [_A])
    assert roomy["provenance"]["candidate_articles"] == {"full_text": 2, "abstract": 4}
    assert roomy["provenance"]["year_bands"] == _band_of(y, None)
    assert roomy["provenance"]["settings"]["candidate_articles"] == 500
    assert "passage_scan" not in roomy["provenance"]["settings"]
    assert "index_chunks" not in roomy["provenance"]
    assert not [n for n in roomy["notes"] if "newest articles" in n]
    _set_limit(db, "candidate_articles", 1)
    try:
        out = _call(db, [_A])
    finally:
        api_settings.sync(db)
    assert "capped: 1 newest articles of full_text" in out["notes"]
    assert "capped: 1 newest articles of abstract" in out["notes"]
    assert _ids(out, "full_text") == ["pmcid:PMC1"]
    assert _ids(out, "abstract") == ["pmid:11"]
    assert out["provenance"]["candidate_articles"] == {"full_text": 1, "abstract": 1}
    assert out["provenance"]["year_bands"] == _band_of(y, 2019)
    assert out["provenance"]["settings"]["candidate_articles"] == 1


def _add_passage(conn, article_id: str, ord_: int, text: str) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO episteme.article_passage (article_id, source, ord, section_path, "
            "kind, text, n_words, source_file) VALUES (%s, 'pmc', %s, 'Results', "
            "'paragraph', %s, %s, 'oa/extra.xml')",
            (article_id, ord_, text, len(text.split())),
        )
    conn.commit()


def test_search_passages_mesh_only_article(seeded):
    """PMC5 is indexed with A (article_mesh); its title and abstract do not name A. One
    paragraph names A's entry term: that paragraph is returned, basis {A: mesh}. Its
    other paragraph matches no descriptor and is not returned."""
    y = _year_now(seeded)
    _add_pmc(seeded, "PMC5", "15", y, "Nothing relevant here.", [_A])
    _add_passage(seeded, "pmcid:PMC5", 1, "Two zymoquartz syndromes were seen.")
    _build_indexes(seeded)
    out = _call(seeded, [_A])
    rows = [r for r in out["rows"] if r["article_id"] == "pmcid:PMC5"]
    assert [(r["tier"], r["ord"]) for r in rows] == [("full_text", 1)]
    assert rows[0]["basis"] == {_A: "mesh"}
    assert rows[0]["matched_descriptors"] == [_A]
    assert rows[0]["bm25_score"] > 0


def test_search_passages_body_only_match_not_found(seeded):
    """Spec 3 limit: PMC6 names A only in a passage (no MeSH indexing, no title or
    abstract match). It is not found, although the passage matches A."""
    y = _year_now(seeded)
    _add_pmc(seeded, "PMC6", None, y, "Nothing relevant here.")
    _add_passage(seeded, "pmcid:PMC6", 1, "Zymoquartz syndrome in the body only.")
    _build_indexes(seeded)
    with seeded.cursor() as cur:
        cur.execute(
            "SELECT to_tsvector('english', p.text) @@ "
            "episteme_api_internal.descriptor_tsquery(%s) FROM episteme.article_passage p "
            "WHERE p.article_id = 'pmcid:PMC6' AND p.ord = 1",
            (_A,),
        )
        assert cur.fetchone() == (True,)
    seeded.rollback()
    out = _call(seeded, [_A])
    assert "pmcid:PMC6" not in _ids(out)
    assert {"pmcid:PMC1", "pmcid:PMC2"} <= set(_ids(out, "full_text"))


def test_search_passages_basis_on_rows(db):
    """Every row carries its article's basis, one key per searched descriptor, the same
    on every row of one article."""
    out = _call(db, [_A, _B])
    assert out["rows"]
    for r in out["rows"]:
        assert set(r["basis"]) == {_A, _B}, r["article_id"]
    pmc1 = [r["basis"] for r in out["rows"] if r["article_id"] == "pmcid:PMC1"]
    assert len(pmc1) == 3 and all(b == {_A: "text", _B: "mesh"} for b in pmc1)
    abstract = [r["basis"] for r in out["rows"] if r["article_id"] == "pmid:11"]
    assert abstract == [{_A: "text", _B: "text"}]
    # With narrower terms PMC3 qualifies: A through C in its title, B in its abstract.
    wide = _call(db, [_A, _B], include_narrower=True)
    pmc3 = [r["basis"] for r in wide["rows"] if r["article_id"] == "pmcid:PMC3"]
    assert pmc3 and all(b == {_A: "text", _B: "text"} for b in pmc3)


def test_search_passages_missing_text_index_note(db):
    """Without the PubMed year index the abstract text route is not run: the note names
    the index once, no error; the full-text tier is unchanged."""
    with db.cursor() as cur:
        cur.execute(f"DROP INDEX {_YEAR_IDX}")
    db.commit()
    try:
        out = _call(db, [_A, _B])
    finally:
        with db.cursor() as cur:
            cur.execute(_CREATE_YEAR_IDX)
        db.commit()
    assert out["notes"].count(f"missing index: {_YEAR_IDX}") == 1
    assert _ids(out, "full_text") == ["pmcid:PMC1"]
    # The fixture records have no MeSH names: no abstract candidate without the text route.
    assert _ids(out, "abstract") == []
    assert f"missing index: {_YEAR_IDX}" not in _call(db, [_A, _B])["notes"]


def _scoring_template(index_arg: str) -> str:
    """The format() template of a search_passages scoring query, as the SQL string value."""
    text = (MIGRATIONS / "0021_passages_articles_first.sql").read_text("utf-8")
    body = text[text.index("CREATE OR REPLACE FUNCTION episteme_api.search_passages(") :]
    m = re.search(
        r"EXECUTE pg_catalog\.format\(\s*'((?:[^']|'')*)',\s*v_ext, v_rank, " + index_arg, body
    )
    assert m, index_arg
    return m.group(1).replace("''", "'")


def test_search_passages_no_seqscan_plan(db):
    """The scoring queries, built as search_passages builds them for [A], read the
    candidate rows by key: the passage primary key, no sequential scan, no BM25 index
    scan of the whole table."""
    out = _call(db, [_A])
    prov = out["provenance"]
    ids = ["pmcid:PMC1", "pmcid:PMC2"]
    with db.cursor() as cur:
        cur.execute(
            "SELECT quote_ident(n.nspname) FROM pg_extension e "
            "JOIN pg_namespace n ON n.oid = e.extnamespace WHERE e.extname = 'pg_textsearch'"
        )
        (ext,) = cur.fetchone()
        cur.execute("SET LOCAL enable_seqscan = off")
        cur.execute("SET LOCAL default_text_search_config = 'pg_catalog.english'")
        cur.execute(
            "SELECT format(%s, %s::text, %s::text, %s::text, %s::text[], %s::text, %s::int)",
            (
                _scoring_template("c_pass_idx"),
                ext,
                prov["rank_text"],
                _PASS_IDX,
                ids,
                prov["query"],
                200,
            ),
        )
        (passage_sql,) = cur.fetchone()
        cur.execute(
            "SELECT format(%s, %s::text, %s::text, %s::text, %s::text[], %s::int)",
            (
                _scoring_template("c_abs_idx"),
                ext,
                prov["rank_text"],
                _ABS_IDX,
                ["pmid:11", "pmid:13"],
                200,
            ),
        )
        (abstract_sql,) = cur.fetchone()
        cur.execute("EXPLAIN " + passage_sql)
        passage_plan = "\n".join(r[0] for r in cur.fetchall())
        cur.execute("EXPLAIN " + abstract_sql)
        abstract_plan = "\n".join(r[0] for r in cur.fetchall())
        cur.execute(passage_sql)
        (got_ids, got_ords, _scores) = cur.fetchone()
    db.rollback()
    assert "article_passage_pkey" in passage_plan, passage_plan
    assert "Seq Scan on article_passage" not in passage_plan, passage_plan
    assert "Index Scan using article_passage_bm25_idx" not in passage_plan, passage_plan
    assert "Seq Scan" not in abstract_plan, abstract_plan
    assert "_pkey" in abstract_plan, abstract_plan
    assert "Index Scan using article_body_pubmed_abstract_bm25_idx" not in abstract_plan
    # The rebuilt statement gives the rows search_passages returned for [A].
    assert sorted(set(got_ids)) == ids
    assert [(r["article_id"], r["ord"]) for r in out["rows"] if r["tier"] == "full_text"] == [
        (a, o) for a, o in zip(got_ids, got_ords, strict=True)
    ]


def test_search_passages_budget_spent_gives_no_rows(db):
    """Migration 0023: search_passages takes its deadline from passage_time_budget_ms."""
    _set_limit(db, "passage_time_budget_ms", 1)
    try:
        with db.cursor() as cur:
            cur.execute(
                "SELECT episteme_api.search_passages("
                "CASE WHEN s.z IS NOT NULL THEN ARRAY[%s, %s] END, false) "
                "FROM (SELECT pg_sleep(0.05) IS NULL) AS s(z)",
                (_A, _B),
            )
            (out,) = cur.fetchone()
        db.rollback()
    finally:
        api_settings.sync(db)
    assert out["rows"] == []
    assert out["notes"][-1] == "not run: time budget; search with fewer terms"
    # No counts of partial work (finding 8); the limit note stays (a searched result).
    assert out["provenance"]["candidate_articles"] == {"full_text": 0, "abstract": 0}
    assert out["provenance"]["year_bands"] == 0
    assert not [n for n in out["notes"] if n.startswith("capped:")]
    assert _LIMIT_NOTE in out["notes"]


def test_search_passages_ignores_the_lookup_budget(db):
    """Migration 0023: time_budget_ms (the other lookups) does not stop search_passages;
    provenance settings shows the passage budget under both keys."""
    want = _call(db, [_A, _B])
    # The 0023 seed is 45000. The database needs `api_settings sync` after the migrations
    # to hold the config value (owner 2026-12-02).
    assert want["provenance"]["settings"]["passage_time_budget_ms"] == 110000
    assert want["provenance"]["settings"]["time_budget_ms"] == 110000
    _set_limit(db, "time_budget_ms", 1)
    try:
        with db.cursor() as cur:
            cur.execute(
                "SELECT episteme_api.search_passages("
                "CASE WHEN s.z IS NOT NULL THEN ARRAY[%s, %s] END, false) "
                "FROM (SELECT pg_sleep(0.05) IS NULL) AS s(z)",
                (_A, _B),
            )
            (out,) = cur.fetchone()
        db.rollback()
    finally:
        api_settings.sync(db)
    assert "not run: time budget; search with fewer terms" not in out["notes"]
    assert out["rows"] == want["rows"]


def test_search_passages_refusals(db):
    assert _call(db, None)["notes"] == ["no descriptors given"]
    assert _call(db, [f"D{i:07d}" for i in range(21)])["notes"] == [
        "at most 20 descriptors per search"
    ]
    out = _call(db, ["D0000000", _A])
    assert out["notes"][0] == "unknown descriptor: D0000000"
    assert out["rows"] == _call(db, [_A])["rows"]


def test_search_passages_limit_note(db):
    """Finding 5: every searched result has the limit note once, after the descriptor
    notes; a refusal or a result without a searchable descriptor has none."""
    out = _call(db, [_A, _B], include_narrower=True)
    assert out["notes"].count(_LIMIT_NOTE) == 1
    i = out["notes"].index(_LIMIT_NOTE)
    assert all(n.startswith(("terms used: ", "narrower added to ")) for n in out["notes"][:i])
    assert out["notes"][0].startswith("terms used: ")
    for uis in (None, [], [f"D{i:07d}" for i in range(21)], ["D0000000"], [_STOP]):
        assert _LIMIT_NOTE not in _call(db, uis)["notes"], uis
    assert _call(db, ["D0000000", _A])["notes"].count(_LIMIT_NOTE) == 1


def test_search_passages_mesh_only_record_scores_zero(seeded):
    """Ruling R7: a PubMed record indexed with P (articles.mesh) whose title and abstract
    do not name P is returned in the abstract tier with BM25 score 0 and no matched
    descriptor; its basis is {P: mesh}."""
    y = _year_now(seeded)
    _add_pubmed(seeded, "985", y, "Nothing relevant here.", ["Quellaric Disease"])
    _build_indexes(seeded)
    out = _call(seeded, [_P])
    rows = [r for r in out["rows"] if r["article_id"] == "pmid:985"]
    assert [(r["tier"], r["ord"]) for r in rows] == [("abstract", 0)]
    assert rows[0]["bm25_score"] == 0
    assert rows[0]["matched_descriptors"] == []
    assert rows[0]["basis"] == {_P: "mesh"}
    assert rows[0]["text"] == "Nothing relevant here."


def test_article_passages_in_order(db):
    with db.cursor() as cur:
        cur.execute("SELECT episteme_api.article_passages(%s)", ("pmcid:PMC1",))
        (out,) = cur.fetchone()
        cur.execute("SELECT episteme_api.article_passages(%s)", ("pmcid:PMC404",))
        (missing,) = cur.fetchone()
        cur.execute("SELECT episteme_api.article_passages(%s)", ("pmid:11",))
        (abstract,) = cur.fetchone()
    db.rollback()
    assert [r["ord"] for r in out["rows"]] == [0, 1, 2, 3]
    assert [r["section_path"] for r in out["rows"]] == [p[2] for p in _PASSAGES[:4]]
    assert out["rows"][3]["text"] == "Three hospitals took part in the study."
    art = out["article"]
    assert (art["pmcid"], art["pmid"], art["doi"], art["license"]) == (
        "PMC1",
        "12",
        "10.1/pmc1",
        "cc-by",
    )
    assert out["notes"] == []
    assert missing["rows"] == [] and missing["notes"] == ["article not found: pmcid:PMC404"]
    # An abstract-only PubMed record reads as one Abstract passage.
    assert [(r["section_path"], r["kind"], r["text"]) for r in abstract["rows"]] == [
        ("Abstract", "abstract", "Zymoquartz syndrome treated with flurbinex.")
    ]


def test_search_terms_unchanged_after_refactor(db):
    """search_terms gives the same result with the 0018 body (inline term loop) and the
    0019 body (descriptor_tsquery). The existing 0018 tests (test_api_search_terms) run on
    the 0019 body too."""
    query = (
        "SELECT kind, article_id, source, note FROM episteme_api_internal.search_terms("
        "%s::text[], ARRAY['pmc', 'dailymed'], NULL)"
    )
    params = ([_A, _STOP, "D0000000", _B, _C],)

    def run() -> list[tuple]:
        with db.cursor() as cur:
            cur.execute(query, params)
            rows = cur.fetchall()
        db.rollback()
        return rows

    new = run()
    with db.cursor() as cur:
        cur.execute((MIGRATIONS / "0018_question_terms.sql").read_text("utf-8"))
    db.commit()
    try:
        old = run()
    finally:
        with db.cursor() as cur:
            cur.execute((MIGRATIONS / "0019_passages.sql").read_text("utf-8"))
            # 0019 replaces search_passages: the later bodies again.
            for name in (
                "0021_passages_articles_first.sql",
                "0022_passages_probe_fence.sql",
                "0023_passage_time_budget.sql",
            ):
                cur.execute((MIGRATIONS / name).read_text("utf-8"))
        db.commit()
        grant_owner(db)
    assert new == old
    assert any(n and n.startswith(f"terms used: {_A} ") for _, _, _, n in new)


# ---------------------------------------------------------------------------
# The reader role (as test_api_roles: a throwaway LOGIN member of episteme_api_reader).
# ---------------------------------------------------------------------------
def _su_dsn() -> str:
    parts = conninfo_to_dict(os.environ["TEST_PG_DSN"])
    with psycopg.connect(make_conninfo(**parts)) as conn:
        if conn.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user").fetchone()[0]:
            return make_conninfo(**parts)
    pw = os.environ.get("POSTGRES_SUPERUSER_PASSWORD")
    if not pw:
        pytest.skip("POSTGRES_SUPERUSER_PASSWORD not set: the grants file needs a superuser")
    parts["user"] = os.environ.get("POSTGRES_SUPERUSER") or "postgres"
    parts["password"] = pw
    return make_conninfo(**parts)


def test_reader_can_call_search_passages(db):
    su_dsn = _su_dsn()
    with psycopg.connect(su_dsn, autocommit=False) as su:
        su.execute((DB_DIR / "grants" / "0015_api_roles.sql").read_text(encoding="utf-8"))
        su.commit()
    grant_owner(db)
    role = f"episteme_api_reader_t_{secrets.token_hex(4)}"
    password = secrets.token_urlsafe(24)
    with psycopg.connect(su_dsn, autocommit=True) as su:
        su.execute(
            sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                sql.Identifier(role), sql.Literal(password)
            )
        )
        su.execute(sql.SQL("GRANT episteme_api_reader TO {}").format(sql.Identifier(role)))
    parts = conninfo_to_dict(os.environ["TEST_PG_DSN"])
    parts.update(user=role, password=password)
    try:
        with psycopg.connect(make_conninfo(**parts), autocommit=False) as reader:
            as_reader = _call(reader, [_A, _B], include_narrower=True)
            with reader.cursor() as cur:
                cur.execute("SELECT episteme_api.article_passages(%s)", ("pmcid:PMC1",))
                (passages,) = cur.fetchone()
            reader.rollback()
    finally:
        with psycopg.connect(su_dsn, autocommit=True) as su:
            su.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
            su.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))
    assert as_reader == _call(db, [_A, _B], include_narrower=True)
    with db.cursor() as cur:
        cur.execute(
            "SELECT has_column_privilege('episteme_api_owner', "
            "'episteme.article_body_pubmed', c, 'SELECT') FROM unnest(ARRAY['title', "
            "'abstract', 'body_text']) AS c"
        )
        cols = [r[0] for r in cur.fetchall()]
        cur.execute(
            "SELECT has_table_privilege('episteme_api_owner', "
            "'episteme.article_body_pubmed', 'SELECT')"
        )
        (table,) = cur.fetchone()
    db.rollback()
    # Only the two columns of the abstract index expression, no table-level read.
    assert cols == [True, True, False] and table is False
    assert _ids(as_reader, "full_text") and _ids(as_reader, "abstract")
    assert len(passages["rows"]) == 4


def test_pipeline_role_writes_pubmed_with_the_abstract_index(db):
    """episteme_app (the PubMed loader) writes article_body_pubmed while the abstract BM25
    index exists: it evaluates abstract_doc (c_app of the roles file). Rolled back."""
    su_dsn = _su_dsn()
    with psycopg.connect(su_dsn, autocommit=False) as su:
        su.execute((DB_DIR / "grants" / "0015_api_roles.sql").read_text(encoding="utf-8"))
        su.commit()
        if su.execute("SELECT to_regrole('episteme_app') IS NULL").fetchone()[0]:
            pytest.skip("role episteme_app does not exist")
        assert su.execute(f"SELECT to_regclass('{_ABS_IDX}') IS NOT NULL").fetchone()[0]
        su.execute("SET ROLE episteme_app")
        su.execute(
            "INSERT INTO episteme.article_body (article_id, source, year, title, abstract) "
            "VALUES ('pmid:99', 'pubmed', 2021, 'Written by the loader', "
            "'Zymoquartz syndrome abstract.')"
        )
        su.execute(
            "UPDATE episteme.article_body SET abstract = 'Flurbinex abstract.' "
            "WHERE article_id = 'pmid:99' AND source = 'pubmed'"
        )
        su.rollback()


def _chunks(conn, branches: list[str]) -> list[tuple]:
    """bm25_chunks over tsquery texts: (chunk, branch, query text, operands)."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT c.chunk, c.branch, c.query::text, c.operands "
            "FROM episteme_api_internal.bm25_chunks(%s::tsquery[]) AS c "
            "ORDER BY c.chunk, c.branch",
            (branches,),
        )
        rows = cur.fetchall()
    conn.rollback()
    return rows


def _tsq_text(conn, *queries: str) -> str:
    """The OR of the tsquery texts, as tsquery text."""
    with conn.cursor() as cur:
        cur.execute(f"SELECT ({' || '.join(['%s::tsquery'] * len(queries))})::text", queries)
        (v,) = cur.fetchone()
    conn.rollback()
    return v


def test_bm25_chunks_absorption(seeded):
    """'steven' & 'johnson' & 'syndrom' absorbs the branches that hold its lexemes and
    have no '|' or '!' (an '&' superset, a phrase); a branch with '|' stays."""
    a = "'steven' & 'johnson' & 'syndrom'"
    branches = [
        "'toxic' & 'epiderm' & 'necrolysi' & 'steven' & 'johnson' & 'syndrom'",
        a,
        "'steven-johnson' <-> 'steven' <-> 'johnson' <-> 'syndrom'",
        "'lyell' | 'syndrom'",
        a,  # a repeat counts once
    ]
    rows = _chunks(seeded, branches)
    assert rows == [(1, None, _tsq_text(seeded, "'lyell' | 'syndrom'", a), 5)]
    # Two '&' branches with the same lexemes: the smaller text stays.
    rows = _chunks(seeded, ["'b' & 'a'", "'a' & 'b'"])
    assert rows == [(1, None, "'a' & 'b'", 2)]
    # A phrase does not absorb an '&' branch, and '!' blocks absorption.
    rows = _chunks(seeded, ["'a' <-> 'b'", "'a' & 'b' & !'c'"])
    assert [r[3] for r in rows] == [5]


def test_bm25_chunks_split_at_64_operands(seeded):
    """40 two-operand branches: chunks of 32 and 8 branches (64 and 16 operands), in text
    order; a branch of 65 operands is returned alone as chunk 0 with its position."""
    branches = [f"'w{i:02d}' & 'x{i:02d}'" for i in range(40)]
    big = " & ".join(f"'b{i:02d}'" for i in range(65))
    rows = _chunks(seeded, [*branches, big, None])
    assert [(r[0], r[1], r[3]) for r in rows] == [(0, 41, 65), (1, None, 64), (2, None, 16)]
    assert rows[1][2] == _tsq_text(seeded, *branches[:32])
    assert rows[2][2] == _tsq_text(seeded, *branches[32:])
    # Exactly 64 operands is one chunk.
    assert [r[3] for r in _chunks(seeded, branches[:32])] == [64]


def test_bm25_chunks_absorber_guards(seeded):
    """An absorber with more than 64 operands (it is not searched) and a prefix or
    weighted branch do not absorb; a prefix branch is not absorbed either."""
    small = "'a' & 'b' & 'c'"
    big = " & ".join(["'a'"] * 65)  # 65 operands, lexemes {a}
    rows = _chunks(seeded, [big, small])
    assert [(r[0], r[3]) for r in rows] == [(0, 65), (1, 3)]
    rows = _chunks(seeded, ["'a':* & 'b'", "'a' & 'b' & 'c'"])
    assert [r[3] for r in rows] == [5]
    rows = _chunks(seeded, ["'a' & 'b'", "'a' & 'b':* & 'c'"])
    assert [r[3] for r in rows] == [5]
    rows = _chunks(seeded, ["'a':B & 'b'", "'a' & 'b' & 'c'"])
    assert [r[3] for r in rows] == [5]


# ---------------------------------------------------------------------------
# passage_candidates (migration 0021): the qualifying articles of one tier.
# ---------------------------------------------------------------------------
def _year_now(conn) -> int:
    with conn.cursor() as cur:
        cur.execute("SELECT extract(year FROM current_date)::int")
        (y,) = cur.fetchone()
    conn.rollback()
    return y


def _add_pubmed(conn, pmid: str, year, abstract: str, mesh=None) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO episteme.articles (id, source, source_file, pmid, year, mesh) "
            "VALUES (%s, 'pubmed', 'pubmed/c1.xml', %s, %s, %s)",
            (f"pmid:{pmid}", pmid, year, mesh),
        )
        cur.execute(
            "INSERT INTO episteme.article_body (article_id, source, year, title, abstract) "
            "VALUES (%s, 'pubmed', %s, 'Record', %s)",
            (f"pmid:{pmid}", year, abstract),
        )
    conn.commit()


def _add_pmc(conn, pmcid: str, pmid, year, abstract: str, mesh_uis=(), passages=True) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO episteme.articles (id, source, source_file, pmid, pmcid, year) "
            "VALUES (%s, 'pmc', %s, %s, %s, %s)",
            (f"pmcid:{pmcid}", f"oa/{pmcid}.xml", pmid, pmcid, year),
        )
        cur.execute(
            "INSERT INTO episteme.article_body (article_id, source, year, title, abstract) "
            "VALUES (%s, 'pmc', %s, 'Article', %s)",
            (f"pmcid:{pmcid}", year, abstract),
        )
        if passages:
            cur.execute(
                "INSERT INTO episteme.article_passage (article_id, source, ord, section_path, "
                "kind, text, n_words, source_file) VALUES (%s, 'pmc', 0, 'Body', 'paragraph', "
                "'A passage.', 2, %s)",
                (f"pmcid:{pmcid}", f"oa/{pmcid}.xml"),
            )
        for ui in mesh_uis:
            cur.execute(
                "INSERT INTO episteme.article_mesh (pmid, descriptor_ui, descriptor_name, "
                "major_topic, source_file) VALUES (%s, %s, 'x', false, 'pubmed/c1.xml')",
                (pmid, ui),
            )
    conn.commit()


def _cands(conn, tier: str, uis, groups=None, cap: int = 10, secs: float = 3600.0) -> dict:
    """passage_candidates with q_i = descriptor_tsquery(UI), deadline now + secs."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT episteme_api_internal.passage_candidates(%s, %s::text[], "
            "ARRAY(SELECT episteme_api_internal.descriptor_tsquery(x.ui) "
            "FROM unnest(%s::text[]) WITH ORDINALITY AS x(ui, n) ORDER BY x.n), "
            "%s::jsonb, %s, statement_timestamp() + make_interval(secs => %s))",
            (tier, list(uis), list(uis), Jsonb(groups or {}), cap, secs),
        )
        (out,) = cur.fetchone()
    conn.rollback()
    return out


def _cand_ids(out) -> list[str]:
    return [a["article_id"] for a in out["articles"]]


def _band_of(y: int, year) -> int:
    """The 1-based band (spec 2b.1) that holds `year` (None: the NULL band, the last)."""
    if year is not None and year >= y:
        return 1
    k, lo, ranged = 1, y, True
    while True:
        k += 1
        if not ranged:
            return k
        hi, lo = lo, lo - 2 ** (k - 2)
        if lo < 1000:
            ranged = False
            if year is not None and year < hi:
                return k
        elif year is not None and lo <= year < hi:
            return k


def test_candidates_mixed_routes_and(seeded):
    """R1: descriptor P by MeSH only, Q by text only: it qualifies. R2: P only: no."""
    y = _year_now(seeded)
    _add_pubmed(seeded, "901", y, "Brontavex was given twice daily.", ["Quellaric Disease"])
    _add_pubmed(seeded, "902", y, "No drug was given.", ["Quellaric Disease"])
    out = _cands(seeded, "abstract", [_P, _Q])
    assert _cand_ids(out) == ["pmid:901"]
    assert out["articles"][0]["basis"] == {_P: "mesh", _Q: "text"}
    assert out["articles"][0]["pmid"] == "901" and out["articles"][0]["source"] == "pubmed"
    assert out["missing"] == [] and out["not_run"] is False and out["capped"] is False
    # The same on the full-text tier (article_mesh route, pmc text route).
    _add_pmc(seeded, "PMC901", "9901", y, "Brontavex was given.", [_P])
    _add_pmc(seeded, "PMC902", "9902", y, "No drug was given.", [_P])
    ft = _cands(seeded, "full_text", [_P, _Q])
    assert _cand_ids(ft) == ["pmcid:PMC901"]
    assert ft["articles"][0]["basis"] == {_P: "mesh", _Q: "text"}
    assert ft["articles"][0]["pmcid"] == "PMC901" and ft["bands"] == 0


def test_candidates_and_before_cap(seeded):
    """Cap 2. P matches five records (Y .. Y-4); Q only the Y-4 one and one Y one. The
    Y-4 record is not among the newest two of P's own set, but it is returned."""
    y = _year_now(seeded)
    for i in range(5):
        drug = " Brontavex too." if i in (0, 4) else ""
        _add_pubmed(seeded, f"91{i}", y - i, "Quellaric disease seen." + drug)
    # One more P-only record of year Y: P's own newest two are both of year Y.
    _add_pubmed(seeded, "919", y, "Quellaric disease alone.")
    out = _cands(seeded, "abstract", [_P, _Q], cap=2)
    assert _cand_ids(out) == ["pmid:910", "pmid:914"]
    assert [a["year"] for a in out["articles"]] == [y, y - 4]
    # The cap filled in band 4 with older bands unread: capped (ruling R3, an accepted
    # over-report when exactly cap records qualify in all).
    assert out["capped"] is True
    assert out["articles"][0]["basis"] == {_P: "text", _Q: "text"}


def test_candidates_bands_equal_all_years(seeded):
    """Qualifying records in Y, Y-1, Y-5, Y-40 and without a year. Cap 3: the bands give
    Y, Y-1, Y-5 and the walk stops in the band of Y-5. Cap 10: all five, NULL last."""
    y = _year_now(seeded)
    years = [y, y - 1, y - 5, y - 40, None]
    for i, year in enumerate(years):
        _add_pubmed(seeded, f"92{i}", year, "Nothing here.", ["Quellaric Disease"])
    three = _cands(seeded, "abstract", [_P], cap=3)
    assert _cand_ids(three) == ["pmid:920", "pmid:921", "pmid:922"]
    assert three["bands"] == _band_of(y, y - 5) == 4
    assert three["capped"] is True
    every = _cands(seeded, "abstract", [_P], cap=10)
    assert _cand_ids(every) == ["pmid:920", "pmid:921", "pmid:922", "pmid:923", "pmid:924"]
    assert [a["year"] for a in every["articles"]] == years
    assert every["bands"] == _band_of(y, None)
    assert every["capped"] is False
    assert all(a["basis"] == {_P: "mesh"} for a in every["articles"])


def test_candidates_text_route_finds_unindexed_record(seeded):
    """A PubMed record without MeSH headings (NULL or empty) is found by its abstract."""
    y = _year_now(seeded)
    _add_pubmed(seeded, "941", y, "A new case of quellaric disease.", None)
    _add_pubmed(seeded, "942", y, "A new case of quellaric disease.", [])
    out = _cands(seeded, "abstract", [_P])
    assert _cand_ids(out) == ["pmid:941", "pmid:942"]
    assert [a["basis"] for a in out["articles"]] == [{_P: "text"}, {_P: "text"}]


def test_candidates_full_text_needs_passages(seeded):
    y = _year_now(seeded)
    _add_pmc(seeded, "PMC951", "9951", y, "Quellaric disease.", [_P], passages=False)
    _add_pmc(seeded, "PMC952", "9952", y, "Quellaric disease.", [_P])
    out = _cands(seeded, "full_text", [_P])
    assert _cand_ids(out) == ["pmcid:PMC952"]
    assert out["articles"][0]["basis"] == {_P: "mesh+text"}


def test_candidates_narrower_names(seeded):
    """Group {P: [P, P1]}: a record indexed with P1's name only matches P by MeSH."""
    y = _year_now(seeded)
    _add_pubmed(seeded, "961", y, "Nothing here.", ["Quellaric Palsy"])
    _add_pmc(seeded, "PMC961", "9961", y, "Nothing here.", [_P1])
    groups = {_P: [_P, _P1]}
    out = _cands(seeded, "abstract", [_P], groups=groups)
    assert _cand_ids(out) == ["pmid:961"]
    assert out["articles"][0]["basis"] == {_P: "mesh"}
    ft = _cands(seeded, "full_text", [_P], groups=groups)
    assert _cand_ids(ft) == ["pmcid:PMC961"]
    # Without the group, P1's records are not candidates of P.
    assert _cand_ids(_cands(seeded, "abstract", [_P])) == []


def test_candidates_missing_year_index(seeded):
    """Without the year index the abstract text route is not run (no slow scan); the
    MeSH route still works."""
    y = _year_now(seeded)
    _add_pubmed(seeded, "971", y, "Nothing here.", ["Quellaric Disease"])
    _add_pubmed(seeded, "972", y, "Quellaric disease, no headings.", None)
    with seeded.cursor() as cur:
        cur.execute(f"DROP INDEX {_YEAR_IDX}")
    seeded.commit()
    try:
        out = _cands(seeded, "abstract", [_P])
    finally:
        with seeded.cursor() as cur:
            cur.execute(_CREATE_YEAR_IDX)
        seeded.commit()
    assert out["missing"] == [_YEAR_IDX]
    assert _cand_ids(out) == ["pmid:971"]
    assert out["not_run"] is False
    both = _cands(seeded, "abstract", [_P])
    assert both["missing"] == [] and _cand_ids(both) == ["pmid:971", "pmid:972"]


def test_candidates_deadline_past(seeded):
    y = _year_now(seeded)
    _add_pubmed(seeded, "981", y, "Quellaric disease.", ["Quellaric Disease"])
    for tier in ("abstract", "full_text"):
        out = _cands(seeded, tier, [_P], secs=-1.0)
        assert out["not_run"] is True, tier
        assert out["articles"] == [] and out["capped"] is False, tier


def test_candidates_capped_flag(seeded):
    """Exactly cap qualifying: not capped; cap + 1: capped (the newest cap kept). Full
    text (no bands); abstract where the cap fills only in the last band (NULL year), so
    no band is left unread."""
    y = _year_now(seeded)
    _add_pmc(seeded, "PMC991", "9991", y, "Quellaric disease.")
    _add_pmc(seeded, "PMC992", "9992", y - 1, "Quellaric disease.")
    _add_pubmed(seeded, "991", y, "Quellaric disease.")
    _add_pubmed(seeded, "992", None, "Quellaric disease.")
    assert _cands(seeded, "full_text", [_P], cap=2)["capped"] is False
    exact = _cands(seeded, "abstract", [_P], cap=2)
    assert exact["capped"] is False and _cand_ids(exact) == ["pmid:991", "pmid:992"]
    _add_pmc(seeded, "PMC993", "9993", y - 2, "Quellaric disease.")
    _add_pubmed(seeded, "993", y, "Quellaric disease.")
    ft = _cands(seeded, "full_text", [_P], cap=2)
    assert ft["capped"] is True and _cand_ids(ft) == ["pmcid:PMC991", "pmcid:PMC992"]
    ab = _cands(seeded, "abstract", [_P], cap=2)
    assert ab["capped"] is True and _cand_ids(ab) == ["pmid:991", "pmid:993"]


def test_candidates_capped_at_band_edge(seeded):
    """Ruling R3: cap 2, two qualifying records in band 1 and one more in an older band.
    The walk stops after band 1 with exactly cap collected: capped is still true."""
    y = _year_now(seeded)
    _add_pubmed(seeded, "995", y, "Quellaric disease.")
    _add_pubmed(seeded, "996", y, "Quellaric disease.")
    _add_pubmed(seeded, "997", y - 5, "Quellaric disease.")
    out = _cands(seeded, "abstract", [_P], cap=2)
    assert out["bands"] == 1
    assert out["capped"] is True
    assert _cand_ids(out) == ["pmid:995", "pmid:996"]


def test_candidates_article_once_when_years_differ(seeded):
    """articles.year NULL, article_body.year 0: the text route finds the record in the
    last ranged band (year < ...), the MeSH route in the NULL band. It is returned once,
    from the newer band."""
    with seeded.cursor() as cur:
        cur.execute(
            "INSERT INTO episteme.articles (id, source, source_file, pmid, year, mesh) "
            "VALUES ('pmid:931', 'pubmed', 'pubmed/c1.xml', '931', NULL, "
            "ARRAY['Quellaric Disease'])"
        )
        cur.execute(
            "INSERT INTO episteme.article_body (article_id, source, year, title, abstract) "
            "VALUES ('pmid:931', 'pubmed', 0, 'Record', 'Quellaric disease.')"
        )
    seeded.commit()
    out = _cands(seeded, "abstract", [_P])
    assert _cand_ids(out) == ["pmid:931"]
    assert out["articles"][0]["basis"] == {_P: "text"}
    assert out["articles"][0]["year"] == 0
    assert out["capped"] is False


def test_candidates_year_zero_in_last_ranged_band(seeded):
    """The loaders store year 0 for a record without a year (production has no NULL
    year): year 0 is in the last ranged band (year < ...), not in the IS NULL band. Cap 1:
    the walk stops in that band (capped, ruling R3). Year 0 sorts before NULL."""
    y = _year_now(seeded)
    _add_pubmed(seeded, "926", 0, "Nothing here.", ["Quellaric Disease"])
    last_ranged = _band_of(y, 0)
    assert last_ranged == _band_of(y, None) - 1
    one = _cands(seeded, "abstract", [_P], cap=1)
    assert _cand_ids(one) == ["pmid:926"]
    assert one["articles"][0]["year"] == 0
    assert one["bands"] == last_ranged
    assert one["capped"] is True
    _add_pubmed(seeded, "927", None, "Nothing here.", ["Quellaric Disease"])
    both = _cands(seeded, "abstract", [_P], cap=10)
    assert _cand_ids(both) == ["pmid:926", "pmid:927"]
    assert [a["year"] for a in both["articles"]] == [0, None]
    assert both["bands"] == _band_of(y, None)
    assert both["capped"] is False


def _add_mesh_rows(conn, ui: str, pmids) -> None:
    with conn.cursor() as cur:
        for pmid in pmids:
            cur.execute(
                "INSERT INTO episteme.article_mesh (pmid, descriptor_ui, descriptor_name, "
                "major_topic, source_file) VALUES (%s, %s, 'x', false, 'pubmed/c1.xml')",
                (pmid, ui),
            )
    conn.commit()


def test_candidates_rarest_first_same_result(seeded):
    """Finding 1: the rarest descriptor runs first, the others probe its set. The result
    (articles, basis, capped, bands) does not depend on the input order: broad first
    [P, Q] equals rare first [Q, P], on both tiers, with mesh, text and mesh+text bases.
    First with no article_mesh rows (a tie: input order), then with P broad."""
    y = _year_now(seeded)
    _add_pubmed(seeded, "801", y, "Brontavex was given.", ["Quellaric Disease"])
    _add_pubmed(seeded, "802", y, "No drug was given.", ["Quellaric Disease"])
    _add_pubmed(seeded, "803", y - 3, "Quellaric disease and brontavex.", None)
    _add_pubmed(seeded, "804", y - 1, "Quellaric disease seen.", ["Quellaric Disease", "Brontavex"])
    _add_pubmed(seeded, "805", y - 6, "Brontavex alone.", None)
    want_abs = [
        ("pmid:801", y, {_P: "mesh", _Q: "text"}),
        ("pmid:804", y - 1, {_P: "mesh+text", _Q: "mesh"}),
        ("pmid:803", y - 3, {_P: "text", _Q: "text"}),
    ]

    def got(out):
        return [(a["article_id"], a["year"], a["basis"]) for a in out["articles"]]

    # A tie (no article_mesh rows): [P, Q] runs P first, [Q, P] runs Q first.
    for cap in (10, 2):
        broad = _cands(seeded, "abstract", [_P, _Q], cap=cap)
        rare = _cands(seeded, "abstract", [_Q, _P], cap=cap)
        assert broad == rare, cap
        assert got(broad) == want_abs[:cap], cap
    # Full-text tier; P is broad in article_mesh (8 rows), Q rare (1 row).
    _add_pmc(seeded, "PMC801", "9801", y, "Brontavex was given.", [_P])
    _add_pmc(seeded, "PMC802", "9802", y, "No drug was given.", [_P])
    _add_pmc(seeded, "PMC803", "9803", y - 2, "Quellaric disease seen.", [_P, _Q])
    _add_pmc(seeded, "PMC804", None, y - 4, "Quellaric disease with brontavex.")
    _add_mesh_rows(seeded, _P, [f"98{i}" for i in range(11, 16)])
    want_ft = [
        ("pmcid:PMC801", y, {_P: "mesh", _Q: "text"}),
        ("pmcid:PMC803", y - 2, {_P: "mesh+text", _Q: "mesh"}),
        ("pmcid:PMC804", y - 4, {_P: "text", _Q: "text"}),
    ]
    for tier, want in (("abstract", want_abs), ("full_text", want_ft)):
        for cap in (10, 2):
            broad = _cands(seeded, tier, [_P, _Q], cap=cap)
            rare = _cands(seeded, tier, [_Q, _P], cap=cap)
            assert broad == rare, (tier, cap)
            assert got(broad) == want[:cap], (tier, cap)
            assert broad["not_run"] is False and broad["missing"] == []


def test_candidates_probe_chunk_one_same_result(seeded):
    """Migration 0022: with probe_chunk 1 every probe runs one id per statement. The result
    (articles, basis, capped, bands) equals the result with the default chunk, on both
    tiers and in both descriptor orders. A past deadline still gives not_run."""
    y = _year_now(seeded)
    _add_pubmed(seeded, "701", y, "Brontavex was given.", ["Quellaric Disease"])
    _add_pubmed(seeded, "702", y, "No drug was given.", ["Quellaric Disease"])
    _add_pubmed(seeded, "703", y - 3, "Quellaric disease and brontavex.", None)
    _add_pubmed(seeded, "704", y - 1, "Quellaric disease seen.", ["Quellaric Disease", "Brontavex"])
    _add_pubmed(seeded, "705", y - 6, "Brontavex alone.", None)
    _add_pubmed(seeded, "706", y - 6, "Quellaric disease, brontavex later.", None)
    _add_pmc(seeded, "PMC701", "9701", y, "Brontavex was given.", [_P])
    _add_pmc(seeded, "PMC702", "9702", y, "No drug was given.", [_P])
    _add_pmc(seeded, "PMC703", "9703", y - 2, "Quellaric disease seen.", [_P, _Q])
    _add_pmc(seeded, "PMC704", None, y - 4, "Quellaric disease with brontavex.")
    _add_pmc(seeded, "PMC705", None, y - 5, "Quellaric disease, brontavex later.")
    calls = [
        (tier, uis, cap)
        for tier in ("abstract", "full_text")
        for uis in ((_P, _Q), (_Q, _P))
        for cap in (10, 2)
    ]
    want = {c: _cands(seeded, c[0], list(c[1]), cap=c[2]) for c in calls}
    assert len(_cand_ids(want[("abstract", (_P, _Q), 10)])) == 4
    assert len(_cand_ids(want[("full_text", (_P, _Q), 10)])) == 4
    _set_limit(seeded, "probe_chunk", 1)
    try:
        for c in calls:
            assert _cands(seeded, c[0], list(c[1]), cap=c[2]) == want[c], c
        for tier in ("abstract", "full_text"):
            late = _cands(seeded, tier, [_P, _Q], secs=-1.0)
            assert late["not_run"] is True, tier
            assert late["articles"] == [] and late["capped"] is False, tier
    finally:
        api_settings.sync(seeded)


def test_candidates_bad_tier_raises(seeded):
    with pytest.raises(psycopg.errors.RaiseException):
        _cands(seeded, "openalex", [_P])
    seeded.rollback()


def _probe_template() -> str:
    """The format() template of the abstract text-route probe of passage_candidates
    (migration 0022), as the SQL string value."""
    text = (MIGRATIONS / "0022_passages_probe_fence.sql").read_text("utf-8")
    # The regex expects the exact layout of the 0022 probe format() call; the guard of
    # the probe shape is the structural test in test_migration_0022.
    m = re.search(
        r"v_sql := pg_catalog\.format\(\s*'((?:[^']|'')*)',\s*v_band_b, v_in_b, v_q::text\)",
        text,
    )
    assert m, "no probe template"
    return m.group(1).replace("''", "'")


def test_candidates_probe_reads_by_primary_key(seeded):
    """Migration 0022: the abstract text-route probe, built as passage_candidates builds
    it (band and ids as fixed literals), reads the candidate rows through
    article_body_pubmed_pkey, never through article_body_pubmed_fts_idx, and gives the
    records of the ids that match the query. The regression guard is the structural test
    (test_migration_0022::test_probes_read_candidates_behind_a_fence): on this small
    fixture an unfenced probe can also choose the primary key."""
    ids = ["pmid:11", "pmid:13"]
    in_b = " AND b.article_id = ANY ('{" + ",".join(ids) + "}'::pg_catalog.text[])"
    with seeded.cursor() as cur:
        # Real statistics: the band holds every fixture record (all of 2019), so the year
        # index alone is not the cheap path.
        cur.execute("ANALYZE episteme.article_body_pubmed")
        cur.execute("SET LOCAL enable_seqscan = off")
        cur.execute("SET LOCAL default_text_search_config = 'pg_catalog.english'")
        cur.execute("SELECT episteme_api_internal.descriptor_tsquery(%s)::text", (_B,))
        (q,) = cur.fetchone()
        cur.execute(
            "SELECT format(%s, %s::text, %s::text, %s::text)",
            (_probe_template(), "b.year >= 2019 AND b.year < 2023", in_b, q),
        )
        (probe_sql,) = cur.fetchone()
        cur.execute("EXPLAIN " + probe_sql)
        plan = "\n".join(r[0] for r in cur.fetchall())
        cur.execute(probe_sql)
        (got_ids, got_years) = cur.fetchone()
    seeded.rollback()
    assert "article_body_pubmed_pkey" in plan, plan
    assert "article_body_pubmed_fts_idx" not in plan, plan
    assert "Seq Scan" not in plan, plan
    # Of the two ids, only pmid:11 names flurbinex.
    assert got_ids == ["pmid:11"] and got_years == [2019]
