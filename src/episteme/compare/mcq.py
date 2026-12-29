"""MCQ by the letter method (spec section 5).

One chat call per item, the user message is ``format_prompt(item)`` and no system message.
The reply is stored whole in the row (``text``); ``parse_choice`` reads one option from it or
gives ``None``. A rerun keeps the rows with status ``ok`` and asks again for missing and error
rows only. ``reparse_mcq`` applies ``parse_choice`` again to the stored text, with no call.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from episteme.compare.client import BudgetStop, Client, stop_reason
from episteme.train.mcq import MCQItem, format_prompt

_ERROR_CHARS = 200
_CHECKPOINT_EVERY = 50
_MARKDOWN = re.compile(r"[*_`#]")
_LETTER = re.compile(r"(?<![A-Za-z0-9])([A-Z])(?![A-Za-z0-9])")
_MARKER = re.compile(
    r"correct answer is|correct option is|answer is|answer\s*:|\boption\b", re.IGNORECASE
)
_LEAD = re.compile(r"[\s(\[]*")
_JOIN = re.compile(r"[.):]?\s+(?:or|and)\s+", re.IGNORECASE)


def _option_tokens(text: str, options: tuple[str, ...]) -> list[tuple[int, int, str]]:
    """(start, end, option) of every standalone option in the text, in order."""
    if all(len(o) == 1 for o in options):
        return [
            (m.start(), m.end(), m.group(1))
            for m in _LETTER.finditer(text)
            if m.group(1) in options
        ]
    words = {o.lower(): o for o in options}
    pattern = r"\b(" + "|".join(re.escape(w) for w in words) + r")\b"
    return [
        (m.start(), m.end(), words[m.group(1).lower()])
        for m in re.finditer(pattern, text, flags=re.IGNORECASE)
    ]


def parse_choice(reply: str, options: tuple[str, ...]) -> str | None:
    """The option the reply gives as its answer (spec section 5), else ``None``.

    Markdown is removed first. (1) After the first answer marker ("answer is", "answer:",
    "correct answer is", "correct option is", "option"), the first option is the answer.
    (2) Else an option as the first token of the reply. (3) Else the first standalone option
    anywhere. The chosen option followed directly by "or" or "and" and another option
    ("A or B", "yes and no") is ambiguous: ``None``."""
    text = _MARKDOWN.sub("", reply or "")
    tokens = _option_tokens(text, options)
    if not tokens:
        return None
    chosen: int | None = None
    marker = _MARKER.search(text)
    if marker is not None:
        chosen = next((i for i, t in enumerate(tokens) if t[0] >= marker.end()), None)
    if chosen is None and tokens[0][0] == _LEAD.match(text).end():
        chosen = 0
    if chosen is None:
        chosen = 0
    _, end, option = tokens[chosen]
    join = _JOIN.match(text, end)
    if join is not None and chosen + 1 < len(tokens):
        nxt = tokens[chosen + 1]
        if nxt[0] == join.end() and nxt[2] != option:
            return None
    return option


def _write(out: Path, benchmark: str, payload: dict) -> None:
    out.mkdir(parents=True, exist_ok=True)
    tmp = out / f"{benchmark}.json.tmp"
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, out / f"{benchmark}.json")


def _summary(
    benchmark: str,
    contestant: str,
    model: str,
    items: list[MCQItem],
    rows: dict[str, dict],
    extra: list[dict],
    stopped: str | None,
    retry_errors: int = 0,
) -> dict:
    """The file payload: the summary covers the rows of ``items``; ``extra`` (old ok rows of
    items outside this run) is kept after them and is not counted."""
    ordered = [rows[i.id] for i in items if i.id in rows]
    ok = [r for r in ordered if r["status"] == "ok"]
    correct = sum(1 for r in ok if r["pred"] == r["answer"])
    return {
        "benchmark": benchmark,
        "contestant": contestant,
        "model": model,
        "n": len(ok),
        "correct": correct,
        "accuracy_percent": round(100 * correct / len(ok), 1) if ok else 0.0,
        "no_answer": sum(1 for r in ok if r["pred"] is None),
        "errors": sum(1 for r in ordered if r["status"] == "error"),
        "retried": sum(1 for r in ordered if r.get("retried")),
        "retry_errors": retry_errors,
        "cost_usd": sum(r.get("cost_usd", 0.0) for r in ordered),
        "stopped": stopped,
        "rows": ordered + extra,
    }


def _load_own(path: Path, name: str, model: str | None) -> dict:
    """The stored file, refused (ValueError) when it belongs to another contestant or model."""
    old = json.loads(path.read_text(encoding="utf-8"))
    if old.get("contestant") != name or (model is not None and old.get("model") != model):
        raise ValueError(
            f"{path} belongs to contestant {old.get('contestant')!r} model "
            f"{old.get('model')!r}, not {name!r} model {model!r}"
        )
    return old


def _error_row(item: MCQItem, exc: Exception) -> dict:
    return {
        "id": item.id,
        "pred": None,
        "answer": item.answer,
        "status": "error",
        "error": f"{type(exc).__name__}: {exc}"[:_ERROR_CHARS],
        "text": "",
        "empty": False,
        "provider": None,
        "input_tokens": 0,
        "output_tokens": 0,
        "cost_usd": 0.0,
    }


def run_mcq_letter(
    benchmark: str,
    items: list[MCQItem],
    client: Client,
    out: Path,
    *,
    max_tokens: int,
    limit: int | None = None,
    max_consecutive_errors: int = 5,
) -> dict:
    """Ask every item not yet ok. Stops on a budget stop (``stopped: "budget"``), after
    ``max_consecutive_errors`` error rows in a row (``"errors"``) and at once on HTTP 401,
    402 or 403 (``"auth"``)."""
    out = Path(out)
    items = items if limit is None else items[:limit]
    path = out / f"{benchmark}.json"
    rows: dict[str, dict] = {}
    old_ok: list[dict] = []
    contestant = client.contestant
    if path.exists():
        old = _load_own(path, contestant.name, contestant.model)
        old_ok = [r for r in old.get("rows", []) if r.get("status") == "ok"]
        rows = {r["id"]: r for r in old_ok}
    current = {i.id for i in items}
    extra = [r for r in old_ok if r["id"] not in current]
    stopped: str | None = None

    def snapshot() -> dict:
        return _summary(benchmark, contestant.name, contestant.model, items, rows, extra, stopped)

    asked = 0
    errors_in_row = 0
    try:
        for item in items:
            if item.id in rows:
                continue
            messages = [{"role": "user", "content": format_prompt(item)}]
            try:
                reply = client.chat(messages, max_tokens=max_tokens, item_id=item.id)
            except BudgetStop:
                stopped = "budget"
                break
            except Exception as exc:
                rows[item.id] = _error_row(item, exc)
                errors_in_row += 1
                stopped = stop_reason(exc, errors_in_row, max_consecutive_errors)
                if stopped:
                    break
            else:
                errors_in_row = 0
                rows[item.id] = {
                    "id": item.id,
                    "pred": parse_choice(reply.text, tuple(item.options)),
                    "answer": item.answer,
                    "status": "ok",
                    "error": None,
                    "text": reply.text,
                    "empty": reply.empty,
                    "provider": reply.provider,
                    "input_tokens": reply.input_tokens,
                    "output_tokens": reply.output_tokens,
                    "cost_usd": reply.cost_usd,
                }
            asked += 1
            if asked % _CHECKPOINT_EVERY == 0:
                _write(out, benchmark, snapshot())
    finally:
        final = snapshot()
        _write(out, benchmark, final)
    return final


def reparse_mcq(benchmark: str, items: list[MCQItem], out: Path, *, contestant: str) -> dict:
    """Apply ``parse_choice`` again to the stored text of every ok row; rewrite ``pred`` and
    the summary. No client call. A row with no stored ``text`` keeps its ``pred``."""
    out = Path(out)
    path = out / f"{benchmark}.json"
    old = _load_own(path, contestant, None)
    by_id = {i.id: i for i in items}
    rows: dict[str, dict] = {}
    extra: list[dict] = []
    for r in old.get("rows", []):
        item = by_id.get(r["id"])
        if item is None:
            extra.append(r)
            continue
        if r.get("status") == "ok" and isinstance(r.get("text"), str):
            r = {**r, "pred": parse_choice(r["text"], tuple(item.options))}
        rows[r["id"]] = r
    payload = _summary(
        benchmark,
        contestant,
        old.get("model"),
        items,
        rows,
        extra,
        old.get("stopped"),
    )
    _write(out, benchmark, payload)
    return payload


def retry_cut_mcq(
    benchmark: str,
    items: list[MCQItem],
    client: Client,
    out: Path,
    *,
    cut_tokens: int,
    max_tokens: int,
    max_consecutive_errors: int = 5,
    name: str | None = None,
) -> dict:
    """Ask once more, with ``max_tokens``, every ok row of ``items`` with no answer whose
    ``output_tokens`` reached ``cut_tokens`` and that was not retried before. A new reply
    replaces the text and the answer, adds its tokens and its cost to those of the first
    call (``first_output_tokens`` keeps the first count) and marks the row ``retried``. A
    ``stopped`` reason of the MCQ run stays unless this run stops. A failed retry keeps the
    first row unchanged (counted in ``retry_errors``), so a rerun asks it again. Stops as
    ``run_mcq_letter`` does. A row with a stored ``prompt`` (the lookup rows of spec section
    11) is asked with that prompt, else with ``format_prompt(item)``. ``name`` is the
    contestant of the file when it is not the contestant of the client (``ours-r3-lookups``
    asked through ``ours-r3``)."""
    out = Path(out)
    path = out / f"{benchmark}.json"
    contestant = client.contestant
    name = name or contestant.name
    old = _load_own(path, name, contestant.model)
    current = {i.id for i in items}
    rows = {r["id"]: r for r in old.get("rows", []) if r["id"] in current}
    extra = [r for r in old.get("rows", []) if r["id"] not in current]
    stopped: str | None = old.get("stopped")  # a stop of the MCQ run stays visible
    retry_errors = 0
    errors_in_row = 0
    asked = 0

    def snapshot() -> dict:
        return _summary(
            benchmark, name, contestant.model, items, rows, extra, stopped, retry_errors
        )

    try:
        for item in items:
            row = rows.get(item.id)
            if (
                row is None
                or row.get("status") != "ok"
                or row.get("pred") is not None
                or row.get("retried")
                or (row.get("output_tokens") or 0) < cut_tokens
            ):
                continue
            prompt = row.get("prompt") or format_prompt(item)
            messages = [{"role": "user", "content": prompt}]
            try:
                reply = client.chat(messages, max_tokens=max_tokens, item_id=item.id)
            except BudgetStop:
                stopped = "budget"
                break
            except Exception as exc:
                retry_errors += 1
                errors_in_row += 1
                reason = stop_reason(exc, errors_in_row, max_consecutive_errors)
                if reason:
                    stopped = reason
                    break
            else:
                errors_in_row = 0
                rows[item.id] = {
                    **row,
                    "pred": parse_choice(reply.text, tuple(item.options)),
                    "text": reply.text,
                    "empty": reply.empty,
                    "provider": reply.provider,
                    "input_tokens": (row.get("input_tokens") or 0) + reply.input_tokens,
                    "output_tokens": (row.get("output_tokens") or 0) + reply.output_tokens,
                    "first_output_tokens": row.get("output_tokens") or 0,
                    "cost_usd": (row.get("cost_usd") or 0.0) + reply.cost_usd,
                    "retried": True,
                }
            asked += 1
            if asked % _CHECKPOINT_EVERY == 0:
                _write(out, benchmark, snapshot())
    finally:
        final = snapshot()
        _write(out, benchmark, final)
    return final
