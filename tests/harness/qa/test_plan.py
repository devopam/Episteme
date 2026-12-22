"""The typed plan and its limit check."""

from __future__ import annotations

import inspect

from episteme.harness.qa.plan import ALLOWED_TOOLS, Plan, SubQuestion, check_plan
from episteme.harness.qa.tools import QATools

ALLOWED = set(ALLOWED_TOOLS)


def _plan(*subs):
    return Plan(
        subquestions=[SubQuestion(text=t, kind=k, tools=list(tools)) for t, k, tools in subs]
    )


def test_allowed_tools_are_the_qatools_methods():
    public = {
        n for n, m in inspect.getmembers(QATools, inspect.isfunction) if not n.startswith("_")
    }
    assert set(ALLOWED_TOOLS) == public
    assert len(ALLOWED_TOOLS) == 13
    assert "translate_question" in ALLOWED_TOOLS and "faers_counts" in ALLOWED_TOOLS
    # An explicit tuple: every name is a QATools method, each named once.
    assert isinstance(ALLOWED_TOOLS, tuple) and len(set(ALLOWED_TOOLS)) == 13
    for name in ALLOWED_TOOLS:
        assert inspect.isfunction(getattr(QATools, name, None)), name


def test_good_plan_passes():
    plan = _plan(
        ("liver harm", "literature", ["translate_question", "search_passages"]),
        ("approval", "drug_fact", ["resolve_entity", "approval_status"]),
    )
    assert check_plan(plan, ALLOWED, max_sub=4, max_hops=5) == []


def test_unknown_tool_named():
    plan = _plan(("x", "literature", ["translate_question", "run_sql"]))
    problems = check_plan(plan, ALLOWED, 4, 5)
    assert len(problems) == 1 and "unknown tool run_sql" in problems[0]


def test_too_many_subquestions_and_hops():
    subs = [(f"q{i}", "trial", ["resolve_entity", "trials"]) for i in range(5)]
    problems = check_plan(_plan(*subs), ALLOWED, max_sub=4, max_hops=5)
    assert any("at most 4 sub-questions, not 5" in p for p in problems)
    assert any("names 10 tools" in p and "at most 5" in p for p in problems)


def test_hops_count_all_tools():
    plan = _plan(
        ("a", "drug_fact", ["resolve_entity", "approval_status", "trials"]),
        ("b", "safety", ["safety_actions", "faers_counts", "label_changes"]),
    )
    assert any("names 6 tools" in p for p in check_plan(plan, ALLOWED, 4, 5))
    assert check_plan(plan, ALLOWED, 4, 6) == []


def test_empty_plan_and_empty_parts_rejected():
    assert check_plan(Plan(subquestions=[]), ALLOWED, 4, 5) == ["give 1 to 4 sub-questions"]
    problems = check_plan(_plan((" ", "trial", [])), ALLOWED, 4, 5)
    assert "sub-question 1: write its text" in problems
    assert "sub-question 1: name the tools it needs" in problems


def test_model_only_plan_without_tools_passes():
    plan = _plan(("what is hypertension", "model_only", []))
    assert check_plan(plan, ALLOWED, 4, 5) == []


def test_model_only_with_tools_fails():
    plan = _plan(("x", "model_only", ["search_passages"]))
    assert check_plan(plan, ALLOWED, 4, 5) == ["sub-question 1: model_only needs no tools"]


def test_other_kind_without_tools_still_fails():
    for kind in ("literature", "drug_fact", "label_change", "trial", "safety", "ontology"):
        problems = check_plan(_plan(("x", kind, [])), ALLOWED, 4, 5)
        assert problems == ["sub-question 1: name the tools it needs"], kind
    # model_only is a plan of its own: next to another sub-question it needs tools too.
    plan = _plan(("a", "model_only", []), ("b", "trial", ["trials"]))
    assert "sub-question 1: name the tools it needs" in check_plan(plan, ALLOWED, 4, 5)


def test_plan_instructions_name_find_terms_and_model_only():
    from episteme.harness.qa.run import PLAN_INSTRUCTIONS

    assert "ontology" in PLAN_INSTRUCTIONS and "model_only" in PLAN_INSTRUCTIONS
    flat = " ".join(PLAN_INSTRUCTIONS.split())
    assert (
        "An ontology question: find_terms with the medical name of the concept when you know "
        "it, the most specific name first (for example the neonatal form of a finding). When "
        "find_terms gives no conclusive match, call it again with the broader medical name, "
        "then with the described words." in flat
    )
    assert "Name as few tools as the question needs" in PLAN_INSTRUCTIONS
    assert "{max_hops}" in PLAN_INSTRUCTIONS
