"""Model adapter and server check for the question-answering harness."""

from __future__ import annotations

import json
import urllib.request
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from openai import AsyncOpenAI
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider

from episteme.config import Settings

if TYPE_CHECKING:
    import httpx

# Fixed sampling: same question, same model, same answer.
TEMPERATURE = 0.0
SEED = 7
MODEL_SETTINGS: dict[str, Any] = {"temperature": TEMPERATURE, "seed": SEED}

# Sent in the request body when ``harness_disable_thinking`` is true. Qwen3 on llama.cpp
# reads it and skips the hidden reasoning. Other servers ignore it or reject it.
THINKING_OFF: dict[str, Any] = {"enable_thinking": False}

# A local server needs no key, but the client library needs a non-empty one.
_API_KEY = "none"
_CHECK_TIMEOUT_S = 10.0


class ServerNotReady(Exception):
    """The model server is down, or it does not serve the configured model."""


def build_model(settings: Settings) -> OpenAIChatModel:
    """The chat model for the local server named in ``settings``. The client does not
    retry (``max_retries=0``): the run's limits are the one retry policy, and a request
    that times out is not sent again."""
    client = AsyncOpenAI(base_url=settings.harness_base_url, api_key=_API_KEY, max_retries=0)
    provider = OpenAIProvider(openai_client=client)
    model_settings: dict[str, Any] = {
        **MODEL_SETTINGS,
        "timeout": float(settings.harness_request_timeout_s),
    }
    if settings.harness_disable_thinking:
        model_settings["extra_body"] = {"chat_template_kwargs": dict(THINKING_OFF)}
    return OpenAIChatModel(settings.harness_model, provider=provider, settings=model_settings)


def build_teacher_model(
    settings: Settings, *, http_client: httpx.AsyncClient | None = None
) -> OpenAIChatModel:
    """The teacher (``teacher_base_url``, ``teacher_api_key``, ``teacher_model``) as the
    agent model of a capture run. The same fixed sampling as the harness, no
    ``extra_body`` (the thinking switch is for the local server only), no client retry,
    and ``teacher_request_timeout_s`` per request. The key goes into the client and
    nowhere else; errors name env keys, never values. ``http_client`` is for tests."""
    if not settings.teacher_base_url:
        raise ValueError("TEACHER_BASE_URL is not set (scripts/data/_lib/sources.env)")
    if not settings.teacher_api_key:
        raise ValueError("EPISTEME_TEACHER_API_KEY is not set")
    client = AsyncOpenAI(
        base_url=settings.teacher_base_url,
        api_key=settings.teacher_api_key,
        max_retries=0,
        http_client=http_client,
    )
    provider = OpenAIProvider(openai_client=client)
    model_settings: dict[str, Any] = {
        **MODEL_SETTINGS,
        "timeout": float(settings.teacher_request_timeout_s),
    }
    return OpenAIChatModel(settings.teacher_model, provider=provider, settings=model_settings)


def _http_get(url: str, timeout: float) -> dict:
    if not url.startswith(("http://", "https://")):
        raise ValueError(f"base URL must start with http:// or https://: {url}")
    with urllib.request.urlopen(url, timeout=timeout) as resp:  # nosec B310 - scheme checked
        return json.loads(resp.read().decode("utf-8"))


# The fields of llama-server ``/props`` that the trace keeps (server build, model file).
PROPS_FIELDS: tuple[str, ...] = ("build_info", "model_path")


def _props(base: str, get: Callable[[str, float], dict]) -> dict[str, Any]:
    """``PROPS_FIELDS`` of ``<base without /v1>/props``; empty when the server has no such
    page or it fails (another server type)."""
    root = base[: -len("/v1")] if base.endswith("/v1") else base
    try:
        payload = get(f"{root}/props", _CHECK_TIMEOUT_S)
    except Exception:  # noqa: BLE001 - the props are optional
        return {}
    if not isinstance(payload, dict):
        return {}
    return {k: payload[k] for k in PROPS_FIELDS if payload.get(k) is not None}


def check_server(
    settings: Settings, get: Callable[[str, float], dict] = _http_get
) -> dict[str, Any]:
    """Raise ``ServerNotReady`` (one line) unless the server lists the configured model.
    Return what the trace snapshot keeps of the server: the ``/v1/models`` payload
    (``models``) and the build and model file of llama-server ``/props`` (``props``)."""
    base = settings.harness_base_url.rstrip("/")
    try:
        payload = get(f"{base}/models", _CHECK_TIMEOUT_S)
    except Exception as exc:
        reason = (str(exc).splitlines() or [type(exc).__name__])[0]
        raise ServerNotReady(f"model server not reachable at {base}: {reason}") from exc
    data = payload.get("data") if isinstance(payload, dict) else None
    ids = [m.get("id") for m in data if isinstance(m, dict)] if isinstance(data, list) else []
    if settings.harness_model not in ids:
        raise ServerNotReady(
            f"model server at {base} does not serve {settings.harness_model!r}; "
            f"it lists {', '.join(str(i) for i in ids) or 'no models'}"
        )
    return {"models": payload, "props": _props(base, get)}
