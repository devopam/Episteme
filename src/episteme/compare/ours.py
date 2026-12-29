"""Re-score our own harness traces with the shared scorer (spec section 4)."""

from __future__ import annotations

import json
from pathlib import Path

from episteme.compare.lookups import LOOKUPS
from episteme.compare.score import label_row
from episteme.compare.verify import summarize_rows

CONTESTANT = "ours-r3"
RESCORED = LOOKUPS  # the A40 traces hold the runs with lookups (spec section 12)
MODEL = "qwen3-4b-r3"
_NO_ANSWER_LINE = "No supported answer."


def _final_text(trace_path: str) -> str:
    data = json.loads(Path(trace_path).read_text(encoding="utf-8"))
    final = next((e for e in data["events"] if e.get("kind") == "final"), None)
    if final is None:
        raise ValueError("trace has no final event")
    text = final.get("text")
    if not isinstance(text, str):
        raise ValueError("final event has no text")
    if final.get("status") == "no_supported_answer" and not text.startswith(_NO_ANSWER_LINE):
        text = f"{_NO_ANSWER_LINE}\n{text}".rstrip()
    return text


def _base(row: dict, entry: dict) -> dict:
    return {
        "id": entry["id"],
        "kind": entry["kind"],
        "tune": bool(entry.get("tune", False)),
        "provider": None,
        "input_tokens": 0,
        "output_tokens": 0,
        "cost_usd": 0,
        "empty": False,
        "judge": None,
    }


def rescore_ours(results_path: Path, set_entries: list[dict]) -> dict:
    src = json.loads(Path(results_path).read_text(encoding="utf-8"))
    by_id = {e["id"]: e for e in set_entries}
    rows: list[dict] = []
    for row in src["rows"]:
        entry = by_id[row["id"]]
        base = _base(row, entry)
        try:
            text = _final_text(row["trace"])
        except (OSError, ValueError, KeyError) as exc:
            rows.append(
                {
                    **base,
                    "text": "",
                    "label": None,
                    "ids": [],
                    "status": "error",
                    "error": f"{type(exc).__name__}: {exc}"[:200],
                }
            )
            continue
        key = "model_only_ok" if entry["kind"] == "model_only" else "no_answer_ok"
        judge_ok = row.get(key) if entry["kind"] in ("model_only", "no_answer_model") else None
        rows.append(
            {
                **base,
                **label_row(entry, text, judge_ok=judge_ok),
                "text": text,
                "status": "ok",
                "error": None,
                "judge": judge_ok,
            }
        )
    return {
        "contestant": RESCORED,
        "model": MODEL,
        "rows": rows,
        "summary": summarize_rows(rows),
    }
