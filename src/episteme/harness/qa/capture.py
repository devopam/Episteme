"""Capture mode: a run's messages as the OpenAI chat messages the model was sent.

The training data of later steps must have the exact form the harness model sees. So the
conversion is PydanticAI's own: ``prepare_messages`` and the message mapping of an
``OpenAIChatModel`` (no request is sent; the client is never used). The model name picks
the PydanticAI profile, which decides details such as the protection of chat-template
special tokens; use the student's name (``harness_model``).

- ``to_openai_messages``: the step's messages, starting with the instructions as the
  system message; the trailing request (the tool reply to the accepted ``final_result``),
  which the model never got, is dropped.
- ``strip_failed_attempts``: removes the answers that the output checks refused, with
  the retry prompts that refused them. Tool feedback on ordinary calls stays.
- ``harness_tool_schemas``: the OpenAI ``tools`` list one step sends, ``final_result``
  included.

These use private methods of ``OpenAIChatModel`` (``_map_messages``, ``_get_tool_choice``):
the tests check the result against the request bodies a real ``OpenAIChatModel`` sends,
so a PydanticAI upgrade that changes them fails there.
"""

from __future__ import annotations

import asyncio
import copy
import json
from typing import Any, Literal

from openai import AsyncOpenAI
from pydantic_ai.messages import ModelMessage
from pydantic_ai.models import ModelRequestParameters
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider

from episteme.config import DEFAULT_HARNESS_MODEL

OUTPUT_TOOL = "final_result"
# Never contacted: the mapper only converts.
_NO_SERVER = "http://127.0.0.1:9/v1"


def _mapper(model_name: str) -> OpenAIChatModel:
    client = AsyncOpenAI(base_url=_NO_SERVER, api_key="none", max_retries=0)
    return OpenAIChatModel(model_name, provider=OpenAIProvider(openai_client=client))


def to_openai_messages(
    instructions: str,
    messages: list[ModelMessage],
    *,
    model_name: str = DEFAULT_HARNESS_MODEL,
) -> list[dict]:
    """``messages`` (one step of a run) as OpenAI chat messages: ``system`` (the
    ``instructions``), ``user``, ``assistant`` with optional ``tool_calls``, and ``tool``.
    The mapping is the one ``OpenAIChatModel`` applies to a request. The leading system
    messages of the mapping (the instructions the messages carry) are replaced by
    ``instructions``. Messages after the last assistant message are dropped: the model
    never got them. Call it outside a running event loop."""
    mapper = _mapper(model_name)
    params = ModelRequestParameters()
    prepared = mapper.prepare_messages(list(messages), params)
    mapped = asyncio.run(mapper._map_messages(prepared, params))  # noqa: SLF001
    out = [json.loads(json.dumps(m, default=str)) for m in mapped]
    start = 0
    while start < len(out) and out[start].get("role") == "system":
        start += 1
    out = [{"role": "system", "content": instructions}, *out[start:]]
    last = max((i for i, m in enumerate(out) if m["role"] == "assistant"), default=0)
    return out[: last + 1]


def _is_error_reply(message: dict) -> bool:
    """A tool message that is a retry prompt: the mapping renders it as ``{"error": ...}``."""
    try:
        content = json.loads(message.get("content") or "")
    except (TypeError, ValueError):
        return False
    return isinstance(content, dict) and set(content) == {"error"}


