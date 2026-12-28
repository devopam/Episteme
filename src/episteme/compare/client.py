"""Chat client for the model comparison: one OpenAI-compatible endpoint per contestant,
with a persistent USD ledger.

The budget check runs before every request: when the USD spent so far plus the estimate of
the next request (prompt characters / 4 at the input price, plus ``max_tokens`` at the output
price) would pass the cap, ``BudgetStop`` is raised and nothing is sent. A request that fails
after it may have been sent counts its estimate; only a request that provably never reached
the server (a connect timeout, a failed connect or name lookup) counts nothing.
One request per call: no retry.
A local contestant (``endpoint`` "local") costs nothing: no ledger check and no ledger line.

The API key goes into the request header and nowhere else: not into logs, ``repr`` or
exception text. Errors name env keys, never values.
"""

from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)


class _ReplyError(ValueError):
    """The reply body is unreadable."""


# Class names (requests and urllib3 are not imported here) that prove no connection was made.
# requests raises ConnectionError also after the request was sent (ProtocolError,
# RemoteDisconnected, ReadTimeoutError): only the wrapped cause can tell.
_NO_CONNECTION_CAUSES = frozenset(
    {"NewConnectionError", "NameResolutionError", "ConnectTimeoutError"}
)


def _never_sent(exc: BaseException) -> bool:
    """True only when the request provably never reached the server: a ``ConnectTimeout``, or
    a ``ConnectionError`` whose wrapped cause (``args[0]``, or its ``reason`` when that is a
    ``MaxRetryError``) is a failed connect or name lookup. Any other error is charged."""
    name = type(exc).__name__
    if name == "ConnectTimeout":
        return True
    if name != "ConnectionError" or not exc.args:
        return False
    cause = exc.args[0]
    if type(cause).__name__ == "MaxRetryError":
        cause = getattr(cause, "reason", None)
    return type(cause).__name__ in _NO_CONNECTION_CAUSES


# HTTP status codes that stop a run at once: the key, the credit or the access is wrong.
_AUTH_STATUS = frozenset({401, 402, 403})


def stop_reason(exc: BaseException, errors_in_row: int, max_errors: int) -> str | None:
    """Why a runner stops after the error row of ``exc``: ``"auth"`` on HTTP 401, 402 or 403,
    ``"errors"`` after ``max_errors`` error rows in a row, else ``None``."""
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status in _AUTH_STATUS:
        return "auth"
    if errors_in_row >= max_errors:
        return "errors"
    return None


class BudgetStop(Exception):
    """The next request could pass the USD cap; it was not sent."""


@dataclass(frozen=True)
class Contestant:
    name: str
    model: str
    endpoint: str  # "api" | "local"
    base_url: str | None  # local only
    usd_in_per_m: float
    usd_out_per_m: float
    extra_body: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Reply:
    text: str
    input_tokens: int
    output_tokens: int
    cost_usd: float
    provider: str | None
    empty: bool


def load_contestants(path: Path | None = None) -> dict[str, Contestant]:
    """Read the contestants file (the packaged one when ``path`` is None)."""
    if path is None:
        raw = (resources.files("episteme.compare") / "contestants.json").read_text(encoding="utf-8")
    else:
        raw = Path(path).read_text(encoding="utf-8")
    out: dict[str, Contestant] = {}
    for name, d in json.loads(raw).items():
        out[name] = Contestant(
            name=name,
            model=d["model"],
            endpoint=d["endpoint"],
            base_url=d.get("base_url"),
            usd_in_per_m=float(d["usd_in_per_m"]),
            usd_out_per_m=float(d["usd_out_per_m"]),
            extra_body=dict(d.get("extra_body") or {}),
        )
    return out


class Ledger:
    """Append-only JSON-lines record of USD spent; the total survives restarts."""

    def __init__(self, path: Path, cap_usd: float):
        self.path = Path(path)
        self.cap_usd = cap_usd

    def spent(self) -> float:
        if not self.path.exists():
            return 0.0
        total = 0.0
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                total += float(json.loads(line)["cost_usd"])
        return total

    def check(self, estimate_usd: float) -> None:
        spent = self.spent()
        if not (spent + estimate_usd <= self.cap_usd):  # fail closed: NaN stops the run
            raise BudgetStop(
                f"compare budget: spent {spent:.6f} + estimate {estimate_usd:.6f}"
                f" > cap {self.cap_usd:.6f} USD"
            )

    def add(self, contestant: str, item_id: str, cost_usd: float) -> None:
        if not (isinstance(cost_usd, (int, float)) and math.isfinite(cost_usd) and cost_usd >= 0):
            raise ValueError("ledger cost must be a finite number >= 0")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        rec = {"contestant": contestant, "item_id": item_id, "cost_usd": cost_usd}
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")


def _prompt_chars(messages: list[dict]) -> int:
    return sum(len(str(m.get("content") or "")) for m in messages)


