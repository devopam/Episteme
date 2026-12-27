"""Stage B examples as training records in the harness format.

A record of a harness kind is the answer step as the QA harness sends it to the model
(``episteme.harness.qa.run``): the answer instructions with the plan as the system
message, the question as the user message, the tool calls and tool replies, and the
accepted ``final_result`` call, with the ``tools`` list of that step. The messages are
built as PydanticAI messages and converted by ``capture.to_openai_messages``, the
conversion of capture mode, so ids, argument strings and tool replies have the form
the harness model gets. A tuned model then works with the harness unchanged.

- ``grounded_qa``: a ``translate_question`` call with the question and its real reply
  (``terms``), then a ``search_passages`` call with descriptor UIs of that reply; its
  reply holds the passage as the one passage of one article, in the shape and within
  the size cap of ``QATools.search_passages``. The passage is one chunk of a slice row
  (``episteme.sft.passages.passage_rows``, id ``<article id>#<ord>``). The answer is one
  statement that cites the passage.
- ``abstain``: a ``translate_question`` call and its reply, then ``final_result`` with
  no statements and one gap (``ABSTAIN_GAPS``).
- ``background``: a ``translate_question`` call and its reply, then ``final_result``
  with no statements and the background.

Each record's plan names exactly the tools its messages call, so no record teaches the
model to leave a planned tool uncalled. The answer gaps are the gap notes of the tool
replies (``tool_gaps``: the notes ``finalize`` would add), in call order; an abstain
answer lists its own gap after them.
- ``medquad``: plain chat (user, assistant), no system message and no tools.
"""

from __future__ import annotations

import copy
import functools
import hashlib
import json
from typing import Any

from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)

from episteme.config import get_settings
from episteme.harness.qa.answer import _ORD
from episteme.harness.qa.capture import OUTPUT_TOOL, harness_tool_schemas, to_openai_messages
from episteme.harness.qa.evidence import GAP_PREFIXES, EvidenceStore
from episteme.harness.qa.plan import Plan, SubQuestion
from episteme.harness.qa.run import ANSWER_INSTRUCTIONS, PLAN_INSTRUCTIONS
from episteme.harness.qa.tools import compact
from episteme.reference.rules import MAH_MARKER
from episteme.sft.examples import PROMPTS, Abstain, Background, Example, GroundedQA
from episteme.sft.medquad import MedQuADExample

# The model name that picks the PydanticAI profile of the rendering: the student's.
RENDER_MODEL = "qwen3-4b"
TRANSLATE_TOOL = "translate_question"
SEARCH_TOOL = "search_passages"
# The gap of an abstain answer, by abstain reason.
ABSTAIN_GAPS: dict[str, str] = {
    MAH_MARKER: f"{MAH_MARKER}: the answer needs company data, which is not available",
    "unverified": "unverified: no source confirms this",
}
_TYPES: dict[str, type] = {
    "grounded_qa": GroundedQA,
    "abstain": Abstain,
    "background": Background,
    "medquad": MedQuADExample,
}


def prompt_digest(*, teacher: bool = False) -> str:
    """sha256 of the unformatted ``PLAN_INSTRUCTIONS``, ``ANSWER_INSTRUCTIONS`` and the
    ``GAP_PREFIXES`` tuple, the text of the training system prompts.
    ``teacher`` adds the ``background`` teacher prompt. The manifests of a render and of a
    capture hold it, so records made under different
    prompts show."""
    parts = [PLAN_INSTRUCTIONS, ANSWER_INSTRUCTIONS, json.dumps(list(GAP_PREFIXES))]
    if teacher:
        parts.append(PROMPTS["background"])
    return hashlib.sha256("\x00".join(parts).encode("utf-8")).hexdigest()


@functools.lru_cache(maxsize=8)
def _tools(model_name: str) -> list[dict]:
    return harness_tool_schemas("answer", model_name=model_name)


