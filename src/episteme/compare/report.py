"""Comparison report: markdown tables from the per-contestant result files.

Folder layout under the comparison root: ``<contestant>/verify/results.json``,
``<contestant>/mcq/<benchmark>.json`` and one ledger ``spend.jsonl``.
"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path

from episteme.compare.lookups import (
    OWN_ARTICLE_BENCHMARKS,
    all_tool_calls_failed,
    harness_failed,
)
from episteme.compare.score import LABELS, stated_ids
from episteme.compare.verify import summarize_rows

OURS = "ours-r3"
LOOKUPS = "ours-r3-lookups"  # same name as episteme.compare.lookups.LOOKUPS
BASE = "qwen3-4b-base"  # base Qwen3-4B, the 1:1 contestant (spec section 12)
LOGPROB_MODEL = "qwen3-4b-r3"
BENCHMARKS = ("medqa", "medmcqa", "pubmedqa")

JUDGE_NOTE = (
    "Judge bias: the judge is DeepSeek (the teacher settings). It also judges DeepSeek V4.1 "
    "Flash on the 26 `model_only` and `no_answer_model` rows. Read that contestant's score on "
    "these rows with care. All other kinds are scored by a mechanical match, with no judge."
)


def spend_by_contestant(ledger_path: Path) -> dict[str, float]:
    """USD per contestant name (the judge has its own name) from the ledger file."""
    out: dict[str, float] = {}
    path = Path(ledger_path)
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rec = json.loads(line)
            out[rec["contestant"]] = out.get(rec["contestant"], 0.0) + float(rec["cost_usd"])
    return out


def _load(path: Path) -> dict | None:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def _extra_ids(rows: list[dict], by_id: dict[str, dict]) -> int:
    """Rows labelled correct whose stated ids include an id outside expected + fallback."""
    count = 0
    for r in rows:
        if r.get("label") != "correct" or r["id"] not in by_id:
            continue
        e = by_id[r["id"]]
        allowed = stated_ids(
            " ".join([*(e.get("expected_elements") or []), *(e.get("fallback_elements") or [])])
        )
        if set(r.get("ids") or []) - allowed:
            count += 1
    return count


_UNCLEAR_CHARS = 120


def _cell(text: str) -> str:
    """One markdown table cell: no line break, no bare ``|``."""
    return " ".join(text.split()).replace("|", "\\|")


def _unclear_section(root: Path, names: list[str]) -> list[str]:
    """The unclear rows (an id and an abstain phrase) of the counted rows, for a check by hand
    (spec section 4)."""
    found: list[str] = []
    for name in names:
        data = _load(root / name / "verify" / "results.json")
        for r in (data or {}).get("rows", []):
            if r.get("label") == "unclear" and not r.get("tune"):
                ids = ", ".join(r.get("ids") or [])
                text = _cell((r.get("text") or "")[:_UNCLEAR_CHARS])
                found.append(f"| {name} | {r['id']} | {ids} | {text} |")
    if not found:
        return []
    return [
        "Unclear rows (check by hand; the text is cut at 120 characters):",
        "",
        "| Contestant | Id | Stated ids | Text |",
        "|---|---|---|---|",
        *found,
        "",
    ]


def _stopped_section(root: Path, names: list[str]) -> list[str]:
    """One line per verify or MCQ file whose run stopped (budget, errors or auth)."""
    found: list[str] = []
    for name in names:
        data = _load(root / name / "verify" / "results.json")
        stopped = ((data or {}).get("summary") or {}).get("stopped")
        if stopped:
            found.append(f"- {name} verify: stopped ({stopped})")
        for bench in BENCHMARKS:
            data = _load(root / name / "mcq" / f"{bench}.json")
            stopped = (data or {}).get("stopped")
            if stopped:
                found.append(f"- {name} mcq {bench}: stopped ({stopped})")
    if not found:
        return []
    return ["## Stopped runs", "", *found, ""]


_VERIFY_HEAD = (
    "| Contestant | Correct | Wrong (incl. unclear) | Abstain | Unclear | Unjudged | Errors "
    "| Non-tune rows | Extra ids |"
)
_VERIFY_SEP = "|---|---|---|---|---|---|---|---|---|"


def _verify_row(name: str, s: dict, rows: list[dict], by_id: dict, has_set: bool) -> str:
    t = s["total"]
    extra = _extra_ids([r for r in rows if not r.get("tune")], by_id) if has_set else "n/a"
    return (
        f"| {name} | {t['correct']} | {t['wrong'] + t['unclear']} | {t['abstain']} "
        f"| {t['unclear']} | {t['unjudged']} | {s['errors']} | {s['n']} | {extra} |"
    )


def _verify_section(root: Path, names: list[str], set_entries: list[dict] | None) -> list[str]:
    by_id = {e["id"]: e for e in set_entries or []}
    lines = ["## Verify set", "", _VERIFY_HEAD, _VERIFY_SEP]
    kinds: dict[str, dict[str, str]] = {}
    for name in names:
        data = _load(root / name / "verify" / "results.json")
        if data is None:
            continue
        rows = data["rows"]
        s = summarize_rows(rows)
        lines.append(_verify_row(name, s, rows, by_id, bool(set_entries)))
        for kind, k in s["by_kind"].items():
            n = sum(k[label] for label in LABELS)
            kinds.setdefault(kind, {})[name] = f"{k['correct']}/{n}"
    shown = [n for n in names if any(n in v for v in kinds.values())]
    if kinds:
        lines += ["", "Correct per kind (correct/rows):", ""]
        lines.append("| Kind | " + " | ".join(shown) + " |")
        lines.append("|---|" + "---|" * len(shown))
        for kind in sorted(kinds):
            lines.append(f"| {kind} | " + " | ".join(kinds[kind].get(n, "-") for n in shown) + " |")
    lines += [
        "",
        "`ours-r3-lookups` used the database lookups (re-scored A40 traces); every other row "
        "answered from its own knowledge, with no tools.",
        "",
        "Wrong includes the unclear rows (an answer with an id and an abstain phrase). "
        "Check the unclear rows by hand. Extra ids: rows labelled correct that also state an id "
        "outside the expected and fallback ids.",
        "",
    ]
    return lines


def _mcq_section(root: Path, names: list[str], logprob_dir: Path | None) -> list[str]:
    show_lp = logprob_dir is not None
    head = (
        "| Contestant | Benchmark | Letter-method accuracy % | No answer | Errors | n |"
        " Retried (cut at the token limit) |"
    )
    sep = "|---|---|---|---|---|---|---|"
    if show_lp:
        head += " Log-prob accuracy % (round 3, separate method) |"
        sep += "---|"
    lines = ["## MCQ (letter method)", "", head, sep]
    for name in names:
        for bench in BENCHMARKS:
            data = _load(root / name / "mcq" / f"{bench}.json")
            if data is None:
                continue
            cells = [
                name,
                bench,
                f"{data['accuracy_percent']}",
                str(data["no_answer"]),
                str(data.get("errors", 0)),
                str(data["n"]),
                str(data.get("retried", 0)),
            ]
            if show_lp:
                lp = ""
                if name == OURS:
                    d = _load(Path(logprob_dir) / f"{LOGPROB_MODEL}-{bench}.json")
                    lp = f"{d['accuracy_percent']}" if d else "-"
                cells.append(lp)
            lines.append("| " + " | ".join(cells) + " |")
    lines.append("")
    return lines


def _ok_rows(root: Path, name: str, bench: str) -> dict[str, dict]:
    data = _load(root / name / "mcq" / f"{bench}.json")
    return {r["id"]: r for r in (data or {}).get("rows", []) if r.get("status") == "ok"}


def _right(row: dict) -> bool:
    """A row with no answer (``pred`` None) counts as wrong, as in section 5."""
    return row.get("pred") is not None and row.get("pred") == row.get("answer")


def _pct(right: int, n: int) -> str:
    return f"{100.0 * right / n:.1f}" if n else "-"


def _diff(look: dict, plain: dict, ids: list[str]) -> str:
    """The accuracy difference (points) of ``look`` against ``plain`` on ``ids``."""
    if not ids:
        return "-"
    gain = sum(_right(look[i]) for i in ids) - sum(_right(plain[i]) for i in ids)
    return f"{100.0 * gain / len(ids):+.1f}"


def _own_article(look: dict, ids: list[str]) -> tuple[set[str], int]:
    """The ids whose trace file names the id as a whole number (the lookups may have read
    the item's own article), and the count of rows with no trace file."""
    seen: set[str] = set()
    missing = 0
    for i in ids:
        trace = look[i].get("trace")
        path = Path(trace) if trace else None
        if path is None or not path.is_file():
            missing += 1
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if re.search(rf"(?<!\d){re.escape(i)}(?!\d)", text):
            seen.add(i)
    return seen, missing


def _lookups_section(root: Path, names: list[str]) -> list[str]:
    """Our model with lookups against the same model without, on the same sample ids (spec
    section 11). Present only when ``ROOT/ours-r3-lookups/mcq`` exists. Only ok rows count; an
    id with no ok row on one side is left out of both and counted as unpaired."""
    if not (root / LOOKUPS / "mcq").exists():
        return []
    paired = [
        "| Benchmark | n paired | Unpaired | Not yet ok | Accuracy % with lookups "
        "| Accuracy % with lookups, harness answered (n) | Accuracy % `ours-r3` "
        "| Difference (points) | Wrong to right | Right to wrong "
        "| Own article seen | Difference without them (points) | Trace missing |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    others = ["| Contestant | Benchmark | n | Accuracy % |", "|---|---|---|---|"]
    statuses = [
        "| Benchmark | Harness status (rows) | Tool calls with an error / tool calls "
        "| Rows where every tool call failed |",
        "|---|---|---|---|",
    ]
    for bench in BENCHMARKS:
        look = _ok_rows(root, LOOKUPS, bench)
        if not look and not (root / LOOKUPS / "mcq" / f"{bench}.json").exists():
            continue
        sample = _load(root / "lookup-sample" / f"{bench}.json")
        ids = set((sample or {}).get("ids") or look)
        plain = _ok_rows(root, OURS, bench)
        both = sorted(i for i in ids if i in look and i in plain)
        unpaired = len([i for i in ids if i in look and i not in plain])
        not_ok = len([i for i in ids if i not in look])
        n = len(both)
        with_lookups = sum(_right(look[i]) for i in both)
        without = sum(_right(plain[i]) for i in both)
        w2r = sum(_right(look[i]) and not _right(plain[i]) for i in both)
        r2w = sum(_right(plain[i]) and not _right(look[i]) for i in both)
        diff = _diff(look, plain, both)
        # Harness answered: the lookups ran (no harness error, not every tool call failed).
        ran = [
            i
            for i in both
            if look[i].get("harness_status") in ("answered", "no_supported_answer")
            and not harness_failed(look[i])
        ]
        ran_cell = f"{_pct(sum(_right(look[i]) for i in ran), len(ran))} ({len(ran)})"
        own = ["-", "-", "-"]
        if bench in OWN_ARTICLE_BENCHMARKS:
            seen, missing = _own_article(look, both)
            rest = [i for i in both if i not in seen]
            own = [str(len(seen)), _diff(look, plain, rest), str(missing)]
        paired.append(
            f"| {bench} | {n} | {unpaired} | {not_ok} | {_pct(with_lookups, n)} "
            f"| {ran_cell} | {_pct(without, n)} "
            f"| {diff} | {w2r} | {r2w} | " + " | ".join(own) + " |"
        )
        for name in names:
            if name in (LOOKUPS, OURS):
                continue
            rows = [r for i, r in _ok_rows(root, name, bench).items() if i in ids]
            if rows:
                right = sum(_right(r) for r in rows)
                others.append(f"| {name} | {bench} | {len(rows)} | {_pct(right, len(rows))} |")
        count: dict[str, int] = {}
        for r in look.values():
            s = r.get("harness_status")
            if s:
                count[s] = count.get(s, 0) + 1
        if count:
            steps = [r for r in look.values() if "harness_status" in r]
            calls = sum(int(r.get("tool_calls") or 0) for r in steps)
            errored = sum(int(r.get("tool_errors") or 0) for r in steps)
            failed = sum(all_tool_calls_failed(r) for r in steps)
            statuses.append(
                f"| {bench} | "
                + ", ".join(f"{k}: {v}" for k, v in sorted(count.items()))
                + f" | {errored}/{calls} | {failed} |"
            )
    return [
        "## Lookups on MCQ (sample)",
        "",
        "Our model with database lookups against the same model with none, on the same sample "
        "ids. Only ok rows count. A row with no answer counts as wrong. An id with no ok row on "
        "one side is left out of both and counted as unpaired.",
        "",
        *paired,
        "",
        "Harness answered: the paired rows with harness status `answered` or "
        "`no_supported_answer` where not every tool call failed. Own article seen (PubMedQA "
        "only): the paired rows whose trace cites or names the item id (a PMID) as a whole "
        "number. The trace keeps no list of the articles read, so a read that is not cited "
        "is not counted. The run leaves out the item's own article (it holds the answer), "
        "so this column is a check and should be 0. The next column gives the difference "
        "with these rows left out. Trace missing: rows with no trace file; they count as not seen.",
        "",
        "Other contestants on the same sample ids (ok rows among them):",
        "",
        *others,
        "",
        "Each contestant's n counts its own ok rows among the sample ids, so n can differ per row.",
        "",
        "Harness status of the lookup rows (`limit`, `over_context` and `error` rows are scored "
        "with no findings). A tool error does not stop the harness: it becomes a gap of that "
        "call. A row where every tool call failed is a harness failure, as `error` is:",
        "",
        *statuses,
        "",
    ]


def mcnemar_exact(b: int, c: int) -> float | None:
    """Exact two-sided McNemar p of ``b`` wrong-to-right and ``c`` right-to-wrong answers;
    None when no answer changed."""
    n = b + c
    if n == 0:
        return None
    tail = sum(math.comb(n, k) for k in range(min(b, c) + 1))
    return min(1.0, 2 * tail / 2**n)


def _paired(
    root: Path, a: str, b: str, bench: str, ids: set[str] | None
) -> tuple[list[str], int] | None:
    """The ids with an ok row on both sides, and the count of unpaired ids. ``ids`` None means
    every id with an ok row on either side. None when a side has no ok row at all for the
    benchmark (a missing run leaves its row out)."""
    ra, rb = _ok_rows(root, a, bench), _ok_rows(root, b, bench)
    if not ra or not rb:
        return None
    if ids is None:
        ids = set(ra) | set(rb)
    if not ids:
        return None
    both = sorted(i for i in ids if i in ra and i in rb)
    return both, len(ids) - len(both)


def _paired_row(root: Path, bench: str, a: str, b: str, ids: set[str] | None) -> str | None:
    """One paired row: ``a`` against ``b`` on the ids with an ok row on both sides."""
    found = _paired(root, a, b, bench, ids)
    if found is None:
        return None
    both, unpaired = found
    ra, rb = _ok_rows(root, a, bench), _ok_rows(root, b, bench)
    n = len(both)
    w2r = sum(_right(ra[i]) and not _right(rb[i]) for i in both)
    r2w = sum(_right(rb[i]) and not _right(ra[i]) for i in both)
    p = mcnemar_exact(w2r, r2w)
    p_cell = "-" if p is None else f"{p:.3g}"
    return (
        f"| {bench} | {n} | {unpaired} | {_pct(sum(_right(ra[i]) for i in both), n)} "
        f"| {_pct(sum(_right(rb[i]) for i in both), n)} | {_diff(ra, rb, both)} "
        f"| {w2r} | {r2w} | {p_cell} |"
    )


def _verify_rows(root: Path, names: list[str], by_id: dict, has_set: bool) -> list[str]:
    out: list[str] = []
    for name in names:
        data = _load(root / name / "verify" / "results.json")
        if data is not None:
            rows = data["rows"]
            out.append(_verify_row(name, summarize_rows(rows), rows, by_id, has_set))
    return out


def _like_for_like_section(root: Path, set_entries: list[dict] | None = None) -> list[str]:
    """Two tests of our model against base Qwen3-4B (spec section 12). Each part shows only
    what is present. Absent when the base contestant has no result file."""
    if not (root / BASE / "verify").exists() and not (root / BASE / "mcq").exists():
        return []
    by_id = {e["id"]: e for e in set_entries or []}
    has_set = bool(set_entries)
    mcq_head = [
        "| Benchmark | n paired | Unpaired | Accuracy % {a} | Accuracy % {b} "
        "| Difference (points) | Wrong to right | Right to wrong | McNemar p (exact, two-sided) |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    tests: list[str] = []
    for title, ours, label, sampled, vcap in (
        (
            "Test 1: Base Qwen3-4B against our model without lookups",
            OURS,
            "ours-r3",
            False,
            "Verify set (no tools on either side):",
        ),
        (
            "Test 2: Base Qwen3-4B against our model with lookups",
            LOOKUPS,
            "with lookups",
            True,
            "Verify set (ours with lookups, base own knowledge, no tools):",
        ),
    ):
        verify = _verify_rows(root, [ours, BASE], by_id, has_set)
        mcq: list[str] = []
        for bench in BENCHMARKS:
            ids = None
            if sampled:
                sample = _load(root / "lookup-sample" / f"{bench}.json")
                ids = set((sample or {}).get("ids") or _ok_rows(root, ours, bench))
            row = _paired_row(root, bench, ours, BASE, ids)
            if row:
                mcq.append(row)
        if not any(r.startswith(f"| {ours} |") for r in verify) and not mcq:
            continue
        tests += [f"### {title}", ""]
        if verify:
            tests += [vcap, "", _VERIFY_HEAD, _VERIFY_SEP]
            tests += [*verify, ""]
        if mcq:
            head = [h.format(a=label, b=BASE) for h in mcq_head]
            note = (
                "MCQ on the sample ids of the lookup run, paired:"
                if sampled
                else "MCQ on all ids of each set, paired:"
            )
            tests += [note, "", *head, *mcq, ""]
    if not tests:
        return []
    return [
        "## Like for like: our model against base Qwen3-4B",
        "",
        "Base model: `Qwen/Qwen3-4B` (revision `1cfa9a72`), GGUF `Qwen3-4B-Q4_K_M.gguf`. Our "
        "model is this base with our training. Same quantization (Q4_K_M) and same items. "
        "Test 1 differs by our training only. Test 2 differs by our training, the lookups and "
        "the harness prompt. Only ok rows count in the "
        "paired rows. A row with no answer counts as wrong. An id with no ok row on one side "
        "is left out of both and counted as unpaired. The McNemar test uses only the items where "
        "the two answers differ. A p below 0.05 means the difference is unlikely to be chance.",
        "",
        *tests,
    ]


def render_report(
    root: Path, *, set_entries: list[dict] | None = None, logprob_dir: Path | None = None
) -> str:
    root = Path(root)
    names = (
        sorted(
            d.name
            for d in root.iterdir()
            if d.is_dir() and ((d / "verify").exists() or (d / "mcq").exists())
        )
        if root.exists()
        else []
    )
    # Order: ours, ours with lookups, the base model, then the others sorted.
    first = [n for n in (OURS, LOOKUPS, BASE) if n in names]
    names = first + [n for n in names if n not in first]
    lines = ["# Comparison with contemporary models", ""]
    lines += _like_for_like_section(root, set_entries)
    lines += ["## Contemporary models", ""]
    # The verify table covers a whole set for every contestant. The MCQ table leaves out the
    # lookup contestant: it ran a sample, and has its own section.
    mcq_names = [n for n in names if n != LOOKUPS]
    lines += _verify_section(root, names, set_entries)
    lines += _unclear_section(root, names)
    lines += _mcq_section(root, mcq_names, logprob_dir)
    lines += _lookups_section(root, names)
    lines += _stopped_section(root, names)
    lines += ["## Notes", "", JUDGE_NOTE, ""]
    by = spend_by_contestant(root / "spend.jsonl")
    lines += [f"Total spend: {sum(by.values()):.4f} USD (judge calls included).", ""]
    return "\n".join(lines)
