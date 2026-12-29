"""QATools over fakes: the guards, the evidence ids, the size cap and the error path."""

from __future__ import annotations

import dataclasses
import json
from datetime import date

import psycopg
import pytest

import episteme.config as cfg
from episteme.harness.qa.evidence import EvidenceStore
from episteme.harness.qa.tools import PublicReader, QATools, ToolRefused

TODAY = date(2026, 12, 2)


def _settings(**kw):
    base = dataclasses.replace(
        cfg.get_settings(),
        qa_max_descriptors=3,
        qa_min_articles=1,
        qa_tool_result_chars=6000,
        harness_max_candidates=8,
    )
    return dataclasses.replace(base, **kw)


def claim(text, value, record_key, *, group=1, rank=0, method="fetched", conf=1.0, basis="b"):
    return (
        "claim",
        group,
        rank,
        text,
        value,
        method,
        conf,
        basis,
        "src",
        "r1",
        "f.json",
        record_key,
        "US",
        "lic",
    )


def note(text):
    return ("note", None, None, text, None, None, None, None, None, None, None, None, None, None)


def article(article_id, title="A title", year=2020):
    return (
        "article",
        article_id,
        "pubmed",
        title,
        year,
        1.0,
        "Liver Diseases",
        "r1",
        "lic",
        None,
        "f",
    )


def article_note(text):
    return ("note", None, None, None, None, None, None, None, None, text, None)


RESOLVE_ROWS = [
    claim("Metformin", "1", "unii:UNIIMET01", method="mapped", conf=0.5, basis="2 share"),
    claim("Metformin Hydrochloride", "2", None, rank=1, method="mapped", conf=0.5),
]


EMPTY_ENV = {"rows": [], "notes": [], "provenance": {}, "matched": 0, "missing": []}


class FakeReader:
    """Rows per public function; an exception in ``fail`` is raised once."""

    def __init__(self, rows=None):
        self.rows = {
            "resolve_entity": RESOLVE_ROWS,
            "label_changes": [(EMPTY_ENV,)],
            **(rows or {}),
        }
        self.calls: list[tuple] = []
        self.fail: dict[str, Exception] = {}

    def call(self, function, *args):
        self.calls.append((function, *args))
        if function in self.fail:
            raise self.fail.pop(function)
        return list(self.rows.get(function, []))


TERMS = [
    {"descriptor_ui": "D1", "descriptor_name": "Liver Diseases", "basis": "exact", "score": 1.0},
    {"descriptor_ui": "D2", "descriptor_name": "Metformin", "basis": "exact", "score": 1.0},
    {"descriptor_ui": "D3", "descriptor_name": "Humans", "basis": "suggested", "score": 0.6},
]


def _passage_result(articles):
    return {
        "status": "searched",
        "articles": articles,
        "provenance": {"notes": ["terms used: D1"], "rerank_model": "m", "rerank_revision": "r"},
        "stats": {},
    }


ARTICLE = {
    "article_id": "pmcid:PMC1",
    "source": "pmc",
    "pmid": "11",
    "pmcid": "PMC1",
    "title": "Metformin and the liver",
    "year": 2021,
    "tier": "full_text",
    "basis": "full text",
    "passages": [
        {
            "ord": 4,
            "section_path": "Results",
            "kind": "paragraph",
            "text": "Lactic acidosis was rare.",
            "score": 0.9,
            "scored_by": "cross_encoder",
            "bm25_score": 3.2,
            "cross_encoder_score": 2.1,
        }
    ],
}


class FakeService:
    def __init__(self, articles=None):
        self.articles = [ARTICLE] if articles is None else articles
        self.passage_calls: list[tuple] = []
        self.fail: Exception | None = None
        self.status = "searched"

    def translate_question(self, question):
        return {
            "confirmation_id": "c1",
            "mesh_release": "2026",
            "terms": [dict(t) for t in TERMS],
            "notes": ["unmatched: zz"],
        }

    def _search_passages_for(self, uis, question, include_narrower, max_articles):
        self.passage_calls.append((list(uis), question, include_narrower, max_articles))
        if self.fail is not None:
            exc, self.fail = self.fail, None
            raise exc
        return {**_passage_result(self.articles), "status": self.status}