def _instructions(question: str, tools: list[str]) -> str:
    """The answer instructions as ``_answer_agent`` formats them, with a one-step
    literature plan that names ``tools``."""
    sub = SubQuestion(text=question, kind="literature", tools=tools)
    return ANSWER_INSTRUCTIONS.format(
        plan=Plan(subquestions=[sub]).model_dump_json(indent=1),
        max_descriptors=get_settings().qa_max_descriptors,
        gaps=", ".join(GAP_PREFIXES),
    )


def _checked_reply(terms: dict | None) -> Any:
    """The ``translate_question`` reply content of ``terms``; ``ValueError`` when absent."""
    if not isinstance(terms, dict) or terms.get("reply") is None:
        raise ValueError("terms need the translate_question reply")
    return terms["reply"]


def _checked_terms(terms: dict | None) -> tuple[Any, list[str]]:
    """The ``translate_question`` reply content and the descriptor UIs of ``terms``.
    Raises ``ValueError`` unless the UIs are 1 to ``qa_max_descriptors`` UIs that the
    reply's terms give. A reply given as JSON text is sent unchanged."""
    reply = _checked_reply(terms)
    try:
        parsed = json.loads(reply) if isinstance(reply, str) else reply
    except ValueError:
        raise ValueError("terms reply is not JSON") from None
    items = parsed.get("terms") if isinstance(parsed, dict) else None
    known = {t.get("descriptor_ui") for t in items or [] if isinstance(t, dict)}
    uis = (terms or {}).get("descriptor_uis")
    if not isinstance(uis, list) or not uis or not all(isinstance(u, str) for u in uis):
        raise ValueError("terms need 1 or more descriptor UIs")
    cap = get_settings().qa_max_descriptors
    if len(uis) > cap:
        raise ValueError(f"terms give {len(uis)} descriptor UIs; at most {cap}")
    unknown = [u for u in uis if u not in known]
    if unknown:
        raise ValueError(f"descriptor UIs {unknown} are not in the translate_question reply")
    return reply, list(uis)


def reply_object(reply: Any) -> dict[str, Any]:
    """A tool reply as a dict: JSON text parsed; anything else that is not a dict is
    ``{}``."""
    if isinstance(reply, str):
        try:
            reply = json.loads(reply)
        except ValueError:
            return {}
    return reply if isinstance(reply, dict) else {}


def tool_gaps(replies: list[tuple[str, Any]]) -> list[str]:
    """The gap notes of the tool replies ``[(tool, reply), ...]``, in call order, each
    once: the notes the harness records for the calls (``QATools._run`` adds every note
    to the store) and that ``finalize`` adds to an answer that leaves them out
    (``EvidenceStore.gap_notes``)."""
    store = EvidenceStore()
    for tool, reply in replies:
        for note in reply_object(reply).get("notes") or []:
            store.add_note(tool, str(note))
    return store.gap_notes()


def _search_reply(passage_ref: str, passage: str, uis: list[str]) -> dict[str, Any]:
    """The ``search_passages`` reply that holds one passage, as ``QATools._run`` returns
    it: one article (the passage id without its ordinal) with that passage, the thin
    result note of ``QATools._few_results`` when one article is below
    ``qa_min_articles``, and the size cap ``qa_tool_result_chars``. Raises
    ``ValueError`` when the cap would cut the passage: the teacher quoted it whole."""
    settings = get_settings()
    article = {
        "id": _ORD.sub("", passage_ref),
        "title": "",
        "year": None,
        "passages": [{"id": passage_ref, "section": None, "text": passage}],
    }
    notes: list[str] = []
    if settings.qa_min_articles > 1:
        notes.append(
            f"few results: drop {uis[-1]}"
            if len(uis) >= 2
            else "few results: try other descriptors from translate_question"
        )
    reply = {"tool": SEARCH_TOOL, "status": "searched", "items": [article], "notes": notes}
    out, dropped = compact(reply, settings.qa_tool_result_chars)
    if dropped is not None or out != reply:
        raise ValueError(
            f"the search_passages reply of {passage_ref!r} is over qa_tool_result_chars "
            f"({settings.qa_tool_result_chars}): the passage would be cut"
        )
    return reply