def strip_failed_attempts(messages: list[dict]) -> list[dict]:
    """``messages`` without the failed output attempts. The input is not changed.

    - An assistant turn with a ``final_result`` call whose tool reply is a retry prompt
      (``{"error": ...}``) lost that call and its reply. Calls of the same turn whose
      replies are retry prompts too go with it; calls that succeeded stay, with their
      replies. A turn with no call left and no text goes.
    - An assistant turn with no tool calls (plain text) before the last assistant message
      is a refused text output: it goes, with the messages up to the next assistant turn
      (the retry prompt and any system note on it).
    - Retry prompts on ordinary calls in a turn without a failed ``final_result`` stay:
      they are tool feedback, and the corrected call after them teaches the correction.
    """
    replies = {m.get("tool_call_id"): m for m in messages if m.get("role") == "tool"}
    last_assistant = max(
        (i for i, m in enumerate(messages) if m.get("role") == "assistant"), default=-1
    )
    drop_ids: set[str] = set()
    out: list[dict] = []
    skipping = False
    for i, m in enumerate(messages):
        role = m.get("role")
        if role == "assistant":
            skipping = False
            calls = m.get("tool_calls") or []
            if not calls:
                if i < last_assistant:
                    skipping = True  # refused text output and its retry prompt
                    continue
                out.append(copy.deepcopy(m))
                continue
            failed_final = any(
                c["function"]["name"] == OUTPUT_TOOL
                and c["id"] in replies
                and _is_error_reply(replies[c["id"]])
                for c in calls
            )
            if not failed_final:
                out.append(copy.deepcopy(m))
                continue
            gone = {
                c["id"] for c in calls if c["id"] in replies and _is_error_reply(replies[c["id"]])
            }
            drop_ids |= gone
            kept = [copy.deepcopy(c) for c in calls if c["id"] not in gone]
            if kept or m.get("content"):
                turn = copy.deepcopy(m)
                turn["tool_calls"] = kept
                if not kept:
                    del turn["tool_calls"]
                out.append(turn)
            else:
                skipping = True  # the whole request answers the dropped turn
            continue
        if skipping:
            continue
        if role == "tool" and m.get("tool_call_id") in drop_ids:
            continue
        out.append(copy.deepcopy(m))
    return out


class _Recorded(Exception):
    """Ends the recording run once the first request's parameters are kept."""


def harness_tool_schemas(
    step: Literal["plan", "answer"],
    *,
    settings: Any = None,
    model_name: str | None = None,
) -> list[dict]:
    """The OpenAI ``tools`` list that ``step`` sends, with the ``final_result`` output tool.
    A ``FunctionModel`` records the request parameters of the step's agent (no network);
    ``OpenAIChatModel`` prepares and maps them as it does for a request. ``model_name``
    defaults to ``settings.harness_model``, the name ``run_question`` renders messages with."""
    from datetime import date

    from pydantic_ai.models.function import AgentInfo, FunctionModel

    from episteme.config import get_settings
    from episteme.harness.qa.evidence import EvidenceStore
    from episteme.harness.qa.plan import ALLOWED_TOOLS, Plan, SubQuestion
    from episteme.harness.qa.run import _answer_agent, _plan_agent, _Run
    from episteme.harness.qa.tools import QATools
    from episteme.harness.qa.trace import Trace

    if step not in ("plan", "answer"):
        raise ValueError(f"step must be plan or answer, not {step!r}")
    settings = settings if settings is not None else get_settings()
    model_name = model_name or settings.harness_model
    seen: list[ModelRequestParameters] = []

    def record(messages: list[ModelMessage], info: AgentInfo) -> Any:
        seen.append(info.model_request_parameters)
        raise _Recorded

    fmodel = FunctionModel(record, model_name="schemas")
    r = _Run("", settings, "verify", lambda: 0.0, Trace())
    if step == "plan":
        agent = _plan_agent(r, fmodel)
    else:
        plan = Plan(
            subquestions=[SubQuestion(text="-", kind="literature", tools=list(ALLOWED_TOOLS))]
        )
        tools = QATools(None, None, EvidenceStore(), settings, date(2000, 1, 1))  # type: ignore[arg-type]
        agent = _answer_agent(r, fmodel, tools, plan)
    try:
        asyncio.run(agent.run("-"))
    except _Recorded:
        pass
    if not seen:
        raise RuntimeError("the agent sent no request")
    mapper = _mapper(model_name)
    model_settings, params = mapper.prepare_request(None, seen[0])
    tools_out, _choice = mapper._get_tool_choice(model_settings or {}, params)  # type: ignore[arg-type]  # noqa: SLF001
    return [json.loads(json.dumps(t, default=str)) for t in tools_out]
