"""Judge filter for own-knowledge training records (spec 2026-12-28, section 5.3).

The tuned model's main remaining error is a wrong fact in the ``Background`` of an answer
from its own knowledge. The teacher records that teach those answers are checked here with
the DeepSeek judge (``harness/qa/judge.py``, the ``model_only`` rule). A record that fails
is dropped.

Candidates (all other records pass through unchanged):

- the ``answer`` record of a ``tool_use`` row with ``lineage.question_kind`` ``model_only``
  (its ``plan`` record follows the verdict of the row);
- every record of kind ``background`` (the Stage B examples).

The judge reads the question (first user message) and the answer rendered as the harness
renders it (``No supported answer.`` then the ``Background`` list, then the gaps).

Budget and resume: the cap is a token count (default: the settings
``judge_filter_budget_usd`` and ``teacher_usd_per_m_tokens``).
Each verdict is appended to ``judged.jsonl`` with its token use, so a re-run skips the
records that have a verdict and counts the tokens of earlier runs against the cap. The step
stops cleanly at the cap (``BudgetExceeded`` from the teacher) and writes what it judged.
A record with no verdict (cap reached, call failed, unreadable reply) is not kept and not
dropped: it goes to ``unjudged.jsonl`` and a re-run judges it. ``--count`` judges nothing:
it counts the candidates and estimates the tokens and USD.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Callable, Iterable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import requests

from episteme.harness.qa import judge
from episteme.harness.qa.answer import render
from episteme.sft.render import prompt_digest
from episteme.sft.reuse import (
    file_sha256,
    final_answer,
    question_text,
    read_jsonl,
    write_jsonl,
)
from episteme.sft.teacher import BudgetExceeded, TeacherError

# Consecutive failed calls (no verdict) that stop the step.
MAX_CONSECUTIVE_FAILURES = 5
JUDGE_KIND = "model_only"


class JudgeFilterError(ValueError):
    """The input or the options are not usable."""


def token_cap(budget_usd: float, usd_per_m_tokens: float) -> int:
    if budget_usd <= 0 or usd_per_m_tokens <= 0:
        raise JudgeFilterError("the budget and the price must be positive")
    return int(budget_usd / usd_per_m_tokens * 1_000_000)


# -- candidates -------------------------------------------------------------------------
def candidate_id(rec: dict) -> str | None:
    """A stable id for a record the judge checks, else None."""
    lin = rec.get("lineage") or {}
    row = lin.get("row")
    if not isinstance(row, str):
        return None
    if rec.get("kind") == "background":
        return f"background/{row}"
    if (
        rec.get("kind") == "tool_use"
        and lin.get("step") == "answer"
        and lin.get("question_kind") == JUDGE_KIND
    ):
        return f"tool_use/{row}"
    return None


def rendered_answer(rec: dict) -> str | None:
    """The final answer of the record as the harness renders it, or None when the record
    has no readable ``final_result`` call."""
    final = final_answer(rec)
    if final is None:
        return None
    return render(
        SimpleNamespace(
            statements=list(final.get("statements") or []),
            background=[str(b) for b in final.get("background") or []],
            gaps=[str(g) for g in final.get("gaps") or []],
        )
    )


def collect(records: Iterable[dict]) -> tuple[list[dict], dict[str, dict]]:
    """``(records, candidates)``: the records without a repeated candidate id, and
    ``{id: {"question", "answer", "kind"}}`` in file order. A candidate id seen twice (the
    same row in two input files) keeps its first record; the repeat is left out."""
    out: list[dict] = []
    cands: dict[str, dict] = {}
    for rec in records:
        cid = candidate_id(rec)
        if cid is not None:
            if cid in cands:
                continue
            cands[cid] = {
                "kind": rec.get("kind"),
                "question": question_text(rec),
                "answer": rendered_answer(rec),
            }
        out.append(rec)
    return out, cands


def prompt_tokens(entry: dict, rendered: str) -> int:
    """The prompt of one judge call in tokens (characters / 4, rounded up, as
    ``Teacher.estimate`` counts)."""
    chars = sum(len(m["content"]) for m in judge._prompt(entry, rendered))
    return -(-chars // 4)


def count_candidates(records: Iterable[dict], *, max_tokens: int, usd_per_m_tokens: float) -> dict:
    """The number of calls and the token and USD estimate. No teacher call."""
    _, cands = collect(records)
    judged = [c for c in cands.values() if c["answer"] is not None]
    prompts = [
        prompt_tokens({"kind": JUDGE_KIND, "question": c["question"]}, c["answer"]) for c in judged
    ]
    low, high = sum(prompts), sum(prompts) + max_tokens * len(prompts)
    return {
        "candidates": len(cands),
        "unreadable": len(cands) - len(judged),
        "by_kind": dict(Counter(c["kind"] for c in cands.values())),
        "calls": len(judged),
        "prompt_tokens": low,
        "tokens_upper_bound": high,
        "usd_per_m_tokens": usd_per_m_tokens,
        "usd_prompt_only": round(low / 1e6 * usd_per_m_tokens, 3),
        "usd_upper_bound": round(high / 1e6 * usd_per_m_tokens, 3),
    }


def load_records(
    in_paths: Iterable[Path | str], background_paths: Iterable[Path | str]
) -> list[dict]:
    """The records of ``in_paths`` and the ``background`` records of ``background_paths``
    (round files hold ``tool_use`` rows that the reuse step may have dropped; they must not
    come back)."""
    records: list[dict] = []
    for p in in_paths:
        records.extend(read_jsonl(p))
    for p in background_paths:
        records.extend(r for r in read_jsonl(p) if r.get("kind") == "background")
    return records


# -- the step ---------------------------------------------------------------------------
def read_spend(path: Path) -> list[dict]:
    """The calls of earlier runs that gave no verdict (``id``, ``tokens``, ``reason``)."""
    return read_jsonl(path) if path.exists() else []


def tokens_used_before(out_dir: Path | str) -> int:
    """Tokens that earlier runs in ``out_dir`` spent: verdicts and calls with no verdict."""
    out = Path(out_dir)
    judged = read_judged(out / "judged.jsonl").values()
    return sum(int(r.get("tokens") or 0) for r in [*judged, *read_spend(out / "spend.jsonl")])


def read_judged(path: Path) -> dict[str, dict]:
    """The verdicts of earlier runs by id. A line without a boolean ``ok`` is ignored."""
    done: dict[str, dict] = {}
    if path.exists():
        for row in read_jsonl(path):
            if isinstance(row.get("id"), str) and isinstance(row.get("ok"), bool):
                done[row["id"]] = row
    return done


def judge_digest() -> str:
    """sha256 of the rules the judge sends for ``model_only``."""
    text = json.dumps(judge._prompt({"kind": JUDGE_KIND, "question": ""}, "")[0])
    return hashlib.sha256(text.encode()).hexdigest()


def run_judge_filter(
    in_paths: list[Path | str],
    out_dir: Path | str,
    settings: Any,
    teacher: Any,
    *,
    cap_tokens: int,
    background_paths: list[Path | str] | None = None,
    progress: Callable[[str], None] | None = None,
) -> dict:
    """Judge the candidates, write ``judged.jsonl`` (appended), ``records.jsonl``,
    ``dropped.jsonl``, ``unjudged.jsonl`` and ``manifest.json`` to ``out_dir``; return the
    manifest. ``teacher`` is any object with ``complete`` (a ``Teacher``); a ``used_tokens``
    attribute gives the tokens of each call."""
    background_paths = background_paths or []
    records, cands = collect(load_records(in_paths, background_paths))
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    judged_path = out / "judged.jsonl"
    done = read_judged(judged_path)
    spend_path = out / "spend.jsonl"
    earlier_tokens = tokens_used_before(out)
    todo = [i for i, c in cands.items() if i not in done and c["answer"] is not None]
    stopped = None
    failures = consecutive = this_run = 0
    this_tokens = 0
    if todo and earlier_tokens >= cap_tokens:
        stopped = "cap"
        todo = []
    with (
        judged_path.open("a", encoding="utf-8", newline="\n") as fh,
        spend_path.open("a", encoding="utf-8", newline="\n") as spend,
    ):

        def no_verdict(cid: str, used: int, why: str) -> bool:
            """Record a call with no verdict (its tokens count); True when to stop."""
            nonlocal failures, consecutive
            failures += 1
            consecutive += 1
            spend.write(json.dumps({"id": cid, "tokens": used, "reason": why}) + "\n")
            spend.flush()
            if progress:
                progress(f"judge-filter: {cid} has no verdict: {why}")
            return consecutive >= MAX_CONSECUTIVE_FAILURES

        for n, cid in enumerate(todo, start=1):
            before = getattr(teacher, "used_tokens", 0)
            try:
                verdict = judge.judge_answer(
                    {"kind": JUDGE_KIND, "question": cands[cid]["question"]},
                    cands[cid]["answer"],
                    teacher,
                    max_tokens=settings.judge_max_tokens,
                    temperature=settings.judge_temperature,
                )
            except BudgetExceeded:
                stopped = "cap"
                break
            except (TeacherError, requests.RequestException, OSError, ValueError) as exc:
                used = getattr(teacher, "used_tokens", 0) - before
                this_tokens += used
                if no_verdict(cid, used, type(exc).__name__):
                    stopped = "failures"
                    break
                continue
            used = getattr(teacher, "used_tokens", 0) - before
            this_tokens += used
            if verdict["ok"] is None:
                if no_verdict(cid, used, verdict["reason"]):
                    stopped = "failures"
                    break
                continue
            consecutive = 0
            this_run += 1
            row = {"id": cid, "ok": verdict["ok"], "reason": verdict["reason"], "tokens": used}
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            fh.flush()
            done[cid] = row
            if progress and (n % 100 == 0 or n == len(todo)):
                progress(f"judge-filter: {n}/{len(todo)} judged this run, {this_tokens} tokens")
    return _write_outputs(
        out, [*in_paths, *background_paths], records, cands, done, settings,
        cap_tokens=cap_tokens, earlier_tokens=earlier_tokens, this_tokens=this_tokens,
        this_run=this_run, failures=failures, stopped=stopped,
    )  # fmt: skip


def _write_outputs(
    out: Path,
    in_paths: list[Path | str],
    records: list[dict],
    cands: dict[str, dict],
    done: dict[str, dict],
    settings: Any,
    *,
    cap_tokens: int,
    earlier_tokens: int,
    this_tokens: int,
    this_run: int,
    failures: int,
    stopped: str | None,
) -> dict:
    # Drop and hold decisions by row, so the plan record follows its answer record.
    drop_rows: set[tuple[str, str]] = set()
    hold_rows: set[tuple[str, str]] = set()
    dropped: list[dict] = []
    unjudged: list[str] = []
    for cid, c in cands.items():
        kind = "tool_use" if cid.startswith("tool_use/") else "background"
        key = (kind, cid.split("/", 1)[1])
        if c["answer"] is None:
            drop_rows.add(key)
            dropped.append({"id": cid, "reason": "unreadable_record", "detail": ""})
        elif cid not in done:
            hold_rows.add(key)
            unjudged.append(cid)
        elif not done[cid]["ok"]:
            drop_rows.add(key)
            dropped.append({"id": cid, "reason": "judge_failed", "detail": done[cid]["reason"]})
    kept, held = [], []
    for rec in records:
        lin = rec.get("lineage") or {}
        key = (str(rec.get("kind")), str(lin.get("row")))
        if key in drop_rows:
            continue
        (held if key in hold_rows else kept).append(rec)
    write_jsonl(out / "records.jsonl", kept)
    write_jsonl(out / "unjudged.jsonl", held)
    write_jsonl(out / "dropped.jsonl", dropped)
    verdicts = [done[i] for i in cands if i in done]
    manifest = {
        "inputs": [{"path": str(p), "sha256": file_sha256(p)} for p in in_paths],
        "prompt_digest": prompt_digest(),
        "judge_digest": judge_digest(),
        "judge_max_tokens": settings.judge_max_tokens,
        "records_in": len(records),
        "records_kept": len(kept),
        "records_unjudged": len(held),
        "candidates": len(cands),
        "candidates_by_kind": dict(Counter(c["kind"] for c in cands.values())),
        "judged": len(verdicts),
        "judged_this_run": this_run,
        "passed": sum(1 for v in verdicts if v["ok"]),
        "failed": sum(1 for v in verdicts if not v["ok"]),
        "unreadable": sum(1 for c in cands.values() if c["answer"] is None),
        "unjudged": len(unjudged),
        "failed_calls_this_run": failures,
        "complete": not unjudged,
        "stopped": stopped,
        "cap_tokens": cap_tokens,
        "tokens_used_earlier": earlier_tokens,
        "tokens_used_this_run": this_tokens,
        "dropped_ids": [d["id"] for d in dropped],
    }
    (out / "manifest.json").write_text(
        json.dumps(manifest, indent=1, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return manifest
