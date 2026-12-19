"""Training data readers: Stage A slice texts, chat mix, SFT records, rendering."""

from __future__ import annotations

import json
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from episteme.train.data import (
    cpt_texts,
    make_renderer,
    make_turn_renderer,
    pack_token_ids,
    prepare_messages,
    sft_examples,
    sft_records,
)


def _record(i: int, *, tool: bool = False) -> dict:
    messages = [{"role": "user", "content": f"q{i}"}]
    tools: list[dict] = []
    if tool:
        messages.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "search", "arguments": '{"q": "x", "k": 3}'},
                    }
                ],
            }
        )
        messages.append({"role": "tool", "tool_call_id": "c1", "content": "[]"})
        tools = [{"type": "function", "function": {"name": "search", "parameters": {}}}]
    messages.append({"role": "assistant", "content": f"a{i}"})
    return {"kind": "k", "messages": messages, "tools": tools, "lineage": {"row": str(i)}}


def _write_jsonl(path: Path, recs: list[dict]) -> Path:
    path.write_text("".join(json.dumps(r) + "\n" for r in recs), encoding="utf-8")
    return path


def _write_slice(stage: Path, n: int, parts: int = 2) -> None:
    stage.mkdir(parents=True)
    per = n // parts
    for p in range(parts):
        rows = range(p * per, n if p == parts - 1 else (p + 1) * per)
        pq.write_table(
            pa.table({"text": [f"doc{i}" for i in rows], "source": ["pmc"] * len(rows)}),
            stage / f"part-{p:05d}.parquet",
        )


def _fake_render(messages, tools):
    return "CHAT:" + messages[0]["content"]


def test_cpt_texts_interleaves_chat(tmp_path):
    _write_slice(tmp_path / "stage_a", 190)
    chat = _write_jsonl(tmp_path / "cpt_chat.jsonl", [_record(i) for i in range(10)])
    out = list(cpt_texts(tmp_path, chat, _fake_render))
    assert len(out) == 200
    # every slice text once, in order; every chat record once, in order
    assert [t for t in out if t.startswith("doc")] == [f"doc{i}" for i in range(190)]
    assert [t for t in out if t.startswith("CHAT:")] == [f"CHAT:q{i}" for i in range(10)]
    # 5% share preserved within +-1 in every window of 40
    for start in range(0, 200, 40):
        window = out[start : start + 40]
        assert abs(sum(t.startswith("CHAT:") for t in window) - 2) <= 1


def test_cpt_texts_accepts_stage_dir_and_no_chat(tmp_path):
    _write_slice(tmp_path / "stage_a", 4, parts=1)
    assert list(cpt_texts(tmp_path / "stage_a", None, _fake_render)) == [
        "doc0",
        "doc1",
        "doc2",
        "doc3",
    ]


def test_cpt_texts_reads_jsonl_parts_and_skips_empty(tmp_path):
    stage = tmp_path / "stage_a"
    stage.mkdir()
    _write_jsonl(stage / "part-00000.jsonl", [{"text": "a"}, {"text": ""}, {"text": "b"}])
    assert list(cpt_texts(stage, None, _fake_render)) == ["a", "b"]


def test_cpt_texts_without_parts_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        list(cpt_texts(tmp_path, None, _fake_render))


def test_sft_records_reads_and_checks(tmp_path):
    path = _write_jsonl(tmp_path / "train.jsonl", [_record(0), _record(1, tool=True)])
    recs = list(sft_records(path))
    assert [r["lineage"]["row"] for r in recs] == ["0", "1"]
    bad = _write_jsonl(tmp_path / "bad.jsonl", [{"kind": "k", "messages": "x", "tools": []}])
    with pytest.raises(ValueError, match="bad.jsonl:1"):
        list(sft_records(bad))


def test_prepare_messages_parses_arguments_without_mutating():
    rec = _record(0, tool=True)
    out = prepare_messages(rec["messages"])
    assert out[1]["tool_calls"][0]["function"]["arguments"] == {"q": "x", "k": 3}
    assert rec["messages"][1]["tool_calls"][0]["function"]["arguments"] == '{"q": "x", "k": 3}'
    assert out[0] == rec["messages"][0]


def test_prepare_messages_rejects_non_object_arguments():
    rec = _record(0, tool=True)
    rec["messages"][1]["tool_calls"][0]["function"]["arguments"] = "not json"
    with pytest.raises(ValueError, match="arguments"):
        prepare_messages(rec["messages"])


class _FakeTokenizer:
    def __init__(self):
        self.calls = []

    def apply_chat_template(self, messages, **kwargs):
        self.calls.append((messages, kwargs))
        return "RENDERED"


def test_make_renderer_calls_template_with_thinking_off():
    tok = _FakeTokenizer()
    render = make_renderer(tok)
    rec = _record(0, tool=True)
    assert render(rec["messages"], rec["tools"]) == "RENDERED"
    assert render(_record(1)["messages"], []) == "RENDERED"
    (m1, kw1), (_, kw2) = tok.calls
    assert kw1 == {"tools": rec["tools"], "tokenize": False, "enable_thinking": False}
    assert m1[1]["tool_calls"][0]["function"]["arguments"] == {"q": "x", "k": 3}
    assert kw2["tools"] is None  # plain chat: no tool block in the system prompt


def test_pack_token_ids_makes_full_blocks():
    blocks = list(pack_token_ids([[1, 2, 3], [4, 5], [6, 7, 8, 9, 10]], 4))
    assert blocks == [[1, 2, 3, 4], [5, 6, 7, 8]]  # remainder [9, 10] dropped
    with pytest.raises(ValueError):
        list(pack_token_ids([[1]], 0))


