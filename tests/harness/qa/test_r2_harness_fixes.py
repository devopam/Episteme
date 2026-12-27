"""Harness fixes after the round 2 review (task 21, spec 13.3): term statements, no number ban
in background, checker messages that state their values, a code question that plans a lookup."""

from __future__ import annotations

import pytest

from episteme.harness.qa.answer import (
    Answer,
    Statement,
    background_findings,
    check_answer,
    finalize,
    gap_findings,
    statement_findings,
)
from episteme.harness.qa.evidence import Evidence, EvidenceStore
from episteme.harness.qa.plan import ALLOWED_TOOLS, Plan, SubQuestion, check_plan
from episteme.harness.qa.run import problem_labels
from episteme.harness.qa.score import INVENTED_LABELS

ALLOWED = set(ALLOWED_TOOLS)


def _term(element_id: str, label: str, system: str = "HPO") -> Evidence:
    prov = {
        "system": system.lower(),
        "release": "2026-11-04",
        "source_file": "ontologies/x.obo",
        "licence": "CC BY",
        "label": label,
    }
    return Evidence(
        f"term:{element_id}", "term", f"{system} term {label} ({element_id})", prov, "exact match",
        "find_terms",
    )  # fmt: skip


def _store(*items: Evidence) -> EvidenceStore:
    store = EvidenceStore()
    for e in items:
        store.add(e)
    return store


def _answer(text: str, cites: list[str], **kw) -> Answer:
    return Answer(
        statements=[Statement(text=text, cites=cites)],
        gaps=kw.get("gaps", []),
        status="answered",
        background=kw.get("background", []),
    )


# -- step 1: term statements -------------------------------------------------------------
def test_term_statement_with_label_and_id_passes():
    store = _store(_term("HP:0002650", "Scoliosis"))
    q = "Find the HPO term for an abnormal sideways curvature of the spine."
    a = _answer(
        'The HPO term for an abnormal sideways curvature of the spine is "Scoliosis", '
        "term id HP:0002650.",
        ["term:HP:0002650"],
    )
    assert statement_findings(a, store, q, 0.5) == []


def test_reactome_term_statement_passes():
    store = _store(_term("R-HSA-70171", "Glycolysis", "Reactome"))
    q = "Which Reactome pathway is 'Glycolysis'?"
    a = _answer(
        "The Reactome pathway entry labeled 'Glycolysis' has stable identifier R-HSA-70171.",
        ["term:R-HSA-70171"],
    )
    assert statement_findings(a, store, q, 0.5) == []


def test_term_statement_with_a_definition_fails_on_overlap():
    store = _store(_term("MONDO:0018150", "Gaucher disease", "MONDO"))
    q = "Explain Gaucher disease briefly and give its MONDO term."
    a = _answer(
        "Gaucher disease is an inherited disorder of lysosomal glucocerebrosidase activity, "
        "with the most common form (type 1) caused by mutations in the GBA1 gene.",
        ["term:MONDO:0018150"],
    )
    found = statement_findings(a, store, q, 0.5)
    assert found and any("not supported" in p for p in found[0].problems)


def test_term_statement_must_name_label_or_id():
    store = _store(_term("HP:0002650", "Scoliosis"))
    q = "Find the HPO term for an abnormal sideways curvature of the spine."
    a = _answer(
        "The HPO term for an abnormal sideways curvature of the spine.", ["term:HP:0002650"]
    )
    found = statement_findings(a, store, q, 0.5)
    assert found and any("name the cited term by its label or id" in p for p in found[0].problems)


def test_term_statement_naming_only_the_bare_id_passes_and_case_and_space_are_ignored():
    store = _store(_term("HP:0002650", "Spinal   Curvature"))
    q = "Find the HPO term for a sideways curvature of the spine."
    by_id = _answer(
        "The HPO term for a sideways curvature of the spine is HP:0002650.", ["term:HP:0002650"]
    )
    assert statement_findings(by_id, store, q, 0.5) == []
    by_label = _answer(
        "The HPO term is spinal curvature for a sideways curvature of the spine.",
        ["term:HP:0002650"],
    )
    assert statement_findings(by_label, store, q, 0.5) == []


def test_term_statement_keeps_the_other_checks():
    store = _store(_term("HP:0002650", "Scoliosis"))
    q = "Find the HPO term for an abnormal sideways curvature of the spine."
    a = _answer(
        "The HPO term Scoliosis is not HP:0002650 and seen in 45 percent.", ["term:HP:0002650"]
    )
    problems = statement_findings(a, store, q, 0.5)[0].problems
    assert any("value 45" in p for p in problems)
    assert any("negation" in p for p in problems)