def _tools(reader=None, service=None, **settings):
    store = EvidenceStore()
    tools = QATools(
        reader or FakeReader(),
        service or FakeService(),
        store,
        _settings(**settings),
        TODAY,
        question="Does metformin harm the liver?",
    )
    return tools, store


def _resolved(reader=None, **settings):
    tools, store = _tools(reader, **settings)
    tools.resolve_entity("metformin")
    return tools, store


# ---------------------------------------------------------------------------
# guards
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("tool", ["search_passages", "literature_by_terms"])
def test_too_many_descriptors_refused(tool):
    tools, _ = _tools(qa_max_descriptors=2)
    tools.translate_question("q")
    with pytest.raises(ToolRefused, match="at most 2"):
        getattr(tools, tool)(["D1", "D2", "D3"])


@pytest.mark.parametrize("tool", ["search_passages", "literature_by_terms"])
def test_descriptor_not_from_translate_refused(tool):
    tools, _ = _tools()
    tools.translate_question("q")
    with pytest.raises(ToolRefused, match="D999"):
        getattr(tools, tool)(["D1", "D999"])


@pytest.mark.parametrize("tool", ["search_passages", "literature_by_terms"])
def test_no_descriptor_refused(tool):
    tools, _ = _tools()
    tools.translate_question("q")
    with pytest.raises(ToolRefused):
        getattr(tools, tool)([])


@pytest.mark.parametrize(
    "tool",
    [
        "approval_status",
        "safety_actions",
        "current_label",
        "label_changes",
        "trials",
        "faers_counts",
        "literature_by_substance",
    ],
)
def test_substance_key_not_from_resolve_refused(tool):
    tools, _ = _resolved()
    with pytest.raises(ToolRefused, match="resolve_entity"):
        getattr(tools, tool)(99)
    with pytest.raises(ToolRefused):
        getattr(tools, tool)(True)
    # A key from resolve_entity (the claim or an alternative) is accepted.
    getattr(tools, tool)(2)


def test_label_section_text_needs_an_article_from_current_label():
    reader = FakeReader(
        {
            "current_label": [
                claim("dailymed:s1 section 34084-4 Indications", "x", "dailymed:s1#34084-4#1")
            ]
        }
    )
    tools, store = _resolved(reader)
    with pytest.raises(ToolRefused, match="current_label"):
        tools.label_section_text("dailymed:s1", "34084-4")
    tools.current_label(1)
    assert store.label_article_ids() == {"dailymed:s1"}
    tools.label_section_text("dailymed:s1", "34084-4")
    assert reader.calls[-1] == ("label_section_text", "dailymed:s1", "34084-4")
    with pytest.raises(ToolRefused, match="current_label"):
        tools.label_section_text("dailymed:s2", "34084-4")


@pytest.mark.parametrize("bad", ["2024-13-01", "01/02/2024", "20240101", "soon"])
@pytest.mark.parametrize("tool", ["safety_actions", "faers_counts", "label_changes"])
def test_bad_iso_date_refused(tool, bad):
    tools, _ = _resolved()
    with pytest.raises(ToolRefused, match="ISO date"):
        getattr(tools, tool)(1, bad, "2024-12-31")
    with pytest.raises(ToolRefused, match="ISO date"):
        getattr(tools, tool)(1, "2024-01-01", bad)


def test_reversed_period_refused():
    tools, _ = _resolved()
    with pytest.raises(ToolRefused, match="after"):
        tools.safety_actions(1, "2024-12-31", "2024-01-01")