# --- the real Qwen3 template (tests/train/data/qwen3_chat_template.jinja) -----------


def _harness_records() -> list[dict]:
    """Real training records of ``episteme.sft.render``: multi-turn tool records with
    assistant turns that hold only tool calls (``content: None``) and plain chat."""
    from episteme.sft.examples import Background, GroundedQA
    from episteme.sft.medquad import MedQuADExample
    from episteme.sft.render import to_training_record

    reply = {
        "tool": "translate_question",
        "terms": [{"descriptor_ui": "D005234", "name": "Fatty Liver", "basis": "exact"}],
        "notes": [],
    }
    terms = {"reply": reply, "descriptor_uis": ["D005234"]}
    q = "Does metformin reduce liver fat?"
    gqa = GroundedQA(q, "Metformin reduced liver fat.", "pmc:1#0", '"Metformin" [pmc:1#0]')
    bg = Background(q, ("Fatty liver is fat in liver cells.",), "pmc:1")
    mq = MedQuADExample("What is glaucoma?", "An eye disease.", "medquad:x#1", "c")
    return [
        to_training_record(gqa, kind="grounded_qa", lineage={"row": "a"}, terms=terms),
        to_training_record(bg, kind="background", lineage={"row": "b"}, terms=terms),
        to_training_record(mq, kind="medquad", lineage={"row": "c"}),
    ]


def test_template_fixture_is_unchanged():
    import hashlib

    from ._qwen3_template import TEMPLATE_PATH, TEMPLATE_SHA256

    assert hashlib.sha256(TEMPLATE_PATH.read_bytes()).hexdigest() == TEMPLATE_SHA256


def test_prepare_messages_maps_none_content_to_empty():
    rec = _record(0, tool=True)
    rec["messages"][1]["content"] = None
    out = prepare_messages(rec["messages"])
    assert out[1]["content"] == ""
    assert rec["messages"][1]["content"] is None


def test_real_template_renders_harness_records():
    from ._qwen3_template import Qwen3TemplateTokenizer

    render = make_renderer(Qwen3TemplateTokenizer())
    recs = _harness_records()
    assert any(m.get("content") is None for m in recs[0]["messages"])
    for rec in recs:
        text = render(rec["messages"], rec["tools"])
        assert text.startswith("<|im_start|>")
        assert ("<tools>" in text) == bool(rec["tools"])


def test_turn_examples_match_inference_prompt():
    from ._qwen3_template import GENERATION_PROMPT, Qwen3TemplateTokenizer

    turns = make_turn_renderer(Qwen3TemplateTokenizer())
    for rec in _harness_records():
        pairs = turns(rec["messages"], rec["tools"])
        n_assistant = sum(m["role"] == "assistant" for m in rec["messages"])
        assert len(pairs) == n_assistant
        for prompt, completion in pairs:
            # Every prompt ends as the server's prompt with thinking off.
            assert prompt.endswith(GENERATION_PROMPT)
            assert completion.endswith("<|im_end|>\n")
            assert "<|im_start|>" not in completion
    # A tool call turn is trained after the empty think block, as at inference.
    pairs = turns(_harness_records()[0]["messages"], _harness_records()[0]["tools"])
    assert pairs[0][1].startswith('<tool_call>\n{"name": "translate_question"')
    assert pairs[-1][1].startswith('<tool_call>\n{"name": "final_result"')


def test_turn_renderer_refuses_a_prompt_that_is_no_prefix():
    class Odd:
        def apply_chat_template(self, messages, **kw):
            return "P" if kw.get("add_generation_prompt") else "X" + str(len(messages))

    with pytest.raises(ValueError, match="prefix"):
        make_turn_renderer(Odd())(_record(0)["messages"], [])


def test_sft_examples_mask_prompt_and_drop_over_length():
    from ._qwen3_template import Qwen3TemplateTokenizer

    tok = Qwen3TemplateTokenizer()
    turns = make_turn_renderer(tok)
    recs = _harness_records()
    examples, counts = sft_examples(recs, turns, tok, max_len=100_000)
    assert counts["records"] == 3 and counts["examples"] == 3 + 2 + 1
    assert counts["dropped_over_length"] == 0
    for ex in examples:
        assert len(ex["input_ids"]) == len(ex["labels"])
        n_prompt = sum(1 for lab in ex["labels"] if lab == -100)
        prompt = "".join(chr(i) for i in ex["input_ids"][:n_prompt])
        assert prompt.endswith("<think>\n\n</think>\n\n")
        assert all(lab != -100 for lab in ex["labels"][n_prompt:])
    # The medquad example is short; the tool records carry the tool schemas.
    short = min(len(ex["input_ids"]) for ex in examples)
    examples, counts = sft_examples(recs, turns, tok, max_len=short)
    assert counts["examples"] == 1
    assert counts["dropped_over_length"] == 5
    assert counts["dropped_over_length_grounded_qa"] == 3
    assert counts["dropped_over_length_background"] == 2
    assert counts["dropped_over_length_medquad"] == 0


def test_prepare_messages_drops_reasoning_content():
    messages = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "a", "reasoning_content": "thinking"},
    ]
    out = prepare_messages(messages)
    assert all("reasoning_content" not in m for m in out)
    assert messages[1]["reasoning_content"] == "thinking"  # input not changed
