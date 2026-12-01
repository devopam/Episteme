"""Minimal tool loop over an OpenAI-compatible chat endpoint.

``post`` and ``call_tool`` are injected. The loop adds ``tenant`` and ``caller`` to every
tool call and drops any value the model sends for them. ``make_call_tool`` owns the
conversion that the tool schemas need (ISO date strings to ``date``).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import date
from typing import Any

import psycopg

from episteme.config import get_settings
from episteme.harness.pbrer import SECTION_SOURCES
from episteme.reference import literature as _literature
from episteme.reference import lookups as _lookups
from episteme.reference import resolve as _resolve
from episteme.reference.claims import LookupResult

log = logging.getLogger(__name__)


class ToolArgumentError(Exception):
    """The model sent arguments that do not fit the tool schema."""


_INT = {"type": "integer", "description": "substance_key from resolve_entity"}
_DATE = {"type": "string", "description": "ISO date YYYY-MM-DD"}
# Parameter order equals the positional order of the real function, after ``conn``.
_PARAMS: dict[str, dict[str, Any]] = {
    "resolve_entity": {
        "text": {"type": "string", "description": "drug name or UNII"},
        "id_type": {"type": "string", "description": "optional identifier type"},
    },
    "approval_status": {"substance_key": _INT},
    "safety_actions": {"substance_key": _INT, "start": _DATE, "end": _DATE},
    "current_label": {"substance_key": _INT},
    "label_changes": {"substance_key": _INT, "from_date": _DATE, "to_date": _DATE},
    "trials": {"substance_key": _INT},
    "faers_counts": {"substance_key": _INT, "start": _DATE, "end": _DATE},
    "literature": {
        "substance_key": _INT,
        "topic": {"type": ["string", "null"], "description": "topic, or null for none"},
    },
}
_OPTIONAL = {"id_type"}
_DOC = {
    "resolve_entity": "Resolve a drug name or UNII to a substance.",
    "approval_status": "Marketing authorisation status from FDA and EMA records.",
    "safety_actions": "Recalls, referrals, DHPCs and PSUSA outcomes in a date range.",
    "current_label": "Current US label sections.",
    "label_changes": "Label changes between two kept releases (US sections, EU revision dates).",
    "trials": "Registered trials of the substance.",
    "faers_counts": "FAERS report counts in a date range.",
    "literature": "Literature records for the substance.",
}

# The tool set must match the lookups the PBRER section map uses.
_NAMES = ["resolve_entity", *sorted({n for v in SECTION_SOURCES.values() for n in v})]
if set(_NAMES) != set(_PARAMS):
    raise RuntimeError("TOOLS and SECTION_SOURCES have drifted")

TOOLS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": n,
            "description": _DOC[n],
            "parameters": {
                "type": "object",
                "properties": _PARAMS[n],
                "required": [p for p in _PARAMS[n] if p not in _OPTIONAL],
            },
        },
    }
    for n in _NAMES
]
_TOOL_NAMES = frozenset(_NAMES)
# The loop sets these on every tool call; a value the model sends is dropped.
RESERVED_ARGS: tuple[str, ...] = ("tenant", "caller")


def _convert(name: str, args: dict) -> list[Any]:
    """Check ``args`` against the schema of ``name``; return values in call order."""
    spec = _PARAMS[name]
    args = {k: v for k, v in args.items() if k not in RESERVED_ARGS}
    if extra := set(args) - set(spec):
        raise TypeError(f"unexpected arguments: {sorted(extra)}")
    values: list[Any] = []
    for pname, schema in spec.items():
        if pname not in args:
            if pname in _OPTIONAL:
                values.append(None)
                continue
            raise KeyError(pname)
        v = args[pname]
        if schema is _INT:
            v = int(v)
        elif schema is _DATE:
            # The model sends ISO strings; in-process callers (bench.build_cases) pass dates.
            v = v if isinstance(v, date) else date.fromisoformat(v)
        elif pname == "topic" and v is not None and not isinstance(v, str):
            raise TypeError("topic must be a string or null")
        values.append(v)
    return values


def _rollback(conn: psycopg.Connection) -> None:
    """End the failed transaction of a non-autocommit ``conn``; otherwise every later
    statement fails with InFailedSqlTransaction."""
    if not getattr(conn, "autocommit", True):
        try:
            conn.rollback()
        except psycopg.Error:
            # A dead connection cannot roll back; keep the original error, not this one.
            log.warning("rollback failed after a tool error", exc_info=True)


def make_call_tool(
    conn: psycopg.Connection, *, tenant: str, caller: str
) -> Callable[[str, dict], LookupResult]:
    """Build the ``call_tool`` for ``run``: check and convert the arguments, add the
    audit identity and call the real function. Bad arguments raise ToolArgumentError
    (from KeyError, TypeError or ValueError).

    ``conn`` must be an autocommit connection (read-only by preference). Each lookup then
    runs in its own short statement, so a long harness or bench run holds no transaction
    that blocks loader partition DDL. On a connection that is not autocommit, a
    ``psycopg.Error`` from a lookup rolls the transaction back before it propagates, so
    ``run`` can send the error to the model and the next tool call still works."""

    def call(name: str, args: dict) -> LookupResult:
        try:
            values = _convert(name, args)
        except (KeyError, TypeError, ValueError) as exc:
            raise ToolArgumentError(type(exc).__name__) from exc
        # Outside the try: an error in the lookup itself is a bug and must propagate.
        if name == "resolve_entity":
            try:
                return _resolve.resolve_entity(
                    conn, values[0], id_type=values[1], tenant=tenant, caller=caller
                )
            except psycopg.Error:
                _rollback(conn)
                raise
        module = _literature if name == "literature" else _lookups
        try:
            return getattr(module, name)(conn, *values, tenant=tenant, caller=caller)
        except psycopg.Error:
            _rollback(conn)
            raise

    return call


def _default_post(payload: dict) -> dict:
    import requests

    from episteme.config import get_settings

    settings = get_settings()
    url = settings.harness_base_url.rstrip("/") + "/chat/completions"
    resp = requests.post(url, json=payload, timeout=settings.harness_request_timeout_s)
    resp.raise_for_status()
    return resp.json()


def _tool_message(call_id: str, content: str) -> dict:
    return {"role": "tool", "tool_call_id": call_id, "content": content}


def run(
    messages: list[dict],
    *,
    call_tool: Callable[[str, dict], LookupResult],
    post: Callable[[dict], dict] = _default_post,
    max_tool_calls: int | None = None,
    tenant: str,
    caller: str,
) -> tuple[str, list[LookupResult]]:
    """Chat until the model answers. Returns the answer and every lookup result.

    Each tool call counts toward ``max_tool_calls``, an unknown tool included. When the
    budget is spent the loop asks once more with no tools and returns that answer.
    Only ToolArgumentError and psycopg.Error go back to the model, as a fixed text that
    names the tool; any other exception propagates. ``max_tool_calls`` defaults to
    ``Settings.harness_max_tool_calls``."""
    if max_tool_calls is None:
        max_tool_calls = get_settings().harness_max_tool_calls
    msgs = list(messages)
    results: list[LookupResult] = []
    used = 0
    while True:
        exhausted = used >= max_tool_calls
        payload: dict[str, Any] = {"messages": msgs}
        if not exhausted:
            payload["tools"] = TOOLS
        message = post(payload)["choices"][0]["message"]
        calls = message.get("tool_calls") or []
        if not calls or exhausted:
            return message.get("content") or "", results
        msgs.append(message)
        for call in calls:
            used += 1
            fn = call["function"]
            name = fn["name"]
            if used > max_tool_calls:
                msgs.append(_tool_message(call["id"], "error: tool-call budget spent"))
                continue
            if name not in _TOOL_NAMES:
                msgs.append(_tool_message(call["id"], f"error: unknown tool {name!r}"))
                continue
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except ValueError:
                args = None
            if not isinstance(args, dict):
                msgs.append(
                    _tool_message(call["id"], f"error: arguments of {name} are not valid JSON")
                )
                continue
            args = {k: v for k, v in args.items() if k not in RESERVED_ARGS}
            args.update(tenant=tenant, caller=caller)
            try:
                result = call_tool(name, args)
            except ToolArgumentError as exc:
                log.warning("tool %s: argument error %s", name, exc)
                msgs.append(_tool_message(call["id"], f"error: arguments of {name} are invalid"))
                continue
            except psycopg.Error as exc:
                log.warning("tool %s: database error %s", name, type(exc).__name__)
                log.debug("tool %s: database error detail", name, exc_info=True)
                msgs.append(_tool_message(call["id"], f"error: {name} failed (database error)"))
                continue
            results.append(result)
            msgs.append(_tool_message(call["id"], json.dumps(result.to_json())))
