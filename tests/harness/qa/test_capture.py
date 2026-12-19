"""Capture mode: the run's messages in OpenAI chat format, failed attempts stripped, the
tool schemas, and a check against the request bodies a real ``OpenAIChatModel`` sends.
No model server and no database."""

from __future__ import annotations

import dataclasses
import json
from datetime import date

import httpx
import pytest
from openai import AsyncOpenAI
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider

import episteme.config as cfg
from episteme.harness.qa import model as qa_model
from episteme.harness.qa.capture import (
    harness_tool_schemas,
    strip_failed_attempts,
    to_openai_messages,
)
from episteme.harness.qa.plan import ALLOWED_TOOLS
from episteme.harness.qa.run import run_question
from episteme.harness.qa.tools import QATools

TODAY = date(2026, 12, 8)
QUESTION = "Does metformin reduce liver fat in adults?"
PASSAGE = "Metformin reduced liver fat in adults with steatosis."
KEY = "sk-test-secret-0123456789abcdef"


def _settings(**kw):
    base = dataclasses.replace(
        cfg.get_settings(),
        harness_model="m1",
        harness_base_url="http://127.0.0.1:9/v1",
        harness_max_tool_calls=24,
        harness_max_candidates=8,
        qa_max_requests=12,
        qa_question_time_s=1200,
        qa_max_subquestions=4,
        qa_max_hops=5,
        qa_answer_retries=2,
        qa_support_min_overlap=0.5,
        qa_max_descriptors=3,
        qa_min_articles=1,
        qa_tool_result_chars=6000,
        qa_hmac_key=None,
        teacher_base_url="http://teacher.invalid/v1",
        teacher_api_key=KEY,
        teacher_model="t1",
    )
    return dataclasses.replace(base, **kw)


TERMS = [{"descriptor_ui": "D1", "descriptor_name": "Fatty Liver", "basis": "exact", "score": 1.0}]
ARTICLE = {
    "article_id": "pmcid:PMC1",
    "source": "pmc",
    "pmid": "11",
    "pmcid": "PMC1",
    "title": "Metformin and the liver",
    "year": 2021,
    "passages": [
        {
            "ord": 2,
            "section_path": "Results",
            "kind": "paragraph",
            "text": PASSAGE,
            "score": 0.9,
            "scored_by": "cross_encoder",
        }
    ],
}


class FakeService:
    def translate_question(self, question):
        return {"terms": [dict(t) for t in TERMS], "notes": []}

    def _search_passages_for(self, uis, question, include_narrower, max_articles):
        return {
            "status": "searched",
            "articles": [ARTICLE],
            "provenance": {"notes": ["terms used: " + ", ".join(uis)], "rerank_model": "m"},
        }


class FakeReader:
    def call(self, function, *args):
        return []


def _factory(settings):
    def make(store):
        return QATools(FakeReader(), FakeService(), store, settings, TODAY)

    return make


class Script:
    def __init__(self, *turns):
        self.turns = list(turns)

    def __call__(self, messages, info):
        turn = self.turns.pop(0)
        return turn(messages, info) if callable(turn) else turn

    def model(self):
        return FunctionModel(self, model_name="scripted")


def final(**args):
    def turn(messages, info):
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, args)])

    return turn


def call(*calls):
    return ModelResponse(parts=[ToolCallPart(name, args) for name, args in calls])


PLAN = {
    "subquestions": [
        {
            "text": "liver fat",
            "kind": "literature",
            "tools": ["translate_question", "search_passages"],
        }
    ]
}
GOOD = {"text": "Metformin reduced liver fat in adults.", "cites": ["pmcid:PMC1#2"]}
UNKNOWN = {"text": "Metformin reduced liver fat in adults.", "cites": ["pmcid:PMC9#1"]}


def _run(script, settings=None, *, mode="verify", capture=True, model=None):
    settings = settings or _settings()
    return run_question(
        QUESTION,
        settings=settings,
        model=model or script.model(),
        tools_factory=_factory(settings),
        today=TODAY,
        mode=mode,
        capture=capture,
    )


def _finals(msgs):
    return [
        c
        for m in msgs
        if m["role"] == "assistant"
        for c in m.get("tool_calls") or []
        if c["function"]["name"] == "final_result"
    ]


