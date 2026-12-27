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
TERMS_REPLY = {
    "tool": "translate_question",
    "terms": [
        {"descriptor_ui": "D005234", "name": "Fatty Liver", "basis": "exact", "score": 1.0},
        {"descriptor_ui": "D008687", "name": "Metformin", "basis": "exact", "score": 1.0},
    ],
    "notes": [],
}
TERMS = {"reply": TERMS_REPLY, "descriptor_uis": ["D005234", "D008687"]}


NO_UI_TERMS = {"reply": TERMS_REPLY, "descriptor_uis": []}


def _gqa_record(**kw) -> dict:
    return to_training_record(gqa, kind="grounded_qa", lineage=LINEAGE, terms=TERMS, **kw)


def _final(rec: dict) -> dict:
    last = rec["messages"][-1]
    assert last["role"] == "assistant"
    (call,) = last["tool_calls"]
    assert call["function"]["name"] == "final_result"
    return json.loads(call["function"]["arguments"])


def test_render_grounded_qa_is_harness_shape():
    rec = to_training_record(gqa, kind="grounded_qa", lineage={"row": "pmcid:PMC1#2"}, terms=TERMS)
    final = rec["messages"][-1]["tool_calls"][0]
    assert final["function"]["name"] == "final_result"
    assert json.loads(final["function"]["arguments"])["statements"][0]["cites"] == ["pmcid:PMC1#2"]
    assert rec["tools"] and rec["messages"][0]["role"] == "system"
    assert rec["kind"] == "grounded_qa" and rec["lineage"] == {"row": "pmcid:PMC1#2"}


def test_grounded_qa_turns_match_capture():
    rec = _gqa_record()
    msgs = rec["messages"]
    roles = [m["role"] for m in msgs]
    assert roles == ["system", "user", "assistant", "tool", "assistant", "tool", "assistant"]
    system = msgs[0]["content"]
    assert "Follow this plan" in system and '"search_passages"' in system
    assert '"translate_question"' in system
    assert '"literature"' in system and "{plan}" not in system
    assert msgs[1] == {"role": "user", "content": QUESTION}
    calls = [c for m in msgs for c in m.get("tool_calls") or []]
    names = [c["function"]["name"] for c in calls]
    assert names == ["translate_question", "search_passages", "final_result"]
    translate, search = calls[0], calls[1]
    assert json.loads(translate["function"]["arguments"]) == {"question": QUESTION}
    assert msgs[3]["tool_call_id"] == translate["id"]
    assert json.loads(msgs[3]["content"]) == TERMS_REPLY
    assert json.loads(search["function"]["arguments"]) == {"descriptor_uis": ["D005234", "D008687"]}
    assert msgs[5]["tool_call_id"] == search["id"]
    assert len({c["id"] for c in calls}) == 3
    reply = json.loads(msgs[5]["content"])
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
    rec = _gqa_record()
    assert rec["tools"] == harness_tool_schemas("answer", model_name=RENDER_MODEL)
    assert {t["function"]["name"] for t in rec["tools"]} == {*ALLOWED_TOOLS, "final_result"}
    assert RENDER_MODEL == "qwen3-4b"
    rec["tools"].clear()  # a caller's change does not leak into the next record
    assert _gqa_record()["tools"]


def test_render_medquad_plain_chat():
    ex = MedQuADExample("What is glaucoma?", "An eye disease.", "medquad:1_CancerGov_QA/x#1", "c")
    rec = to_training_record(ex, kind="medquad", lineage={"ref": ex.source_ref})
    assert [m["role"] for m in rec["messages"]] == ["user", "assistant"] and rec["tools"] == []
    assert rec["messages"][1]["content"] == "An eye disease."


@pytest.mark.parametrize(
    ("reason", "gap"),
    [
        (MAH_MARKER, "MAH data required: the answer needs company data, which is not available"),
        ("unverified", "unverified: no source confirms this"),
    ],
)
def test_render_abstain_status(reason, gap):
    rec = to_training_record(
        Abstain("What is the sales volume?", reason), kind="abstain", lineage={}, terms=NO_UI_TERMS
    )
    roles = [m["role"] for m in rec["messages"]]
    assert roles == ["system", "user", "assistant", "tool", "assistant"]
    assert rec["tools"]
    answer = _final(rec)
    assert answer["status"] == "no_supported_answer" and answer["statements"] == []
    assert answer["gaps"] == [gap]


