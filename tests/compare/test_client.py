from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from episteme.compare.client import (
    BudgetStop,
    Client,
    Contestant,
    Ledger,
    client_for,
    load_contestants,
    stop_reason,
)


class FakeResponse:
    def __init__(self, body):
        self._body = body

    def raise_for_status(self):
        pass

    def json(self):
        return self._body


class FakeSession:
    def __init__(self, body=None, exc=None):
        self.body = body
        self.exc = exc
        self.calls = []

    def post(self, url, json=None, headers=None, timeout=None):
        self.calls.append({"url": url, "json": json, "headers": headers, "timeout": timeout})
        if self.exc:
            raise self.exc
        return FakeResponse(self.body)


def _contestant(**kw):
    base = dict(
        name="c",
        model="vendor/m",
        endpoint="api",
        base_url=None,
        usd_in_per_m=0.10,
        usd_out_per_m=0.50,
        extra_body={"reasoning": {"enabled": False}},
    )
    base.update(kw)
    return Contestant(**base)


def _body(content="A", usage=None, **extra):
    body = {"choices": [{"message": {"content": content}}]}
    body["usage"] = (
        usage if usage is not None else {"prompt_tokens": 1000, "completion_tokens": 100}
    )
    body.update(extra)
    return body


def _client(tmp_path, session, contestant=None, cap=6.0):
    ledger = Ledger(tmp_path / "ledger.jsonl", cap)
    return Client(
        contestant or _contestant(),
        "https://x.test/v1/",
        "k-123",
        ledger,
        timeout_s=5,
        session=session,
    )


MSGS = [{"role": "user", "content": "hello"}]


def test_chat_sends_model_messages_extra_body_and_bearer(tmp_path):
    s = FakeSession(_body())
    _client(tmp_path, s).chat(MSGS, max_tokens=64, item_id="q1")
    call = s.calls[0]
    assert call["url"] == "https://x.test/v1/chat/completions"
    p = call["json"]
    assert p["model"] == "vendor/m"
    assert p["messages"] == MSGS
    assert p["max_tokens"] == 64
    assert p["temperature"] == 0
    assert p["reasoning"] == {"enabled": False}
    assert p["usage"] == {"include": True}
    assert call["headers"]["Authorization"] == "Bearer k-123"
    assert "HTTP-Referer" not in call["headers"]
    assert "X-Title" not in call["headers"]


def test_reply_cost_from_usage_cost_else_prices(tmp_path):
    s = FakeSession(_body(usage={"prompt_tokens": 10, "completion_tokens": 1, "cost": 0.0012}))
    assert _client(tmp_path, s).chat(MSGS, max_tokens=8, item_id="a").cost_usd == 0.0012
    s = FakeSession(_body())
    r = _client(tmp_path, s).chat(MSGS, max_tokens=8, item_id="b")
    assert r.cost_usd == pytest.approx(0.00015)
    assert (r.input_tokens, r.output_tokens) == (1000, 100)