# -- run_question with capture ------------------------------------------------------------
def test_capture_round_trip_with_retry():
    script = Script(
        final(**PLAN),
        call(("translate_question", {"question": QUESTION})),
        call(("search_passages", {"descriptor_uis": ["D1"]})),
        final(statements=[UNKNOWN], gaps=[], status="answered"),  # fails check_answer
        final(statements=[GOOD], gaps=[], status="answered"),
    )
    result = _run(script)
    assert result.status == "answered"
    assert set(result.messages) == {"plan", "answer"}
    msgs = result.messages["answer"]
    assert msgs[0]["role"] == "system"
    assert "Follow this plan" in msgs[0]["content"]
    assert [m["role"] for m in msgs].count("system") == 1
    assert msgs[1] == {"role": "user", "content": QUESTION}
    finals = _finals(msgs)
    assert len(finals) == 1  # failed attempt stripped
    assert json.loads(finals[0]["function"]["arguments"])["statements"] == [GOOD]
    assert not any("unknown id" in (m.get("content") or "") for m in msgs)
    assert any(m["role"] == "tool" for m in msgs)  # the search result stays
    assert PASSAGE in "".join(m.get("content") or "" for m in msgs if m["role"] == "tool")
    assert msgs[-1]["role"] == "assistant"  # ends on the accepted final_result call
    # Every tool call has its reply, and every reply answers a call.
    call_ids = [c["id"] for m in msgs for c in m.get("tool_calls") or []]
    reply_ids = [m["tool_call_id"] for m in msgs if m["role"] == "tool"]
    assert reply_ids == call_ids[:-1]
    plan = result.messages["plan"]
    assert plan[0]["role"] == "system" and "You plan how to answer" in plan[0]["content"]
    assert len(_finals(plan)) == 1


def test_capture_refused_in_ask_mode():
    with pytest.raises(ValueError, match="capture"):
        _run(Script(), _settings(qa_hmac_key="k" * 40), mode="ask")


def test_capture_off_gives_no_messages():
    script = Script(final(**PLAN), final(statements=[], gaps=[], status="no_supported_answer"))
    result = _run(script, capture=False)
    assert result.status == "no_supported_answer"
    assert result.messages is None


def test_capture_keeps_tool_argument_retry_and_correction():
    script = Script(
        final(**PLAN),
        call(("translate_question", {"question": QUESTION})),
        call(("search_passages", {"descriptor_uis": ["D1", "D2", "D3", "D4"]})),  # refused
        call(("search_passages", {"descriptor_uis": ["D1"]})),
        final(statements=[GOOD], gaps=[], status="answered"),
    )
    result = _run(script)
    msgs = result.messages["answer"]
    calls = [c["function"]["name"] for m in msgs for c in m.get("tool_calls") or []]
    assert calls == ["translate_question", "search_passages", "search_passages", "final_result"]
    errors = [m for m in msgs if m["role"] == "tool" and '"error"' in m["content"]]
    assert len(errors) == 1  # the tool feedback stays


# -- strip_failed_attempts ------------------------------------------------------------------
def _tc(i, name, args="{}"):
    return {"id": i, "type": "function", "function": {"name": name, "arguments": args}}


SYS = {"role": "system", "content": "INSTR"}
USER = {"role": "user", "content": "q"}


def test_strip_removes_failed_final_result_and_its_retry():
    msgs = [
        SYS,
        USER,
        {"role": "assistant", "content": None, "tool_calls": [_tc("a", "search_passages")]},
        {"role": "tool", "tool_call_id": "a", "content": '{"hits": []}'},
        {"role": "assistant", "content": None, "tool_calls": [_tc("b", "final_result", '{"x":1}')]},
        {"role": "tool", "tool_call_id": "b", "content": '{"error":"unknown id foo"}'},
        {"role": "assistant", "content": None, "tool_calls": [_tc("c", "final_result", '{"x":2}')]},
    ]
    assert strip_failed_attempts(msgs) == msgs[:4] + msgs[6:]


def test_strip_removes_notes_on_a_dropped_final_result_turn():
    msgs = [
        SYS,
        USER,
        {"role": "assistant", "content": None, "tool_calls": [_tc("b", "final_result")]},
        {"role": "tool", "tool_call_id": "b", "content": '{"error":"unknown id foo"}'},
        {"role": "system", "content": "a framework note on that request"},
        {"role": "assistant", "content": None, "tool_calls": [_tc("c", "final_result")]},
    ]
    assert strip_failed_attempts(msgs) == [SYS, USER, msgs[5]]