def test_render_background():
    ex = Background("Why adjust metformin?", ("Clearance falls with kidney function.",), REF)
    rec = to_training_record(ex, kind="background", lineage=LINEAGE, terms=NO_UI_TERMS)
    answer = _final(rec)
    assert answer == {
        "statements": [],
        "gaps": [],
        "status": "no_supported_answer",
        "background": ["Clearance falls with kidney function."],
    }


def test_rendered_answer_validates():
    examples = [
        (gqa, "grounded_qa", TERMS),
        (Abstain("Q about company data?", MAH_MARKER), "abstain", NO_UI_TERMS),
        (Abstain("Q nobody can confirm?", "unverified"), "abstain", TERMS),
        (Background("Why?", ("Kidneys clear the drug.",), REF), "background", NO_UI_TERMS),
    ]
    for ex, kind, terms in examples:
        rec = to_training_record(ex, kind=kind, lineage={}, terms=terms)
        for m in rec["messages"]:
            for call in m.get("tool_calls") or []:
                if call["function"]["name"] == "final_result":
                    Answer.model_validate(json.loads(call["function"]["arguments"]))


def test_render_refuses_mismatch_and_unknown_kind():
    with pytest.raises(ValueError):
        to_training_record(gqa, kind="abstain", lineage={}, terms=TERMS)
    with pytest.raises(ValueError):
        to_training_record(gqa, kind="grounded_qa", lineage={})  # no terms
    with pytest.raises(ValueError):
        to_training_record(ToolQuestion("Q?", "literature", "x"), kind="tool_question", lineage={})


def test_grounded_qa_terms_reply_as_json_text_is_sent_unchanged():
    text = json.dumps(TERMS_REPLY, separators=(",", ":"))
    rec = to_training_record(
        gqa,
        kind="grounded_qa",
        lineage={},
        terms={"reply": text, "descriptor_uis": ["D008687"]},
    )
    assert rec["messages"][3]["content"] == text


@pytest.mark.parametrize(
    "terms",
    [
        {"reply": TERMS_REPLY, "descriptor_uis": []},
        {"reply": TERMS_REPLY, "descriptor_uis": ["D999999"]},
        {"reply": TERMS_REPLY},
        {"descriptor_uis": ["D008687"]},
        {"reply": {"terms": []}, "descriptor_uis": ["D008687"]},
        {"reply": "not json", "descriptor_uis": ["D008687"]},
        {
            "reply": {
                "terms": [{"descriptor_ui": f"D00000{i}"} for i in range(1, 5)],
            },
            "descriptor_uis": [f"D00000{i}" for i in range(1, 5)],
        },
    ],
)
def test_grounded_qa_refuses_bad_terms(terms):
    with pytest.raises(ValueError):
        to_training_record(gqa, kind="grounded_qa", lineage={}, terms=terms)


def _plan_tools(rec: dict) -> list[str]:
    system = rec["messages"][0]["content"]
    plan = json.loads(system.split("Follow this plan:\n", 1)[1].split("\n\nRules:", 1)[0])
    return [t for sub in plan["subquestions"] for t in sub["tools"]]


@pytest.mark.parametrize(
    "ex",
    [
        Abstain("What is the sales volume?", MAH_MARKER),
        Background("Why adjust metformin?", ("Kidneys clear the drug.",), REF),
    ],
)
def test_abstain_and_background_call_translate_question_first(ex):
    kind = "abstain" if isinstance(ex, Abstain) else "background"
    rec = to_training_record(ex, kind=kind, lineage={}, terms=NO_UI_TERMS)
    msgs = rec["messages"]
    calls = [c for m in msgs for c in m.get("tool_calls") or []]
    assert [c["function"]["name"] for c in calls] == ["translate_question", "final_result"]
    assert [c["id"] for c in calls] == ["call_0", "call_1"]
    assert json.loads(calls[0]["function"]["arguments"]) == {"question": ex.question}
    assert msgs[3]["tool_call_id"] == "call_0"
    assert json.loads(msgs[3]["content"]) == TERMS_REPLY
    assert _plan_tools(rec) == ["translate_question"]
    with pytest.raises(ValueError):
        to_training_record(ex, kind=kind, lineage={})
    with pytest.raises(ValueError):
        to_training_record(ex, kind=kind, lineage={}, terms={"descriptor_uis": []})