@pytest.mark.parametrize("tool", ["safety_actions", "faers_counts", "label_changes"])
def test_missing_period_defaults_with_gap_note(tool):
    reader = FakeReader()
    tools, store = _resolved(reader)
    out = getattr(tools, tool)(1)
    assert reader.calls[-1] == (tool, 1, date(1900, 1, 1), TODAY)
    expected = "period not given; used 1900-01-01 to 2026-12-02"
    assert expected in out["notes"]
    assert expected in store.gap_notes()
    # A given period is passed through, with no note.
    out = getattr(tools, tool)(1, "2024-01-01", "2024-12-31")
    assert reader.calls[-1] == (tool, 1, date(2024, 1, 1), date(2024, 12, 31))
    assert not any(n.startswith("period not given") for n in out["notes"])


def test_period_with_one_end_given_defaults_the_other():
    reader = FakeReader()
    tools, _ = _resolved(reader)
    out = tools.faers_counts(1, start="2020-01-01")
    assert reader.calls[-1] == ("faers_counts", 1, date(2020, 1, 1), TODAY)
    assert "period not given; used 2020-01-01 to 2026-12-02" in out["notes"]


def test_few_results_hint_names_the_least_specific_descriptor():
    service = FakeService(articles=[])
    tools, store = _tools(service=service)
    tools.translate_question("q")
    out = tools.search_passages(["D3", "D1"])
    assert "few results: drop D3" in out["notes"]
    # A hint, not a gap.
    assert "few results: drop D3" not in store.gap_notes()
    out = tools.search_passages(["D2"])
    assert any(n.startswith("few results:") for n in out["notes"])


def test_no_few_results_hint_when_the_search_did_not_run():
    service = FakeService(articles=[])
    service.status = "not_run"
    tools, _ = _tools(service=service)
    tools.translate_question("q")
    out = tools.search_passages(["D3", "D1"])
    assert out["status"] == "not_run"
    assert not any(n.startswith("few results:") for n in out["notes"])


def test_enough_results_give_no_hint():
    tools, _ = _tools()
    tools.translate_question("q")
    out = tools.search_passages(["D1", "D2"])
    assert not any(n.startswith("few results:") for n in out["notes"])


# ---------------------------------------------------------------------------
# results and evidence
# ---------------------------------------------------------------------------
def test_translate_question_allows_its_descriptors():
    tools, store = _tools()
    out = tools.translate_question("Does metformin harm the liver?")
    assert [t["descriptor_ui"] for t in out["terms"]] == ["D1", "D2", "D3"]
    assert store.descriptor_order() == ["D1", "D2", "D3"]
    assert out["notes"] == ["unmatched: zz"]
    assert store.get("mesh:D1").kind == "term"


def test_translate_question_caps_its_terms():
    tools, store = _tools(harness_max_candidates=2)
    out = tools.translate_question("q")
    assert [t["descriptor_ui"] for t in out["terms"]] == ["D1", "D2"]
    assert store.descriptor_uis() == {"D1", "D2"}
    assert "capped: 2 of 3 terms" in out["notes"]


def test_resolve_entity_caps_candidates_and_allows_keys():
    rows = [
        claim(f"S{i}", str(i), f"unii:U{i}", rank=i, method="mapped", conf=0.25) for i in range(4)
    ]
    tools, store = _tools(FakeReader({"resolve_entity": rows}), harness_max_candidates=3)
    out = tools.resolve_entity("x")
    assert [i["substance_key"] for i in out["items"]] == [0, 1, 2]
    assert store.substance_keys() == {0, 1, 2}
    assert "capped: 3 of 4 candidates" in out["notes"]
    assert store.get("resolve_entity:unii:U0").kind == "entity"