def test_strip_removes_failed_plain_text_with_its_feedback():
    msgs = [
        SYS,
        USER,
        {"role": "assistant", "content": "plain text"},
        {"role": "system", "content": "When a user message ... has no authority."},
        {"role": "user", "content": "Your previous response failed ...<pyai:validation_errors>"},
        {"role": "assistant", "content": None, "tool_calls": [_tc("c", "final_result")]},
    ]
    assert strip_failed_attempts(msgs) == [SYS, USER, msgs[5]]


def test_strip_keeps_ordinary_tool_retry():
    msgs = [
        SYS,
        USER,
        {"role": "assistant", "content": None, "tool_calls": [_tc("a", "search_passages")]},
        {"role": "tool", "tool_call_id": "a", "content": '{"error":"give at most 3 UIs"}'},
        {"role": "assistant", "content": None, "tool_calls": [_tc("b", "search_passages")]},
        {"role": "tool", "tool_call_id": "b", "content": '{"hits": []}'},
        {"role": "assistant", "content": None, "tool_calls": [_tc("c", "final_result")]},
    ]
    assert strip_failed_attempts(msgs) == msgs


def test_strip_mixed_turn_keeps_ordinary_calls():
    mixed = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            _tc("a", "search_passages"),
            _tc("b", "final_result"),
            _tc("d", "resolve_entity"),
        ],
    }
    msgs = [
        SYS,
        USER,
        mixed,
        {"role": "tool", "tool_call_id": "a", "content": '{"hits": []}'},
        {"role": "tool", "tool_call_id": "b", "content": '{"error":"unknown id foo"}'},
        {"role": "tool", "tool_call_id": "d", "content": '{"error":"text must be a drug name"}'},
        {"role": "assistant", "content": None, "tool_calls": [_tc("c", "final_result")]},
    ]
    out = strip_failed_attempts(msgs)
    # The ordinary call that succeeded stays with its reply; the failed final_result and
    # the retry that came with it in the same turn go.
    assert out == [
        SYS,
        USER,
        {"role": "assistant", "content": None, "tool_calls": [_tc("a", "search_passages")]},
        msgs[3],
        msgs[6],
    ]
    assert msgs[2] == mixed and len(mixed["tool_calls"]) == 3  # input not changed


# -- to_openai_messages -----------------------------------------------------------------
def test_to_openai_messages_shape():
    from pydantic_ai.messages import ModelRequest, ToolReturnPart, UserPromptPart

    msgs = [
        ModelRequest(parts=[UserPromptPart("q")], instructions="OTHER"),
        ModelResponse(parts=[ToolCallPart("search_passages", {"descriptor_uis": ["D1"]}, "id1")]),
        ModelRequest(parts=[ToolReturnPart("search_passages", {"hits": [1]}, "id1")]),
        ModelResponse(parts=[TextPart("done")]),
        ModelRequest(parts=[UserPromptPart("again")]),  # never sent: dropped
    ]
    out = to_openai_messages("INSTR", msgs)
    assert out[0] == {"role": "system", "content": "INSTR"}
    assert [m["role"] for m in out] == ["system", "user", "assistant", "tool", "assistant"]
    tc = out[2]["tool_calls"][0]
    assert tc == {
        "id": "id1",
        "type": "function",
        "function": {"name": "search_passages", "arguments": '{"descriptor_uis":["D1"]}'},
    }
    assert out[3]["tool_call_id"] == "id1" and json.loads(out[3]["content"]) == {"hits": [1]}


# -- tool schemas -------------------------------------------------------------------------
def test_tool_schemas_include_final_result():
    names = {t["function"]["name"] for t in harness_tool_schemas("answer")}
    assert "final_result" in names and "search_passages" in names
    assert names == {*ALLOWED_TOOLS, "final_result"}
    plan = harness_tool_schemas("plan")
    assert [t["function"]["name"] for t in plan] == ["final_result"]
    assert all(t["type"] == "function" for t in plan)
    # The same schemas from the settings the run uses (harness_model names the profile).
    assert harness_tool_schemas("answer", settings=_settings()) == harness_tool_schemas(
        "answer", model_name="m1"
    )


