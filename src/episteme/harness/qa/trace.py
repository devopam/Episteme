"""The trace of one question run (spec 5.5): a list of events, written as one JSON file.

The run decides what goes into an event; in ``ask`` mode it gives no question or answer
text (spec 5.6). The trace only keeps the events in order, with the time since the start.
Tool calls of one model response run in worker threads, so ``event`` holds a lock.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

TRACE_VERSION = 1


class Trace:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._events: list[dict[str, Any]] = []
        self._t0 = time.perf_counter()

    def event(self, kind: str, **data: Any) -> None:
        """Add the event ``kind`` with ``data`` and the milliseconds since the start."""
        ms = round((time.perf_counter() - self._t0) * 1000, 1)
        with self._lock:
            self._events.append({"kind": kind, "ms": ms, **data})

    def events(self, kind: str | None = None) -> list[dict[str, Any]]:
        """The events (of ``kind`` only, when given), in order."""
        with self._lock:
            return [dict(e) for e in self._events if kind is None or e["kind"] == kind]

    def to_json(self) -> dict[str, Any]:
        return {"version": TRACE_VERSION, "events": self.events()}

    def write(self, path: Path | str) -> Path:
        """Write the trace to ``path`` (parent folders are made) and return the path."""
        out = Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps(self.to_json(), ensure_ascii=False, indent=1, default=str)
        out.write_text(text + "\n", encoding="utf-8", newline="\n")
        return out
