"""Our model with lookups on an MCQ sample (spec section 11).

``draw_sample`` draws the item ids once per benchmark and stores them in
``ROOT/lookup-sample/<benchmark>.json``; a rerun uses the stored ids and refuses another
size, seed or data file. ``run_mcq_lookups`` asks each item in two steps:

1. The harness runs ``format_prompt(item)`` as one question in ``verify`` mode (plan, tool
   calls on the reader database, ``finalize``). The trace goes to
   ``ROOT/ours-r3-lookups/traces/<benchmark>/<safe id>.json``.
2. One chat call (no tools) with ``format_prompt(item)``, a blank line,
   ``Findings from the database lookups:`` and the final answer text of step 1 (or
   ``The lookups found nothing.``). ``parse_choice`` reads the answer.

The rows go to ``ROOT/ours-r3-lookups/mcq/<benchmark>.json`` with the fields of
``run_mcq_letter`` and ``prompt`` (the step 2 user message, which ``retry_cut_mcq`` sends
again), ``findings``, ``harness_status``, ``tool_calls``, ``tool_errors``,
``harness_seconds`` and ``trace``. A tool exception does not end the harness run: it becomes
a ``tool error:`` note of that call (harness ruling R6). ``tool_errors`` counts these calls, and
a row whose tool calls all errored counts as a harness failure (``harness_failed``).
For PubMedQA (``OWN_ARTICLE_BENCHMARKS``: the item ids are PMIDs) the tools of each item
leave out the item's own article (``QATools.exclude_pmids = {item.id}``); ``excluded_own``
counts the results left out (``excluded: own article`` notes). Other benchmarks exclude
nothing.
The harness parts (``check``, ``model_factory``, ``db_factory``, ``run``) are injected.
"""

from __future__ import annotations

import hashlib
import json
import random
import re
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

from episteme.compare.client import BudgetStop, Client, stop_reason
from episteme.compare.mcq import _error_row, _load_own, _summary, _write, parse_choice
from episteme.train.mcq import MCQItem, format_prompt

