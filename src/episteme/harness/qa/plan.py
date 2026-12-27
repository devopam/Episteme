"""The typed plan of one question and its limit check (spec 5.3).

The first model step returns a ``Plan``: sub-questions, each with a kind and the tools it
needs. ``check_plan`` rejects a plan that names a tool outside the allowed set, has too
many sub-questions or names too many tools (hops). A ``model_only`` sub-question names no
tools, alone or next to lookups (round 2: the plan prompt asks for one when a source is not
covered). Every other kind needs tools. The run gives its messages to the model as a retry.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel

SubQuestionKind = Literal[
    "literature", "drug_fact", "label_change", "trial", "safety", "ontology", "model_only"
]

# The tool names the model may plan and call: the public methods of ``QATools``, in the
# order the class defines them. An explicit list: a new public method of ``QATools`` is
# not a tool until it is named here (the tests check both sides).
ALLOWED_TOOLS: tuple[str, ...] = (
    "translate_question",
    "find_terms",
    "search_passages",
    "literature_by_terms",
    "literature_by_substance",
    "resolve_entity",
    "approval_status",
    "safety_actions",
    "current_label",
    "label_section_text",
    "label_changes",
    "trials",
    "faers_counts",
)


class SubQuestion(BaseModel):
    text: str
    kind: SubQuestionKind
    tools: list[str]


class Plan(BaseModel):
    subquestions: list[SubQuestion]


def check_plan(plan: Plan, allowed: set[str], max_sub: int, max_hops: int) -> list[str]:
    """The retry messages for ``plan``; empty when it passes. Hops are the tools named in
    all sub-questions together."""
    problems: list[str] = []
    n = len(plan.subquestions)
    if n == 0:
        problems.append(f"give 1 to {max_sub} sub-questions")
    elif n > max_sub:
        problems.append(f"give at most {max_sub} sub-questions, not {n}; merge or drop some")
    hops = 0
    for i, sub in enumerate(plan.subquestions, start=1):
        if not sub.text.strip():
            problems.append(f"sub-question {i}: write its text")
        if sub.kind == "model_only" and sub.tools:
            problems.append(f"sub-question {i}: model_only needs no tools")
        elif not sub.tools and sub.kind != "model_only":
            # A model_only sub-question needs no tools, alone or next to lookups.
            problems.append(f"sub-question {i}: name the tools it needs")
        unknown = [t for t in sub.tools if t not in allowed]
        if unknown:
            problems.append(
                f"sub-question {i}: unknown tool {', '.join(unknown)}; "
                f"use only {', '.join(sorted(allowed))}"
            )
        hops += len(sub.tools)
    if hops > max_hops:
        problems.append(
            f"the plan names {hops} tools in all; name at most {max_hops} (fewer sub-questions "
            "or fewer tools each)"
        )
    return problems