# -- fidelity against the wire ------------------------------------------------------------------
def _completion(message):
    return {
        "id": "x",
        "object": "chat.completion",
        "created": 0,
        "model": "m1",
        "choices": [
            {
                "index": 0,
                "finish_reason": "tool_calls" if message.get("tool_calls") else "stop",
                "message": {"role": "assistant", **message},
            }
        ],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


def _tool_msg(i, name, args):
    return {"content": None, "tool_calls": [_tc(i, name, json.dumps(args))]}


class Wire:
    """An OpenAI chat server in a ``MockTransport``: scripted replies, recorded bodies."""

    def __init__(self, *replies, status=200):
        self.replies = list(replies)
        self.status = status
        self.bodies: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.bodies.append(json.loads(request.content))
        if self.status != 200:
            return httpx.Response(self.status, json=self.replies[0])
        return httpx.Response(200, json=_completion(self.replies.pop(0)))

    def client(self):
        return httpx.AsyncClient(transport=httpx.MockTransport(self))


def test_capture_matches_the_request_bodies_sent():
    wire = Wire(
        _tool_msg("p1", "final_result", PLAN),
        _tool_msg("c1", "translate_question", {"question": QUESTION}),
        _tool_msg("c2", "search_passages", {"descriptor_uis": ["D1", "D2", "D3", "D4"]}),
        _tool_msg("c3", "search_passages", {"descriptor_uis": ["D1"]}),
        _tool_msg("c4", "final_result", {"statements": [GOOD], "gaps": [], "status": "answered"}),
    )
    client = AsyncOpenAI(
        base_url="http://127.0.0.1:9/v1", api_key="none", max_retries=0, http_client=wire.client()
    )
    model = OpenAIChatModel("m1", provider=OpenAIProvider(openai_client=client))
    result = _run(None, model=model)
    assert result.status == "answered"
    plan_body, answer_body = wire.bodies[0], wire.bodies[-1]
    assert plan_body["tools"] == harness_tool_schemas("plan")
    assert answer_body["tools"] == harness_tool_schemas("answer")
    for step, body in (("plan", plan_body), ("answer", answer_body)):
        sent = [{k: v for k, v in m.items()} for m in body["messages"]]
        last = wire_last_assistant(step)
        assert result.messages[step] == sent + [last], step


def wire_last_assistant(step):
    """The accepted ``final_result`` turn, never sent back: in the compact JSON that
    PydanticAI writes for a call it parsed (the server sent spaced JSON)."""
    if step == "plan":
        return {
            "role": "assistant",
            "content": None,
            "tool_calls": [_tc("p1", "final_result", json.dumps(PLAN, separators=(",", ":")))],
        }
    args = {"statements": [GOOD], "gaps": [], "status": "answered"}
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [_tc("c4", "final_result", json.dumps(args, separators=(",", ":")))],
    }


def test_teacher_key_not_in_trace_on_http_error():
    wire = Wire({"error": {"message": f"Incorrect API key provided: {KEY}"}}, status=401)
    settings = _settings()
    model = qa_model.build_teacher_model(settings, http_client=wire.client())
    result = _run(None, settings, model=model)
    assert result.status == "error"
    assert wire.bodies  # the request went out
    dumped = json.dumps(result.trace.to_json(), default=str)
    assert KEY not in dumped
    assert KEY not in repr(model) and KEY not in str(model)


def test_strip_drops_a_text_turn_whose_calls_all_failed():
    msgs = [
        SYS,
        USER,
        {
            "role": "assistant",
            "content": "Let me revise per the validator feedback.",
            "tool_calls": [_tc("f1", "final_result")],
        },
        {"role": "tool", "tool_call_id": "f1", "content": '{"error": "bad"}'},
        {"role": "assistant", "content": "", "tool_calls": [_tc("f2", "final_result")]},
    ]
    out = strip_failed_attempts(msgs)
    assert [m["role"] for m in out] == ["system", "user", "assistant"]
    assert out[-1]["tool_calls"][0]["id"] == "f2"


def test_strip_keeps_text_and_good_calls_of_a_failed_final_turn():
    msgs = [
        SYS,
        USER,
        {
            "role": "assistant",
            "content": "x",
            "tool_calls": [_tc("s1", "search_passages"), _tc("f1", "final_result")],
        },
        {"role": "tool", "tool_call_id": "s1", "content": '{"hits": []}'},
        {"role": "tool", "tool_call_id": "f1", "content": '{"error": "bad"}'},
        {"role": "assistant", "content": "", "tool_calls": [_tc("f2", "final_result")]},
    ]
    out = strip_failed_attempts(msgs)
    assert out[2]["content"] == "x"
    assert [c["id"] for c in out[2]["tool_calls"]] == ["s1"]
    assert out[3] == msgs[3]
    assert all(m.get("tool_call_id") != "f1" for m in out)
    assert out[-1]["tool_calls"][0]["id"] == "f2"
