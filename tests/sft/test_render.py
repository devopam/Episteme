"""Training records in the harness format: the answer step as the harness sends it
(system instructions, question, tool calls, tool replies, ``final_result``) with the
harness tool schemas; MedQuAD as plain chat. No model server and no database."""

from __future__ import annotations

import json

import pytest

from episteme.harness.qa.answer import Answer
from episteme.harness.qa.capture import harness_tool_schemas
from episteme.harness.qa.plan import ALLOWED_TOOLS
from episteme.reference.rules import MAH_MARKER
from episteme.sft.examples import Abstain, Background, GroundedQA, ToolQuestion
from episteme.sft.medquad import MedQuADExample
from episteme.sft.render import RENDER_MODEL, to_training_record

QUESTION = "Does metformin reduce liver fat in adults?"
PASSAGE = "Metformin reduced liver fat in adults with steatosis."
REF = "pmcid:PMC1#2"

gqa = GroundedQA(QUESTION, PASSAGE, REF, f'"{PASSAGE}" [{REF}]')
LINEAGE = {"row": REF}


def _final(rec: dict) -> dict:
    last = rec["messages"][-1]
    assert last["role"] == "assistant"
    (call,) = last["tool_calls"]
    assert call["function"]["name"] == "final_result"
    return json.loads(call["function"]["arguments"])


def test_render_grounded_qa_is_harness_shape():
    rec = to_training_record(gqa, kind="grounded_qa", lineage={"row": "pmcid:PMC1#2"})
    final = rec["messages"][-1]["tool_calls"][0]
    assert final["function"]["name"] == "final_result"
    assert json.loads(final["function"]["arguments"])["statements"][0]["cites"] == ["pmcid:PMC1#2"]
    assert rec["tools"] and rec["messages"][0]["role"] == "system"
    assert rec["kind"] == "grounded_qa" and rec["lineage"] == {"row": "pmcid:PMC1#2"}


def test_grounded_qa_turns_match_capture():
    rec = to_training_record(gqa, kind="grounded_qa", lineage=LINEAGE)
    msgs = rec["messages"]
    assert [m["role"] for m in msgs] == ["system", "user", "assistant", "tool", "assistant"]
    system = msgs[0]["content"]
    assert "Follow this plan" in system and '"search_passages"' in system
    assert '"literature"' in system and "{plan}" not in system
    assert msgs[1] == {"role": "user", "content": QUESTION}
    (call,) = msgs[2]["tool_calls"]
    assert call["type"] == "function" and call["function"]["name"] == "search_passages"
    json.loads(call["function"]["arguments"])  # a JSON argument string
    assert msgs[3]["tool_call_id"] == call["id"]
    reply = json.loads(msgs[3]["content"])
    assert reply["tool"] == "search_passages" and reply["notes"] == []
    (article,) = reply["items"]
    assert article["id"] == "pmcid:PMC1"
    assert article["passages"] == [{"id": REF, "section": None, "text": PASSAGE}]
    answer = _final(rec)
    assert answer["statements"] == [{"text": gqa.answer, "cites": [REF]}]
    assert answer["gaps"] == [] and answer["status"] == "answered"
    # Compact JSON, as PydanticAI writes a call it parsed.
    args = msgs[-1]["tool_calls"][0]["function"]["arguments"]
    assert ", " not in args.replace(gqa.answer, "")


def test_tools_are_the_answer_step_schemas():
    rec = to_training_record(gqa, kind="grounded_qa", lineage=LINEAGE)
    assert rec["tools"] == harness_tool_schemas("answer", model_name=RENDER_MODEL)
    assert {t["function"]["name"] for t in rec["tools"]} == {*ALLOWED_TOOLS, "final_result"}
    assert RENDER_MODEL == "qwen3-4b"
    rec["tools"].clear()  # a caller's change does not leak into the next record
    assert to_training_record(gqa, kind="grounded_qa", lineage=LINEAGE)["tools"]


def test_render_medquad_plain_chat():
    ex = MedQuADExample("What is glaucoma?", "An eye disease.", "medquad:1_CancerGov_QA/x#1", "c")
    rec = to_training_record(ex, kind="medquad", lineage={"ref": ex.source_ref})
    assert [m["role"] for m in rec["messages"]] == ["user", "assistant"] and rec["tools"] == []
    assert rec["messages"][1]["content"] == "An eye disease."


@pytest.mark.parametrize(
    ("reason", "gap"),
    [
        (MAH_MARKER, f"company data needed: {MAH_MARKER}"),
        ("unverified", "no source confirms this: unverified"),
    ],
)
def test_render_abstain_status(reason, gap):
    rec = to_training_record(
        Abstain("What is the sales volume?", reason), kind="abstain", lineage={}
    )
    assert [m["role"] for m in rec["messages"]] == ["system", "user", "assistant"]
    assert rec["tools"]
    answer = _final(rec)
    assert answer["status"] == "no_supported_answer" and answer["statements"] == []
    assert answer["gaps"] == [gap]


def test_render_background():
    ex = Background("Why adjust metformin?", ("Clearance falls with kidney function.",), REF)
    rec = to_training_record(ex, kind="background", lineage=LINEAGE)
    answer = _final(rec)
    assert answer == {
        "statements": [],
        "gaps": [],
        "status": "no_supported_answer",
        "background": ["Clearance falls with kidney function."],
    }


def test_rendered_answer_validates():
    examples = [
        (gqa, "grounded_qa"),
        (Abstain("Q about company data?", MAH_MARKER), "abstain"),
        (Abstain("Q nobody can confirm?", "unverified"), "abstain"),
        (Background("Why?", ("Kidneys clear the drug.",), REF), "background"),
    ]
    for ex, kind in examples:
        rec = to_training_record(ex, kind=kind, lineage={})
        for m in rec["messages"]:
            for call in m.get("tool_calls") or []:
                if call["function"]["name"] == "final_result":
                    Answer.model_validate(json.loads(call["function"]["arguments"]))


def test_render_refuses_mismatch_and_unknown_kind():
    with pytest.raises(ValueError):
        to_training_record(gqa, kind="abstain", lineage={})
    with pytest.raises(ValueError):
        to_training_record(ToolQuestion("Q?", "literature", "x"), kind="tool_question", lineage={})