def _answer(
    statements: list[dict], gaps: list[str], status: str, background: list[str] | None = None
) -> dict[str, Any]:
    out: dict[str, Any] = {"statements": statements, "gaps": gaps, "status": status}
    if background is not None:
        out["background"] = background
    return out


def _harness_messages(
    example: Example, terms: dict | None
) -> tuple[str, list[str], list[ModelMessage]]:
    """The question, the planned tools and the PydanticAI messages of the answer step of
    ``example``."""
    question = example.question
    msgs: list[ModelMessage] = [ModelRequest(parts=[UserPromptPart(question)])]
    replies: list[tuple[str, Any]] = []
    n = 0

    def call(tool: str, args: dict[str, Any], reply: Any) -> None:
        nonlocal n
        call_id = f"call_{n}"
        n += 1
        replies.append((tool, reply))
        msgs.append(ModelResponse(parts=[ToolCallPart(tool, args, call_id)]))
        msgs.append(ModelRequest(parts=[ToolReturnPart(tool, reply, call_id)]))

    if isinstance(example, GroundedQA):
        terms_reply, uis = _checked_terms(terms)
        call(TRANSLATE_TOOL, {"question": question}, terms_reply)
        # ``include_narrower`` keeps its default, so it is not sent.
        call(
            SEARCH_TOOL,
            {"descriptor_uis": uis},
            _search_reply(example.passage_ref, example.passage, uis),
        )
        planned = [TRANSLATE_TOOL, SEARCH_TOOL]
        statement = {"text": example.answer, "cites": [example.passage_ref]}
        answer = _answer([statement], tool_gaps(replies), "answered")
    elif isinstance(example, Abstain | Background):
        call(TRANSLATE_TOOL, {"question": question}, _checked_reply(terms))
        planned = [TRANSLATE_TOOL]
        gaps = tool_gaps(replies)
        if isinstance(example, Abstain):
            answer = _answer([], [*gaps, ABSTAIN_GAPS[example.reason]], "no_supported_answer")
        else:
            answer = _answer([], gaps, "no_supported_answer", list(example.background))
    else:  # pragma: no cover - guarded by to_training_record
        raise ValueError(f"no harness rendering for {type(example).__name__}")
    msgs.append(ModelResponse(parts=[ToolCallPart(OUTPUT_TOOL, answer, f"call_{n}")]))
    return question, planned, msgs


def to_training_record(
    example: Example | MedQuADExample,
    *,
    kind: str,
    lineage: dict,
    terms: dict | None = None,
    model_name: str = RENDER_MODEL,
) -> dict:
    """``{"kind", "messages", "tools", "lineage"}`` for ``example``: OpenAI chat messages
    and the OpenAI ``tools`` list (``[]`` for plain chat). ``grounded_qa`` needs ``terms``:
    ``{"reply": <translate_question reply content>, "descriptor_uis": [<1 to
    qa_max_descriptors UIs of that reply>]}``. ``abstain`` and ``background`` need
    ``terms`` with the reply; their ``descriptor_uis`` may be empty. Raises
    ``ValueError`` for a kind with no rendering, an example of another kind, or missing
    or bad ``terms``."""
    expected = _TYPES.get(kind)
    if expected is None:
        raise ValueError(f"no training record for kind {kind!r}; expected one of {list(_TYPES)}")
    if not isinstance(example, expected):
        raise ValueError(f"kind {kind!r} needs a {expected.__name__}, not {type(example).__name__}")
    if isinstance(example, MedQuADExample):
        return {"kind": kind, "messages": example.to_chat(), "tools": [], "lineage": lineage}
    question, planned, msgs = _harness_messages(example, terms)
    messages = to_openai_messages(_instructions(question, planned), msgs, model_name=model_name)
    tools = copy.deepcopy(_tools(model_name))
    return {"kind": kind, "messages": messages, "tools": tools, "lineage": lineage}
