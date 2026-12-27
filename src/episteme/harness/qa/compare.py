"""The round keep decision (spec 7.3): a tuned model against its base model.

Input: the ``results.json`` of ``verify --repeat`` for each model (``rows`` and
``repeat_rows``) and the evaluation-only benchmark results of ``python -m episteme.train
mcq`` (one JSON per model and benchmark).

Measures (``measures``): ``invented`` is the sum over both runs; ``tools_terms`` (questions
with ``tools_ok`` and ``terms_ok``), ``answered`` (questions with status ``answered``) and
``facts_carried_mean`` (mean over the drug-fact questions) are each the mean of runs 1 and
2. A run is complete when the summary says so and the repeat run has the same number of
rows.

Keep rule (``keep_decision``): a tuned model is kept when it has ``invented == 0``; it is
better on at least 2 of ``tools_terms``, ``facts_carried_mean`` and ``answered`` and worse
on none; and on every benchmark that both models have, its accuracy is no more than
``FORGET_POINTS`` below the base. "Better" and "worse" need a difference of at least
``COUNT_MARGIN`` questions (``FACTS_MARGIN`` for ``facts_carried_mean``); a smaller
difference is "equal". The benchmarks compare ``accuracy_percent`` (points). An incomplete
run of either model gives ``keep=False`` with the reason ``incomplete run``.

The margins are module constants: the spec fixes them for round 1.

Rule r2 (``measures_r2``, ``keep_decision_r2``; round 2, verify set r2): three shares,
each over the rows of its kinds and left out for rows with ``tune`` true: ``element_ok``
(``both`` and ``db_only``), ``no_answer_ok`` (``no_answer_model`` and ``no_answer_db``) and
``model_only_ok`` (``model_only``). A share is the mean of the shares of run 1 and run 2;
a row whose field is None (not judged) is not counted, and the run is marked
``judge_missing``. ``invented`` is the sum over both runs of the non-tune rows. The tuned
model is kept when ``invented`` is 0, it is better than the base by at least
``r2_share_margin`` (settings, default 0.05) on at least ``r2_min_better`` (default 2) of
the three shares, the run is complete, the judge results are present and the benchmark
guard holds (the same guard as r1; r1 margins stay module constants). A share that is
worse is shown in the table and is not a reason by itself.
"""

from __future__ import annotations

from typing import Any

COUNT_MARGIN = 3
FACTS_MARGIN = 0.05
FORGET_POINTS = 3.0
R2_SHARES: dict[str, tuple[str, ...]] = {
    "element_ok": ("both", "db_only"),
    "no_answer_ok": ("no_answer_model", "no_answer_db"),
    "model_only_ok": ("model_only",),
}
COMPARED = ("tools_terms", "facts_carried_mean", "answered")
MEASURES = ("invented", *COMPARED)
# A float difference such as 0.55 - 0.50 is 0.04999...; this tolerance keeps the
# boundary on the margin itself.
_EPS = 1e-9


def _run_measures(rows: list[dict[str, Any]]) -> dict[str, Any]:
    drug = [r.get("facts_carried") or 0.0 for r in rows if r.get("kind") == "drug_fact"]
    return {
        "invented": sum(r["invented"] for r in rows),
        "tools_terms": sum(1 for r in rows if r["tools_ok"] and r["terms_ok"]),
        "answered": sum(1 for r in rows if r["status"] == "answered"),
        "facts_carried_mean": sum(drug) / len(drug) if drug else None,
    }


def measures(results: dict[str, Any]) -> dict[str, Any]:
    """The four measures of one ``verify --repeat`` result, and ``complete``."""
    rows = results.get("rows") or []
    repeat = results.get("repeat_rows")
    summary = results.get("summary") or {}
    complete = (
        bool(rows)
        and repeat is not None
        and len(repeat) == len(rows)
        and bool(summary.get("complete"))
    )
    first = _run_measures(rows)
    second = _run_measures(repeat or [])
    out: dict[str, Any] = {"invented": first["invented"] + second["invented"]}
    for key in COMPARED:
        a, b = first[key], second[key]
        if a is None or b is None:
            out[key] = None
            complete = False
        else:
            out[key] = (a + b) / 2
    out["complete"] = complete
    return out


