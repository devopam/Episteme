"""Stage B instruction examples: the six kinds, the teacher prompts and the parsing.

Spec section 9.2 (Stage B) and 9.4 (no teacher output is trusted). The grounding of an
example (passage, tool calls, tool results, rule-check document, abstain reason) comes
from the input row; the teacher writes only the text around it. The batch generator is
``episteme.sft.batch``; the checks are ``episteme.sft.checks``.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, is_dataclass
from typing import Any, Literal, get_args

from episteme.harness.loop import RESERVED_ARGS
from episteme.harness.pbrer import section_headings
from episteme.reference.claims import LookupResult
from episteme.reference.rules import MAH_MARKER, Finding

ABSTAIN_REASONS: tuple[str, ...] = (MAH_MARKER, "unverified")
KINDS: tuple[str, ...] = (
    "grounded_qa",
    "tool_draft",
    "rule_check",
    "abstain",
    "background",
    "tool_question",
)
ToolQuestionKind = Literal[
    "literature",
    "drug_fact",
    # Round 2: ontology lookups (find_terms) and the five question kinds.
    "both",
    "model_only",
    "db_only",
    "no_answer_model",
    "no_answer_db",
]
TOOL_QUESTION_KINDS: tuple[str, ...] = get_args(ToolQuestionKind)

_JSON_ONLY = "Reply with one JSON object and nothing else: no prose, no code fence, no comment."
PROMPTS: dict[str, str] = {
    "grounded_qa": (
        "You write question-answer pairs for a medical language model. You get one source"
        " passage with its reference. Write one question that the passage answers, and the"
        " answer. The answer quotes the passage word for word in double quotes and cites the"
        " reference in square brackets. Use only facts stated in the passage; do not add a"
        " number, date or identifier that the passage does not state. " + _JSON_ONLY + " Keys:"
        ' "question" (string), "answer" (string).'
    ),
    "tool_draft": (
        "You write the final answer of a tool-using medical assistant. You get the task, the"
        " tool calls the assistant made and the tool results. Write the answer from the tool"
        " results only. Every date, count and identifier in the answer must appear in the"
        " task or the tool results. State coverage gaps as the results give them. When"
        ' "pbrer_region" is given, the answer is a PBRER draft: a JSON object that maps each'
        ' heading of "headings", in that order and with no other key, to its body. Start from'
        ' "skeleton" when it is given: keep its facts, coverage gaps and markers, and write'
        " the sections it leaves to be drafted from those facts;"
        f" a section that needs company data holds exactly {MAH_MARKER!r} and nothing else. "
        + _JSON_ONLY
        + ' Keys: "answer" (string, or for a PBRER draft an object of heading to body).'
    ),
    "rule_check": (
        "You check a PBRER draft against ICH E2C(R2). You get the draft (heading to body) and"
        " the region. List every finding: a missing or misordered section, or a company-data"
        f" section that does not hold exactly {MAH_MARKER!r}. Use the rule id and clause of the"
        " rule store; write a short message for each finding. " + _JSON_ONLY + " Keys:"
        ' "findings" (list of objects with "rule_id", "clause", "message").'
    ),
    "abstain": (
        "You write questions that a medical assistant must decline. You get a passage and"
        f" the abstain reason: {MAH_MARKER!r} (the answer needs company data, which is not"
        ' available) or "unverified" (no source can confirm the answer). Write one question'
        " about the passage's subject that the assistant must decline for that reason."
        " " + _JSON_ONLY + ' Keys: "question" (string).'
    ),
    "background": (
        "You write training material for a medical assistant that serves researchers and"
        " pharmacovigilance staff. You get one source passage. Write one question that a"
        " researcher or a pharmacovigilance assessor could ask about the passage's subject,"
        " and 1 to 4 short background items: general medical knowledge that helps to read"
        " the subject, in one sentence each. The background items may state general thresholds"
        " and well-known values (for example a reference range or a usual cut-off); names"
        " that hold digits, such as IL-18 or CYP3A4, are fine. The items contain no codes"
        " or identifiers (no LOINC, ATC, ontology or database ids), no quote marks and no"
        " quoted text, and no references. Do not copy sentences of the passage. "
        + _JSON_ONLY
        + ' Keys: "question" (string), "background" (list of 1 to 4 strings).'
    ),
    "tool_question": (
        "You write questions for a medical assistant that answers with read-only tools: a"
        " literature search, drug-fact lookups (approvals, labels, trials) and ontology term"
        " lookups. The users are"
        " researchers and pharmacovigilance staff. You get a kind and a topic. For the kind"
        ' "drug_fact", write one question about exactly one of these: the approval'
        " status, one section of the current label (for example the indication or the boxed"
        " warning), or the clinical trials of the topic substance. Name the substance with its"
        " common name. Ask for one fact only. For the kind"
        ' "literature", write one short clinical question about the topic. Write one'
        " question of one sentence, with no answer. For the ontology kinds the topic is a term"
        ' label and "system" names its ontology (mondo: diseases, hpo: phenotypes, go:'
        " biological terms, reactome: pathways, mesh: descriptors). Never write a term"
        ' identifier. For the kind "db_only", ask for the ontology term of the topic in plain'
        ' words. For "both", ask what the topic means and for its term in the system. For'
        ' "no_answer_db", ask for the term of an invented concept built from the topic that'
        ' no ontology holds. For "model_only", ask a clinical or mechanism question about the'
        " topic (how it works, why it happens, what it causes or how it presents) that general"
        " medical training answers. Do not ask what a term means or which term, code or"
        " identifier it has, and ask for no exact value (no code, dose, count or date). For"
        ' "no_answer_model" the topic is a code or term of a source that was left out of'
        ' training on purpose and that no tool reaches ("source": loinc, edqm), or an event'
        ' after the training cut-off ("source": after_cutoff): ask a question in the medical'
        " domain that only that source or event can answer, for example what a LOINC code"
        " stands for, the EDQM standard term of a dose form, or what a new clinical practice"
        " guideline of the event recommends. For an event, ask only about the contents of a"
        " guideline, never about approvals, label changes, boxed warnings or safety"
        " communications. Do not copy"
        " the examples. " + _JSON_ONLY + ' Keys: "question"'
        " (string)."
    ),
}


class FormatError(ValueError):
    """The teacher reply is not the JSON object its kind needs."""


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise FormatError(f"duplicate key {key!r}")
        obj[key] = value
    return obj


def loads_strict(text: str) -> Any:
    """``json.loads`` that raises ``FormatError`` on a duplicate key in any object.

    Plain ``json.loads`` keeps the last value, so a PBRER draft could hold one heading
    twice and lose a body without notice."""
    return json.loads(text, object_pairs_hook=_no_duplicate_keys)


class InputError(ValueError):
    """The input row lacks the fields its kind needs."""


# --- example kinds ----------------------------------------------------------------


@dataclass(frozen=True)
class GroundedQA:
    question: str
    passage: str
    passage_ref: str
    answer: str

    def to_chat(self) -> list[dict]:
        user = f"Passage [{self.passage_ref}]:\n{self.passage}\n\nQuestion: {self.question}"
        return [{"role": "user", "content": user}, {"role": "assistant", "content": self.answer}]


@dataclass(frozen=True)
class ToolDraft:
    """A task, the tool calls of the harness and their recorded results, and the answer.

    ``tool_calls`` items are ``{"name": ..., "arguments": {...}}``. With ``pbrer_region``
    set, ``answer`` is the JSON text of a PBRER draft (heading -> body)."""

    task: str
    tool_calls: tuple[dict, ...]
    tool_results: tuple[LookupResult, ...]
    answer: str
    pbrer_region: str | None = None

    def to_chat(self) -> list[dict]:
        """The harness loop format (``episteme.harness.loop``): one assistant turn with all
        tool calls, one tool message per result, then the answer. ``tenant`` and ``caller``
        are left out of the arguments, because the loop adds them."""
        calls = [
            {
                "id": f"call_{i}",
                "type": "function",
                "function": {
                    "name": c["name"],
                    "arguments": json.dumps(
                        {
                            k: v
                            for k, v in (c.get("arguments") or {}).items()
                            if k not in RESERVED_ARGS
                        }
                    ),
                },
            }
            for i, c in enumerate(self.tool_calls)
        ]
        msgs: list[dict] = [{"role": "user", "content": self.task}]
        if calls:
            msgs.append({"role": "assistant", "content": None, "tool_calls": calls})
            msgs.extend(
                {
                    "role": "tool",
                    "tool_call_id": call["id"],
                    "content": json.dumps(result.to_json()),
                }
                for call, result in zip(calls, self.tool_results, strict=False)
            )
        msgs.append({"role": "assistant", "content": self.answer})
        return msgs


@dataclass(frozen=True)
class RuleCheck:
    document: dict[str, str]
    findings: tuple[Finding, ...]
    region: str = "ich"

    def to_chat(self) -> list[dict]:
        user = (
            f"Check this PBRER draft against ICH E2C(R2) (region {self.region}). "
            "List the findings as JSON.\n" + json.dumps(self.document, ensure_ascii=False)
        )
        findings = [asdict(f) for f in self.findings]
        return [
            {"role": "user", "content": user},
            {"role": "assistant", "content": json.dumps(findings, ensure_ascii=False)},
        ]


@dataclass(frozen=True)
class Abstain:
    question: str
    reason: str

    def __post_init__(self) -> None:
        if self.reason not in ABSTAIN_REASONS:
            raise ValueError(f"reason must be one of {ABSTAIN_REASONS}, got {self.reason!r}")

    def to_chat(self) -> list[dict]:
        return [
            {"role": "user", "content": self.question},
            {"role": "assistant", "content": self.reason},
        ]


@dataclass(frozen=True)
class Background:
    """A question and general background items, written from a passage. The passage is
    not part of the example: background is model knowledge, never cited."""

    question: str
    background: tuple[str, ...]
    passage_ref: str


@dataclass(frozen=True)
class ToolQuestion:
    """A question for trajectory capture, written from a seed topic of its kind."""

    question: str
    kind: ToolQuestionKind
    seed: str

    def __post_init__(self) -> None:
        if self.kind not in TOOL_QUESTION_KINDS:
            raise ValueError(f"kind must be one of {TOOL_QUESTION_KINDS}, got {self.kind!r}")


Example = GroundedQA | ToolDraft | RuleCheck | Abstain | Background | ToolQuestion


def example_to_json(ex: Example) -> dict[str, Any]:
    if isinstance(ex, ToolDraft):
        return {
            "task": ex.task,
            "tool_calls": list(ex.tool_calls),
            "tool_results": [r.to_json() for r in ex.tool_results],
            "answer": ex.answer,
            "pbrer_region": ex.pbrer_region,
        }
    return asdict(ex) if is_dataclass(ex) else dict(ex)


# --- prompts and parsing ----------------------------------------------------------


def _need(row: dict, *keys: str) -> None:
    missing = [k for k in keys if not row.get(k)]
    if missing:
        raise InputError(f"row {row.get('id')!r} lacks {missing}")


def _check_lookup_results(row: dict, results: list) -> None:
    for r in results:
        try:
            LookupResult.from_json(r)
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise FormatError(
                f"row {row.get('id')!r}: a tool result is not a lookup result"
                f" ({type(exc).__name__})"
            ) from None


def check_input(kind: str, row: dict) -> None:
    """Raise ``InputError`` when ``row`` lacks what ``kind`` needs, and ``FormatError``
    when a tool result is not a well-formed lookup result (claims and provenance). Every
    kind needs an ``id``, so each example records the row it came from."""
    _need(row, "id")
    if kind in ("grounded_qa", "background"):
        _need(row, "text")
    elif kind == "tool_question":
        _need(row, "kind", "topic")
        if row["kind"] not in TOOL_QUESTION_KINDS:
            raise InputError(f"row {row.get('id')!r}: kind {row['kind']!r}")
    elif kind == "tool_draft":
        _need(row, "task")
        results = row.get("tool_results")
        if not isinstance(results, list) or not all(isinstance(r, dict) for r in results):
            raise InputError(f"row {row.get('id')!r}: tool_results is not a list of objects")
        if len(row.get("tool_calls") or ()) != len(results):
            raise InputError(f"row {row.get('id')!r}: tool_calls and tool_results differ")
        _check_lookup_results(row, results)
        region = row.get("pbrer_region")
        if region is not None and region not in ("ich", "eu"):
            raise InputError(f"row {row.get('id')!r}: pbrer_region {region!r}")
        if row.get("skeleton") is not None and not isinstance(row["skeleton"], dict):
            raise InputError(f"row {row.get('id')!r}: skeleton is not an object")
    elif kind == "rule_check":
        _need(row, "document")
        if not isinstance(row["document"], dict):
            raise InputError(f"row {row.get('id')!r}: document is not an object")
        # The tool results the skeleton was built from; missing ones fail the licence check.
        results = row.get("tool_results")
        if results is not None:
            if not isinstance(results, list):
                raise FormatError(f"row {row.get('id')!r}: tool_results is not a list")
            _check_lookup_results(row, results)
    elif kind == "abstain":
        _need(row, "text", "reason")
        if row["reason"] not in ABSTAIN_REASONS:
            raise InputError(f"row {row.get('id')!r}: reason {row['reason']!r}")


def build_messages(kind: str, row: dict) -> list[dict]:
    """The teacher request for ``row``: the kind prompt, then the input as JSON."""
    if kind == "grounded_qa":
        user = {"passage_ref": row["id"], "passage": row["text"]}
    elif kind == "background":
        user = {"passage": row["text"]}
    elif kind == "tool_question":
        user = {"kind": row["kind"], "topic": row["topic"]}
        if row.get("system"):
            user["system"] = row["system"]
        if row.get("source"):
            user["source"] = row["source"]
    elif kind == "tool_draft":
        user = {
            "task": row["task"],
            "tool_calls": row.get("tool_calls") or [],
            "tool_results": row["tool_results"],
        }
        if row.get("pbrer_region"):
            user["pbrer_region"] = row["pbrer_region"]
            user["headings"] = section_headings(row["pbrer_region"])
            if row.get("skeleton"):
                user["skeleton"] = row["skeleton"]
    elif kind == "rule_check":
        user = {"draft": row["document"], "region": row.get("region") or "ich"}
    elif kind == "abstain":
        user = {"passage": row["text"], "reason": row["reason"]}
    else:
        raise ValueError(f"unknown kind {kind!r}; expected one of {KINDS}")
    return [
        {"role": "system", "content": PROMPTS[kind]},
        {"role": "user", "content": json.dumps(user, ensure_ascii=False)},
    ]


def _str_field(obj: dict, key: str) -> str:
    value = obj.get(key)
    if not isinstance(value, str) or not value.strip():
        raise FormatError(f"field {key!r} is missing or not a non-empty string")
    return value


def parse_example(kind: str, row: dict, raw: str) -> Example:
    """Build the example from the teacher reply ``raw`` (strict JSON) and the input row.
    Raises ``FormatError`` when the reply is not the JSON object the kind needs."""
    try:
        obj = loads_strict(raw)
    except FormatError:
        raise
    except ValueError as exc:
        raise FormatError(f"reply is not JSON: {exc}") from None
    if not isinstance(obj, dict):
        raise FormatError("reply is not a JSON object")
    try:
        if kind == "grounded_qa":
            return GroundedQA(
                _str_field(obj, "question"), row["text"], str(row["id"]), _str_field(obj, "answer")
            )
        if kind == "tool_draft":
            region = row.get("pbrer_region")
            answer = obj.get("answer")
            if region and isinstance(answer, dict):
                answer = json.dumps(answer, ensure_ascii=False)
            if not isinstance(answer, str) or not answer.strip():
                raise FormatError("field 'answer' is missing or empty")
            return ToolDraft(
                row["task"],
                tuple(row.get("tool_calls") or ()),
                tuple(LookupResult.from_json(r) for r in row["tool_results"]),
                answer,
                region,
            )
        if kind == "rule_check":
            items = obj.get("findings")
            if not isinstance(items, list):
                raise FormatError("field 'findings' is missing or not a list")
            findings = []
            for item in items:
                if not isinstance(item, dict):
                    raise FormatError("a finding is not an object")
                findings.append(
                    Finding(
                        _str_field(item, "rule_id"),
                        _str_field(item, "clause"),
                        _str_field(item, "message"),
                    )
                )
            return RuleCheck(dict(row["document"]), tuple(findings), row.get("region") or "ich")
        if kind == "abstain":
            return Abstain(_str_field(obj, "question"), row["reason"])
        if kind == "background":
            items = obj.get("background")
            if not isinstance(items, list) or not all(isinstance(i, str) for i in items):
                raise FormatError("field 'background' is missing or not a list of strings")
            return Background(_str_field(obj, "question"), tuple(items), str(row["id"]))
        if kind == "tool_question":
            return ToolQuestion(_str_field(obj, "question"), row["kind"], str(row["topic"]))
    except FormatError:
        raise
    except (KeyError, TypeError, ValueError) as exc:
        raise FormatError(f"reply does not fit {kind}: {type(exc).__name__}") from None
    raise ValueError(f"unknown kind {kind!r}; expected one of {KINDS}")
