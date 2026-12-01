"""Passage search acceptance: the acceptance questions through the real passage search.

For each question of ``tests/reference/data/question_terms_acceptance.json`` the ``expected``
descriptor UIs are taken as the confirmed terms. The runner calls the service seam
``QuestionService._search_passages_for`` (the path ``search_passages`` uses, without a
confirmation) with the question text as the re-rank text, twice.

Outputs in ``--out``:

- ``sheet.md``: question, terms, top 3 articles with their top passage and section path
  (for the owner's spot-check).
- ``results.json``: per question ``sql_ms`` and ``rerank_ms`` (from the service stats),
  ``total_ms`` (wall time of the first call), counts, ``reranked``, ``status``, ``repeat_ok``.

``repeat_ok`` is true when both runs give the same articles and provenance.
A call that the reader cancels (statement timeout) is recorded as ``cancelled`` and the run
goes on. ``results.json`` also has ``cancelled``, ``not_run``, ``latency_ms`` and ``gate``.
Both files are written again after every question.
The exit code is 0 only when the gate passes and no question failed the repeat check.
Needs the reader database and the local cross-encoder cache (run on the local machine).

Usage::

    python -m episteme.bench.passage_acceptance --out <dir> [--limit N]
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import sys
import time
from pathlib import Path
from typing import Any

from episteme import config

DEFAULT_ACCEPTANCE = (
    Path(__file__).resolve().parents[3] / "tests/reference/data/question_terms_acceptance.json"
)
TOP_ARTICLES = 3


def _cancel_error() -> type[BaseException] | None:
    """The psycopg cancel error, or None when psycopg is not installed (lazy import)."""
    try:
        from psycopg.errors import QueryCanceled
    except ImportError:
        return None
    return QueryCanceled


def _call(service: Any, question: dict[str, Any]) -> tuple[dict[str, Any], float]:
    t0 = time.perf_counter()
    try:
        result = service._search_passages_for(
            list(question["expected"]), question["question"], False, None
        )
    except Exception as exc:
        cancel = _cancel_error()
        if cancel is None or not isinstance(exc, cancel):
            raise
        message = str(exc).strip()
        result = {
            "status": "cancelled",
            "error": message.splitlines()[0] if message else type(exc).__name__,
            "articles": None,
            "provenance": None,
            "stats": {},
        }
    return result, round((time.perf_counter() - t0) * 1000, 1)


def _percentile(sorted_values: list[float], p: int) -> float | None:
    """Nearest-rank percentile; None for an empty list."""
    if not sorted_values:
        return None
    rank = max(1, math.ceil(p / 100 * len(sorted_values)))
    return sorted_values[rank - 1]


def _latency(rows: list[dict[str, Any]]) -> dict[str, Any]:
    values = sorted(r["total_ms"] for r in rows if r["status"] != "cancelled")
    return {
        "n": len(values),
        "p50": _percentile(values, 50),
        "p90": _percentile(values, 90),
        "max": values[-1] if values else None,
    }


def _summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    cancelled = sum(1 for r in rows if r["status"] == "cancelled")
    not_run = sum(1 for r in rows if r["status"] == "not_run")
    latency = _latency(rows)
    any_cancelled = cancelled > 0 or any(r.get("repeat_status") == "cancelled" for r in rows)
    gate = {
        "no_not_run_or_cancelled": not_run == 0 and cancelled == 0,
        "all_repeat_ok": all(r["repeat_ok"] for r in rows),
        "p90_under_15000": latency["p90"] is not None and latency["p90"] < 15000,
        "max_under_30000": (not any_cancelled and latency["max"] is not None)
        and latency["max"] < 30000,
    }
    gate["pass"] = all(gate.values())
    return {
        "questions": rows,
        "repeat_failures": sum(1 for r in rows if not r["repeat_ok"]),
        "not_reranked": sum(
            1 for r in rows if (r["counts"] or {}).get("candidates") and r["reranked"] is False
        ),
        "cancelled": cancelled,
        "not_run": not_run,
        "latency_ms": latency,
        "gate": gate,
    }


def _write(out_dir: Path, summary: dict[str, Any], sheet: list[str]) -> None:
    (out_dir / "sheet.md").write_text("\n".join(sheet), encoding="utf-8")
    (out_dir / "results.json").write_text(
        json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8"
    )


def _article_line(art: dict[str, Any]) -> str:
    journal = ", ".join(str(art[k]) for k in ("journal", "year") if art.get(k))
    parts = [
        f"PMID {art['pmid']}" if art.get("pmid") else "",
        str(art.get("pmcid") or ""),
        journal,
        str(art.get("license") or ""),
    ]
    return " | ".join(p for p in parts if p)


def _sheet_entry(q: dict[str, Any], result: dict[str, Any]) -> str:
    names = q.get("expected_names") or []
    terms = ", ".join(
        f"{ui} {names[i]}" if i < len(names) else ui for i, ui in enumerate(q["expected"])
    )
    status = f"Status: {result.get('status')}"
    if result.get("status") == "cancelled":
        status += f" ({result.get('error')})"
    lines = [f"## {q['question']}", "", f"Terms: {terms}", status, ""]
    articles = result.get("articles") or []
    if not articles:
        lines.append("No articles.")
    for rank, art in enumerate(articles[:TOP_ARTICLES], 1):
        lines.append(f"{rank}. {art.get('title')} [{art.get('tier')}]")
        lines.append(f"   - {_article_line(art)}")
        passages = art.get("passages") or []
        if passages:
            top = passages[0]
            lines.append(f"   - Section: {top.get('section_path')}")
            lines.append(f"   - Passage: {top.get('text')}")
    lines.append("")
    return "\n".join(lines)


def run(
    service: Any,
    questions: list[dict[str, Any]],
    out_dir: Path,
    limit: int | None = None,
) -> dict[str, Any]:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    selected = questions[:limit] if limit is not None else questions
    rows: list[dict[str, Any]] = []
    summary = _summarize(rows)
    sheet = ["# Passage search acceptance sheet", ""]
    _write(out_dir, summary, sheet)
    for q in selected:
        first, total_ms = _call(service, q)
        stats = first.get("stats") or {}
        timings = stats.get("timings_ms") or {}
        prov = first.get("provenance") or {}
        row: dict[str, Any] = {
            "question": q["question"],
            "kind": q.get("kind"),
            "terms": list(q["expected"]),
            "status": first.get("status"),
            "sql_ms": timings.get("sql"),
            "rerank_ms": timings.get("rerank"),
            "total_ms": total_ms,
            "counts": stats.get("counts"),
            "reranked": prov.get("reranked"),
            "notes": prov.get("notes"),
        }
        if first.get("status") == "cancelled":
            row["error"] = first.get("error")
            row["repeat_ok"] = False
        else:
            second, _ = _call(service, q)
            if second.get("status") == "cancelled":
                row["repeat_status"] = "cancelled"
                row["repeat_ok"] = False
            else:
                row["repeat_ok"] = first.get("articles") == second.get("articles") and first.get(
                    "provenance"
                ) == second.get("provenance")
        rows.append(row)
        sheet.append(_sheet_entry(q, first))
        summary = _summarize(rows)
        _write(out_dir, summary, sheet)
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m episteme.bench.passage_acceptance")
    parser.add_argument("--acceptance", default=str(DEFAULT_ACCEPTANCE))
    parser.add_argument("--out", required=True)
    parser.add_argument("--limit", type=int, default=None)
    args = parser.parse_args(argv)
    from episteme.reference.question_mcp import QuestionService, ReaderDB, reader_conninfo

    logging.basicConfig(stream=sys.stderr, level=logging.INFO)
    settings = config.get_settings()
    try:
        conninfo = reader_conninfo(settings)
    except config.ConfigError as exc:
        print(f"passage_acceptance: {exc}", file=sys.stderr)
        return 2
    questions = json.loads(Path(args.acceptance).read_text(encoding="utf-8"))
    out_dir = Path(args.out)
    db = ReaderDB(conninfo)
    try:
        service = QuestionService(db, out_dir / "_question_log")
        summary = run(service, questions, out_dir, args.limit)
    finally:
        db.close()
    print(
        f"passage_acceptance: {len(summary['questions'])} questions, "
        f"{summary['repeat_failures']} repeat failures, "
        f"{summary['not_reranked']} not reranked, out={out_dir}"
    )
    print(f"passage_acceptance: gate {summary['gate']}")
    return 0 if summary["gate"]["pass"] and summary["repeat_failures"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
