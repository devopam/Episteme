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
    # A model_only sub-question with no tools passes next to a lookup.
    plan = _plan(("a", "model_only", []), ("b", "trial", ["trials"]))
    assert check_plan(plan, ALLOWED, 4, 5) == []
    plan = _plan(("a", "model_only", []), ("b", "model_only", []), ("c", "trial", ["trials"]))
    assert check_plan(plan, ALLOWED, 4, 5) == []
    # The other kind still needs tools, also next to a model_only one.
    plan = _plan(("a", "model_only", []), ("b", "trial", []))
    assert check_plan(plan, ALLOWED, 4, 5) == ["sub-question 2: name the tools it needs"]


def test_plan_instructions_name_find_terms_and_model_only():
    from episteme.harness.qa.run import PLAN_INSTRUCTIONS

    assert "ontology" in PLAN_INSTRUCTIONS and "model_only" in PLAN_INSTRUCTIONS
    flat = " ".join(PLAN_INSTRUCTIONS.split())
    assert (
        "An ontology question: find_terms with the medical name of the concept when you know "
        "it, the most specific name first (for example the neonatal form of a finding). When "
        "find_terms gives no conclusive match, call it again with the broader medical name, "
        "then with the described words. When find_terms gives close matches, do not call it "
        "again: choose the term whose label fits the question." in flat
    )
    assert "Name as few tools as the question needs" in PLAN_INSTRUCTIONS
    assert "{max_hops}" in PLAN_INSTRUCTIONS


def test_check_plan_names_four_tools_against_three():
    plan = _plan(
        ("a", "drug_fact", ["resolve_entity", "approval_status", "trials"]),
        ("b", "safety", ["safety_actions"]),
    )
    problems = check_plan(plan, ALLOWED, max_sub=4, max_hops=3)
    assert len(problems) == 1
    assert problems[0].startswith("the plan names 4 tools in all; name at most 3")


def test_plan_prompt_memory_and_lookup_rules():
    from episteme.harness.qa.run import PLAN_INSTRUCTIONS

    flat = " ".join(PLAN_INSTRUCTIONS.split())
    for text in (
        "Use memory for medical language and explanation: what a finding, disease or process "
        "is, how a mechanism works, why something happens.",
        "Use a lookup for anything that is quoted, cited, exact or current: a term id, a "
        "code, a dose, a date, a count, a label text, a study result, an approval or a "
        "recent change.",
        "A question that asks only for explanation gets one sub-question of kind model_only "
        "with no tools.",
        "When the question needs an exact value from a source that no tool below covers, "
        "also give one sub-question of kind model_only with no tools: the answer then says "
        "that the value is not available.",
        "A literature question: translate_question, then one search tool: search_passages, "
        "or literature_by_terms with descriptor UIs that translate_question returns.",
    ):
        assert text in flat
    assert "Some questions need no lookup" not in flat


def test_rendered_plan_instructions_name_no_withheld_source():
    from episteme.harness.qa.run import PLAN_INSTRUCTIONS

    tool_lines = "\n".join(
        f"- {name}: {(getattr(QATools, name).__doc__ or '').strip().splitlines()[0]}"
        for name in ALLOWED_TOOLS
    )
    text = PLAN_INSTRUCTIONS.format(max_sub=4, max_hops=3, tools=tool_lines).lower()
    assert "loinc" not in text and "edqm" not in text


def test_answer_prompt_rules():
    from episteme.harness.qa.run import ANSWER_INSTRUCTIONS

    flat = " ".join(ANSWER_INSTRUCTIONS.split())
    for text in (
        "- Call only the tools that the plan names. Call each search tool at most twice for "
        "one sub-question; then answer with what the results give.",
        "- When the plan names no tools and the question needs an exact value (a code, id, "
        "dose, date or count), give status no_supported_answer, no statements, a gap that "
        "says no source of this run gives the value, and, if useful, background that "
        "explains the concept without the value.",
    ):
        assert text in flat
    assert (
        "- For an ontology element, cite its term id exactly as find_terms gives it. When "
        "find_terms gives close matches, choose the term whose label fits the question and "
        "cite it, or give no_supported_answer when none fits. When find_terms gives no "
        "conclusive match, say so in gaps. List a close matches note in gaps either way." in flat
    )
    assert "Background may hold general medical values (for example a threshold)" in flat
    assert "gives no code or id" in flat
    assert "no number that a tool result of this run states" in flat
    assert "no dose, count, rate, date" not in flat
    assert flat.rindex("- When the tool results do not answer") > flat.index("- Call only")
    assert "loinc" not in flat.lower() and "edqm" not in flat.lower()
