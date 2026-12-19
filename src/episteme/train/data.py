"""Training data for a round: Stage A slice texts, the chat mix and SFT records.

Inputs:

- the Stage A slice written by ``episteme.sft.slice.build_slice``:
  ``<dir>/stage_a/part-*.parquet`` with a ``text`` column (``part-*.jsonl`` with a
  ``text`` key is also read). Parquet parts are streamed by batch;
- the Stage B files written by ``episteme.sft.dataset.assemble`` (``train.jsonl``,
  ``validation.jsonl``, ``cpt_chat.jsonl``): one ``{kind, messages, tools, lineage}``
  record per line, OpenAI chat format.

Tool-call arguments: our records hold ``tool_calls[].function.arguments`` as JSON
strings (OpenAI format). The Qwen3 chat template pastes a string argument
verbatim and passes anything else through ``tojson``. ``prepare_messages`` parses
the strings to dicts, so every rendered call has the template's own canonical
JSON form, the same form the template gives at inference when the server
re-renders earlier calls from parsed arguments.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path

import pyarrow.parquet as pq

_BATCH_ROWS = 1024

RenderChat = Callable[[list[dict], list[dict]], str]
RenderTurns = Callable[[list[dict], list[dict]], list[tuple[str, str]]]
# Label of a token that carries no loss (the prompt of an SFT example).
IGNORE_INDEX = -100


def slice_parts(slice_dir: Path) -> list[Path]:
    """Return the slice part files, sorted. ``slice_dir`` may be the slice output
    directory or its ``stage_a`` directory. Raises ``FileNotFoundError`` if none."""
    slice_dir = Path(slice_dir)
    if (slice_dir / "stage_a").is_dir():
        slice_dir = slice_dir / "stage_a"
    parts = sorted(slice_dir.glob("part-*.parquet")) + sorted(slice_dir.glob("part-*.jsonl"))
    if not parts:
        raise FileNotFoundError(f"no part-*.parquet or part-*.jsonl in {slice_dir}")
    return parts


def _part_rows(part: Path) -> int:
    if part.suffix == ".parquet":
        return pq.ParquetFile(part).metadata.num_rows
    with part.open(encoding="utf-8") as fh:
        return sum(1 for line in fh if line.strip())


def _part_texts(part: Path) -> Iterator[str | None]:
    if part.suffix == ".parquet":
        for batch in pq.ParquetFile(part).iter_batches(batch_size=_BATCH_ROWS, columns=["text"]):
            yield from batch.column("text").to_pylist()
        return
    with part.open(encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                yield json.loads(line).get("text")


def _read_jsonl(path: Path) -> Iterator[tuple[int, dict]]:
    with Path(path).open(encoding="utf-8") as fh:
        for n, line in enumerate(fh, start=1):
            if line.strip():
                yield n, json.loads(line)


def sft_records(path: Path) -> Iterator[dict]:
    """Yield the training records of a Stage B JSONL file, checked for shape."""
    path = Path(path)
    for n, rec in _read_jsonl(path):
        if (
            not isinstance(rec, dict)
            or not isinstance(rec.get("messages"), list)
            or not rec["messages"]
            or not isinstance(rec.get("tools"), list)
        ):
            raise ValueError(f"{path.name}:{n}: not a {{kind, messages, tools}} record")
        yield rec


def cpt_texts(slice_dir: Path, chat_mix: Path | None, render_chat: RenderChat) -> Iterator[str]:
    """Yield the slice texts with the rendered chat-mix records interleaved evenly.

    Slice text ``i`` of ``N`` sits at position ``(i + 0.5) / N`` and chat record
    ``k`` of ``M`` at ``(k + 0.5) / M``; the two streams merge by position, so every
    stretch of the output holds about the chat share ``M / (N + M)``. Both keep
    their order. Empty slice texts are skipped.
    """
    parts = slice_parts(slice_dir)
    n = sum(_part_rows(p) for p in parts)
    chats = [] if chat_mix is None else list(sft_records(chat_mix))
    m = len(chats)
    k = 0
    i = 0
    for part in parts:
        for text in _part_texts(part):
            # Chat record k goes first when (k + 0.5) / M < (i + 0.5) / N.
            while k < m and (2 * k + 1) * n < (2 * i + 1) * m:
                yield render_chat(chats[k]["messages"], chats[k]["tools"])
                k += 1
            i += 1
            if text:
                yield text
    while k < m:
        yield render_chat(chats[k]["messages"], chats[k]["tools"])
        k += 1


def prepare_messages(messages: list[dict]) -> list[dict]:
    """Return a copy of ``messages`` with tool-call argument strings parsed to dicts and
    ``content: None`` (an assistant turn that holds only tool calls, as the PydanticAI
    mapping writes it) set to ``""``: the Qwen3 template runs ``'</think>' in
    message.content`` and fails on None.

    ``reasoning_content`` is dropped: the Qwen3 template renders it as a ``<think>``
    block, and training has thinking off.

    Raises ``ValueError`` when an argument string is not a JSON object.
    """
    out = copy.deepcopy(messages)
    for msg in out:
        msg.pop("reasoning_content", None)
        if "content" in msg and msg["content"] is None:
            msg["content"] = ""
        for call in msg.get("tool_calls") or []:
            fn = call.get("function", call)
            args = fn.get("arguments")
            if isinstance(args, str):
                try:
                    parsed = json.loads(args)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"tool call arguments are not JSON: {args!r}") from exc
                if not isinstance(parsed, dict):
                    raise ValueError(f"tool call arguments are not a JSON object: {args!r}")
                fn["arguments"] = parsed
    return out


def make_renderer(tokenizer) -> RenderChat:
    """Return ``render(messages, tools) -> str`` through the tokenizer's chat template,
    thinking off. Empty ``tools`` passes ``None``, so plain chat has no tool block.

    The CPT chat mix uses it: one whole conversation per text. With thinking off the
    Qwen3 template puts the empty think block only before the last assistant turn, so
    the text is the last turn's SFT example (``make_turn_renderer``), prompt and
    completion together."""

    def render(messages: list[dict], tools: list[dict]) -> str:
        return tokenizer.apply_chat_template(
            prepare_messages(messages),
            tools=tools or None,
            tokenize=False,
            enable_thinking=False,
        )

    return render


def make_turn_renderer(tokenizer) -> RenderTurns:
    """Return ``turns(messages, tools) -> [(prompt, completion), ...]``: one pair per
    assistant turn, in order.

    ``prompt`` is the messages before the turn, rendered with the generation prompt and
    thinking off: the exact text the server sends at inference (with the Qwen3 template
    it ends with the empty think block). ``completion`` is what the full render up to and
    including the turn adds to the prompt. Raises ``ValueError`` when the full render
    does not start with the prompt."""

    def turns(messages: list[dict], tools: list[dict]) -> list[tuple[str, str]]:
        msgs = prepare_messages(messages)
        out: list[tuple[str, str]] = []
        for k, msg in enumerate(msgs):
            if msg.get("role") != "assistant":
                continue
            kwargs = {"tools": tools or None, "tokenize": False, "enable_thinking": False}
            prompt = tokenizer.apply_chat_template(msgs[:k], add_generation_prompt=True, **kwargs)
            full = tokenizer.apply_chat_template(
                msgs[: k + 1], add_generation_prompt=False, **kwargs
            )
            if not full.startswith(prompt):
                raise ValueError(
                    f"assistant turn {k}: the rendered turn is not a prefix extension of "
                    "the inference prompt"
                )
            out.append((prompt, full[len(prompt) :]))
        return out

    return turns


def sft_examples(
    records: Iterable[dict], turns: RenderTurns, tokenizer, max_len: int
) -> tuple[list[dict], dict[str, int]]:
    """Tokenized SFT examples of ``records``: one per assistant turn.

    Each example is ``{"input_ids", "labels"}``: the prompt and the completion tokenized
    apart (no special tokens), as the server tokenizes the prompt and the model then
    generates; the prompt tokens have the label ``IGNORE_INDEX``, so the loss is on the
    completion only. An example longer than ``max_len`` tokens is dropped, never
    truncated (a cut would lose the end of the turn). The other turns of its record stay.

    Returns the examples and the counts ``records``, ``examples``,
    ``dropped_over_length`` and ``dropped_over_length_<kind>`` per record kind."""
    examples: list[dict] = []
    counts: dict[str, int] = {"records": 0, "examples": 0, "dropped_over_length": 0}
    for rec in records:
        counts["records"] += 1
        kind = str(rec.get("kind"))
        key = f"dropped_over_length_{kind}"
        counts.setdefault(key, 0)
        for prompt, completion in turns(rec["messages"], rec["tools"]):
            p = tokenizer(prompt, add_special_tokens=False)["input_ids"]
            c = tokenizer(completion, add_special_tokens=False)["input_ids"]
            if len(p) + len(c) > max_len:
                counts["dropped_over_length"] += 1
                counts[key] += 1
                continue
            examples.append(
                {"input_ids": list(p) + list(c), "labels": [IGNORE_INDEX] * len(p) + list(c)}
            )
    counts["examples"] = len(examples)
    return examples, counts


def pack_token_ids(token_lists: Iterable[list[int]], block_size: int) -> Iterator[list[int]]:
    """Concatenate token lists and cut them into blocks of exactly ``block_size``.

    A trailing remainder shorter than a block is dropped (standard causal-LM packing).
    """
    if block_size <= 0:
        raise ValueError("block_size must be greater than 0")
    buf: list[int] = []
    for ids in token_lists:
        buf.extend(ids)
        while len(buf) >= block_size:
            yield buf[:block_size]
            buf = buf[block_size:]