def _verdict(key: str, base: float, tuned: float) -> str:
    margin = FACTS_MARGIN if key == "facts_carried_mean" else COUNT_MARGIN
    diff = tuned - base
    if diff >= margin - _EPS:
        return "better"
    if -diff >= margin - _EPS:
        return "worse"
    return "equal"


# Spec 7.3 rule 3: the forgetting guard needs all three benchmarks on both sides.
REQUIRED_BENCHMARKS: tuple[str, ...] = ("medmcqa", "medqa", "pubmedqa")


def _benchmark_guard(
    base_mcq: dict[str, float], tuned_mcq: dict[str, float], reasons: list[str]
) -> dict[str, Any]:
    """The forgetting guard: a benchmark table, with a reason added for each drop of more
    than ``FORGET_POINTS`` and for each missing required benchmark."""
    benchmarks: dict[str, Any] = {}
    for name in sorted(set(base_mcq) | set(tuned_mcq)):
        b, t = base_mcq.get(name), tuned_mcq.get(name)
        shared = b is not None and t is not None
        drop = shared and b - t > FORGET_POINTS + _EPS
        benchmarks[name] = {"base": b, "tuned": t, "shared": shared, "forgetting": drop}
        if drop:
            reasons.append(f"{name}: {t:.2f} is more than {FORGET_POINTS} points below {b:.2f}")
    missing = [n for n in REQUIRED_BENCHMARKS if not benchmarks.get(n, {}).get("shared")]
    if missing:
        reasons.append(f"no benchmark evidence: {', '.join(missing)}")
    return benchmarks


def keep_decision(
    base: dict[str, Any],
    tuned: dict[str, Any],
    base_mcq: dict[str, float],
    tuned_mcq: dict[str, float],
) -> dict[str, Any]:
    """Apply the keep rule. ``base_mcq`` and ``tuned_mcq`` map a benchmark name to its
    accuracy in points (``accuracy_percent``). Without an accuracy of each of
    ``REQUIRED_BENCHMARKS`` on both sides the model is not kept (reason ``no benchmark
    evidence: <names>``)."""
    reasons: list[str] = []
    table: dict[str, Any] = {}
    complete = bool(base.get("complete")) and bool(tuned.get("complete"))
    if not complete:
        reasons.append("incomplete run")
    table["invented"] = {"base": base.get("invented"), "tuned": tuned.get("invented")}
    if tuned.get("invented") != 0:
        reasons.append(f"invented: {tuned.get('invented')} invented values (must be 0)")
    better = 0
    for key in COMPARED:
        b, t = base.get(key), tuned.get(key)
        verdict = None if b is None or t is None else _verdict(key, b, t)
        table[key] = {"base": b, "tuned": t, "verdict": verdict}
        if verdict == "better":
            better += 1
        elif verdict == "worse":
            reasons.append(f"{key}: worse ({t} against {b})")
    if complete and better < 2:
        reasons.append(f"better on {better} of {len(COMPARED)} measures (need 2)")
    benchmarks = _benchmark_guard(base_mcq, tuned_mcq, reasons)
    table["benchmarks"] = benchmarks
    return {"keep": not reasons, "reasons": reasons, "table": table}


def _share_of(rows: list[dict[str, Any]], key: str, kinds: tuple[str, ...]) -> float | None:
    counted = [
        r[key]
        for r in rows
        if not r.get("tune") and r.get("kind") in kinds and r.get(key) is not None
    ]
    return sum(1 for v in counted if v) / len(counted) if counted else None


def _judge_missing(rows: list[dict[str, Any]]) -> bool:
    """A non-tune row of a judged kind has no verdict (``model_only`` or
    ``no_answer_model`` with a None field)."""
    for r in rows:
        if r.get("tune"):
            continue
        if r.get("kind") == "model_only" and r.get("model_only_ok") is None:
            return True
        if r.get("kind") == "no_answer_model" and r.get("no_answer_ok") is None:
            return True
    return False


