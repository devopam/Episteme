"""Verify run for one contestant, with no tools (spec section 3).

One row per set entry, written after every item. A rerun keeps the rows with status ``ok``
and asks again for missing and error rows only. A results file of another contestant or model
is refused; old ok rows of entries outside the run stay in the file but not in the summary.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from pathlib import Path

from episteme.compare.client import BudgetStop, Client, stop_reason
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


def _with_judge(old: dict, entry: dict, judge_ok: bool | None, jerr: str | None) -> dict:
    labelled = label_row(entry, old["text"], judge_ok=judge_ok)
    return {**old, **labelled, "judge": judge_ok, "judge_error": jerr}


def run_verify(
    entries: list[dict],
    client: Client,
    out: Path,
    *,
    judge: Callable[[dict, str], bool | None] | None,
    max_tokens: int,
    limit: int | None = None,
    max_consecutive_errors: int = 5,
) -> dict:
    """Ask every entry not yet ok; returns the summary. Stops on a budget stop
    (``stopped: "budget"``), after ``max_consecutive_errors`` error rows in a row
    (``"errors"``) and at once on HTTP 401, 402 or 403 (``"auth"``). A judge error does not
    count: the row stays ok."""
    out = Path(out)
    entries = entries if limit is None else entries[:limit]
    path = out / "results.json"
    contestant = client.contestant
    done: dict[str, dict] = {}
    old_ok: list[dict] = []
    if path.exists():
        old = json.loads(path.read_text(encoding="utf-8"))
        if old.get("contestant") != contestant.name or old.get("model") != contestant.model:
            raise ValueError(
                f"{path} belongs to contestant {old.get('contestant')!r} model "
                f"{old.get('model')!r}, not {contestant.name!r} model {contestant.model!r}"
            )
        old_ok = [r for r in old.get("rows", []) if r.get("status") == "ok"]
        done = {r["id"]: r for r in old_ok}
    rows: dict[str, dict] = dict(done)
    current = {e["id"] for e in entries}
    # Old ok rows of entries outside this run stay in the file, after the current rows.
    extra = [r for r in old_ok if r["id"] not in current]
    stopped: str | None = None

    def snapshot() -> dict:
        ordered = [rows[e["id"]] for e in entries if e["id"] in rows]
        summary = summarize_rows(ordered)
        if stopped:
            summary["stopped"] = stopped
        return {
            "contestant": contestant.name,
            "model": contestant.model,
            "rows": ordered + extra,
            "summary": summary,
        }

    def run_judge(entry: dict, text: str) -> tuple[bool | None, str | None, bool]:
        """(verdict, judge_error, budget_stop)."""
        if judge is None or entry["kind"] not in _JUDGED_KINDS:
            return None, None, False
        try:
            return judge(entry, text), None, False
        except BudgetStop as exc:
            return None, f"{type(exc).__name__}: {exc}"[:_ERROR_CHARS], True
        except Exception as exc:
            return None, f"{type(exc).__name__}: {exc}"[:_ERROR_CHARS], False

    errors_in_row = 0
    for entry in entries:
        old = done.get(entry["id"])
        if old is not None:
            # A paid reply whose judge failed earlier: judge the stored text again.
            if (
                judge is not None
                and old.get("label") == "unjudged"
                and entry["kind"] in _JUDGED_KINDS
            ):
                judge_ok, jerr, bstop = run_judge(entry, old["text"])
                rows[entry["id"]] = _with_judge(old, entry, judge_ok, jerr)
                write_results(out, snapshot())
                if bstop:
                    stopped = "budget"
                    break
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
            errors_in_row += 1
            stopped = stop_reason(exc, errors_in_row, max_consecutive_errors)
            write_results(out, snapshot())
            if stopped:
                break
            continue
        errors_in_row = 0
        judge_ok, jerr, bstop = run_judge(entry, reply.text)
        labelled = label_row(entry, reply.text, judge_ok=judge_ok)
        rows[entry["id"]] = {
            **labelled,
            "text": reply.text,
            "status": "ok",
            "error": None,
            "judge_error": jerr,
            "empty": reply.empty,
            "provider": reply.provider,
            "input_tokens": reply.input_tokens,
            "output_tokens": reply.output_tokens,
            "cost_usd": reply.cost_usd,
            "judge": judge_ok,
        }
        write_results(out, snapshot())
        if bstop:
            stopped = "budget"
            break
    final = snapshot()
    write_results(out, final)
    return final["summary"]
