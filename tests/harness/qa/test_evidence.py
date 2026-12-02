from __future__ import annotations

import pytest

from episteme.harness.qa.evidence import GAP_PREFIXES, Evidence, EvidenceStore, is_gap


def _ev(id_: str, kind: str = "claim", text: str = "t", **kw) -> Evidence:
    return Evidence(
        id=id_,
        kind=kind,
        text=text,
        provenance=kw.get("provenance", {}),
        confidence_basis=kw.get("confidence_basis", "basis"),
        source_tool=kw.get("source_tool", "tool"),
    )


def test_gap_prefixes_are_the_spec_list_plus_the_harness_notes():
    assert GAP_PREFIXES == (
        "capped:",
        "not run:",
        "partial:",
        "missing index:",
        "history starts",
        "history ends",
        "changes after",
        "one release only",
        "US: no release",
        "EU history starts",
        "EU: no release",
        "limit:",
        "unknown descriptor:",
        "no searchable terms:",
        "not reranked:",
        "tool error:",
        "period not given;",
        "a statement was removed:",
    )


def test_gap_notes_filtered_by_prefix():
    store = EvidenceStore()
    store.add_note("faers_counts", "FAERS counts are by quarter")
    store.add_note("faers_counts", "quarters that overlap the interval are counted whole")
    store.add_note("search_passages", "terms used: D1")
    store.add_note("search_passages", "capped: 20 articles")
    store.add_note("safety_actions", "period not given; used 1900-01-01 to 2026-12-02")
    store.add_note("search_passages", "capped: 20 articles")  # a repeat is kept once
    assert store.gap_notes() == [
        "capped: 20 articles",
        "period not given; used 1900-01-01 to 2026-12-02",
    ]
    assert len(store.notes()) == 5
    assert not is_gap("FAERS counts are by quarter")
    assert is_gap("not reranked: budget")


def test_passages_resolve_by_article_id():
    store = EvidenceStore()
    store.add(_ev("pmcid:PMC1", "article", "A title"))
    store.add(_ev("pmcid:PMC1#3", "passage", "first passage"))
    store.add(_ev("pmcid:PMC1#7", "passage", "second passage"))
    store.add(_ev("pmid:9#1", "passage", "lone passage"))
    assert store.get("pmcid:PMC1#3").text == "first passage"
    article = store.get("pmcid:PMC1")
    assert article.kind == "article"
    assert "A title" in article.text
    assert "first passage" in article.text and "second passage" in article.text
    # An article known only through its passages still resolves.
    assert store.get("pmid:9").text == "lone passage"
    assert store.ids() >= {"pmcid:PMC1", "pmcid:PMC1#3", "pmcid:PMC1#7", "pmid:9", "pmid:9#1"}
    assert store.get("pmid:10") is None


def test_claim_id_suffix_when_keys_repeat():
    store = EvidenceStore()
    first = store.claim_id("trials", "NCT1", "phase 2", {"release": "r1"})
    store.add(_ev(first, text="phase 2", provenance={"release": "r1"}))
    # The same claim again keeps its id; another claim with the same key gets #2.
    assert store.claim_id("trials", "NCT1", "phase 2", {"release": "r1"}) == "trials:NCT1"
    second = store.claim_id("trials", "NCT1", "phase 3", {"release": "r1"})
    assert second == "trials:NCT1#2"
    store.add(_ev(second, text="phase 3", provenance={"release": "r1"}))
    assert store.claim_id("trials", "NCT1", "phase 4", {}) == "trials:NCT1#3"


def test_allowed_keys_and_calls():
    store = EvidenceStore()
    store.allow_descriptors(["D2", "D1", "D2"])
    store.allow_substance_keys([5, 6])
    store.allow_label_articles(["dailymed:s1"])
    assert store.descriptor_uis() == {"D1", "D2"}
    assert store.descriptor_order() == ["D2", "D1"]
    assert store.substance_keys() == {5, 6}
    assert store.label_article_ids() == {"dailymed:s1"}
    store.record_call("trials", {"substance_key": 5}, "abc", ["n"], 1.5)
    assert store.calls() == [
        {"tool": "trials", "args": {"substance_key": 5}, "digest": "abc", "notes": ["n"], "ms": 1.5}
    ]


def test_add_keeps_the_first_evidence_of_an_id():
    store = EvidenceStore()
    store.add(_ev("pmid:1", "article", "from literature"))
    store.add(_ev("pmid:1", "article", "again"))
    assert store.get("pmid:1").text == "from literature"


def test_evidence_kind_is_checked():
    with pytest.raises(ValueError):
        _ev("x", "opinion")