def measures_r2(results: dict[str, Any]) -> dict[str, Any]:
    """The r2 measures of one ``verify --repeat`` result: ``invented`` (sum of both runs,
    non-tune rows), the three shares (mean of both runs; None when a run has no row of the
    kinds), ``judge_missing`` and ``complete``."""
    rows = results.get("rows") or []
    repeat = results.get("repeat_rows")
    summary = results.get("summary") or {}
    complete = (
        bool(rows)
        and repeat is not None
        and len(repeat) == len(rows)
        and bool(summary.get("complete"))
    )
    both = [rows, repeat or []]
    out: dict[str, Any] = {
        "invented": sum(r.get("invented", 0) for run in both for r in run if not r.get("tune"))
    }
    for key, kinds in R2_SHARES.items():
        shares = [_share_of(run, key, kinds) for run in both]
        if any(x is None for x in shares):
            out[key] = None
            complete = False
        else:
            out[key] = sum(shares) / 2
    out["judge_missing"] = _judge_missing(rows) or _judge_missing(repeat or [])
    out["complete"] = complete
    return out


def keep_decision_r2(
    base: dict[str, Any],
    tuned: dict[str, Any],
    base_mcq: dict[str, float],
    tuned_mcq: dict[str, float],
    *,
    margin: float,
    min_better: int,
) -> dict[str, Any]:
    """Apply rule r2 (see the module text) to two ``measures_r2`` results. ``margin`` and
    ``min_better`` come from the settings (``r2_share_margin``, ``r2_min_better``)."""
    reasons: list[str] = []
    table: dict[str, Any] = {}
    complete = bool(base.get("complete")) and bool(tuned.get("complete"))
    if not complete:
        reasons.append("incomplete run")
    if base.get("judge_missing") or tuned.get("judge_missing"):
        reasons.append("judge results missing: run verify --judge for the judged rows")
    table["invented"] = {"base": base.get("invented"), "tuned": tuned.get("invented")}
    if tuned.get("invented") != 0:
        reasons.append(f"invented: {tuned.get('invented')} invented values (must be 0)")
    better = 0
    for key in R2_SHARES:
        b, t = base.get(key), tuned.get(key)
        verdict = None
        if b is not None and t is not None:
            diff = t - b
            if diff >= margin - _EPS:
                verdict = "better"
            elif -diff >= margin - _EPS:
                verdict = "worse"
            else:
                verdict = "equal"
        table[key] = {"base": b, "tuned": t, "verdict": verdict}
        better += verdict == "better"
    if complete and better < min_better:
        reasons.append(f"better on {better} of {len(R2_SHARES)} shares (need {min_better})")
    table["benchmarks"] = _benchmark_guard(base_mcq, tuned_mcq, reasons)
    return {"keep": not reasons, "reasons": reasons, "table": table}


def _fmt(value: Any) -> str:
    if value is None:
        return "-"
    if isinstance(value, float):
        return f"{value:.4g}"
    return str(value)


def markdown(decision: dict[str, Any], base_label: str, tuned_label: str) -> str:
    """A Markdown table of the four measures and the benchmarks."""
    table = decision["table"]
    lines = [
        "# Round keep decision",
        "",
        f"Base: {base_label}",
        f"Tuned: {tuned_label}",
        "",
        f"Keep: {'yes' if decision['keep'] else 'no'}",
        "",
        "| Measure | Base | Tuned | Verdict |",
        "|---|---|---|---|",
    ]
    for key in (k for k in table if k != "benchmarks"):
        row = table[key]
        lines.append(
            f"| {key} | {_fmt(row['base'])} | {_fmt(row['tuned'])} | {_fmt(row.get('verdict'))} |"
        )
    for name, row in table["benchmarks"].items():
        verdict = "forgetting" if row["forgetting"] else ("ok" if row["shared"] else "not shared")
        lines.append(
            f"| {name} (accuracy, points) | {_fmt(row['base'])} | {_fmt(row['tuned'])} "
            f"| {verdict} |"
        )
    lines += ["", "Reasons:", ""]
    lines += [f"- {r}" for r in decision["reasons"]] or ["- none"]
    return "\n".join(lines) + "\n"
