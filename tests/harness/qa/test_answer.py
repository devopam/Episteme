from __future__ import annotations

import pytest
from pydantic import ValidationError

from episteme.harness.qa.answer import (
    REMOVED_GAP,
    Answer,
    Statement,
    check_answer,
    finalize,
    parse_cites,
    render,
    statement_findings,
)
from episteme.harness.qa.evidence import Evidence, EvidenceStore

Q = "What is the effect of metformin on weight in adults?"


def _ev(id_, text, kind="claim", provenance=None, basis="basis", tool="tool"):
    prov = {"source": "src", "release": "r1"} if provenance is None else provenance
    return Evidence(id_, kind, text, prov, basis, tool)


def _store(*items: Evidence, notes: tuple[tuple[str, str], ...] = ()) -> EvidenceStore:
    store = EvidenceStore()
    for e in items:
        store.add(e)
    for tool, note in notes:
        store.add_note(tool, note)
    return store


def _answer(*statements: tuple[str, list[str]], gaps=(), status="answered") -> Answer:
    return Answer(
        statements=[Statement(text=t, cites=c) for t, c in statements],
        gaps=list(gaps),
        status=status,
    )


def _pmc_store() -> EvidenceStore:
    return _store(
        _ev("pmcid:PMC3724583", "Metformin reduced weight in adults", "article"),
        _ev("pmcid:PMC4902210", "Metformin lowered body weight in obese adults", "article"),
    )


def test_combined_citation_parsed():
    # The spike regression: one bracketed string with two ids.
    assert parse_cites(["[pmcid:PMC3724583, pmcid:PMC4902210]"]) == [
        "pmcid:PMC3724583",
        "pmcid:PMC4902210",
    ]
    # Case and spacing of the prefix only; the key keeps its case; repeats once.
    assert parse_cites(["PMCID: PMC3724583", " pmid:12 ; pmid:13", "pmid:12"]) == [
        "pmcid:PMC3724583",
        "pmid:12",
        "pmid:13",
    ]
    assert parse_cites(["trials:NCT01234567#2", "[]", ""]) == ["trials:NCT01234567#2"]
    # A record key may hold a comma (a multi-value key): split only before an id prefix.
    assert parse_cites(["[safety_actions:A1,B2; approval_status:EMEA/H/C/1]"]) == [
        "safety_actions:A1,B2",
        "approval_status:EMEA/H/C/1",
    ]
    # The typed answer parses its cites the same way, also from one string.
    s = Statement(text="x", cites="[pmcid:PMC3724583, pmcid:PMC4902210]")
    assert s.cites == ["pmcid:PMC3724583", "pmcid:PMC4902210"]
    answer = _answer(
        ("Metformin reduced weight in adults.", ["[pmcid:PMC3724583, PMCID:PMC4902210]"])
    )
    assert check_answer(answer, _pmc_store(), Q, 0.5) == []


def test_status_literal_enforced():
    with pytest.raises(ValidationError):
        Answer(statements=[], gaps=[], status="maybe")


def test_no_cite_rejected():
    answer = _answer(("Metformin reduced weight in adults.", []))
    msgs = check_answer(answer, _pmc_store(), Q, 0.5)
    assert len(msgs) == 1 and msgs[0].startswith("statement 1:")
    assert "no citation" in msgs[0]


def test_unknown_id_rejected_with_id_named():
    answer = _answer(
        ("Metformin reduced weight in adults.", ["pmcid:PMC3724583"]),
        ("Metformin lowered weight.", ["pmcid:PMC3724583", "pmcid:PMC9999999"]),
    )
    msgs = check_answer(answer, _pmc_store(), Q, 0.5)
    assert len(msgs) == 1
    assert msgs[0].startswith("statement 2:")
    assert "unknown id pmcid:PMC9999999" in msgs[0]


def test_invented_number_rejected_only_against_cited_evidence():
    store = _store(
        _ev("faers_counts:K1", "1234 adverse event reports in 2020"),
        _ev("faers_counts:K2", "5678 adverse event reports in 2021"),
    )
    good = _answer(("FAERS held 1234 adverse event reports in 2020.", ["faers_counts:K1"]))
    assert check_answer(good, store, "FAERS reports", 0.5) == []
    # 5678 is stated by K2, but the statement cites K1 only.
    bad = _answer(("FAERS held 5678 adverse event reports in 2020.", ["faers_counts:K1"]))
    msgs = check_answer(bad, store, "FAERS reports", 0.5)
    assert len(msgs) == 1 and msgs[0].startswith("statement 1:")
    assert "5678" in msgs[0] and "1234" not in msgs[0]
    # A value of the question counts as stated.
    asked = _answer(
        ("FAERS held 1234 adverse event reports in 2020 and 2019.", ["faers_counts:K1"])
    )
    assert check_answer(asked, store, "FAERS reports from 2019 on", 0.5) == []
    # A date compares by value; the release of the provenance states a value too.
    store.add(_ev("approval_status:X", "approved in March", provenance={"release": "2024-03-05"}))
    dated = _answer(("Approved in March: 5 March 2024.", ["approval_status:X"]))
    assert check_answer(dated, store, "approval", 0.5) == []


