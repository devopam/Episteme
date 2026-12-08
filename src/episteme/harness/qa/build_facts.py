"""Frozen required facts of the drug-fact questions of the verification set (spec 6.1).

``build_facts`` calls the same tools the run calls (``QATools`` over a ``PublicReader``),
so the caps, the size limit and the evidence ids are the same: ``resolve_entity`` with the
entry's substance, then each other expected tool with the first substance key it gives
and the entry's period. The required facts are the first items of the tool result (what
the model sees) that have a value, at most ``max_facts`` distinct values per tool (ruling
R17: one fact per (tool, value)). Each fact holds the tool, the value, and the id
(without a ``#<n>`` suffix) and full text of the first evidence item with that value, as
an example; the entry gets the ``substance_key`` used. A fact is carried by a statement
that holds the value and cites any evidence item of the same tool that states it
(``score.fact_carried``). ``facts_as_of`` is the build date.
Read-only: the tools call only the public ``episteme_api.*`` functions.

The command ``build-facts`` writes the set again on purpose; facts never change silently.
"""

from __future__ import annotations

import copy
import json
import re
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
_ORD = re.compile(r"#\d+$")
PERIOD_ARGS: dict[str, tuple[str, str]] = {
    "safety_actions": ("start", "end"),
    "faers_counts": ("start", "end"),
    "label_changes": ("from_date", "to_date"),
}


def fact_id(evidence_id: str) -> str:
    """``evidence_id`` without a final ``#<n>`` (a claim counter or a passage ordinal)."""
    return _ORD.sub("", evidence_id)


class _NoService:
    """The passage service is not used by the drug tools."""

    def __getattr__(self, name: str) -> Any:
        raise RuntimeError(f"build_facts calls no passage service ({name})")


def load_set(path: Path | str) -> list[dict[str, Any]]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def dump_set(entries: list[dict[str, Any]]) -> str:
    """The set as the committed file holds it."""
    return json.dumps(entries, indent=2, ensure_ascii=False) + "\n"


def _resolve(tools: QATools, substance: str) -> int | None:
    """The first substance key ``resolve_entity`` gives for ``substance`` (the key the run
    most likely uses), or None."""
    resolved = tools.resolve_entity(substance)
    return next(
        (
            i["substance_key"]
            for i in resolved.get("items") or []
            if i.get("substance_key") is not None
        ),
        None,
    )


def _facts_for(
    entry: dict[str, Any], tools: QATools, key: int, max_facts: int
) -> list[dict[str, Any]]:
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
            value = str(item.get("value") or "").strip()
            if not value or value in seen:
                continue
            seen.add(value)
            evidence = tools.store.get(item["id"])
            text = evidence.text if evidence is not None else str(item.get("text") or "")
            facts.append({"tool": tool, "id": fact_id(item["id"]), "value": value, "text": text})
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
    """A copy of ``entries`` with ``required_facts``, ``facts_as_of`` and
    ``substance_key`` filled for each ``drug_fact`` entry, and ``substance_key`` for each
    ``gap`` entry that names a substance (None when ``resolve_entity`` gives no key).
    ``settings`` (default: the current settings) gives the caps the run uses."""
    if settings is None:
        from episteme import config

        settings = config.get_settings()
    out = copy.deepcopy(entries)
    for entry in out:
        if entry.get("kind") not in ("drug_fact", "gap") or not entry.get("substance"):
            continue
        tools = QATools(reader, _NoService(), EvidenceStore(), settings, today)
        key = _resolve(tools, entry["substance"])
        entry["substance_key"] = key
        if entry["kind"] == "drug_fact":
            entry["required_facts"] = (
                [] if key is None else _facts_for(entry, tools, key, max_facts)
            )
            entry["facts_as_of"] = today.isoformat()
    return out