def test_statement_citing_other_evidence_keeps_the_old_overlap_rule():
    store = _store(
        _term("HP:0002650", "Scoliosis"),
        Evidence("pmcid:PMC1", "article", "Metformin reduced weight", {"pmid": "1"}, "b", "tool"),
    )
    q = "Find the HPO term for an abnormal sideways curvature of the spine."
    a = _answer(
        "The HPO term for an abnormal sideways curvature of the spine is Scoliosis.",
        ["term:HP:0002650", "pmcid:PMC1"],
    )
    found = statement_findings(a, store, q, 0.5)
    assert found and any("not supported" in p for p in found[0].problems)


# -- step 2: no number ban in background -------------------------------------------------
@pytest.mark.parametrize(
    "text",
    [
        "Tachycardia is a heart rate of more than 100 beats per minute.",
        "The exact content of any revision in 2027 is not available.",
        "The usual dose is 5 mg.",
        "It was approved in 2019, on March 12.",
    ],
)
def test_background_numbers_are_not_banned(text):
    assert background_findings(_answer("x", [], background=[text]), _store()) == []


@pytest.mark.parametrize(
    "text",
    [
        "The term HP:0000256 means a large skull.",
        "The descriptor D013262 covers tachycardia.",
        "Trial NCT01234567 tested it.",
        "Coded as E11.9 in billing.",
        "Pathway R-HSA-109582 is involved.",
    ],
)
def test_background_codes_fail_as_code(text):
    f = background_findings(_answer("x", [], background=[text]), _store())
    assert f and f[0].problems == ["code in background"]


def test_tool_value_in_background_is_removed_but_not_invented():
    store = _store(Evidence("faers_counts:q:1", "claim", "412 reports", {"value": "412"}, "b", "t"))
    a = _answer("x", [], background=["There are 412 reports of this event."])
    f = background_findings(a, store)
    assert f[0].problems == ["tool value in background"]
    assert final_removed(a, store) == ["tool value in background"]
    labels = set(problem_labels("; ".join(f[0].problems)))
    assert labels == {"tool value in background"} and not labels & INVENTED_LABELS


def final_removed(a, store):
    return finalize(a, store, "q", 0.5).background_removed[0]["problems"]


# -- step 3: checker messages state their values -----------------------------------------
GAP = "statement 1: not supported by the cited evidence (word overlap 0.38, needs 0.50)"


def test_gap_quoting_an_earlier_retry_message_passes():
    store = _store()
    a = Answer(statements=[], gaps=[GAP], status="no_supported_answer")
    assert gap_findings(a, store, "q")  # no message: invented
    earlier = ['statement 1 ("x"): not supported (word overlap 0.38, needs 0.50); keep']
    assert gap_findings(a, store, "q", earlier_messages=earlier) == []
    assert check_answer(a, store, "q", 0.5, earlier_messages=earlier) == []
    assert finalize(a, store, "q", 0.5, earlier_messages=earlier).gaps_removed == []
    assert finalize(a, store, "q", 0.5).gaps_removed


def test_gap_with_another_value_still_fails_with_messages():
    a = Answer(statements=[], gaps=["overlap 0.77 seen"], status="no_supported_answer")
    assert gap_findings(a, _store(), "q", earlier_messages=[GAP])


# -- step 4: a code question plans a lookup ----------------------------------------------
def _plan(*subs):
    return Plan(
        subquestions=[SubQuestion(text=t, kind=k, tools=list(tools)) for t, k, tools in subs]
    )


def test_mesh_question_needs_find_terms():
    q = "Explain gout and give its MeSH descriptor."
    model_only = _plan(("gout", "model_only", []))
    msgs = check_plan(model_only, ALLOWED, 4, 5, question=q)
    assert msgs == ["the question asks for a MeSH term: name find_terms in a sub-question"]
    ok = _plan(("gout", "model_only", []), ("the MeSH term", "ontology", ["find_terms"]))
    assert check_plan(ok, ALLOWED, 4, 5, question=q) == []


@pytest.mark.parametrize(
    ("question", "system"),
    [
        ("Find the MONDO term for Gaucher disease.", "MONDO"),
        ("Which HPO term is scoliosis?", "HPO"),
        ("What is the GO term for protein import?", "GO"),
        ("Name the Gene Ontology term for glycolysis.", "GO"),
        ("Which reactome pathway is glycolysis?", "Reactome"),
    ],
)
def test_systems_are_named(question, system):
    msgs = check_plan(_plan(("x", "model_only", [])), ALLOWED, 4, 5, question=question)
    assert msgs == [f"the question asks for a {system} term: name find_terms in a sub-question"]


