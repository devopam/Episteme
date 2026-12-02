"""Command line of the question-answering harness.

``python -m episteme.harness.qa ask "<question>"`` runs one question and prints the
answer and a short trace summary. The stored trace holds no question or answer text: only
an HMAC of the question and the tool and check records (spec 5.6). ``ask`` refuses (exit
2, one line) without ``EPISTEME_QA_HMAC_KEY`` and when the model server is not ready.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
import uuid
from collections.abc import Callable
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, TextIO

import pydantic_ai

from episteme import config
from episteme.harness.qa.model import ServerNotReady, build_model, check_server
from episteme.harness.qa.run import (
    HMAC_KEY_MIN_CHARS,
    RunResult,
    reader_tools_factory,
    run_question,
)

_EXIT_OK = 0
_EXIT_NOT_ANSWERED = 1
_EXIT_REFUSED = 2


def _default_db(settings: Any) -> Any:
    from episteme.reference.question_mcp import ReaderDB, reader_conninfo

    return ReaderDB(reader_conninfo(settings), settings.passage_statement_timeout_s)


def _summary(result: RunResult, path: Path) -> list[str]:
    calls = result.trace.events("tool_call")
    status = result.trace.events("status")[-1]
    lines = [
        f"status: {result.status}; {result.seconds:.1f} s; "
        f"{status['requests']} model requests; {len(calls)} tool calls",
    ]
    lines += [f"  {c['tool']} ({c['tool_ms']:.0f} ms, {len(c['notes'])} notes)" for c in calls]
    if result.final is not None and result.final.removed:
        lines.append(f"removed statements: {len(result.final.removed)}")
    for kind in ("limit", "error"):
        for e in result.trace.events(kind):
            lines.append(f"{kind}: {e.get('reason') or e.get('type')}")
    lines.append(f"trace: {path}")
    return lines


def _ask(
    question: str,
    settings: Any,
    *,
    check: Callable[[Any], None],
    model_factory: Callable[[Any], Any],
    db_factory: Callable[[Any], Any],
    run: Callable[..., RunResult],
    today: date,
    now: Callable[[], datetime],
    out: TextIO,
    err: TextIO,
) -> int:
    if not settings.qa_hmac_key:
        print(
            "ask: EPISTEME_QA_HMAC_KEY is not set; ask stores only a keyed hash of the question",
            file=err,
        )
        return _EXIT_REFUSED
    if len(settings.qa_hmac_key) < HMAC_KEY_MIN_CHARS:
        print(
            f"ask: EPISTEME_QA_HMAC_KEY is shorter than {HMAC_KEY_MIN_CHARS} characters",
            file=err,
        )
        return _EXIT_REFUSED
    try:
        check(settings)
    except ServerNotReady as exc:
        print(f"ask: {exc}", file=err)
        return _EXIT_REFUSED
    try:
        db = db_factory(settings)
    except config.ConfigError as exc:
        print(f"ask: {exc}", file=err)
        return _EXIT_REFUSED
    try:
        # The question log of translate_question goes to a folder that is deleted after
        # the run: ask keeps no question text (controller ruling R7).
        with tempfile.TemporaryDirectory(prefix="episteme-qa-ask-") as log_dir:
            factory = reader_tools_factory(db, settings, today, Path(log_dir))
            result = run(
                question,
                settings=settings,
                model=model_factory(settings),
                tools_factory=factory,
                today=today,
                mode="ask",
            )
    finally:
        db.close()
    # The folder date and the file stamp come from one UTC time.
    stamp = now().astimezone(timezone.utc)
    name = f"ask-{stamp:%H%M%S}-{uuid.uuid4().hex[:8]}.json"
    path = Path(settings.qa_trace_dir) / f"{stamp:%Y-%m-%d}" / name
    result.trace.write(path)
    if result.final is not None:
        print(result.final.text, file=out)
    else:
        print(f"No answer: the run ended with status {result.status}.", file=out)
    print("", file=out)
    print("\n".join(_summary(result, path)), file=out)
    return _EXIT_OK if result.status in ("answered", "no_supported_answer") else _EXIT_NOT_ANSWERED


def main(
    argv: list[str] | None = None,
    *,
    settings: Any = None,
    check: Callable[[Any], None] = check_server,
    model_factory: Callable[[Any], Any] = build_model,
    db_factory: Callable[[Any], Any] = _default_db,
    run: Callable[..., RunResult] = run_question,
    today: date | None = None,
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    parser = argparse.ArgumentParser(prog="python -m episteme.harness.qa")
    sub = parser.add_subparsers(dest="command", required=True)
    ask = sub.add_parser("ask", help="answer one question; the stored trace has no text")
    ask.add_argument("question")
    args = parser.parse_args(argv)
    pydantic_ai.BANNER_ENABLED = False  # the output of this command is the answer
    out = out or sys.stdout
    err = err or sys.stderr
    if not args.question.strip():
        print("ask: the question is empty", file=err)
        return _EXIT_REFUSED
    return _ask(
        args.question,
        settings if settings is not None else config.get_settings(),
        check=check,
        model_factory=model_factory,
        db_factory=db_factory,
        run=run,
        today=today or date.today(),
        now=now,
        out=out,
        err=err,
    )


if __name__ == "__main__":
    raise SystemExit(main())