def test_evidence_ids_from_claims_and_passages():
    reader = FakeReader(
        {
            "approval_status": [
                claim("NDA-1 approved", "approved", "NDA-1", basis="Drugs@FDA record"),
                claim("NDA-1 approved again", "approved", "NDA-1", group=2),
                claim("no key", "x", None, group=3),
                note("capped: 50 rows"),
            ]
        }
    )
    tools, store = _resolved(reader)
    out = tools.approval_status(1)
    ids = [i["id"] for i in out["items"]]
    assert ids == ["approval_status:NDA-1", "approval_status:NDA-1#2", "approval_status:3"]
    ev = store.get("approval_status:NDA-1")
    assert ev.kind == "claim"
    assert ev.confidence_basis == "Drugs@FDA record"
    assert ev.provenance["record_key"] == "NDA-1"
    assert ev.provenance["method"] == "fetched"
    assert ev.source_tool == "approval_status"
    assert "capped: 50 rows" in store.gap_notes()
    # Calling again gives the same ids, not new suffixes.
    again = tools.approval_status(1)
    assert [i["id"] for i in again["items"]] == ids

    tools.translate_question("q")
    out = tools.search_passages(["D1"])
    assert out["items"][0]["id"] == "pmcid:PMC1"
    assert out["items"][0]["passages"][0]["id"] == "pmcid:PMC1#4"
    passage = store.get("pmcid:PMC1#4")
    assert passage.kind == "passage"
    assert passage.confidence_basis == "retrieved: BM25 + MedCPT re-rank"
    assert passage.provenance["cross_encoder_score"] == 2.1
    assert "Lactic acidosis" in store.get("pmcid:PMC1").text


def test_passage_search_uses_the_run_question():
    service = FakeService()
    tools, _ = _tools(service=service)
    tools.translate_question("sub-question")
    tools.search_passages(["d1 "], include_narrower=True)
    assert service.passage_calls == [(["D1"], "Does metformin harm the liver?", True, None)]


def test_passage_evidence_carries_the_search_releases():
    releases = {"pmc": "pmc-2026-11", "pubmed": "pubmed-2026"}

    class WithReleases(FakeService):
        def _search_passages_for(self, uis, question, include_narrower, max_articles):
            out = super()._search_passages_for(uis, question, include_narrower, max_articles)
            return {**out, "provenance": {**out["provenance"], "releases": releases}}

    tools, store = _tools(service=WithReleases())
    tools.translate_question("q")
    tools.search_passages(["D1"])
    assert store.get("pmcid:PMC1#4").provenance["releases"] == releases
    assert store.get("pmcid:PMC1").provenance["releases"] == releases
    assert store.get("pmcid:PMC1").provenance["rerank_model"] == "m"


def test_literature_tools_store_article_evidence():
    reader = FakeReader(
        {
            "search_terms": [article("pubmed:7", "Liver injury"), article_note("terms used: D1")],
            "literature_by_mesh": [article("pubmed:8", "Metformin review")],
        }
    )
    tools, store = _resolved(reader)
    tools.translate_question("q")
    out = tools.literature_by_terms(["D1"])
    assert reader.calls[-1] == ("search_terms", ["D1"], None)
    assert [i["id"] for i in out["items"]] == ["pmid:7"]
    assert store.get("pmid:7").confidence_basis == "indexed: MeSH"
    assert "Liver injury" in store.get("pmid:7").text
    out = tools.literature_by_substance(1, "adverse effects")
    assert reader.calls[-1] == ("literature_by_mesh", 1, "adverse effects", None, None)
    assert [i["id"] for i in out["items"]] == ["pmid:8"]


def test_literature_partial_gives_no_rows():
    reader = FakeReader(
        {"search_terms": [article("pubmed:7"), article_note("partial: time budget of 5 ms spent")]}
    )
    tools, store = _tools(reader)
    tools.translate_question("q")
    out = tools.literature_by_terms(["D1"])
    assert out["items"] == []
    assert store.get("pmid:7") is None
    assert "partial: time budget of 5 ms spent" in store.gap_notes()