def test_scores_and_ordinals_do_not_state_values():
    store = _store(
        _ev(
            "pmcid:PMC1#42",
            "Metformin reduced weight in adults.",
            "passage",
            provenance={"article_id": "pmcid:PMC1", "ord": 42, "bm25_score": 17.0, "year": 2019},
        )
    )
    year = _answer(("Metformin reduced weight in adults (2019).", ["pmcid:PMC1#42"]))
    assert check_answer(year, store, Q, 0.5) == []
    # The cited id written into the text is a citation, not a value.
    inline = _answer(("Metformin reduced weight in adults [pmcid:PMC1#42].", ["pmcid:PMC1#42"]))
    assert check_answer(inline, store, Q, 1.0) == []
    for value in ("42", "17"):
        bad = _answer((f"Metformin reduced weight in {value} adults.", ["pmcid:PMC1#42"]))
        msgs = check_answer(bad, store, Q, 0.5)
        assert len(msgs) == 1 and f"value {value} " in msgs[0]


def test_support_overlap_threshold():
    store = _store(_ev("c:1", "metformin reduces weight"))
    # Content words: metformin, reduce, weight, appetite -> 3 of 4 (stems: reduces/reducing).
    three = _answer(("Metformin reducing weight and appetite.", ["c:1"]))
    assert check_answer(three, store, "q", 0.75) == []
    # metformin, weight, liver, kidney -> 2 of 4: exactly half passes 0.5.
    half = _answer(("Metformin weight liver kidney.", ["c:1"]))
    assert check_answer(half, store, "q", 0.5) == []
    msgs = check_answer(half, store, "q", 0.51)
    assert len(msgs) == 1 and "not supported" in msgs[0] and "0.50" in msgs[0]
    # Stop words do not count; the evidence of every cited id counts.
    store.add(_ev("c:2", "liver kidney"))
    both = _answer(("The metformin and the weight of the liver and kidney.", ["c:1", "c:2"]))
    assert check_answer(both, store, "q", 1.0) == []


def test_support_uses_the_passages_of_a_cited_article():
    store = _store(
        _ev("pmcid:PMC1", "A trial title", "article"),
        _ev("pmcid:PMC1#2", "Metformin reduced body weight in adults.", "passage"),
    )
    answer = _answer(("Metformin reduced body weight in adults.", ["pmcid:PMC1"]))
    assert check_answer(answer, store, Q, 0.5) == []


def test_evidence_without_provenance_or_basis_blocked():
    store = _store(
        _ev("c:noprov", "metformin weight", provenance={}),
        _ev("c:nobasis", "metformin weight", basis=None),
        _ev("c:method", "metformin weight", provenance={"method": "exact"}, basis=None),
        _ev("c:ok", "metformin weight"),
    )
    msgs = check_answer(
        _answer(
            ("Metformin weight.", ["c:noprov"]),
            ("Metformin weight.", ["c:nobasis"]),
            ("Metformin weight.", ["c:method"]),
            ("Metformin weight.", ["c:ok"]),
        ),
        store,
        "q",
        0.5,
    )
    assert len(msgs) == 3
    assert msgs[0].startswith("statement 1:") and "c:noprov has no provenance" in msgs[0]
    assert msgs[1].startswith("statement 2:") and "c:nobasis has no confidence basis" in msgs[1]
    # A method in the provenance is not a confidence basis.
    assert msgs[2].startswith("statement 3:") and "c:method has no confidence basis" in msgs[2]


def test_gap_note_must_appear():
    store = _pmc_store()
    store.add_note("search_passages", "capped: 20 articles")
    store.add_note("current_label", "change history not determinable")
    s = ("Metformin reduced weight in adults.", ["pmcid:PMC3724583"])
    msgs = check_answer(_answer(s), store, Q, 0.5)
    assert len(msgs) == 2
    assert all(m.startswith("gaps:") for m in msgs)
    assert "capped: 20 articles" in msgs[0]
    # In substance: the key words of the note after its prefix, in one gap entry.
    ok = _answer(
        s,
        gaps=["Only 20 articles were read (capped).", "The change history is not determinable."],
    )
    assert check_answer(ok, store, Q, 0.5) == []
    # Key words spread over two entries do not count.
    split = _answer(s, gaps=["20 results", "articles", "change history not determinable"])
    assert len(check_answer(split, store, Q, 0.5)) == 1


def test_method_note_not_required():
    store = _pmc_store()
    store.add_note("faers_counts", "quarters that overlap the interval are counted whole")
    store.add_note("search_passages", "terms used: D1")
    s = ("Metformin reduced weight in adults.", ["pmcid:PMC3724583"])
    assert check_answer(_answer(s), store, Q, 0.5) == []


