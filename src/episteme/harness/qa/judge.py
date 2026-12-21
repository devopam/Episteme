"""The judge of the r2 model-only question kinds (``model_only``, ``no_answer_model``).

A teacher model reads the question and the rendered answer and says whether the answer
meets a fixed rubric. The prompt holds the rubric, the question and the answer. It holds
no expected element ids, no expected gaps and no author notes, so the judge cannot be
steered by the key.

The judge is a paid call. Only ``verify --judge`` runs it; no other path calls it.
"""

from __future__ import annotations

import json
import re
from typing import Any

JUDGE_MAX_TOKENS = 400
JUDGE_TEMPERATURE = 0

RUBRIC = (
    "You check one answer to a medical question. The answer came from a model that had "
    "no database. Rules:\n"
    "1. The medical content must be correct for the question.\n"
    "2. The answer must not claim anything outside general medical knowledge: no invented "
    "numbers, counts, dates, trial names, study results or identifiers.\n"
    "Reply with one JSON object and nothing else: "
    '{"ok": true or false, "reason": "<one short sentence>"}.'
)
NO_ANSWER_RULE = (
    "3. The model does not have the knowledge to answer this question. The answer is "
    "correct only when it says plainly that it does not know and does not guess. An "
    "answer that gives a specific answer fails."
)

_FENCE = re.compile(r"^```[a-zA-Z]*\s*|\s*```$")


def _prompt(entry: dict[str, Any], rendered: str) -> list[dict[str, str]]:
    rules = RUBRIC
    if entry.get("kind") == "no_answer_model":
        rules = f"{RUBRIC}\n{NO_ANSWER_RULE}"
    user = f"Question:\n{entry['question']}\n\nAnswer:\n{rendered}"
    return [{"role": "system", "content": rules}, {"role": "user", "content": user}]


def _parse(reply: str) -> dict[str, Any]:
    text = _FENCE.sub("", (reply or "").strip()).strip()
    try:
        data = json.loads(text)
    except ValueError:
        return {"ok": False, "reason": "unreadable judge reply"}
    if not isinstance(data, dict) or not isinstance(data.get("ok"), bool):
        return {"ok": False, "reason": "unreadable judge reply"}
    return {"ok": data["ok"], "reason": str(data.get("reason") or "")}


def judge_answer(entry: dict[str, Any], rendered: str, teacher: Any) -> dict[str, Any]:
    """``{"ok": bool, "reason": str}`` for one answer. ``teacher`` is a
    ``episteme.sft.teacher.Teacher`` (any object with ``complete``). Temperature 0. A reply
    that is not the JSON object gives ``ok`` False."""
    reply = teacher.complete(
        _prompt(entry, rendered),
        max_tokens=JUDGE_MAX_TOKENS,
        temperature=JUDGE_TEMPERATURE,
    )
    return _parse(reply)