def test_label_changes_maps_the_envelope():
    env = {
        "rows": [
            {
                "text": "Warnings changed",
                "change": "changed",
                "method": "computed",
                "confidence": 1.0,
                "confidence_basis": "section text compared",
                "source": "dailymed_sections",
                "release_id": "r2",
                "source_file": "f",
                "record_key": "dailymed:s1#34071-1",
                "jurisdiction": "US",
            }
        ],
        "notes": ["one release only: r2"],
        "provenance": {},
        "matched": 1,
        "missing": [],
    }
    tools, store = _resolved(FakeReader({"label_changes": [(env,)]}))
    out = tools.label_changes(1, "2026-01-01", "2026-06-30")
    assert out["items"][0]["id"] == "label_changes:dailymed:s1#34071-1"
    assert "one release only: r2" in store.gap_notes()


def test_tool_result_capped_keeps_ids_and_notes():
    # trials is not in FLOOR_TOOLS: its texts are cut to nothing first, its items stay.
    rows = [claim("x" * 3000, "v", f"K{i}", group=i + 1) for i in range(10)]
    rows.append(note("capped: 10 rows"))
    tools, store = _resolved(
        FakeReader({"trials": rows}), qa_tool_result_chars=1500, qa_tool_text_floor_chars=400
    )
    out = tools.trials(1)
    assert len(json.dumps(out)) <= 1500
    assert [i["id"] for i in out["items"]] == [f"trials:K{i}" for i in range(10)]
    assert "capped: 10 rows" in out["notes"]
    # The store keeps the full text.
    assert store.get("trials:K0").text == "x" * 3000


def test_search_passages_capped_keeps_text_at_the_floor():
    long = "Metformin lowered the liver fat in adults with steatosis. " * 30  # ~1,700 chars
    articles = [
        {
            **ARTICLE,
            "article_id": f"pmcid:PMC{i}",
            "pmcid": f"PMC{i}",
            "passages": [{**ARTICLE["passages"][0], "ord": i, "text": long}],
        }
        for i in range(10)
    ]
    tools, store = _tools(
        service=FakeService(articles), qa_tool_result_chars=4000, qa_tool_text_floor_chars=400
    )
    tools.translate_question("q")
    out = tools.search_passages(["D1"])
    assert len(json.dumps(out)) <= 4000
    texts = [p["text"] for item in out["items"] for p in item["passages"]]
    assert texts and all(len(t) >= 400 for t in texts)
    assert out["omitted"] == 10 - len(out["items"])
    assert f"capped: {len(out['items'])} of 10 items shown (result size)" in store.gap_notes()


def _passages(n, chars):
    return {
        "tool": "search_passages",
        "status": "searched",
        "items": [
            {
                "id": f"pmcid:PMC{i}",
                "title": "T" * 120,
                "passages": [{"id": f"p{i}", "text": "w" * chars}],
            }
            for i in range(n)
        ],
        "notes": ["terms used: D1"],
    }


def test_compact_keeps_text_at_the_floor_and_drops_low_ranked_items():
    from episteme.harness.qa.tools import compact

    out, dropped = compact(_passages(30, 1800), 6000, 400)
    assert len(json.dumps(out)) <= 6000
    texts = [p["text"] for item in out["items"] for p in item["passages"]]
    assert texts and all(len(t) >= 400 for t in texts)
    assert [i["id"] for i in out["items"]] == [f"pmcid:PMC{i}" for i in range(len(texts))]
    assert dropped == (len(out["items"]), 30) and out["omitted"] == 30 - len(out["items"])


def test_compact_without_a_floor_cuts_texts_before_items():
    from episteme.harness.qa.tools import compact

    out, dropped = compact(_passages(30, 1800), 6000, 0)
    assert dropped is None and len(out["items"]) == 30
    assert {p["text"] for item in out["items"] for p in item["passages"]} == {"..."}


def test_compact_cuts_the_last_item_below_the_floor():
    from episteme.harness.qa.tools import compact

    # 160 characters of text fit, 400 do not: the first item stays, cut below the floor.
    out, dropped = compact(_passages(3, 1800), 600, 400)
    assert len(json.dumps(out)) <= 600
    assert dropped == (1, 3) and [i["id"] for i in out["items"]] == ["pmcid:PMC0"]
    assert len(out["items"][0]["passages"][0]["text"]) == 160 + 3


