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
Needs the reader database and the local cross-encoder cache (run on the local machine).

Usage::

    python -m episteme.bench.passage_acceptance --out <dir> [--limit N]
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from pathlib import Path
from typing import Any

from episteme import config

DEFAULT_ACCEPTANCE = (
    Path(__file__).resolve().parents[3] / "tests/reference/data/question_terms_acceptance.json"
)
TOP_ARTICLES = 3


def _call(service: Any, question: dict[str, Any]) -> tuple[dict[str, Any], float]:
    t0 = time.perf_counter()
    result = service._search_passages_for(
        list(question["expected"]), question["question"], False, None
    )
    return result, round((time.perf_counter() - t0) * 1000, 1)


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
    lines = [f"## {q['question']}", "", f"Terms: {terms}", f"Status: {result.get('status')}", ""]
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
    sheet = ["# Passage search acceptance sheet", ""]
    for q in selected:
        first, total_ms = _call(service, q)
        second, _ = _call(service, q)
        repeat_ok = first.get("articles") == second.get("articles") and first.get(
            "provenance"
        ) == second.get("provenance")
        stats = first.get("stats") or {}
        timings = stats.get("timings_ms") or {}
        prov = first.get("provenance") or {}
        rows.append(
            {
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
                "repeat_ok": repeat_ok,
            }
        )
        sheet.append(_sheet_entry(q, first))
    summary = {
        "questions": rows,
        "repeat_failures": sum(1 for r in rows if not r["repeat_ok"]),
        "not_reranked": sum(
            1 for r in rows if (r["counts"] or {}).get("candidates") and r["reranked"] is False
        ),
    }
    (out_dir / "sheet.md").write_text("\n".join(sheet), encoding="utf-8")
    (out_dir / "results.json").write_text(
        json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8"
    )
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
    return 0 if summary["repeat_failures"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