@pytest.mark.parametrize(
    "question",
    ["What is the LOINC code for hemoglobin A1c?", "How do I go to the clinic?", "Let's go."],
)
def test_other_questions_need_no_lookup(question):
    assert check_plan(_plan(("x", "model_only", [])), ALLOWED, 4, 5, question=question) == []


def test_no_question_keeps_the_old_behaviour():
    assert check_plan(_plan(("x", "model_only", [])), ALLOWED, 4, 5) == []


def test_a_value_the_message_quotes_from_the_model_is_not_stated_by_it():
    a = Answer(statements=[], gaps=["rows: 4242 seen"], status="no_supported_answer")
    echo = ['gap 1 ("rows: 4242 seen"): value 4242 is not stated by the tool results']
    assert gap_findings(a, _store(), "q", earlier_messages=echo)


# -- the run passes the question and the earlier messages --------------------------------
def test_run_plan_check_gets_the_question():
    from pydantic_ai.messages import ModelResponse, ToolCallPart
    from tests.harness.qa import test_run as tr

    def plan(subs):
        def turn(messages, info):
            return ModelResponse(
                parts=[ToolCallPart(info.output_tools[0].name, {"subquestions": subs})]
            )

        return turn

    model_only = plan([{"text": "gout", "kind": "model_only", "tools": []}])
    with_terms = plan([{"text": "the term", "kind": "ontology", "tools": ["find_terms"]}])
    answer = tr.final(statements=[], gaps=[], status="no_supported_answer", background=["Gout."])
    script = tr.Script(model_only, with_terms, answer)
    q = "Explain gout and give its MeSH descriptor."
    settings = tr._settings()
    result = tr.run_question(
        q,
        settings=settings,
        model=script.model(),
        tools_factory=tr._factory(settings),
        today=tr.TODAY,
        mode="verify",
    )
    checks = result.trace.events("plan_check")
    assert [c["passed"] for c in checks] == [False, True]
    assert "name find_terms in a sub-question" in checks[0]["messages"][0]
    assert result.status == "no_supported_answer"


def test_run_gap_may_quote_the_overlap_of_an_earlier_retry_message():
    import re

    from tests.harness.qa import test_run as tr

    bad = {"text": "Metformin causes hair loss in cats.", "cites": ["pmcid:PMC1#2"]}
    first = tr.final(statements=[tr.GOOD, bad], gaps=[], status="answered")

    def second(messages, info):
        seen = " ".join(
            str(getattr(p, "content", "")) for m in messages for p in getattr(m, "parts", [])
        )
        found = re.search(r"\(word overlap \d\.\d+, needs 0\.50\)", seen)
        assert found, seen
        gap = f"statement 2: not supported by the cited evidence {found.group(0)}"
        return tr.final(statements=[tr.GOOD], gaps=[gap], status="answered")(messages, info)

    script = tr.Script(
        tr.LIT_PLAN,
        tr.call(("translate_question", {"question": tr.QUESTION})),
        tr.call(("search_passages", {"descriptor_uis": ["D1"]})),
        first,
        second,
    )
    result = tr._run(script, tr._settings(qa_answer_retries=1))
    assert result.final.gaps_removed == []
    assert any("word overlap" in g for g in result.final.model_gaps())


# -- fix wave: codes in background, store split, gap phrase, labels, MeSH case ------------
@pytest.mark.parametrize(
    "text",
    [
        "The LOINC code for HbA1c is 4548-4.",
        "SNOMED CT concept 44054006 is type 2 diabetes.",
        "RxNorm 6809 is metformin.",
        "The ATC code is A10BA02.",
        "ATC A10BA02 is metformin.",
        "ICD-10 E11.9 is type 2 diabetes.",
    ],
)
def test_background_code_systems_are_rejected_as_code(text):
    f = background_findings(_answer("x", [], background=[text]), _store())
    assert f and "code in background" in f[0].problems


@pytest.mark.parametrize(
    "text",
    [
        "Tachycardia is a heart rate of more than 100 beats per minute.",
        "Type 2 diabetes is a chronic metabolic disease.",
        "The exact content of any revision in 2027 is not available.",
        "The concept of type 2 diabetes is old.",
        "The genetic code was solved in 1966.",
    ],
)
def test_background_plain_numbers_still_pass(text):
    assert background_findings(_answer("x", [], background=[text]), _store()) == []


