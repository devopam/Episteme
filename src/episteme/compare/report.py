"""Comparison report: markdown tables from the per-contestant result files.

Folder layout under the comparison root: ``<contestant>/verify/results.json``,
``<contestant>/mcq/<benchmark>.json`` and one ledger ``spend.jsonl``.
"""

from __future__ import annotations

import json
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


def _verify_section(root: Path, names: list[str], set_entries: list[dict] | None) -> list[str]:
    by_id = {e["id"]: e for e in set_entries or []}
    head = (
        "| Contestant | Correct | Wrong (incl. unclear) | Abstain | Unclear | Unjudged | Errors "
        "| Non-tune rows | Extra ids |"
    )
    lines = [
        "## Verify set (own knowledge only)",
        "",
        head,
        "|---|---|---|---|---|---|---|---|---|",
    ]
    kinds: dict[str, dict[str, str]] = {}
    for name in names:
        data = _load(root / name / "verify" / "results.json")
        if data is None:
            continue
        rows = data["rows"]
        s = summarize_rows(rows)
        t = s["total"]
        extra = _extra_ids([r for r in rows if not r.get("tune")], by_id) if set_entries else "n/a"
        lines.append(
            f"| {name} | {t['correct']} | {t['wrong'] + t['unclear']} | {t['abstain']} "
            f"| {t['unclear']} | {t['unjudged']} | {s['errors']} | {s['n']} | {extra} |"
        )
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
    if OURS in names:
        names.remove(OURS)
        names.insert(0, OURS)
    lines = ["# Comparison with contemporary models", ""]
    # The headline tables are model-only and cover whole sets: the lookup contestant (a sample
    # with lookups) has its own section and the stopped-runs list only.
    headline = [n for n in names if n != LOOKUPS]
    lines += _verify_section(root, headline, set_entries)
    lines += _unclear_section(root, headline)
    lines += _mcq_section(root, headline, logprob_dir)
    lines += _lookups_section(root, names)
    lines += _stopped_section(root, names)
    lines += ["## Notes", "", JUDGE_NOTE, ""]
    by = spend_by_contestant(root / "spend.jsonl")
    lines += [f"Total spend: {sum(by.values()):.4f} USD (judge calls included).", ""]
    return "\n".join(lines)
