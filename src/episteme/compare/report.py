"""Comparison report: markdown tables from the per-contestant result files.

Folder layout under the comparison root: ``<contestant>/verify/results.json``,
``<contestant>/mcq/<benchmark>.json`` and one ledger ``spend.jsonl``.
"""

from __future__ import annotations

import json
from pathlib import Path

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


def _lookups_section(root: Path, names: list[str]) -> list[str]:
    """Our model with lookups against the same model without, on the same sample ids (spec
    section 11). Present only when ``ROOT/ours-r3-lookups/mcq`` exists. Only ok rows count; an
    id with no ok row on one side is left out of both and counted as unpaired."""
    if not (root / LOOKUPS / "mcq").exists():
        return []
    paired = [
        "| Benchmark | n paired | Unpaired | Not yet ok | Accuracy % with lookups "
        "| Accuracy % `ours-r3` "
        "| Difference (points) | Wrong to right | Right to wrong |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    others = ["| Contestant | Benchmark | n | Accuracy % |", "|---|---|---|---|"]
    statuses = ["| Benchmark | Harness status (rows) |", "|---|---|"]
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
        diff = f"{(100.0 * (with_lookups - without) / n):+.1f}" if n else "-"
        paired.append(
            f"| {bench} | {n} | {unpaired} | {not_ok} | {_pct(with_lookups, n)} "
            f"| {_pct(without, n)} "
            f"| {diff} | {w2r} | {r2w} |"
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
            statuses.append(
                f"| {bench} | " + ", ".join(f"{k}: {v}" for k, v in sorted(count.items())) + " |"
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
        "Other contestants on the same sample ids (ok rows among them):",
        "",
        *others,
        "",
        "Harness status of the lookup rows (`limit`, `over_context` and `error` rows are scored "
        "with no findings):",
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
