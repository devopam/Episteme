from __future__ import annotations

import pytest
from pydantic import ValidationError

from episteme.harness.qa.answer import (
    BACKGROUND_HEADING,
    REMOVED_GAP,
    Answer,
    Statement,
    background_findings,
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
    assert len(msgs) == 1 and msgs[0].startswith("statement 1 (")
    assert "no citation" in msgs[0]


def test_unknown_id_rejected_with_id_named():
    answer = _answer(
        ("Metformin reduced weight in adults.", ["pmcid:PMC3724583"]),
        ("Metformin lowered weight.", ["pmcid:PMC3724583", "pmcid:PMC9999999"]),
    )
    msgs = check_answer(answer, _pmc_store(), Q, 0.5)
    assert len(msgs) == 1
    assert msgs[0].startswith("statement 2 (")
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
    assert len(msgs) == 1 and msgs[0].startswith("statement 1 (")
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
    assert msgs[0].startswith("statement 1 (") and "c:noprov has no provenance" in msgs[0]
    assert msgs[1].startswith("statement 2 (") and "c:nobasis has no confidence basis" in msgs[1]
    # A method in the provenance is not a confidence basis.
    assert msgs[2].startswith("statement 3 (") and "c:method has no confidence basis" in msgs[2]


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
    assert final.gaps_added == [REMOVED_GAP] and final.model_gaps() == [
        "Only 20 articles (capped)."
    ]
    assert REMOVED_GAP == "a statement was removed: not supported by the sources"
    assert final.text == render(final)


def test_uncited_statement_values_are_still_scanned():
    answer = _answer(("Metformin reduced weight in 42 adults.", []))
    (finding,) = statement_findings(answer, _pmc_store(), Q, 0.5)
    assert finding.problems[0].startswith("no citation")
    assert any("value 42 is not stated" in p for p in finding.problems)


def test_model_gap_with_unstated_value_is_retried_then_removed():
    store = _pmc_store()
    store.add_note("search_passages", "capped: 20 articles")
    s = ("Metformin reduced weight in adults.", ["pmcid:PMC3724583"])
    answer = _answer(s, gaps=["Only 25 articles were read (capped)."])
    msgs = check_answer(answer, store, Q, 0.5)
    assert msgs[0].startswith('gap 1 ("Only 25 articles')
    assert "value 25 is not stated by the tool results" in msgs[0]
    # The failing gap covers no note, so the note is also asked for.
    assert msgs[1].startswith("gaps: the tool note 'capped: 20 articles'")
    final = finalize(answer, store, Q, 0.5)
    assert final.gaps == ["capped: 20 articles"] and final.gaps_added == ["capped: 20 articles"]
    assert [(g["index"], g["text"]) for g in final.gaps_removed] == [
        (1, "Only 25 articles were read (capped).")
    ]
    # Values of a note, of the question and of store ids are stated.
    ok = _answer(s, gaps=["capped at 20 articles", f"pmcid:PMC3724583 read for {Q}"])
    assert check_answer(ok, store, Q, 0.5) == []
    assert finalize(ok, store, Q, 0.5).gaps_removed == []


def test_finalize_adds_gap_notes_the_model_left_out():
    store = _pmc_store()
    store.add_note("search_passages", "capped: 20 articles")
    answer = _answer(("Metformin reduced weight in adults.", ["pmcid:PMC3724583"]))
    final = finalize(answer, store, Q, 0.5)
    assert final.gaps == ["capped: 20 articles"]
    assert final.gaps_added == ["capped: 20 articles"] and final.model_gaps() == []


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
    store.add_note("search_passages", "capped: 20 articles")  # states the gap's value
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
    none = finalize(_answer(status="no_supported_answer"), _pmc_store(), Q, 0.5)
    assert render(none) == "No supported answer."


# -- review fixes (round 1) ----------------------------------------------------------
def _one(text, cites, store, question=Q, min_overlap=0.5):
    return check_answer(_answer((text, cites)), store, question, min_overlap)


def test_id_written_in_text_must_be_cited():
    store = _pmc_store()
    store.add(_ev("pmcid:PMC10234567", "Metformin reduced weight in adults", "article"))
    # An uncited 8-digit PMCID in the text fails, with the id named.
    msgs = _one(
        "Metformin reduced weight in adults (pmcid:PMC10234567).", ["pmcid:PMC3724583"], store
    )
    assert len(msgs) == 1 and "id pmcid:PMC10234567 is written in the text but not cited" in msgs[0]
    # So do an unknown id, a DOI, a claim id and a bare PMC number.
    for written in ("pmcid:PMC12", "doi:10.1000/xyz123", "trials:NCT01234567", "PMC12345"):
        msgs = _one(f"Metformin reduced weight in adults ({written}).", ["pmcid:PMC3724583"], store)
        assert len(msgs) == 1 and "is written in the text but not cited" in msgs[0], written
    # A cited longer id is not cut by a shorter cited prefix (PMC1 vs PMC10234567).
    store.add(_ev("pmcid:PMC1", "Metformin reduced weight in adults", "article"))
    text = "Metformin reduced weight in adults [pmcid:PMC1, pmcid:PMC10234567]."
    assert _one(text, ["pmcid:PMC1", "pmcid:PMC10234567"], store) == []
    assert "pmcid:PMC10234567 is written" in _one(text, ["pmcid:PMC1"], store)[0]


def test_bare_descriptor_ui_must_be_stated():
    store = _store(
        _ev("mesh:D008687", "Metformin (D008687)", "term", provenance={"descriptor_ui": "D008687"})
    )
    assert _one("Metformin is descriptor D008687.", ["mesh:D008687"], store, "q", 0.3) == []
    msgs = _one("Metformin is descriptor D009999.", ["mesh:D008687"], store, "q", 0.3)
    assert len(msgs) == 1 and "value D009999" in msgs[0]


def test_decimals_and_unit_digits_are_exact_values():
    store = _store(_ev("c:1", "Metformin reduced weight by 2.5 kg; HR 0.85; dose 5 mg; n=8"))
    q = "metformin"
    assert _one("Metformin reduced weight by 2.5 kg (HR 0.85).", ["c:1"], store, q) == []
    assert _one("Metformin dose 5 mg reduced weight in 3 studies.", ["c:1"], store, q) == []
    other = _store(_ev("c:2", "Metformin reduced weight in adults"))
    for text, value in (
        ("Metformin reduced weight by 2.5 kg.", "2.5"),
        ("Metformin reduced weight, HR 0.85.", "0.85"),
        ("Metformin 5 mg reduced weight.", "5"),
        ("Metformin reduced weight in adults (n = 7).", "7"),
    ):
        msgs = _one(text, ["c:2"], other, q)
        assert len(msgs) == 1 and f"value {value} " in msgs[0], text
    # A plain single-digit count is not checked.
    assert _one("Metformin reduced weight in 3 studies of adults.", ["c:2"], other, q) == []


def test_stemmer_forms_match():
    from episteme.harness.qa.answer import _stem

    groups = [
        ("bleed", "bleeds", "bleeding"),
        ("virus", "viruses"),
        ("analysis", "analyses"),
        ("stop", "stopped", "stopping"),
        ("reduce", "reduces", "reduced", "reducing"),
        ("dose", "doses", "dosing"),
    ]
    for group in groups:
        assert len({_stem(w) for w in group}) == 1, group


def test_one_word_statement_fails_support():
    store = _pmc_store()
    msgs = _one("Metformin.", ["pmcid:PMC3724583"], store)
    assert len(msgs) == 1 and "fewer than 2 content words" in msgs[0]


def test_negation_must_be_in_the_evidence():
    store = _pmc_store()
    msgs = _one("Metformin did not reduce weight in adults.", ["pmcid:PMC3724583"], store)
    assert len(msgs) == 1 and "negation" in msgs[0]
    store.add(_ev("c:neg", "Metformin did not reduce weight in adults"))
    assert _one("Metformin did not reduce weight in adults.", ["c:neg"], store) == []


def test_ids_case_fallback_and_space_split():
    store = _pmc_store()
    assert parse_cites(["pmcid:PMC3724583 pmcid:PMC4902210"]) == [
        "pmcid:PMC3724583",
        "pmcid:PMC4902210",
    ]
    assert parse_cites(["pmcid:PMC3724583, PMC4902210"]) == [
        "pmcid:PMC3724583",
        "pmcid:PMC4902210",
    ]
    # A space after the prefix colon is not a split point.
    assert parse_cites(["pmcid: PMC3724583"]) == ["pmcid:PMC3724583"]
    # One store id equal but for case: it resolves, and finalize keeps the store id.
    answer = _answer(("Metformin reduced weight in adults.", ["pmcid:pmc3724583"]))
    assert check_answer(answer, store, Q, 0.5) == []
    assert finalize(answer, store, Q, 0.5).statements[0]["cites"] == ["pmcid:PMC3724583"]
    # Two store ids equal but for case: no guess.
    store.add(_ev("c:Ab", "Metformin reduced weight in adults"))
    store.add(_ev("c:AB", "Metformin reduced weight in adults"))
    msgs = _one("Metformin reduced weight in adults.", ["c:ab"], store)
    assert len(msgs) == 1 and "unknown id c:ab" in msgs[0]


def test_retry_message_quotes_an_excerpt():
    store = _pmc_store()
    answer = _answer(
        ("Metformin reduced weight in adults.", ["pmcid:PMC3724583"]),
        ("Metformin cured 99 adults in a very long trial of many years.", ["pmcid:PMC3724583"]),
    )
    (msg,) = check_answer(answer, store, Q, 0.5)
    assert msg.startswith('statement 2 ("Metformin cured 99 adults in a very long…"): ')


def test_provenance_cannot_overwrite_the_id():
    store = _store(
        _ev("c:1", "Metformin reduced weight in adults", provenance={"id": "other", "source": "s"})
    )
    final = finalize(_answer(("Metformin reduced weight in adults.", ["c:1"])), store, Q, 0.5)
    assert final.statements[0]["provenance"] == [{"id": "c:1", "source": "s"}]


# -- review fixes (round 2) ----------------------------------------------------------
def test_cited_key_with_comma_or_space_written_in_text():
    store = _store(
        _ev("safety_actions:A1,B2", "Metformin recall in adults"),
        _ev("approval_status:EU 123", "Metformin approved in adults"),
    )
    q = "metformin recall approval EU 123"
    for text, cite in (
        ("Metformin recall in adults [safety_actions:A1,B2].", "safety_actions:A1,B2"),
        ("Metformin recall in adults (safety_actions:A1,B2)", "safety_actions:A1,B2"),
        ("Metformin approved in adults [approval_status:EU 123].", "approval_status:EU 123"),
    ):
        assert check_answer(_answer((text, [cite])), store, q, 0.5) == [], text
    # Another key written next to a cited one is still caught.
    msgs = _one(
        "Metformin recall in adults [safety_actions:A1,B2, safety_actions:C3].",
        ["safety_actions:A1,B2"],
        store,
        q,
    )
    assert len(msgs) == 1 and "id safety_actions:C3 is written in the text" in msgs[0]


def test_written_id_differs_from_cite_only_by_passage_suffix():
    store = _store(
        _ev("pmcid:PMC1", "A title", "article"),
        _ev("pmcid:PMC1#4", "Metformin reduced weight in adults.", "passage"),
    )
    assert _one("Metformin reduced weight in adults [pmcid:PMC1#4].", ["pmcid:PMC1"], store) == []
    assert _one("Metformin reduced weight in adults [pmcid:PMC1].", ["pmcid:PMC1#4"], store) == []


def test_stemmer_eed_doubled_ed_and_kept_words():
    from episteme.harness.qa.answer import _stem

    for group in (
        ("exceed", "exceeds", "exceeded", "exceeding"),
        ("succeed", "succeeded"),
        ("add", "added", "adding"),
    ):
        assert len({_stem(w) for w in group}) == 1, group
    assert (_stem("bias"), _stem("lens")) == ("bias", "lens")
    assert _stem("edemas") == _stem("edema")


# -- background part -----------------------------------------------------------------
@pytest.fixture
def store_with_faers():
    return _store(
        _ev(
            "faers_counts:q:1",
            "2024Q1: 412 reports name metformin as suspect",
            provenance={"source": "faers", "release": "r1", "value": "412"},
        )
    )


def _bg(*items: str) -> Answer:
    return Answer(statements=[], gaps=[], status="no_supported_answer", background=list(items))


def test_background_kept_when_clean(store_with_faers):
    a = _bg("Lactic acidosis risk rises with renal impairment.")
    assert background_findings(a, store_with_faers) == []
    final = finalize(a, store_with_faers, "q", 0.5)
    assert final.background == ["Lactic acidosis risk rises with renal impairment."]
    assert BACKGROUND_HEADING in final.text
    assert final.status == "no_supported_answer"


@pytest.mark.parametrize(
    "text",
    [
        "Interleukin-18 and IL-1 beta drive the inflammation.",
        "CYP3A4 metabolises the drug.",
    ],
)
def test_background_keeps_names_with_digits(store_with_faers, text):
    assert background_findings(_bg(text), store_with_faers) == []


@pytest.mark.parametrize("text", ["The dose is 500 mg.", "It was approved in 2019."])
def test_background_flags_values(store_with_faers, text):
    assert background_findings(_bg(text), store_with_faers)


@pytest.mark.parametrize(
    "text,label",
    [
        ("See pmcid:PMC123#4 for details.", "citation in background"),
        ("Risk is described in D007003 papers.", "citation in background"),
        ("The report faers_counts:q:1 is relevant.", "citation in background"),
        ('The label says "use with caution in renal impairment" for this.', "quote in background"),
        ("The label says “use with caution in renal impairment” here.", "quote in background"),
        ("There are 412 reports of this event.", "tool value in background"),
    ],
)
def test_background_rejected(store_with_faers, text, label):
    a = _bg(text)
    findings = background_findings(a, store_with_faers)
    assert findings and label in findings[0].problems
    final = finalize(a, store_with_faers, "q", 0.5)
    assert (
        final.background == [] and final.background_removed[0]["problems"] == findings[0].problems
    )
    assert final.background_removed[0]["index"] == 1
    assert BACKGROUND_HEADING not in final.text


def test_background_short_quote_and_unstated_number_pass(store_with_faers):
    a = _bg('Often called "lactic acidosis" in many notes.')
    assert background_findings(a, store_with_faers) == []


def test_check_answer_names_background_item(store_with_faers):
    a = _bg("There are 412 reports.")
    msgs = check_answer(a, store_with_faers, "q", 0.5)
    assert any(m.startswith('background 1 ("') for m in msgs)


def test_background_does_not_change_status(store_with_faers):
    a = _answer(("Metformin reduced weight in adults", ["pmcid:PMC3724583"]), status="answered")
    a.background = ["Good general knowledge."]
    store = _pmc_store()
    final = finalize(a, store, Q, 0.5)
    assert final.status == "answered" and final.background == ["Good general knowledge."]
    text = final.text
    assert text.index("1. ") < text.index(BACKGROUND_HEADING)


def test_render_puts_background_before_gaps(store_with_faers):
    a = _bg("General knowledge here.")
    a.gaps = []
    final = finalize(a, store_with_faers, "q", 0.5)
    expected = f"No supported answer.\n\n{BACKGROUND_HEADING}:\n- General knowledge here."
    assert final.text == expected


def test_answer_without_background_field_still_parses():
    parsed = Answer.model_validate({"statements": [], "gaps": [], "status": "no_supported_answer"})
    assert parsed.background == []


@pytest.mark.parametrize(
    "text",
    [
        "The usual dose is 5 mg.",
        "Give 2.5 mg/kg twice.",
        "Take it 2 times daily.",
        "About 30 percent of patients respond.",
        "Blood pressure above 140 mmHg.",
        "It was approved in 2019.",
        "Seen on 2020-03-04.",
        "Reported on March 12 by a clinic.",
        "Trial NCT01234567 tested it.",
        "Uses term:D007003 as the topic.",
        "Coded as E11.9 in billing.",
    ],
)
def test_value_in_background_is_invented(text):
    findings = background_findings(_bg(text), _store())
    assert findings and "value in background" in findings[0].problems


def test_dose_in_background_is_invented():
    a = _bg("The usual dose is 5 mg.")
    final = finalize(a, _store(), "q", 0.5)
    assert final.background == []
    assert "value in background" in final.background_removed[0]["problems"]


def test_year_in_background_is_invented():
    final = finalize(_bg("Metformin came into use in 1957."), _store(), "q", 0.5)
    assert final.background == []
    assert "value in background" in final.background_removed[0]["problems"]


def test_plain_background_passes():
    plain = [
        "Type 2 diabetes is a chronic metabolic disease.",
        "COVID-19 is caused by SARS-CoV-2.",
        "Down syndrome is caused by trisomy 21.",
        "The gene sits on chromosome 21.",
        "Metformin lowers hepatic glucose output.",
        "Vitamin B12 deficiency can follow long use. Interleukin 6 is a cytokine.",
        "Patients may have 2 or 3 symptoms.",
    ]
    final = finalize(_bg(*plain), _store(), "q", 0.5)
    assert final.background == plain and final.background_removed == []
    assert final.status == "no_supported_answer"


def test_repeated_statement_dropped_once():
    text = "Metformin reduced weight in adults"
    s = [(text, ["pmcid:PMC3724583"])] * 20
    final = finalize(_answer(*s), _pmc_store(), Q, 0.5)
    assert len(final.statements) == 1 and final.status == "answered"
    assert [r["problems"] for r in final.repeated] == [["repeated"]] * 19
    assert final.removed == [] and REMOVED_GAP not in final.gaps


def test_repeat_ignores_case_spacing_and_end_punctuation():
    a = _answer(
        ("Metformin reduced weight in adults.", ["pmcid:PMC3724583"]),
        ("  metformin  REDUCED weight in adults ", ["pmcid:PMC3724583"]),
    )
    final = finalize(a, _pmc_store(), Q, 0.5)
    assert len(final.statements) == 1 and len(final.repeated) == 1


def test_repeated_citation_in_one_statement_reduced():
    a = _answer(("Metformin reduced weight in adults", ["pmcid:PMC3724583", "pmcid:PMC3724583"]))
    final = finalize(a, _pmc_store(), Q, 0.5)
    assert final.statements[0]["cites"] == ["pmcid:PMC3724583"]
    assert [r["problems"] for r in final.repeated] == [["repeated"]]


def test_later_copy_with_valid_cite_survives_a_failing_first_copy():
    text = "Metformin reduced weight in adults"
    a = _answer((text, ["pmcid:PMC9999999"]), (text, ["pmcid:PMC3724583"]))
    final = finalize(a, _pmc_store(), Q, 0.5)
    assert [s["cites"] for s in final.statements] == [["pmcid:PMC3724583"]]
    assert len(final.removed) == 1 and final.repeated == []
    assert final.status == "answered"


def test_later_copy_with_another_valid_cite_adds_its_cite():
    text = "Metformin reduced weight in adults"
    a = _answer((text, ["pmcid:PMC3724583"]), (text, ["pmcid:PMC4902210"]))
    final = finalize(a, _pmc_store(), Q, 0.5)
    assert len(final.statements) == 1 and len(final.repeated) == 1
    s = final.statements[0]
    assert s["cites"] == ["pmcid:PMC3724583", "pmcid:PMC4902210"]
    assert len(s["provenance"]) == len(s["confidence_basis"]) == len(s["evidence"]) == 2


def test_value_label_is_kept_beside_tool_value_label():
    from episteme.harness.qa.run import problem_labels
    from episteme.harness.qa.score import INVENTED_LABELS

    store = _store(_ev("faers_counts:q:1", "50 reports", provenance={"value": "50"}))
    problems = background_findings(_bg("The dose is 50 mg daily."), store)[0].problems
    assert "tool value in background" in problems and "value in background" in problems
    assert set(problem_labels("; ".join(problems))) >= {"value in background"}
    assert set(problem_labels("; ".join(problems))) & INVENTED_LABELS
    assert problem_labels("tool value in background") == ["tool value in background"]


@pytest.mark.parametrize(
    "text",
    [
        "Give 5 milligrams twice.",
        "Give 5 MG once.",
        "Give 2 International Units.",
        "Pathway R-HSA-109582 is involved.",
        "Coded U07.1 for the disease.",
        "The CD4 count of 200 cells is low.",
        "About 1 in 700 births.",
        "Take 10 g/day for a week.",
        "Drink 2 L of fluid.",
        "Dose 5g now.",
        "It was studied from 1990-2000.",
        "Common in the 1990s.",
    ],
)
def test_more_values_in_background_are_flagged(text):
    findings = background_findings(_bg(text), _store())
    assert findings and "value in background" in findings[0].problems


@pytest.mark.parametrize(
    "text",
    [
        "Type 2 U-shaped curves are seen.",
        "In stage 2 L-dopa helps.",
        "Factor 8 u was low in some cases.",
        "Chromosome 21 g bands are studied.",
        "Interleukin 6 L chains differ.",
        "Class 2 G-protein receptors signal.",
        "About 1 in 3 patients respond.",
        "Course lasts 2 weeks or 1 to 2 hours daily.",
    ],
)
def test_plain_language_with_small_numbers_passes(text):
    assert background_findings(_bg(text), _store()) == []


@pytest.fixture
def store_with_name_numbers():
    return _store(_ev("c:1", "Reported values 18, 19 and 125 and 2.5 appear here"))


def test_background_name_tokens_are_not_values(store_with_name_numbers):
    a = _bg("IL-18 and COVID-19 raise CA-125 and miR-155 levels.")
    assert background_findings(a, store_with_name_numbers) == []


@pytest.mark.parametrize(
    "text",
    [
        "In 18 of the patients the level rose.",
        "A count of 1500 patients was seen.",
        "The level is 2.5 here.",
        "Take it twice daily 3 times a day.",
        "The dose is 500 mg.",
        "It was approved in 2019.",
    ],
)
def test_background_standalone_numbers_still_flagged(store_with_name_numbers, text):
    assert background_findings(_bg(text), store_with_name_numbers)


def test_mask_name_tokens_masks_names_but_not_ids_decimals_or_statistics():
    from episteme.harness.qa.answer import mask_name_tokens

    assert mask_name_tokens("IL-18, COVID-19, CA-125, miR-155, CYP3A4, HbA1c, H1N1.") == (
        "NAME, NAME, NAME, NAME, NAME, NAME, NAME."
    )
    for kept in ("PMID-12345678", "LOINC-2345-7", "HR-0.65", "OR-1.5", "NCT-123", "CI-95"):
        assert mask_name_tokens(kept) == kept


def test_mask_name_tokens_is_linear_on_a_long_letter_run():
    import time

    from episteme.harness.qa.answer import mask_name_tokens

    start = time.perf_counter()
    mask_name_tokens("A0" + "A" * 50_000 + "!")
    assert time.perf_counter() - start < 1.0
