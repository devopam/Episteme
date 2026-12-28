"""MCQ by the letter method (spec section 5).

One chat call per item, the user message is ``format_prompt(item)`` and no system message.
The reply is read whole; ``parse_choice`` finds exactly one option or gives ``None``.
A rerun keeps the rows with status ``ok`` and asks again for missing and error rows only.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from episteme.compare.client import BudgetStop, Client
from episteme.train.mcq import MCQItem, format_prompt

_ERROR_CHARS = 200
_CHECKPOINT_EVERY = 50
_MARKDOWN = re.compile(r"[*_`]")
_LETTER = re.compile(r"(?<![A-Za-z0-9])([A-Z])(?:[.):]|(?![A-Za-z0-9]))")


def parse_choice(reply: str, options: tuple[str, ...]) -> str | None:
    """The one option the reply names, or ``None`` for no option or more than one."""
    text = _MARKDOWN.sub("", reply or "")
    if all(len(o) == 1 for o in options):
        found = {m for m in _LETTER.findall(text) if m in options}
    else:
        words = {o.lower(): o for o in options}
        pattern = r"\b(" + "|".join(re.escape(w) for w in words) + r")\b"
        found = {words[m.lower()] for m in re.findall(pattern, text, flags=re.IGNORECASE)}
    return next(iter(found)) if len(found) == 1 else None


def _write(out: Path, benchmark: str, payload: dict) -> None:
    out.mkdir(parents=True, exist_ok=True)
    tmp = out / f"{benchmark}.json.tmp"
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, out / f"{benchmark}.json")


def run_mcq_letter(
    benchmark: str,
    items: list[MCQItem],
    client: Client,
    out: Path,
    *,
    max_tokens: int,
    limit: int | None = None,
) -> dict:
    out = Path(out)
    items = items if limit is None else items[:limit]
    path = out / f"{benchmark}.json"
    rows: dict[str, dict] = {}
    old_ok: list[dict] = []
    contestant = client.contestant
    if path.exists():
        old = json.loads(path.read_text(encoding="utf-8"))
        if old.get("contestant") != contestant.name or old.get("model") != contestant.model:
            raise ValueError(
                f"{path} belongs to contestant {old.get('contestant')!r} model "
                f"{old.get('model')!r}, not {contestant.name!r} model {contestant.model!r}"
            )
        old_ok = [r for r in old.get("rows", []) if r.get("status") == "ok"]
        rows = {r["id"]: r for r in old_ok}
    stopped: str | None = None

    def snapshot() -> dict:
        ordered = [rows[i.id] for i in items if i.id in rows]
        current = {i.id for i in items}
        extra = [r for r in old_ok if r["id"] not in current]
        ok = [r for r in ordered if r["status"] == "ok"]
        correct = sum(1 for r in ok if r["pred"] == r["answer"])
        return {
            "benchmark": benchmark,
            "contestant": contestant.name,
            "model": contestant.model,
            "n": len(ok),
            "correct": correct,
            "accuracy_percent": round(100 * correct / len(ok), 1) if ok else 0.0,
            "no_answer": sum(1 for r in ok if r["pred"] is None),
            "errors": sum(1 for r in ordered if r["status"] == "error"),
            "cost_usd": sum(r.get("cost_usd", 0.0) for r in ordered),
            "stopped": stopped,
            "rows": ordered + extra,
        }

    asked = 0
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
                rows[item.id] = {
                    "id": item.id,
                    "pred": None,
                    "answer": item.answer,
                    "status": "error",
                    "error": f"{type(exc).__name__}: {exc}"[:_ERROR_CHARS],
                    "empty": False,
                    "cost_usd": 0.0,
                }
            else:
                rows[item.id] = {
                    "id": item.id,
                    "pred": parse_choice(reply.text, tuple(item.options)),
                    "answer": item.answer,
                    "status": "ok",
                    "error": None,
                    "empty": reply.empty,
                    "cost_usd": reply.cost_usd,
                }
            asked += 1
            if asked % _CHECKPOINT_EVERY == 0:
                _write(out, benchmark, snapshot())
    finally:
        final = snapshot()
        _write(out, benchmark, final)
    return final