def test_reply_takes_content_only(tmp_path):
    body = {
        "choices": [{"message": {"content": "", "reasoning": "x"}}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        "provider": "SomeHost",
    }
    r = _client(tmp_path, FakeSession(body)).chat(MSGS, max_tokens=8, item_id="a")
    assert r.text == ""
    assert r.empty is True
    assert r.provider == "SomeHost"


def test_ledger_stops_before_cap(tmp_path):
    s = FakeSession(_body())
    c = _client(tmp_path, s, cap=0.001)
    c._ledger.add("c", "old", 0.0009)
    # 400 chars -> 100 tokens * 0.10 / 1e6 = 1e-5; 400 max_tokens * 0.50 / 1e6 = 2e-4
    msgs = [{"role": "user", "content": "x" * 400}]
    with pytest.raises(BudgetStop):
        c.chat(msgs, max_tokens=400, item_id="q")
    assert s.calls == []


def test_failed_request_counts_the_estimate(tmp_path):
    s = FakeSession(exc=TimeoutError("t"))
    c = _client(tmp_path, s)
    with pytest.raises(TimeoutError):
        c.chat([{"role": "user", "content": "x" * 400}], max_tokens=400, item_id="q")
    assert c._ledger.spent() == pytest.approx(100 * 0.10e-6 + 400 * 0.50e-6)


def test_ledger_persists_across_instances(tmp_path):
    path = tmp_path / "l.jsonl"
    a = Ledger(path, 1.0)
    a.add("c", "i1", 0.25)
    a.add("c", "i2", 0.25)
    assert Ledger(path, 1.0).spent() == pytest.approx(0.5)
    lines = path.read_text().splitlines()
    assert json.loads(lines[0])["item_id"] == "i1"


def test_api_contestant_without_key_names_the_env_key(tmp_path):
    settings = SimpleNamespace(
        compare_base_url="https://x.test/v1", compare_api_key=None, compare_request_timeout_s=5
    )
    with pytest.raises(ValueError, match="EPISTEME_COMPARE_API_KEY"):
        client_for(_contestant(), settings, Ledger(tmp_path / "l", 1.0), session=FakeSession())


def test_local_contestant_uses_own_base_url_and_no_key(tmp_path):
    settings = SimpleNamespace(
        compare_base_url="https://x.test/v1", compare_api_key=None, compare_request_timeout_s=5
    )
    c = _contestant(endpoint="local", base_url="http://127.0.0.1:8080/v1")
    s = FakeSession(_body())
    client_for(c, settings, Ledger(tmp_path / "l", 1.0), session=s).chat(
        MSGS, max_tokens=8, item_id="a"
    )
    assert s.calls[0]["url"] == "http://127.0.0.1:8080/v1/chat/completions"
    assert "Authorization" not in s.calls[0]["headers"]
    assert "usage" not in s.calls[0]["json"]


def test_load_contestants_reads_packaged_file():
    cs = load_contestants()
    assert set(cs) == {
        "ours-r3",
        "haiku-5.5",
        "deepseek-v4.1-flash",
        "qwen3.7-flash",
        "medgemma-2-e4b",
        "qwen3.5-4b",
        "qwen3-4b-base",
    }
    assert cs["haiku-5.5"].endpoint == "api"
    assert cs["ours-r3"].base_url == "http://127.0.0.1:8080/v1"


def test_ledger_rejects_bad_cost_and_fails_closed(tmp_path):
    led = Ledger(tmp_path / "l", 1.0)
    for bad in (float("nan"), float("inf"), -0.1):
        with pytest.raises(ValueError):
            led.add("c", "i", bad)
    with pytest.raises(BudgetStop):
        led.check(float("nan"))


def test_bad_usage_cost_is_not_trusted(tmp_path):
    for bad in (float("nan"), float("inf"), -5.0):
        s = FakeSession(_body(usage={"prompt_tokens": 1000, "completion_tokens": 100, "cost": bad}))
        r = _client(tmp_path, s).chat(MSGS, max_tokens=8, item_id="a")
        assert r.cost_usd == pytest.approx(0.00015)


def test_key_with_bad_characters_is_rejected_without_its_text(tmp_path):
    for key in ("ab cd", "ab\ncd", "abc\u00e9"):
        settings = SimpleNamespace(
            compare_base_url="https://x.test/v1", compare_api_key=key, compare_request_timeout_s=5
        )
        with pytest.raises(ValueError) as ei:
            client_for(_contestant(), settings, Ledger(tmp_path / "l", 1.0), session=FakeSession())
        assert "EPISTEME_COMPARE_API_KEY" in str(ei.value)
        assert key not in str(ei.value)


def test_header_errors_are_sanitized(tmp_path):
    class InvalidHeader(Exception):
        pass

    for exc in (ValueError("bad Bearer k-123"), InvalidHeader("bad Bearer k-123")):
        c = _client(tmp_path, FakeSession(exc=exc))
        with pytest.raises(RuntimeError) as ei:
            c.chat(MSGS, max_tokens=8, item_id="q")
        assert "k-123" not in str(ei.value)
        assert ei.value.__cause__ is None and ei.value.__suppress_context__


def test_malformed_reply_counts_the_estimate_once(tmp_path):
    for body in ({"choices": []}, [1, 2], None):
        c = _client(tmp_path, FakeSession(body))
        before = c._ledger.spent()
        with pytest.raises(ValueError):
            c.chat([{"role": "user", "content": "x" * 400}], max_tokens=400, item_id="q")
        assert c._ledger.spent() - before == pytest.approx(100 * 0.10e-6 + 400 * 0.50e-6)


def test_bad_token_counts_charge_the_estimate(tmp_path):
    s = FakeSession(_body(usage={"prompt_tokens": -1, "completion_tokens": "x"}))
    c = _client(tmp_path, s)
    r = c.chat([{"role": "user", "content": "x" * 400}], max_tokens=400, item_id="q")
    assert r.cost_usd == pytest.approx(100 * 0.10e-6 + 400 * 0.50e-6)
    assert c._ledger.spent() == pytest.approx(r.cost_usd)


def test_extra_body_cannot_override_fixed_fields(tmp_path):
    s = FakeSession(_body())
    c = _contestant(extra_body={"temperature": 1, "model": "evil", "max_tokens": 9, "messages": []})
    _client(tmp_path, s, c).chat(MSGS, max_tokens=64, item_id="q")
    p = s.calls[0]["json"]
    assert (p["temperature"], p["model"], p["max_tokens"], p["messages"]) == (
        0,
        "vendor/m",
        64,
        MSGS,
    )


def test_local_contestant_skips_the_ledger(tmp_path):
    local = _contestant(endpoint="local", base_url="http://127.0.0.1:8080/v1")
    c = _client(tmp_path, FakeSession(_body()), local, cap=0.001)
    c._ledger.add("haiku", "old", 0.5)  # an API overrun: the ledger is over the cap
    lines = c._ledger.path.read_text().splitlines()
    assert c.chat(MSGS, max_tokens=400, item_id="q").text == "A"
    failing = _client(tmp_path, FakeSession(exc=TimeoutError("t")), local, cap=0.001)
    with pytest.raises(TimeoutError):
        failing.chat(MSGS, max_tokens=400, item_id="q2")
    assert c._ledger.path.read_text().splitlines() == lines
    api = _client(tmp_path, FakeSession(_body()), cap=0.001)
    with pytest.raises(BudgetStop):
        api.chat(MSGS, max_tokens=400, item_id="q3")


def _named(name):
    return type(name, (Exception,), {})


def _charged(tmp_path, exc):
    c = _client(tmp_path, FakeSession(exc=exc))
    before = c._ledger.spent()
    with pytest.raises(type(exc)):
        c.chat([{"role": "user", "content": "x" * 400}], max_tokens=400, item_id="q")
    return c._ledger.spent() - before


def test_only_a_proven_unsent_request_is_not_charged(tmp_path):
    estimate = 100 * 0.10e-6 + 400 * 0.50e-6
    conn = _named("ConnectionError")
    max_retry = _named("MaxRetryError")
    assert _charged(tmp_path, _named("ConnectTimeout")("t")) == 0
    for cause in ("NewConnectionError", "NameResolutionError", "ConnectTimeoutError"):
        wrapped = max_retry("retries")
        wrapped.reason = _named(cause)("no connection")
        assert _charged(tmp_path, conn(wrapped)) == 0, cause
        assert _charged(tmp_path, conn(_named(cause)("direct"))) == 0, cause
    for cause in ("ProtocolError", "ReadTimeoutError", "RemoteDisconnected"):
        assert _charged(tmp_path, conn(_named(cause)("after send"))) == pytest.approx(estimate)
        wrapped = max_retry("retries")
        wrapped.reason = _named(cause)("after send")
        assert _charged(tmp_path, conn(wrapped)) == pytest.approx(estimate), cause
    assert _charged(tmp_path, conn("plain message")) == pytest.approx(estimate)
    assert _charged(tmp_path, conn()) == pytest.approx(estimate)
    read_timeout = type("ReadTimeout", (Exception,), {})
    c = _client(tmp_path, FakeSession(exc=read_timeout("slow")))
    before = c._ledger.spent()
    with pytest.raises(read_timeout):
        c.chat([{"role": "user", "content": "x" * 400}], max_tokens=400, item_id="q")
    assert c._ledger.spent() - before == pytest.approx(100 * 0.10e-6 + 400 * 0.50e-6)


def _http_error(status):
    exc = type("HTTPError", (Exception,), {})(f"{status} error")
    exc.response = SimpleNamespace(status_code=status)
    return exc


def test_stop_reason():
    for status in (401, 402, 403):
        assert stop_reason(_http_error(status), 1, 5) == "auth"
    assert stop_reason(_http_error(500), 1, 5) is None
    assert stop_reason(_http_error(429), 4, 5) is None
    assert stop_reason(RuntimeError("x"), 5, 5) == "errors"
    assert stop_reason(RuntimeError("x"), 1, 5) is None