LOOKUPS = "ours-r3-lookups"
FINDINGS_HEADER = "\n\nFindings from the database lookups:\n"
NOTHING_FOUND = "The lookups found nothing."
_FINDING_STATUSES = frozenset({"answered", "no_supported_answer"})
_TOOL_ERROR = "tool error:"  # the gap prefix of a tool exception (harness tools.py, R6)
EXCLUDED_NOTE = "excluded: own article"  # same text as episteme.harness.qa.tools.EXCLUDED_NOTE
# Benchmarks whose item id is the PMID of the source article.
OWN_ARTICLE_BENCHMARKS = ("pubmedqa",)
_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def draw_sample(
    benchmark: str, items: list[MCQItem], data_path: Path, root: Path, *, size: int, seed: int
) -> list[MCQItem]:
    """The sample items, in the order of ``items``. The first call draws
    ``random.Random(seed).sample(sorted ids, min(size, len(items)))`` and stores it; a later
    call uses the stored ids. ValueError (naming the sample file) when the stored file has
    another benchmark, size, seed or data file sha256, or names an id not in ``items``."""
    path = Path(root) / "lookup-sample" / f"{benchmark}.json"
    sha = _sha256(data_path)
    if path.exists():
        stored = json.loads(path.read_text(encoding="utf-8"))
        want = {"benchmark": benchmark, "size": size, "seed": seed, "data_sha256": sha}
        diff = [k for k, v in want.items() if stored.get(k) != v]
        if diff:
            raise ValueError(
                f"{path} does not match this run ({', '.join(diff)} differ); "
                "keep the old settings and data, or move the file away"
            )
        ids = set(stored["ids"])
        missing = ids - {i.id for i in items}
        if missing:
            raise ValueError(f"{path} names {len(missing)} ids not in the loaded items")
    else:
        ids = set(random.Random(seed).sample(sorted(i.id for i in items), min(size, len(items))))
        payload = {
            "benchmark": benchmark,
            "seed": seed,
            "size": size,
            "data_sha256": sha,
            "ids": [i.id for i in items if i.id in ids],
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    return [i for i in items if i.id in ids]


def _trace_name(item_id: str) -> str:
    """A file name safe on every system and unique per id (a short hash of the id)."""
    safe = _UNSAFE.sub("_", item_id).strip("._")[:80] or "item"
    return f"{safe}-{hashlib.sha256(item_id.encode('utf-8')).hexdigest()[:10]}.json"


def _is_tool_error(note: Any) -> bool:
    """A ``tool error:`` note: plain text (``verify`` mode) or redacted ``{label, hmac}``."""
    if isinstance(note, dict):
        return note.get("label") == _TOOL_ERROR
    return isinstance(note, str) and _TOOL_ERROR in note


def count_tool_errors(events: list[dict[str, Any]]) -> int:
    """The ``tool_call`` events with at least one ``tool error:`` note."""
    return sum(any(_is_tool_error(n) for n in e.get("notes") or []) for e in events)


def count_excluded(events: list[dict[str, Any]]) -> int:
    """The ``excluded: own article`` notes of the ``tool_call`` events."""
    return sum(n == EXCLUDED_NOTE for e in events for n in e.get("notes") or [])


def all_tool_calls_failed(row: dict[str, Any]) -> bool:
    """True when the row made tool calls and every one errored."""
    calls = int(row.get("tool_calls") or 0)
    return calls > 0 and int(row.get("tool_errors") or 0) >= calls


def harness_failed(row: dict[str, Any]) -> bool:
    """True when step 1 gave no lookups: ``harness_status`` ``"error"``, or tool calls were
    made and every one errored. Such a row counts toward the harness-error stop, and a
    rerun asks it again. A row with no step 1 fields is False."""
    if "harness_status" not in row:
        return False
    return row["harness_status"] == "error" or all_tool_calls_failed(row)


def _findings(result: Any) -> str:
    final = getattr(result, "final", None)
    text = getattr(final, "text", None) if final is not None else None
    if result.status in _FINDING_STATUSES and isinstance(text, str) and text.strip():
        return text
    return NOTHING_FOUND


def run_mcq_lookups(
    benchmark: str,
    items: list[MCQItem],
    client: Client,
    root: Path,
    *,
    settings: Any,
    check: Callable[[Any], Any],
    model_factory: Callable[[Any], Any],
    db_factory: Callable[[Any], Any],
    run: Callable[..., Any],
    today: date,
    max_tokens: int,
    max_consecutive_errors: int = 5,
) -> dict:
    """Ask every item not yet ok in two steps (module doc) and return the file payload.
    Resume, stops and the file follow ``run_mcq_letter``: ok rows are kept, missing and error
    rows (and ok rows that ``harness_failed``) are asked again; a file of another
    contestant or model is refused (ValueError);
    ``BudgetStop`` gives ``stopped: "budget"``, ``stop_reason`` gives ``"errors"`` or
    ``"auth"``, and ``max_consecutive_errors`` rows in a row that ``harness_failed`` give
    ``"errors"`` (the rows stay scored). Any exception of step 1 or step 2
    gives an error row; a step 2 error row keeps the step 1 fields (``trace`` among them).
    ``check`` raises (``ServerNotReady``) and ``db_factory`` raises (``ConfigError``) before
    any row is asked; the database is closed in ``finally``."""
    root = Path(root)
    out = root / LOOKUPS / "mcq"
    traces = root / LOOKUPS / "traces" / benchmark
    path = out / f"{benchmark}.json"
    model_name = client.contestant.model
    rows: dict[str, dict] = {}
    old_ok: list[dict] = []
    if path.exists():
        old = _load_own(path, LOOKUPS, model_name)
        # An ok row whose harness failed had no lookups: ask it again.
        old_ok = [
            r for r in old.get("rows", []) if r.get("status") == "ok" and not harness_failed(r)
        ]
        rows = {r["id"]: r for r in old_ok}
    current = {i.id for i in items}
    extra = [r for r in old_ok if r["id"] not in current]
    stopped: str | None = None

    def snapshot() -> dict:
        return _summary(benchmark, LOOKUPS, model_name, items, rows, extra, stopped)

    server = check(settings)
    db = db_factory(settings)
    errors_in_row = 0
    harness_errors_in_row = 0
    try:
        from episteme.harness.qa.run import reader_tools_factory

        # One factory (one QuestionService: the re-rank model loads once) for the run.
        base = reader_tools_factory(db, settings, today, root / LOOKUPS / "_question_log")
        own_article = benchmark in OWN_ARTICLE_BENCHMARKS
        for item in items:
            if item.id in rows:
                continue
            question = format_prompt(item)
            exclude = frozenset({item.id}) if own_article else frozenset()

            def tools(store: Any, _exclude: frozenset[str] = exclude) -> Any:
                t = base(store)
                t.exclude_pmids = _exclude
                return t

            step1: dict[str, Any] = {}
            try:
                # A new model per question: run_question runs its own event loop.
                result = run(
                    question,
                    settings=settings,
                    model=model_factory(settings),
                    tools_factory=tools,
                    today=today,
                    mode="verify",
                    server=server,
                )
                trace = result.trace.write(traces / _trace_name(item.id))
                calls = result.trace.events("tool_call")
                findings = _findings(result)
                prompt = question + FINDINGS_HEADER + findings
                step1 = {
                    "prompt": prompt,
                    "findings": findings,
                    "harness_status": result.status,
                    "tool_calls": len(calls),
                    "tool_errors": count_tool_errors(calls),
                    "excluded_own": count_excluded(calls),
                    "harness_seconds": result.seconds,
                    "trace": str(trace),
                }
                messages = [{"role": "user", "content": prompt}]
                reply = client.chat(messages, max_tokens=max_tokens, item_id=item.id)
            except BudgetStop:
                stopped = "budget"
                break
            except Exception as exc:
                # A step 2 error keeps what step 1 found (and its trace path).
                rows[item.id] = {**_error_row(item, exc), **step1}
                errors_in_row += 1
                stopped = stop_reason(exc, errors_in_row, max_consecutive_errors)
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
                    **step1,
                }
            # A harness that fails on every question (or a database whose every tool call
            # errors) gives scored rows with no lookups: stop after ``max_consecutive_errors``
            # such rows in a row. ``limit`` and ``over_context`` are outcomes of one question
            # and reset the count.
            if "harness_status" in step1:
                harness_errors_in_row = harness_errors_in_row + 1 if harness_failed(step1) else 0
                if not stopped and harness_errors_in_row >= max_consecutive_errors:
                    stopped = "errors"
            _write(out, benchmark, snapshot())  # one item takes minutes: write each row
            if stopped:
                break
    finally:
        try:
            db.close()
        finally:
            final = snapshot()
            _write(out, benchmark, final)
    return final
