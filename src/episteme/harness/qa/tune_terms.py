"""Tune the ``find_terms`` thresholds on the ``tune: true`` entries of a verify set r2.

``python -m episteme.harness.qa tune-terms --set <file>`` reads the set, runs the raw
``find_terms`` (``QuestionService.find_terms_raw``: the rows before the conclusive rule)
for each ``tune: true`` entry of kind ``db_only``, ``both`` or ``no_answer_db``, and
searches the pair (``find_terms_min_score``, ``find_terms_min_margin``) by ruling R15:
fewest wrong conclusive answers first, then most right answers. The query text is the
entry's ``find_text`` and its systems are
``find_systems``; an entry with no ``find_text`` is skipped with a warning. The CLI needs
the database and the MedCPT encoder; the search itself (``best_thresholds``) is pure.

Right: a ``db_only`` or ``both`` entry is right when the result is conclusive and its first
element is an expected element; a ``no_answer_db`` entry is right when the result is not
conclusive. Wrong: the result is conclusive and not right (a ``db_only`` or ``both`` entry
whose top element is not expected, or a ``no_answer_db`` entry). An entry that is not
conclusive and has an expected element is neither right nor wrong (a missed answer).
The grid is 0.0 plus the observed scores (min_score) and the observed margins
of the top element over the best other element of its own system (min_margin,
``question_mcp.vector_lead``). The conclusive rule is ``question_mcp.terms_conclusive``,
the same function the service uses; both read the margin from ``vector_lead``. Ranking (R15):
fewest wrong, then most right, then the higher min_score, then the higher min_margin.
The grid has no value above the highest observed score, so a no_answer entry whose top
score is the highest of all can be rejected only by the margin.
"""

from __future__ import annotations

from typing import Any, TextIO

from episteme.reference.question_mcp import terms_conclusive, vector_lead

TUNE_KINDS = frozenset({"db_only", "both", "no_answer_db"})
TOP_PAIRS = 5


def _top_element(terms: list[dict[str, Any]]) -> str | None:
    """The first element the caller would see: the first exact term, else the best score."""
    if not terms:
        return None
    exact = [t for t in terms if t["match"] == "exact"]
    if exact:
        return exact[0]["element_id"]
    scored = [t for t in terms if t["score"] is not None]
    return max(scored, key=lambda t: t["score"])["element_id"] if scored else None


def outcome(row: dict[str, Any], min_score: float, min_margin: float) -> dict[str, Any]:
    """The result of one tune row under a threshold pair."""
    terms = row["terms"]
    conclusive = terms_conclusive(terms, min_score, min_margin)
    top = _top_element(terms) if conclusive else None
    if row["kind"] == "no_answer_db":
        right = not conclusive
    else:
        right = conclusive and (top in row["expected"] or top in row.get("fallback", []))
    return {
        "id": row["id"],
        "kind": row["kind"],
        "conclusive": conclusive,
        "top": top,
        "right": right,
        "wrong": conclusive and not right,
    }


def _grid(rows: list[dict[str, Any]]) -> tuple[list[float], list[float]]:
    scores = {0.0}
    margins = {0.0}
    for r in rows:
        scores.update(t["score"] for t in r["terms"] if t["score"] is not None)
        lead = vector_lead(r["terms"])
        if lead is not None and lead[1] is not None:
            margins.add(lead[1])
    return sorted(scores), sorted(margins)


def ranked_pairs(rows: list[dict[str, Any]]) -> list[tuple[int, int, float, float]]:
    """(right count, wrong count, min_score, min_margin) for each grid pair, best first
    (R15): fewest wrong, then most right, then higher min_score, then higher min_margin."""
    scores, margins = _grid(rows)
    pairs = []
    for s in scores:
        for m in margins:
            outs = [outcome(r, s, m) for r in rows]
            pairs.append((sum(o["right"] for o in outs), sum(o["wrong"] for o in outs), s, m))
    return sorted(pairs, key=lambda p: (-p[1], p[0], p[2], p[3]), reverse=True)


def best_thresholds(rows: list[dict[str, Any]]) -> tuple[float, float]:
    """The (min_score, min_margin) pair with the fewest wrong conclusive entries; then
    the most right; then the higher min_score, then the higher min_margin (R15).
    No rows: (0.0, 0.0)."""
    if not rows:
        return (0.0, 0.0)
    _, _, score, margin = ranked_pairs(rows)[0]
    return (score, margin)


def tune_rows(entries: list[dict[str, Any]], service: Any, err: TextIO) -> list[dict[str, Any]]:
    """The raw ``find_terms`` rows of the tune entries; an entry with no ``find_text`` is
    skipped with a warning."""
    rows: list[dict[str, Any]] = []
    for e in entries:
        if not e.get("tune") or e.get("kind") not in TUNE_KINDS:
            continue
        if not e.get("find_text"):
            print(f"tune-terms: {e.get('id')} skipped: no find_text", file=err)
            continue
        terms, _notes = service.find_terms_raw(e["find_text"], e.get("find_systems"))
        rows.append(
            {
                "id": e["id"],
                "kind": e["kind"],
                "expected": list(e.get("expected_elements") or []),
                "fallback": list(e.get("fallback_elements") or []),
                "terms": terms,
            }
        )
    return rows


def run(path: Any, service: Any, *, out: TextIO, err: TextIO) -> int:
    """Read the set, tune, print the chosen pair, the top pairs and each entry's outcome.
    Exit 0; 1 when no entry can be tuned."""
    from episteme.harness.qa.build_facts import load_set

    rows = tune_rows(load_set(path), service, err)
    if not rows:
        print("tune-terms: no tune entry with find_text", file=err)
        return 1
    ranked = ranked_pairs(rows)
    right, wrong, score, margin = ranked[0]
    print(f"entries: {len(rows)}", file=out)
    print(
        f"chosen: find_terms_min_score={score!r} find_terms_min_margin={margin!r} "
        f"right={right} wrong={wrong} of {len(rows)} "
        f"(rule R15: fewest wrong, then most right, then higher min_score, "
        f"then higher min_margin)",
        file=out,
    )
    print(f"top {TOP_PAIRS} pairs (of {len(rows)} entries):", file=out)
    for r_, w_, s, m in ranked[:TOP_PAIRS]:
        print(f"  min_score={s!r} min_margin={m!r}: right={r_} wrong={w_}", file=out)
    print("per entry under the chosen pair:", file=out)
    for r in rows:
        o = outcome(r, score, margin)
        print(
            f"  {o['id']}: {'right' if o['right'] else 'WRONG'} ({o['kind']}; "
            f"conclusive={o['conclusive']}; top={o['top']}; expected={r['expected']})",
            file=out,
        )
    return 0
