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
    pack_token_ids,
    prepare_messages,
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