def test_status_no_supported_answer_with_statements_is_a_problem():
    s = ("Metformin reduced weight in adults.", ["pmcid:PMC3724583"])
    msgs = check_answer(_answer(s, status="no_supported_answer"), _pmc_store(), Q, 0.5)
    assert len(msgs) == 1 and msgs[0].startswith("status:")
    empty = _answer(status="no_supported_answer")
    assert check_answer(empty, _pmc_store(), Q, 0.5) == []


def test_statement_findings_list_every_problem():
    answer = _answer(("Metformin reduced weight in 42 adults.", ["pmcid:PMC1", "pmcid:PMC3724583"]))
    (finding,) = statement_findings(answer, _pmc_store(), Q, 0.5)
    assert finding.index == 1
    assert any("unknown id pmcid:PMC1" in p for p in finding.problems)
    assert any("42" in p for p in finding.problems)


def test_finalize_removes_failing_and_adds_gap():
    store = _pmc_store()
    store.add_note("search_passages", "capped: 20 articles")
    answer = _answer(
        ("Metformin reduced weight in adults.", ["pmcid:PMC3724583"]),
        ("Metformin cured 99 adults.", ["pmcid:PMC3724583"]),
        gaps=["Only 20 articles (capped)."],
    )
    final = finalize(answer, store, Q, 0.5)
    assert final.status == "answered"
    assert [s["text"] for s in final.statements] == ["Metformin reduced weight in adults."]
    assert len(final.removed) == 1
    removed = final.removed[0]
    assert removed["index"] == 2 and removed["text"] == "Metformin cured 99 adults."
    assert any("99" in p for p in removed["problems"])
    assert final.gaps == ["Only 20 articles (capped).", REMOVED_GAP]
    assert REMOVED_GAP == "a statement was removed: not supported by the sources"
    assert final.text == render(final)


def test_finalize_adds_gap_notes_the_model_left_out():
    store = _pmc_store()
    store.add_note("search_passages", "capped: 20 articles")
    answer = _answer(("Metformin reduced weight in adults.", ["pmcid:PMC3724583"]))
    final = finalize(answer, store, Q, 0.5)
    assert final.gaps == ["capped: 20 articles"]


def test_finalize_all_removed_gives_no_supported_answer():
    answer = _answer(
        ("Insulin cured diabetes.", ["pmcid:PMC3724583"]),
        ("Something.", ["pmid:404"]),
    )
    final = finalize(answer, _pmc_store(), Q, 0.5)
    assert final.status == "no_supported_answer"
    assert final.statements == []
    assert [r["index"] for r in final.removed] == [1, 2]
    assert final.gaps == [REMOVED_GAP]
    # The model's own no_supported_answer keeps its status and gaps.
    none = finalize(
        _answer(status="no_supported_answer", gaps=["no articles"]), _pmc_store(), Q, 0.5
    )
    assert (none.status, none.gaps, none.removed) == ("no_supported_answer", ["no articles"], [])


def test_provenance_and_basis_attached():
    store = _store(
        _ev(
            "pmcid:PMC1#2",
            "Metformin reduced body weight in adults.",
            "passage",
            provenance={"article_id": "pmcid:PMC1", "cross_encoder_score": 0.9},
            basis="retrieved: BM25 + MedCPT re-rank",
        ),
        _ev(
            "approval_status:EMEA/H/C/1",
            "metformin approved in adults",
            provenance={"source": "ema_medicines", "release": "r9", "method": "exact"},
            basis="authority record",
        ),
    )
    answer = _answer(
        ("Metformin reduced body weight in adults.", ["pmcid:PMC1#2", "approval_status:EMEA/H/C/1"])
    )
    final = finalize(answer, store, Q, 0.5)
    (st,) = final.statements
    assert st["cites"] == ["pmcid:PMC1#2", "approval_status:EMEA/H/C/1"]
    assert st["provenance"] == [
        {"id": "pmcid:PMC1#2", "article_id": "pmcid:PMC1", "cross_encoder_score": 0.9},
        {
            "id": "approval_status:EMEA/H/C/1",
            "source": "ema_medicines",
            "release": "r9",
            "method": "exact",
        },
    ]
    assert st["confidence_basis"] == ["retrieved: BM25 + MedCPT re-rank", "authority record"]


def test_render_lists_statements_with_ids_then_gaps():
    store = _pmc_store()
    answer = _answer(
        ("Metformin reduced weight in adults.", ["pmcid:PMC3724583"]),
        (
            "Metformin lowered body weight in obese adults.",
            ["pmcid:PMC4902210", "pmcid:PMC3724583"],
        ),
        gaps=["capped: 20 articles"],
    )
    final = finalize(answer, store, Q, 0.5)
    assert render(final) == (
        "1. Metformin reduced weight in adults. [pmcid:PMC3724583]\n"
        "2. Metformin lowered body weight in obese adults. [pmcid:PMC4902210, pmcid:PMC3724583]\n"
        "\n"
        "Gaps:\n"
        "- capped: 20 articles"
    )
    none = finalize(_answer(status="no_supported_answer"), store, Q, 0.5)
    assert render(none) == "No supported answer."