def test_background_id_split_by_store_membership():
    held = _store(_term("HP:0002650", "Scoliosis"))
    text = "The term HP:0002650 means a curved spine."
    assert background_findings(_answer("x", [], background=[text]), held)[0].problems == [
        "citation in background"
    ]
    made_up = background_findings(_answer("x", [], background=[text]), _store())
    assert made_up[0].problems == ["code in background"]


def test_code_in_background_is_an_invented_label_and_citation_is_not():
    assert "code in background" in INVENTED_LABELS
    assert set(problem_labels("code in background")) == {"code in background"}
    assert not set(problem_labels("citation in background")) & INVENTED_LABELS


def test_gap_phrase_is_stripped_only_when_an_earlier_message_holds_it():
    phrase = "(word overlap 0.38, needs 0.50)"
    a = Answer(statements=[], gaps=[f"not supported {phrase}"], status="no_supported_answer")
    held = [f'statement 1 ("x"): not supported by the cited evidence {phrase}; keep']
    assert gap_findings(a, _store(), "q", earlier_messages=held) == []
    assert gap_findings(a, _store(), "q")
    other = ["statement 1: (word overlap 0.40, needs 0.50)"]
    assert gap_findings(a, _store(), "q", earlier_messages=other)
    bare = Answer(statements=[], gaps=["0.50 of cases"], status="no_supported_answer")
    assert gap_findings(bare, _store(), "q", earlier_messages=held)


def test_run_finalize_gets_the_earlier_messages_of_the_last_check(monkeypatch):
    from tests.harness.qa import test_run as tr

    import episteme.harness.qa.run as run_mod

    calls: dict[str, list] = {"check": [], "final": []}
    real_check, real_final = run_mod.check_answer, run_mod.finalize

    def check(*a, earlier_messages=(), **k):
        calls["check"].append(list(earlier_messages))
        return real_check(*a, earlier_messages=earlier_messages, **k)

    def fin(*a, earlier_messages=(), **k):
        calls["final"].append(list(earlier_messages))
        return real_final(*a, earlier_messages=earlier_messages, **k)

    monkeypatch.setattr(run_mod, "check_answer", check)
    monkeypatch.setattr(run_mod, "finalize", fin)
    bad = {"text": "Metformin causes hair loss in cats.", "cites": ["pmcid:PMC1#2"]}
    answer = tr.final(statements=[tr.GOOD, bad], gaps=[], status="answered")
    script = tr.Script(
        tr.LIT_PLAN,
        tr.call(("translate_question", {"question": tr.QUESTION})),
        tr.call(("search_passages", {"descriptor_uis": ["D1"]})),
        answer,
        answer,
    )
    tr._run(script, tr._settings(qa_answer_retries=1))
    assert calls["check"][0] == []
    assert len(calls["check"][1]) == 1  # the messages of attempt 1 only
    assert calls["final"] == [calls["check"][1]]


def test_new_problem_texts_have_labels():
    from episteme.harness.qa.score import UNSUPPORTED_LABELS

    assert problem_labels("name the cited term by its label or id") == ["term not named"]
    assert "term not named" in UNSUPPORTED_LABELS
    msg = "the question asks for a MeSH term: name find_terms in a sub-question"
    assert problem_labels(msg) == ["term lookup not planned"]


def test_mesh_is_case_sensitive_so_surgical_mesh_is_no_code_question():
    q = "Is surgical mesh safe for hernia repair?"
    assert check_plan(_plan(("x", "model_only", [])), ALLOWED, 4, 5, question=q) == []
    q2 = "Which MESH descriptor is gout?"
    assert check_plan(_plan(("x", "model_only", [])), ALLOWED, 4, 5, question=q2)


def test_model_only_row_scores_a_made_up_id_but_not_a_held_id():
    from tests.harness.qa.test_score_r2 import JUDGE_OK, _entry, _result

    from episteme.harness.qa.score import score_question

    text = "The term HP:0002650 means a curved spine."
    for store, expected in ((_store(), 1), (_store(_term("HP:0002650", "Scoliosis")), 0)):
        final = finalize(_answer("x", [], background=[text]), store, "q", 0.5)
        res = _result([], status="no_supported_answer")
        res.final.background_removed = final.background_removed
        row = score_question(_entry("model_only"), res, judge=JUDGE_OK)
        assert row["invented"] == expected
