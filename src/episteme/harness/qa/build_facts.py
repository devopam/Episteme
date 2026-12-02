"""Frozen required facts of the drug-fact questions of the verification set (spec 6.1).

``build_facts`` calls the same tools the run calls (``QATools`` over a ``PublicReader``),
so the caps, the size limit and the evidence ids are the same: ``resolve_entity`` with the
entry's substance, then each other expected tool with the first substance key it gives
and the entry's period. The required facts are the first items of the tool result (what
the model sees) that have a value, at most ``max_facts`` per tool. Each fact holds the
tool, the value and the full text of its evidence. ``facts_as_of`` is the build date.
Read-only: the tools call only the public ``episteme_api.*`` functions.

The command ``build-facts`` writes the set again on purpose; facts never change silently.
"""

from __future__ import annotations

import copy
import json
from datetime import date
from pathlib import Path
from typing import Any

from episteme.harness.qa.evidence import EvidenceStore
from episteme.harness.qa.tools import QATools, ReaderProtocol

DEFAULT_SET = Path(__file__).resolve().parents[4] / "tests/reference/data/qa_verification.json"
# Required facts per tool and question. The global settings list is fixed for this stage,
# so this is a command option (``--max-facts``) with this default, not a setting.
MAX_FACTS = 3
# The period argument names of the tools that take a period.
PERIOD_ARGS: dict[str, tuple[str, str]] = {
    "safety_actions": ("start", "end"),
    "faers_counts": ("start", "end"),
    "label_changes": ("from_date", "to_date"),
}


class _NoService:
    """The passage service is not used by the drug tools."""

    def __getattr__(self, name: str) -> Any:
        raise RuntimeError(f"build_facts calls no passage service ({name})")


def load_set(path: Path | str) -> list[dict[str, Any]]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def dump_set(entries: list[dict[str, Any]]) -> str:
    """The set as the committed file holds it."""
    return json.dumps(entries, indent=2, ensure_ascii=False) + "\n"


def _facts_for(
    entry: dict[str, Any], reader: ReaderProtocol, today: date, settings: Any, max_facts: int
) -> list[dict[str, Any]]:
    store = EvidenceStore()
    tools = QATools(reader, _NoService(), store, settings, today)
    resolved = tools.resolve_entity(entry["substance"])
    key = next(
        (
            i["substance_key"]
            for i in resolved.get("items") or []
            if i.get("substance_key") is not None
        ),
        None,
    )
    if key is None:
        return []
    period = entry.get("period") or {}
    facts: list[dict[str, Any]] = []
    for tool in entry.get("expected_tools") or []:
        if tool == "resolve_entity":
            continue
        kwargs: dict[str, Any] = {}
        if tool in PERIOD_ARGS:
            start, end = PERIOD_ARGS[tool]
            kwargs = {start: period.get("from"), end: period.get("to")}
        out = getattr(tools, tool)(key, **kwargs)
        seen: set[str] = set()
        for item in out.get("items") or []:
            value = item.get("value")
            if value is None or not str(value).strip() or str(value) in seen:
                continue
            seen.add(str(value))
            evidence = store.get(item["id"])
            text = evidence.text if evidence is not None else str(item.get("text") or "")
            facts.append({"tool": tool, "value": str(value), "text": text})
            if len(seen) >= max_facts:
                break
    return facts


def build_facts(
    entries: list[dict[str, Any]],
    reader: ReaderProtocol,
    today: date,
    *,
    settings: Any = None,
    max_facts: int = MAX_FACTS,
) -> list[dict[str, Any]]:
    """A copy of ``entries`` with ``required_facts`` and ``facts_as_of`` filled for each
    ``drug_fact`` entry. ``settings`` (default: the current settings) gives the caps the
    run uses."""
    if settings is None:
        from episteme import config

        settings = config.get_settings()
    out = copy.deepcopy(entries)
    for entry in out:
        if entry.get("kind") != "drug_fact":
            continue
        entry["required_facts"] = _facts_for(entry, reader, today, settings, max_facts)
        entry["facts_as_of"] = today.isoformat()
    return out