def test_grounded_qa_plan_names_both_tools():
    assert _plan_tools(_gqa_record()) == ["translate_question", "search_passages"]


# --- gap notes of the tool replies (final review C1) --------------------------------

NOTE = "unmatched: liver fat"
NOTED_REPLY = dict(TERMS_REPLY, notes=[NOTE, "terms used: exact match"])


def _store_of(rec: dict):
    """An evidence store with the notes of every tool reply of ``rec``, as the harness
    ``_run`` records them, and the passages of the ``search_passages`` reply."""
    from episteme.harness.qa.evidence import Evidence, EvidenceStore
    from episteme.harness.qa.tools import PASSAGE_BASIS

    store = EvidenceStore()
    names = {}
    for m in rec["messages"]:
        for call in m.get("tool_calls") or []:
            names[call["id"]] = call["function"]["name"]
        if m["role"] == "tool":
            reply = json.loads(m["content"])
            for n in reply.get("notes") or []:
                store.add_note(names[m["tool_call_id"]], n)
            for article in reply.get("items") or []:
                for p in article.get("passages") or []:
                    prov = {"article_id": article["id"]}
                    ev = Evidence(p["id"], "passage", p["text"], prov, PASSAGE_BASIS, "search")
                    store.add(ev)
    return store


@pytest.mark.parametrize(
    ("ex", "kind", "own_gap"),
    [
        (gqa, "grounded_qa", None),
        (Background("Why adjust metformin?", ("Kidneys clear it.",), REF), "background", None),
        (Abstain("What is the sales volume?", MAH_MARKER), "abstain", MAH_MARKER),
        (Abstain("Who confirms this?", "unverified"), "abstain", "unverified"),
    ],
)
def test_rendered_gaps_carry_tool_gap_notes(ex, kind, own_gap):
    from episteme.config import get_settings
    from episteme.harness.qa.answer import finalize

    terms = {"reply": NOTED_REPLY, "descriptor_uis": ["D005234"]}
    rec = to_training_record(ex, kind=kind, lineage={}, terms=terms)
    answer = _final(rec)
    assert answer["gaps"][0] == NOTE
    assert "terms used: exact match" not in answer["gaps"]
    if own_gap is not None:
        assert answer["gaps"][1].startswith(own_gap)
    final = finalize(
        Answer.model_validate(answer),
        _store_of(rec),
        ex.question,
        get_settings().qa_support_min_overlap,
    )
    assert final.gaps_added == []
    assert final.gaps_removed == []


def test_rendered_gaps_read_a_reply_given_as_json_text():
    text = json.dumps(NOTED_REPLY)
    ex = Background("Why?", ("Kidneys clear it.",), REF)
    rec = to_training_record(ex, kind="background", lineage={}, terms={"reply": text})
    assert _final(rec)["gaps"] == [NOTE]


def test_search_reply_over_the_tool_cap_is_refused(monkeypatch):
    from episteme.config import get_settings

    cap = get_settings().qa_tool_result_chars
    long_passage = "word " * cap
    ex = GroundedQA(QUESTION, long_passage, REF, f'"{long_passage[:40]}" [{REF}]')
    with pytest.raises(ValueError, match="qa_tool_result_chars"):
        to_training_record(ex, kind="grounded_qa", lineage={}, terms=TERMS)


def test_prompt_digest_changes_with_the_text(monkeypatch):
    from episteme.harness.qa import run
    from episteme.sft import examples, render

    base, teacher = render.prompt_digest(), render.prompt_digest(teacher=True)
    assert len(base) == 64 and base != teacher
    assert render.prompt_digest() == base
    monkeypatch.setattr(render, "ANSWER_INSTRUCTIONS", run.ANSWER_INSTRUCTIONS + " x")
    assert render.prompt_digest() != base
    monkeypatch.undo()
    monkeypatch.setattr(render, "PLAN_INSTRUCTIONS", run.PLAN_INSTRUCTIONS + " x")
    assert render.prompt_digest() != base and render.prompt_digest(teacher=True) != teacher
    monkeypatch.undo()
    monkeypatch.setattr(render, "GAP_PREFIXES", (*render.GAP_PREFIXES, "new:"))
    assert render.prompt_digest() != base
    monkeypatch.undo()
    monkeypatch.setitem(examples.PROMPTS, "background", "other")
    assert render.prompt_digest() == base  # the answer prompts only
    assert render.prompt_digest(teacher=True) != teacher