class Client:
    def __init__(
        self,
        contestant: Contestant,
        base_url: str,
        api_key: str | None,
        ledger: Ledger,
        *,
        timeout_s: int,
        session: Any = None,
    ):
        if session is None:
            import requests

            session = requests.Session()
        self.contestant = contestant
        self.timeout_s = timeout_s
        self._url = base_url.rstrip("/") + "/chat/completions"
        self._api_key = api_key
        self._ledger = ledger
        self._session = session

    def __repr__(self) -> str:
        return f"Client(contestant={self.contestant.name!r}, endpoint={self.contestant.endpoint!r})"

    def estimate_usd(self, messages: list[dict], max_tokens: int) -> float:
        c = self.contestant
        tokens_in = _prompt_chars(messages) / 4
        return tokens_in * c.usd_in_per_m / 1e6 + max_tokens * c.usd_out_per_m / 1e6

    def chat(self, messages: list[dict], *, max_tokens: int, item_id: str) -> Reply:
        c = self.contestant
        paid = c.endpoint != "local"
        estimate = self.estimate_usd(messages, max_tokens) if paid else 0.0
        if paid:
            self._ledger.check(estimate)
        # extra_body first: the contestants file cannot override the fixed fields.
        payload: dict[str, Any] = dict(c.extra_body)
        payload.update(
            {"model": c.model, "messages": messages, "max_tokens": max_tokens, "temperature": 0}
        )
        if c.endpoint == "api":
            payload["usage"] = {"include": True}
        headers: dict[str, str] = {}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        log.info("compare: request %s item=%s estimate_usd=%.6f", c.name, item_id, estimate)
        try:
            resp = self._session.post(
                self._url, json=payload, headers=headers, timeout=self.timeout_s
            )
            resp.raise_for_status()
            reply = self._reply(resp.json(), estimate)
        except BaseException as exc:
            # The server may have charged: count the estimate once, then re-raise. A request
            # that never reached the server counts nothing.
            charge = paid and not _never_sent(exc)
            if charge:
                self._ledger.add(c.name, item_id, estimate)
            log.warning(
                "compare: request failed (%s); counted %.6f USD",
                type(exc).__name__,
                estimate if charge else 0.0,
            )
            if isinstance(exc, ValueError) and not isinstance(exc, _ReplyError):
                raise RuntimeError(
                    "compare request rejected while building the request"
                    " (check EPISTEME_COMPARE_API_KEY)"
                ) from None
            if type(exc).__name__.startswith("InvalidHeader"):
                raise RuntimeError(
                    "compare request rejected: invalid header (check EPISTEME_COMPARE_API_KEY)"
                ) from None
            raise
        if paid:
            self._ledger.add(c.name, item_id, reply.cost_usd)
        return reply

    def _reply(self, body: Any, estimate: float) -> Reply:
        c = self.contestant
        try:
            content = body["choices"][0]["message"].get("content")
        except (KeyError, IndexError, TypeError, AttributeError):
            raise _ReplyError("compare reply has no choices[0].message") from None
        text = content if isinstance(content, str) else ""
        usage = body.get("usage")
        usage = usage if isinstance(usage, dict) else {}
        tin, tout = usage.get("prompt_tokens"), usage.get("completion_tokens")
        tokens_ok = all(
            isinstance(t, int) and not isinstance(t, bool) and t >= 0 for t in (tin, tout)
        )
        cost = usage.get("cost")
        if (
            isinstance(cost, (int, float))
            and not isinstance(cost, bool)
            and math.isfinite(cost)
            and cost >= 0
        ):
            cost_usd = float(cost)
        elif tokens_ok:
            cost_usd = tin * c.usd_in_per_m / 1e6 + tout * c.usd_out_per_m / 1e6
        else:
            cost_usd = estimate
        provider = body.get("provider")
        return Reply(
            text=text,
            input_tokens=tin if tokens_ok else 0,
            output_tokens=tout if tokens_ok else 0,
            cost_usd=cost_usd,
            provider=provider if isinstance(provider, str) else None,
            empty=not text.strip(),
        )


def client_for(
    contestant: Contestant, settings: Any, ledger: Ledger, session: Any = None
) -> Client:
    """Build the client of one contestant. Errors name env keys, never values."""
    if contestant.endpoint == "api":
        if not settings.compare_api_key:
            raise ValueError("EPISTEME_COMPARE_API_KEY is not set")
        api_key = settings.compare_api_key.strip()
        if (
            not api_key
            or not api_key.isascii()
            or not api_key.isprintable()
            or any(ch.isspace() for ch in api_key)
        ):
            raise ValueError(
                "EPISTEME_COMPARE_API_KEY has whitespace, control or non-ASCII characters"
            )
        if not settings.compare_base_url:
            raise ValueError("COMPARE_BASE_URL is not set (scripts/data/_lib/sources.env)")
        base_url, key = settings.compare_base_url, api_key
    else:
        if not contestant.base_url:
            raise ValueError(f"contestant {contestant.name} has no base_url")
        base_url, key = contestant.base_url, None
    return Client(
        contestant,
        base_url,
        key,
        ledger,
        timeout_s=settings.compare_request_timeout_s,
        session=session,
    )
