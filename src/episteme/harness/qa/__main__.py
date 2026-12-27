"""Command line of the question-answering harness.

``python -m episteme.harness.qa ask "<question>"`` runs one question and prints the
answer and a short trace summary. The stored trace holds no question or answer text: only
an HMAC of the question and the tool and check records (spec 5.6), and no question log is
written. ``ask`` refuses (exit 2, one line) without ``EPISTEME_QA_HMAC_KEY`` (or with one
shorter than 32 characters), for an empty question, when the model server is not ready,
and when the database settings are incomplete.

``verify [--set PATH] [--out DIR] [--repeat] [--limit N] [--judge]`` runs the verification set
(spec 6) and keeps the full trace of each question under ``qa_trace_dir/<date>/``. It
writes ``results.json`` (rows, summary, gate) and ``sheet.md`` to ``--out`` after every
question (each file to ``<name>.tmp``, then renamed). ``--repeat`` runs the set a second
time and compares the tools and terms per question. Exit 0 only when the gate passes on a
complete run (no ``--limit``); exit 2 when the model server is not ready. A set of the r2
kinds (``both``, ``model_only``, ``db_only``, ``no_answer_model``, ``no_answer_db``) is
scored by ``score_question`` with the r2 fields; its gate is ``gate_r2`` (no invented
value, no error). ``--judge`` sends the answers of ``model_only`` and ``no_answer_model``
questions to the teacher (a paid call; without the flag no call is made and those rows
have no verdict). Exit 2 for ``--judge`` when the teacher settings are incomplete.

``verify --rejudge RESULTS --out DIR`` reads a finished ``results.json`` and the trace of each
row (no model call, no database), sends the final answer of each ``model_only`` and
``no_answer_model`` row to the judge again with the current rules (a paid call), recomputes
``invented`` from the final event of the trace (a row whose trace cannot be read keeps its
stored values) and the judged scores, and writes a new ``results.json`` to ``DIR``. The input
files stay as they are. Exit 2 without ``--out``, when ``DIR`` holds the input file, or when the
teacher settings are incomplete.

``build-facts [--set PATH] [--out PATH] [--max-facts N]`` fills the required facts of the
drug-fact questions from the database (read-only) and writes the set (default: in place).
Exit 1 when a drug-fact question gets no fact.

``tune-terms --set PATH`` searches the ``find_terms`` thresholds (``find_terms_min_score``,
``find_terms_min_margin``) on the ``tune: true`` entries that have ``find_text`` (and
``find_systems``); it picks the pair by ruling R15 (fewest wrong conclusive answers, then
most right), prints it with the top pairs and each entry's outcome, and
changes nothing (read-only database; the MedCPT encoder runs locally).

``compare [--rule r1|r2] --base DIR --tuned DIR [--base-mcq F...] [--tuned-mcq F...] --out
FILE`` applies the round keep rule (``r1``, the default: spec 7.3; ``r2``: round 2) to
the ``results.json`` of two ``verify --repeat`` runs and the benchmark JSONs of
``python -m episteme.train mcq``. It writes the decision to ``--out`` (JSON) and a Markdown
table next to it (``.md``). It needs no model or database; rule r2 reads its thresholds
from the settings (``r2_share_margin``, ``r2_min_better``). It refuses (exit 2, no
decision written) when the benchmark files of the two models differ in benchmark, ``n`` or
``limit``. Exit 0 when the tuned model is kept, 1 when it is not, 2 when an input cannot be
read or the benchmark files do not match.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, TextIO

import pydantic_ai

from episteme import config
from episteme.harness.qa.build_facts import DEFAULT_SET, MAX_FACTS, build_facts, dump_set, load_set
from episteme.harness.qa.compare import (
    keep_decision,
    keep_decision_r2,
    markdown,
    measures,
    measures_r2,
)
from episteme.harness.qa.judge import judge_answer
from episteme.harness.qa.model import ServerNotReady, build_model, check_server
from episteme.harness.qa.run import (
    HMAC_KEY_MIN_CHARS,
    RunResult,
    reader_tools_factory,
    run_question,
)
from episteme.harness.qa.score import (
    JUDGED_KINDS,
    R2_KINDS,
    count_invented,
    gate,
    gate_r2,
    judged_scores,
    r2_set_problems,
    score_question,
)
from episteme.harness.qa.tools import PublicReader
from episteme.sft.teacher import BudgetExceeded, Teacher, TeacherError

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
    for kind in ("limit", "over_context", "error"):
        for e in result.trace.events(kind):
            lines.append(f"{kind}: {e.get('reason') or e.get('type')}")
    lines.append(f"trace: {path}")
    return lines


def _ask(
    question: str,
    settings: Any,
    *,
    check: Callable[[Any], dict[str, Any] | None],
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
        server = check(settings)
    except ServerNotReady as exc:
        print(f"ask: {exc}", file=err)
        return _EXIT_REFUSED
    try:
        db = db_factory(settings)
    except config.ConfigError as exc:
        print(f"ask: {exc}", file=err)
        return _EXIT_REFUSED
    try:
        # No question log for translate_question: ask keeps no question text (R7).
        factory = reader_tools_factory(db, settings, today, None)
        result = run(
            question,
            settings=settings,
            model=model_factory(settings),
            tools_factory=factory,
            today=today,
            mode="ask",
            server=server,
        )
    finally:
        # A tool call that outlived the wall clock still holds the reader lock in its
        # worker thread: close() can wait until the database statement timeout ends it.
        db.close()
    # The folder date and the file stamp come from one UTC time.
    stamp = now().astimezone(UTC)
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


def _atomic_write(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def _summary_of(
    rows: list[dict[str, Any]], total: int, limited: bool, repeat: bool, done: bool
) -> dict[str, Any]:
    drug = [r["facts_carried"] for r in rows if r["kind"] == "drug_fact"]
    by_status: dict[str, int] = {}
    for r in rows:
        by_status[r["status"]] = by_status.get(r["status"], 0) + 1
    summary = {
        "total_questions": total,
        "completed": len(rows),
        "complete": not limited and len(rows) == total,
        "repeat": repeat,
        "finished": done,
        "by_status": by_status,
        "tools_terms_ok": sum(1 for r in rows if r["tools_ok"] and r["terms_ok"]),
        "gaps_honest": sum(1 for r in rows if r["gaps_honest"]),
        "invented": sum(r["invented"] for r in rows if not r.get("tune")),
        "unsupported_removed": sum(r["unsupported_removed"] for r in rows),
        "background_removed": sum(r.get("background_removed", 0) for r in rows),
        "facts_carried_mean": round(sum(drug) / len(drug), 4) if drug else None,
        "seconds": round(sum(r["seconds"] for r in rows), 1),
    }
    if any(r["kind"] in R2_KINDS for r in rows):
        for key in ("element_ok", "no_answer_ok", "model_only_ok"):
            counted = [r[key] for r in rows if not r.get("tune") and r.get(key) is not None]
            summary[key] = {"ok": sum(1 for v in counted if v), "of": len(counted)}
        summary["element_fallback"] = sum(
            1 for r in rows if not r.get("tune") and r.get("element_level") == "fallback"
        )
    return summary


def _sheet_entry(entry: dict[str, Any], row: dict[str, Any], result: RunResult) -> str:
    facts = row["facts_carried"]
    r2 = ""
    if row["kind"] in R2_KINDS:
        r2 = (
            f", element_ok {row['element_ok']}, no_answer_ok {row['no_answer_ok']}, "
            f"model_only_ok {row['model_only_ok']}, judge {row['judge']}"
        )
    lines = [
        f"## {row['id']} ({row['kind']}){' - repeat' if row['run'] == 2 else ''}",
        "",
        f"Question: {entry['question']}",
        f"Status: {row['status']}; {row['seconds']:.1f} s",
        f"Scores: tools_ok {row['tools_ok']}, terms_ok {row['terms_ok']}, "
        f"facts_carried {facts if facts is None else round(facts, 2)}, "
        f"invented {row['invented']}, unsupported_removed {row['unsupported_removed']}, "
        f"background_removed {row.get('background_removed', 0)}, "
        f"gaps_honest {row['gaps_honest']}{r2}",
        f"Tools: {', '.join(row['tools_used']) or 'none'}",
        f"Terms: {', '.join(row['terms_used']) or 'none'}",
        "",
    ]
    if result.final is not None:
        lines += ["```text", result.final.text, "```"]
    else:
        lines.append(f"No answer (status {result.status}).")
    lines += ["", f"Trace: {row['trace']}", ""]
    return "\n".join(lines)


def _judge_text(
    entry: dict[str, Any], text: str | None, teacher: Any, err: TextIO, settings: Any
) -> dict[str, Any] | None:
    """The judge result for the rendered answer ``text`` of a ``model_only`` or
    ``no_answer_model`` question, or None: no teacher, another kind, or a teacher failure
    (shown on ``err``; the row then has no verdict and ``compare --rule r2`` does not keep
    it: keep=False, exit 1). ``text`` None (a run with no answer) is not sent."""
    if teacher is None or entry.get("kind") not in JUDGED_KINDS:
        return None
    if text is None:
        return {"ok": False, "reason": "no answer"}
    try:
        return judge_answer(
            entry,
            text,
            teacher,
            max_tokens=settings.judge_max_tokens,
            temperature=settings.judge_temperature,
        )
    except (TeacherError, BudgetExceeded, OSError) as exc:
        print(f"verify: judge of {entry.get('id')} failed: {type(exc).__name__}", file=err)
        return None


def _judge(
    entry: dict[str, Any], result: RunResult, teacher: Any, err: TextIO, settings: Any
) -> dict[str, Any] | None:
    """``_judge_text`` for the final answer of ``result``."""
    text = result.final.text if result.final is not None else None
    return _judge_text(entry, text, teacher, err, settings)


def _rejudge_row(
    row: dict[str, Any], teacher: Any, err: TextIO, settings: Any
) -> tuple[dict[str, Any], bool]:
    """``row`` with the judge result, ``invented`` and the judged scores recomputed from its
    trace, and whether the trace was usable. A row whose trace cannot be read, or has no
    question event, is returned as it is, marked ``rejudge`` ``kept: trace unreadable``."""
    kind = row.get("kind")
    try:
        events = json.loads(Path(row["trace"]).read_text(encoding="utf-8"))["events"]
        question = next(e["text"] for e in events if e.get("kind") == "question")
    except (OSError, ValueError, KeyError, StopIteration, TypeError):
        return {**row, "rejudge": "kept: trace unreadable"}, False
    finals = [e for e in events if e.get("kind") == "final"]
    final = finals[-1] if finals else None
    new = dict(row)
    if final is not None:
        new["invented"] = count_invented(
            final.get("removed") or [],
            final.get("gaps_removed") or [],
            final.get("background_removed") or [],
            r2=kind in R2_KINDS,
        )
    new["rejudge"] = "recomputed" if final is not None else "kept: no final event"
    if kind in JUDGED_KINDS:
        entry = {"id": row.get("id"), "kind": kind, "question": question}
        new["judge"] = _judge_text(
            entry, final.get("text") if final is not None else None, teacher, err, settings
        )
        new.update(
            judged_scores(
                kind,
                has_final=final is not None,
                status=row.get("status"),
                called_tools=bool(row.get("tools_used")),
                invented=new["invented"],
                gaps_honest=bool(row.get("gaps_honest")),
                judge=new["judge"],
            )
        )
    return new, True


def _rejudge(
    args: argparse.Namespace,
    settings: Any,
    *,
    out: TextIO,
    err: TextIO,
    teacher_factory: Callable[[Any], Any],
) -> int:
    if not args.out:
        print("verify: --rejudge needs --out DIR", file=err)
        return _EXIT_REFUSED
    source = Path(args.rejudge)
    target = Path(args.out) / "results.json"
    if target.exists() and target.resolve() == source.resolve():
        print("verify: --out holds the input results file; use another directory", file=err)
        return _EXIT_REFUSED
    try:
        old = json.loads(source.read_text(encoding="utf-8"))
        old_rows = list(old["rows"])
        old_repeat = old.get("repeat_rows")
        old_summary = old.get("summary") or {}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"verify: cannot read the results {source}: {exc}", file=err)
        return _EXIT_REFUSED
    try:
        teacher = teacher_factory(settings)
    except TeacherError as exc:
        print(f"verify: --rejudge needs the teacher settings: {exc}", file=err)
        return _EXIT_REFUSED
    kept = 0

    def redo(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        nonlocal kept
        done = []
        for row in rows:
            new, usable = _rejudge_row(row, teacher, err, settings)
            kept += 0 if usable else 1
            done.append(new)
            print(f"rejudge: {new.get('id')} {new.get('rejudge')}", file=out)
        return done

    rows = redo(old_rows)
    repeat_rows = redo(old_repeat) if old_repeat else old_repeat
    r2_set = any(r.get("kind") in R2_KINDS for r in rows)
    repeat = bool(old_summary.get("repeat"))
    results = {
        "set": old.get("set"),
        "run_date": old.get("run_date"),
        "rejudged_from": str(source),
        "rows": rows,
        "repeat_rows": repeat_rows,
        "summary": _summary_of(
            rows,
            int(old_summary.get("total_questions", len(rows))),
            not old_summary.get("complete", True),
            repeat,
            bool(old_summary.get("finished", True)),
        ),
        "gate": (gate_r2 if r2_set else gate)(rows, repeat_rows if repeat else None),
    }
    Path(args.out).mkdir(parents=True, exist_ok=True)
    _atomic_write(target, json.dumps(results, indent=2, ensure_ascii=False, default=str) + "\n")
    g = results["gate"]
    print(f"rejudge: {kept} row(s) kept as stored (no readable trace)", file=out)
    print(f"rejudge: gate {g}; out={args.out}", file=out)
    return _EXIT_OK if g["pass"] and results["summary"]["complete"] else _EXIT_NOT_ANSWERED


def _verify(
    args: argparse.Namespace,
    settings: Any,
    *,
    check: Callable[[Any], dict[str, Any] | None],
    model_factory: Callable[[Any], Any],
    db_factory: Callable[[Any], Any],
    run: Callable[..., RunResult],
    today: date,
    now: Callable[[], datetime],
    out: TextIO,
    err: TextIO,
    teacher_factory: Callable[[Any], Any] = Teacher.from_settings,
) -> int:
    try:
        entries = load_set(args.set)
    except (OSError, ValueError) as exc:
        print(f"verify: cannot read the set {args.set}: {exc}", file=err)
        return _EXIT_REFUSED
    if not isinstance(entries, list) or not entries:
        print(f"verify: the set {args.set} has no questions", file=err)
        return _EXIT_REFUSED
    if args.limit is not None and args.limit < 1:
        print(f"verify: --limit must be 1 or more, not {args.limit}", file=err)
        return _EXIT_REFUSED
    problems = r2_set_problems(entries)
    if problems:
        print(f"verify: the set {args.set} has errors: {'; '.join(problems)}", file=err)
        return _EXIT_REFUSED
    teacher = None
    if args.judge:
        try:
            teacher = teacher_factory(settings)
        except TeacherError as exc:
            print(f"verify: --judge needs the teacher settings: {exc}", file=err)
            return _EXIT_REFUSED
    try:
        server = check(settings)
    except ServerNotReady as exc:
        print(f"verify: {exc}", file=err)
        return _EXIT_REFUSED
    r2_set = any(e.get("kind") in R2_KINDS for e in entries)
    start = now().astimezone(UTC)
    out_dir = (
        Path(args.out)
        if args.out
        else Path(settings.data_root) / "_harness" / "verify" / f"{start:%Y-%m-%dT%H%M%S}"
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        db = db_factory(settings)
    except config.ConfigError as exc:
        print(f"verify: {exc}", file=err)
        return _EXIT_REFUSED
    selected = entries[: args.limit] if args.limit is not None else entries
    limited = args.limit is not None
    runs: list[list[dict[str, Any]]] = [[], []]
    sheet = ["# QA verification sheet", "", f"Set: {args.set}", f"Run date: {today}", ""]

    def write(done: bool) -> dict[str, Any]:
        rows, repeat_rows = runs
        results = {
            "set": str(args.set),
            "run_date": today.isoformat(),
            "rows": rows,
            "repeat_rows": repeat_rows if args.repeat else None,
            "summary": _summary_of(rows, len(entries), limited, args.repeat, done),
            "gate": (gate_r2 if r2_set else gate)(rows, repeat_rows if args.repeat else None),
        }
        _atomic_write(out_dir / "sheet.md", "\n".join(sheet))
        _atomic_write(
            out_dir / "results.json",
            json.dumps(results, indent=2, ensure_ascii=False, default=str) + "\n",
        )
        return results

    try:
        write(False)
        factory = reader_tools_factory(db, settings, today, out_dir / "_question_log")
        for n in range(2 if args.repeat else 1):
            for entry in selected:
                # A new model per question: run_question runs its own event loop, and the
                # HTTP client of the model is bound to the loop it first runs in.
                result = run(
                    entry["question"],
                    settings=settings,
                    model=model_factory(settings),
                    tools_factory=factory,
                    today=today,
                    mode="verify",
                    server=server,
                )
                stamp = now().astimezone(UTC)
                suffix = "-r2" if n == 1 else ""
                name = f"verify-{entry['id']}{suffix}-{stamp:%H%M%S}-{uuid.uuid4().hex[:8]}.json"
                path = Path(settings.qa_trace_dir) / f"{stamp:%Y-%m-%d}" / name
                result.trace.write(path)
                row = {
                    **score_question(entry, result, _judge(entry, result, teacher, err, settings)),
                    "run": n + 1,
                    "trace": str(path),
                }
                runs[n].append(row)
                sheet.append(_sheet_entry(entry, row, result))
                write(False)
                print(f"verify: {row['id']} {row['status']} {row['seconds']:.1f} s", file=out)
    finally:
        db.close()
    results = write(True)
    g = results["gate"]
    print(f"verify: gate {g}; out={out_dir}", file=out)
    return _EXIT_OK if g["pass"] and results["summary"]["complete"] else _EXIT_NOT_ANSWERED


def _build_facts(
    args: argparse.Namespace,
    settings: Any,
    *,
    db_factory: Callable[[Any], Any],
    today: date,
    out: TextIO,
    err: TextIO,
) -> int:
    try:
        entries = load_set(args.set)
    except (OSError, ValueError) as exc:
        print(f"build-facts: cannot read the set {args.set}: {exc}", file=err)
        return _EXIT_REFUSED
    try:
        db = db_factory(settings)
    except config.ConfigError as exc:
        print(f"build-facts: {exc}", file=err)
        return _EXIT_REFUSED
    try:
        built = build_facts(
            entries, PublicReader(db), today, settings=settings, max_facts=args.max_facts
        )
    finally:
        db.close()
    target = Path(args.out or args.set)
    target.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(target, dump_set(built))
    empty = 0
    for e in built:
        if e.get("kind") == "drug_fact":
            n = len(e["required_facts"])
            empty += n == 0
            print(f"{e['id']}: {n} facts ({e['substance']})", file=out)
    print(f"build-facts: facts as of {today}; wrote {target}", file=out)
    if empty:
        print(f"build-facts: {empty} drug-fact questions have no fact", file=out)
    return _EXIT_NOT_ANSWERED if empty else _EXIT_OK


def _tune_terms(
    args: argparse.Namespace,
    settings: Any,
    *,
    db_factory: Callable[[Any], Any],
    out: TextIO,
    err: TextIO,
) -> int:
    from episteme.harness.qa.tune_terms import run as run_tune
    from episteme.reference.question_mcp import QuestionService

    try:
        db = db_factory(settings)
    except config.ConfigError as exc:
        print(f"tune-terms: {exc}", file=err)
        return _EXIT_REFUSED
    try:
        service = QuestionService(db, None, settings=lambda: settings)
        return run_tune(args.set, service, out=out, err=err)
    except (OSError, ValueError) as exc:
        print(f"tune-terms: {exc}", file=err)
        return _EXIT_REFUSED
    finally:
        db.close()


def _read_json(path: Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _mcq_results(files: list[str]) -> dict[str, dict[str, Any]]:
    """Benchmark name -> ``{"points", "n", "limit"}``; one file per benchmark."""
    results: dict[str, dict[str, Any]] = {}
    for f in files:
        data = _read_json(Path(f))
        name = data["benchmark"]
        if name in results:
            raise ValueError(f"benchmark {name} given twice")
        results[name] = {
            "points": float(data["accuracy_percent"]),
            "n": data["n"],
            "limit": data["limit"],
        }
    return results


def _mcq_mismatch(base: dict[str, dict[str, Any]], tuned: dict[str, dict[str, Any]]) -> list[str]:
    """Why the two models' benchmark results cannot be compared: a benchmark of one model
    only, or a different ``n`` or ``limit``."""
    problems = [
        f"benchmark {b} has a result for the base only" for b in sorted(set(base) - set(tuned))
    ]
    problems += [
        f"benchmark {b} has a result for the tuned only" for b in sorted(set(tuned) - set(base))
    ]
    for name in sorted(set(base) & set(tuned)):
        for key in ("n", "limit"):
            if base[name][key] != tuned[name][key]:
                problems.append(
                    f"benchmark {name}: {key} differs (base {base[name][key]}, "
                    f"tuned {tuned[name][key]})"
                )
    return problems


def _compare(args: argparse.Namespace, *, out: TextIO, err: TextIO, settings: Any = None) -> int:
    if Path(args.out).suffix.lower() == ".md":
        print("compare: --out is the JSON file; the .md is written next to it", file=err)
        return _EXIT_REFUSED
    try:
        measure = measures_r2 if args.rule == "r2" else measures
        base = measure(_read_json(Path(args.base) / "results.json"))
        tuned = measure(_read_json(Path(args.tuned) / "results.json"))
        base_results = _mcq_results(args.base_mcq)
        tuned_results = _mcq_results(args.tuned_mcq)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"compare: cannot read the inputs: {exc}", file=err)
        return _EXIT_REFUSED
    mismatch = _mcq_mismatch(base_results, tuned_results)
    if mismatch:
        print("compare: the benchmark results of the two models do not match:", file=err)
        for problem in mismatch:
            print(f"  {problem}", file=err)
        return _EXIT_REFUSED
    base_mcq = {b: r["points"] for b, r in base_results.items()}
    tuned_mcq = {b: r["points"] for b, r in tuned_results.items()}
    if args.rule == "r2":
        st = settings if settings is not None else config.get_settings()
        decision = keep_decision_r2(
            base,
            tuned,
            base_mcq,
            tuned_mcq,
            margin=st.r2_share_margin,
            min_better=st.r2_min_better,
        )
    else:
        decision = keep_decision(base, tuned, base_mcq, tuned_mcq)
    report = {
        **decision,
        "base": {"dir": str(args.base), "measures": base},
        "tuned": {"dir": str(args.tuned), "measures": tuned},
        "mcq": {"base": base_mcq, "tuned": tuned_mcq},
    }
    target = Path(args.out)
    target.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(target, json.dumps(report, indent=2) + "\n")
    _atomic_write(target.with_suffix(".md"), markdown(decision, str(args.base), str(args.tuned)))
    print(f"compare: keep: {'yes' if decision['keep'] else 'no'}; out={target}", file=out)
    for reason in decision["reasons"]:
        print(f"  {reason}", file=out)
    return _EXIT_OK if decision["keep"] else _EXIT_NOT_ANSWERED


def main(
    argv: list[str] | None = None,
    *,
    settings: Any = None,
    check: Callable[[Any], dict[str, Any] | None] = check_server,
    model_factory: Callable[[Any], Any] = build_model,
    db_factory: Callable[[Any], Any] = _default_db,
    run: Callable[..., RunResult] = run_question,
    today: date | None = None,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    out: TextIO | None = None,
    err: TextIO | None = None,
    teacher_factory: Callable[[Any], Any] = Teacher.from_settings,
) -> int:
    parser = argparse.ArgumentParser(prog="python -m episteme.harness.qa")
    sub = parser.add_subparsers(dest="command", required=True)
    ask = sub.add_parser("ask", help="answer one question; the stored trace has no text")
    ask.add_argument("question")
    verify = sub.add_parser("verify", help="run the verification set; full traces")
    verify.add_argument("--set", default=str(DEFAULT_SET))
    verify.add_argument("--out", default=None)
    verify.add_argument("--repeat", action="store_true", help="run the set twice")
    verify.add_argument("--limit", type=int, default=None)
    verify.add_argument(
        "--judge", action="store_true", help="judge model_only and no_answer_model (paid calls)"
    )
    verify.add_argument(
        "--rejudge",
        metavar="RESULTS",
        default=None,
        help="judge the rows of a results.json again from their traces; needs --out; "
        "no model, no database (paid judge calls); --set, --repeat, --limit and --judge "
        "are ignored with --rejudge",
    )
    facts = sub.add_parser("build-facts", help="freeze the required facts (read-only)")
    facts.add_argument("--set", default=str(DEFAULT_SET))
    facts.add_argument("--out", default=None, help="default: write the set in place")
    facts.add_argument("--max-facts", type=int, default=MAX_FACTS)
    tune = sub.add_parser("tune-terms", help="tune the find_terms thresholds (read-only)")
    tune.add_argument("--set", required=True)
    cmp = sub.add_parser("compare", help="round keep decision: tuned against base")
    cmp.add_argument("--rule", choices=("r1", "r2"), default="r1", help="keep rule")
    cmp.add_argument("--base", required=True, help="verify --repeat output dir of the base")
    cmp.add_argument("--tuned", required=True, help="verify --repeat output dir of the tuned")
    cmp.add_argument("--base-mcq", nargs="*", default=[], help="mcq JSONs of the base")
    cmp.add_argument("--tuned-mcq", nargs="*", default=[], help="mcq JSONs of the tuned")
    cmp.add_argument("--out", required=True, help="decision JSON; the .md goes next to it")
    args = parser.parse_args(argv)
    pydantic_ai.BANNER_ENABLED = False  # the output of this command is the answer
    out = out or sys.stdout
    err = err or sys.stderr
    if args.command == "compare":
        return _compare(args, out=out, err=err, settings=settings)
    resolved = settings if settings is not None else config.get_settings()
    run_date = today or date.today()
    if args.command == "build-facts":
        return _build_facts(args, resolved, db_factory=db_factory, today=run_date, out=out, err=err)
    if args.command == "tune-terms":
        return _tune_terms(args, resolved, db_factory=db_factory, out=out, err=err)
    if args.command == "verify" and args.rejudge:
        return _rejudge(args, resolved, out=out, err=err, teacher_factory=teacher_factory)
    if args.command == "verify":
        return _verify(
            args,
            resolved,
            check=check,
            model_factory=model_factory,
            db_factory=db_factory,
            run=run,
            today=run_date,
            now=now,
            out=out,
            err=err,
            teacher_factory=teacher_factory,
        )
    if not args.question.strip():
        print("ask: the question is empty", file=err)
        return _EXIT_REFUSED
    return _ask(
        args.question,
        resolved,
        check=check,
        model_factory=model_factory,
        db_factory=db_factory,
        run=run,
        today=run_date,
        now=now,
        out=out,
        err=err,
    )


if __name__ == "__main__":
    raise SystemExit(main())