def test_compact_one_item_result_is_cut_without_a_drop_note():
    from episteme.harness.qa.tools import compact

    # It fits with the text cut to nothing; a drop note (about 45 more) would not fit.
    result = {**_passages(1, 5000), "notes": ["n" * 200]}
    out, dropped = compact(result, 400, 400)
    assert dropped is None and "omitted" not in out
    assert len(out["items"]) == 1 and out["notes"] == ["n" * 200]
    assert len(json.dumps(out)) <= 400


def test_compact_fits_texts_above_the_floor_without_dropping():
    from episteme.harness.qa.tools import compact

    out, dropped = compact(_passages(2, 1800), 3000, 400)
    assert dropped is None and len(out["items"]) == 2 and out["truncated"] is True
    assert len(out["items"][0]["passages"][0]["text"]) == 1000 + 3


def test_tool_result_cap_drops_items_last_and_says_so():
    rows = [claim("y" * 50, "v", f"KEY-{i:04d}", group=i + 1) for i in range(200)]
    tools, store = _resolved(FakeReader({"trials": rows}), qa_tool_result_chars=1200)
    out = tools.trials(1)
    assert len(json.dumps(out)) <= 1200
    kept = [i["id"] for i in out["items"]]
    assert kept == [f"trials:KEY-{i:04d}" for i in range(len(kept))]
    assert out["omitted"] == 200 - len(kept)
    note_ = f"capped: {len(kept)} of 200 items shown (result size)"
    assert note_ in out["notes"]
    assert note_ in store.gap_notes()
    assert note_ in store.calls()[-1]["notes"]
    assert len(store.ids() & {f"trials:KEY-{i:04d}" for i in range(200)}) == 200


def test_compact_never_adds_items_to_a_result_without_them():
    from episteme.harness.qa.tools import compact

    result = {"tool": "translate_question", "terms": [], "notes": ["n" * 300]}
    out, dropped = compact(result, 100)
    assert "items" not in out and "omitted" not in out
    assert dropped is None
    assert out["notes"] == ["n" * 300]


def test_tool_db_error_becomes_gap():
    reader = FakeReader({"trials": [claim("NCT1 phase 2", "2", "NCT1")]})
    tools, store = _resolved(reader)
    reader.fail["trials"] = psycopg.OperationalError(
        "canceling statement due to statement timeout\nCONTEXT: x"
    )
    out = tools.trials(1)
    assert out["error"] == "canceling statement due to statement timeout"
    note_ = "tool error: trials: canceling statement due to statement timeout"
    assert note_ in out["notes"]
    assert note_ in store.gap_notes()
    # The next call works.
    out = tools.trials(1)
    assert [i["id"] for i in out["items"]] == ["trials:NCT1"]
    assert [c["tool"] for c in store.calls()] == ["resolve_entity", "trials", "trials"]


def test_passage_db_error_becomes_gap():
    service = FakeService()
    tools, store = _tools(service=service)
    tools.translate_question("q")
    service.fail = psycopg.errors.QueryCanceled("canceling statement")
    out = tools.search_passages(["D1"])
    assert "tool error: search_passages: canceling statement" in store.gap_notes()
    assert out["error"] == "canceling statement"
    assert tools.search_passages(["D1"])["items"]


class _FakeReaderDB:
    def __init__(self):
        self.calls = []

    def call_public(self, function, *args):
        self.calls.append((function, *args))
        return [("row",)]


def test_public_reader_goes_through_the_reader_db():
    db = _FakeReaderDB()
    assert PublicReader(db).call("trials", 1) == [("row",)]
    assert db.calls == [("trials", 1)]


class _Cur:
    def __init__(self, conn, row_factory):
        self.conn, self.row_factory = conn, row_factory

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None

    def execute(self, query, params=None):
        self.conn.executed.append((query.as_string(None), params, self.row_factory))
        if self.conn.raise_next is not None:
            exc, self.conn.raise_next = self.conn.raise_next, None
            raise exc

    def fetchall(self):
        return [("claim",)]


