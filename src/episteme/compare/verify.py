"""Verify run for one contestant, with no tools (spec section 3).

One row per set entry, written after every item. A rerun keeps the rows with status ``ok``
and asks again for missing and error rows only.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from pathlib import Path

from episteme.compare.client import BudgetStop, Client
from episteme.compare.score import label_row, summarize

SYSTEM_PROMPT = (
    "Answer the medical question. When the question asks for a code or an identifier, give it. "
    "When you do not know, say that you do not know. Do not guess a code or an identifier."
)

_JUDGED_KINDS = ("model_only", "no_answer_model")
_ERROR_CHARS = 200


def write_results(out: Path, payload: dict) -> None:
    """Write ``out/results.json`` atomically (temp file in the same folder, then replace)."""
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    tmp = out / "results.json.tmp"
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, out / "results.json")


def summarize_rows(rows: list[dict]) -> dict:
    """``summarize`` over the rows that have a label; error rows are counted apart."""
    ok = [r for r in rows if r.get("status") == "ok"]
    summary = summarize(ok)
    summary["errors"] = sum(1 for r in rows if r.get("status") == "error")
    return summary


def _error_row(entry: dict, exc: Exception) -> dict:
    msg = f"{type(exc).__name__}: {exc}"[:_ERROR_CHARS]
    return {
        "id": entry["id"],
        "kind": entry["kind"],
        "tune": bool(entry.get("tune", False)),
        "text": "",
        "label": None,
        "ids": [],
        "status": "error",
        "error": msg,
        "empty": False,
        "provider": None,
        "input_tokens": 0,
        "output_tokens": 0,
        "cost_usd": 0.0,
        "judge": None,
    }


def run_verify(
    entries: list[dict],
    client: Client,
    out: Path,
    *,
    judge: Callable[[dict, str], bool | None] | None,
    max_tokens: int,
    limit: int | None = None,
) -> dict:
    out = Path(out)
    entries = entries if limit is None else entries[:limit]
    path = out / "results.json"
    done: dict[str, dict] = {}
    if path.exists():
        for r in json.loads(path.read_text(encoding="utf-8")).get("rows", []):
            if r.get("status") == "ok":
                done[r["id"]] = r
    rows: dict[str, dict] = dict(done)
    contestant = client.contestant
    stopped: str | None = None

    def snapshot() -> dict:
        ordered = [rows[e["id"]] for e in entries if e["id"] in rows]
        summary = summarize_rows(ordered)
        if stopped:
            summary["stopped"] = stopped
        return {
            "contestant": contestant.name,
            "model": contestant.model,
            "rows": ordered,
            "summary": summary,
        }

    for entry in entries:
        if entry["id"] in done:
            continue
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": entry["question"]},
        ]
        try:
            reply = client.chat(messages, max_tokens=max_tokens, item_id=entry["id"])
        except BudgetStop:
            stopped = "budget"
            break
        except Exception as exc:
            rows[entry["id"]] = _error_row(entry, exc)
            write_results(out, snapshot())
            continue
        judge_ok = None
        if judge is not None and entry["kind"] in _JUDGED_KINDS:
            judge_ok = judge(entry, reply.text)
        labelled = label_row(entry, reply.text, judge_ok=judge_ok)
        rows[entry["id"]] = {
            **labelled,
            "text": reply.text,
            "status": "ok",
            "error": None,
            "empty": reply.empty,
            "provider": reply.provider,
            "input_tokens": reply.input_tokens,
            "output_tokens": reply.output_tokens,
            "cost_usd": reply.cost_usd,
            "judge": judge_ok,
        }
        write_results(out, snapshot())
    final = snapshot()
    write_results(out, final)
    return final["summary"]
