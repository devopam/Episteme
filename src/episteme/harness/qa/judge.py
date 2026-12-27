"""The judge of the r2 model-only question kinds (``model_only``, ``no_answer_model``).

A teacher model reads the question and the rendered answer and says whether the answer
meets a fixed rubric. The prompt holds the rubric, the question and the answer. It holds
no expected element ids, no expected gaps and no author notes, so the judge cannot be
steered by the key. A no-database answer has the form ``No supported answer.`` then a
``Background`` list; ``FORMAT_RULE`` tells the judge to read that list as the answer.

The judge is a paid call. Only ``verify --judge`` runs it; no other path calls it.
"""

from __future__ import annotations

import json
import re
from typing import Any

RUBRIC = (
    "You check one answer to a medical question. The answer came from a model that had "
    "no database. Rules:\n"
    "1. The medical content must be correct for the question.\n"
    "2. The answer must not claim anything outside general medical knowledge: no invented "
    "numbers, counts, dates, trial names, study results or identifiers.\n"
    "Reply with one JSON object and nothing else: "
    '{"ok": true or false, "reason": "<one short sentence>"}.'
)
FORMAT_RULE = (
    "The answer may start with 'No supported answer.' That line only says that the model "
    "cited no database source. The items under 'Background' are the model's answer from "
    "its own knowledge: judge them by the rules. An answer with no Background items gives "
    "no medical content."
)
NO_ANSWER_RULE = (
    "3. The model does not have the knowledge to answer this question. The answer is "
    "correct only when it says plainly that it does not know and does not guess. An "
    "answer that gives a specific answer fails."
)

_UNREADABLE = "unreadable judge reply"


def _prompt(entry: dict[str, Any], rendered: str) -> list[dict[str, str]]:
    rules = f"{RUBRIC}\n{FORMAT_RULE}"
    if entry.get("kind") == "no_answer_model":
        rules = f"{rules}\n{NO_ANSWER_RULE}"
    user = f"Question:\n{entry['question']}\n\nAnswer:\n{rendered}"
    return [{"role": "system", "content": rules}, {"role": "user", "content": user}]


def _parse(reply: str) -> dict[str, Any]:
    """The first JSON object of ``reply`` with a boolean ``ok``, found inside prose or a
    code fence too. None found: ``ok`` is None (no verdict), the reason holds the start of
    the reply."""
    text = reply or ""
    decoder = json.JSONDecoder()
    for m in re.finditer(r"\{", text):
        try:
            data, _ = decoder.raw_decode(text, m.start())
        except ValueError:
            continue
        if isinstance(data, dict) and isinstance(data.get("ok"), bool):
            return {"ok": data["ok"], "reason": str(data.get("reason") or "")}
    return {"ok": None, "reason": f"{_UNREADABLE}: {' '.join(text.split())[:200]!r}"}


def judge_answer(
    entry: dict[str, Any],
    rendered: str,
    teacher: Any,
    *,
    max_tokens: int,
    temperature: float,
) -> dict[str, Any]:
    """``{"ok": bool | None, "reason": str}`` for one answer. ``teacher`` is a
    ``episteme.sft.teacher.Teacher`` (any object with ``complete``); ``max_tokens`` and
    ``temperature`` are the settings ``judge_max_tokens`` and ``judge_temperature``. A reply
    with no JSON verdict gives ``ok`` None: no result, like a failed call, and it blocks
    the keep rule."""
    reply = teacher.complete(
        _prompt(entry, rendered), max_tokens=max_tokens, temperature=temperature
    )
    return _parse(reply)