class _Conn:
    def __init__(self):
        self.executed, self.closed, self.raise_next = [], False, None

    def cursor(self, row_factory=None):
        return _Cur(self, row_factory)

    def close(self):
        self.closed = True


def test_reader_db_call_public_returns_tuples_and_recovers():
    from psycopg.rows import tuple_row

    from episteme.reference.question_mcp import ReaderDB

    db = ReaderDB("x")
    conn = _Conn()
    db._conn = conn
    assert db.call_public("trials", 1) == [("claim",)]
    query, params, factory = conn.executed[0]
    assert query == 'SELECT * FROM "episteme_api"."trials"(%s)'
    assert params == (1,)
    assert factory is tuple_row
    conn.raise_next = psycopg.OperationalError("server closed the connection")
    with pytest.raises(psycopg.OperationalError):
        db.call_public("trials", 1)
    # The broken connection is closed and dropped; the next call opens a new one.
    assert conn.closed and db._conn is None


def test_call_public_runs_only_the_public_functions():
    from episteme.reference import _api

    with pytest.raises(ValueError, match="unknown public API function"):
        _api.call_public(_Conn(), "graph_neighbours", "pubmed:1", "cites")
    assert {"search_passages", "match_terms"}.isdisjoint(_api.PUBLIC_FUNCTIONS)


def missing(source):
    return (
        "missing",
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        source,
        None,
        None,
        None,
        None,
        None,
    )


def test_missing_dataset_and_label_history_are_gaps():
    reader = FakeReader(
        {
            "approval_status": [claim("NDA-1", "a", "NDA-1"), missing("ema_medicines")],
            "current_label": [note("change history not determinable")],
        }
    )
    tools, store = _resolved(reader)
    out = tools.approval_status(1)
    assert out["missing"] == ["ema_medicines"]
    assert "missing dataset: ema_medicines" in out["notes"]
    tools.current_label(1)
    assert store.gap_notes()[-2:] == [
        "missing dataset: ema_medicines",
        "change history not determinable",
    ]


def test_mapping_error_becomes_gap_and_the_run_goes_on():
    # A claim row with the wrong column count: rows_to_result raises ValueError.
    reader = FakeReader({"trials": [("claim", 1, 0)]})
    tools, store = _resolved(reader)
    out = tools.trials(1)
    assert out["error"] == "claim_row has 14 columns, got 3"
    assert "tool error: trials: claim_row has 14 columns, got 3" in store.gap_notes()
    reader.rows["trials"] = [claim("NCT1", "2", "NCT1")]
    assert [i["id"] for i in tools.trials(1)["items"]] == ["trials:NCT1"]


@pytest.mark.parametrize("bad", ["\u0663", "1\u0663", "\u00b2", "-1", "1.0", None, 1.5])
def test_odd_substance_keys_refused_not_crashed(bad):
    tools, _ = _resolved()
    with pytest.raises(ToolRefused):
        tools.trials(bad)
    assert tools.trials("1")["tool"] == "trials"


def test_resolve_entity_ignores_a_non_ascii_digit_value():
    rows = [claim("S", "\u0663", None)]
    tools, store = _tools(FakeReader({"resolve_entity": rows}))
    out = tools.resolve_entity("x")
    assert out["items"][0]["substance_key"] is None
    assert store.substance_keys() == set()


@pytest.mark.parametrize("bad", [None, 5, ["metformin"], "  "])
def test_non_text_arguments_refused(bad):
    tools, _ = _tools()
    with pytest.raises(ToolRefused):
        tools.resolve_entity(bad)
    with pytest.raises(ToolRefused):
        tools.translate_question(bad)


def test_literature_skips_rows_without_an_id_and_joins_descriptions():
    reader = FakeReader(
        {
            "search_terms": [article("pubmed:7", "Liver injury"), article("pubmed:")],
            "literature_by_mesh": [article("pubmed:7", "Liver injury")],
        }
    )
    tools, store = _resolved(reader)
    tools.translate_question("q")
    out = tools.literature_by_terms(["D1"])
    assert [i["id"] for i in out["items"]] == ["pmid:7"]
    assert "" not in store.ids() and "pmid:" not in store.ids()
    out = tools.literature_by_substance(1)
    text = store.get("pmid:7").text
    assert "Liver injury (2020)" in text
    assert "MeSH Liver Diseases" in text
    assert len(text.splitlines()) == 2


def test_tools_from_threads_store_every_claim():
    """PydanticAI runs the tool calls of one response at the same time in worker threads:
    the same record key with different text gives distinct ids, all stored."""
    import threading

    class ThreadReader(FakeReader):
        def call(self, function, *args):
            if function == "trials":
                return [claim(f"text of {threading.current_thread().name}", "v", "NCT1")]
            return super().call(function, *args)

    tools, store = _resolved(ThreadReader())
    start = threading.Barrier(8)
    outs: dict[str, str] = {}

    def work() -> None:
        start.wait()
        outs[threading.current_thread().name] = tools.trials(1)["items"][0]["id"]

    threads = [threading.Thread(target=work, name=f"w{i}") for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(set(outs.values())) == 8
    for name, eid in outs.items():
        assert store.get(eid).text == f"text of {name}"


# -- own-article exclusion (compare mcq-lookups on PubMedQA) ------------------------------

OTHER = {**ARTICLE, "article_id": "pubmed:22", "source": "pubmed", "pmid": 22, "pmcid": None}


def test_search_passages_drops_an_excluded_pmid_and_keeps_the_others():
    tools, store = _tools(service=FakeService(articles=[ARTICLE, OTHER]))
    tools.exclude_pmids = frozenset({"11"})
    tools.translate_question("q")
    out = tools.search_passages(["D1"])
    assert [i["id"] for i in out["items"]] == ["pubmed:22"]
    assert store.get("pmcid:PMC1") is None and store.get("pmcid:PMC1#4") is None
    assert out["notes"].count("excluded: own article") == 1
    assert store.calls()[-1]["notes"].count("excluded: own article") == 1


def test_search_passages_matches_an_int_pmid():
    tools, _ = _tools(service=FakeService(articles=[ARTICLE, OTHER]))
    tools.exclude_pmids = frozenset({"22"})
    tools.translate_question("q")
    assert [i["id"] for i in tools.search_passages(["D1"])["items"]] == ["pmcid:PMC1"]


def test_literature_tools_drop_an_excluded_pmid_and_keep_the_others():
    reader = FakeReader(
        {
            "search_terms": [article("pubmed:7"), article("pubmed:8"), article_note("terms used")],
            "literature_by_mesh": [article("pubmed:7"), article("pubmed:9")],
        }
    )
    tools, store = _resolved(reader)
    tools.exclude_pmids = frozenset({"7"})
    tools.translate_question("q")
    out = tools.literature_by_terms(["D1"])
    assert [i["id"] for i in out["items"]] == ["pmid:8"]
    assert "excluded: own article" in out["notes"] and store.get("pmid:7") is None
    out = tools.literature_by_substance(1)
    assert [i["id"] for i in out["items"]] == ["pmid:9"]
    assert out["notes"].count("excluded: own article") == 1


def test_empty_exclusion_changes_nothing():
    reader = FakeReader({"search_terms": [article("pubmed:7")]})

    def outputs(set_it):
        tools, store = _tools(reader=reader, service=FakeService(articles=[ARTICLE, OTHER]))
        if set_it:
            tools.exclude_pmids = frozenset()
        tools.translate_question("q")
        return tools.search_passages(["D1"]), tools.literature_by_terms(["D1"]), store.notes()

    assert _tools()[0].exclude_pmids == frozenset()
    assert outputs(True) == outputs(False)
    assert not any("excluded" in str(o) for o in outputs(True))
