from __future__ import annotations

import dataclasses

import pytest

import episteme.config as cfg
from episteme.harness.qa import model as qa_model


def _settings(**kw):
    base = dataclasses.replace(
        cfg.get_settings(),
        harness_base_url="http://127.0.0.1:9/v1",
        harness_model="m1",
        harness_request_timeout_s=77,
    )
    return dataclasses.replace(base, **kw)


def test_build_model_uses_settings():
    m = qa_model.build_model(_settings())
    assert m.model_name == "m1"
    assert str(m.client.base_url).rstrip("/") == "http://127.0.0.1:9/v1"
    assert m.settings["temperature"] == 0.0
    assert m.settings["seed"] == 7
    assert m.settings["timeout"] == 77.0
    assert m.client.max_retries == 0  # the run's limits are the one retry policy
    assert qa_model.MODEL_SETTINGS == {"temperature": 0.0, "seed": 7}


def test_check_server_accepts():
    seen = []

    def get(url, timeout):
        seen.append(url)
        return {"data": [{"id": "other"}, {"id": "m1"}]}

    qa_model.check_server(_settings(), get=get)
    assert seen == ["http://127.0.0.1:9/v1/models"]


def test_check_server_refuses():
    def down(url, timeout):
        raise OSError("connection refused\nsecond line")

    with pytest.raises(qa_model.ServerNotReady) as e1:
        qa_model.check_server(_settings(), get=down)
    assert "\n" not in str(e1.value) and "refused" in str(e1.value)

    with pytest.raises(qa_model.ServerNotReady) as e2:
        qa_model.check_server(_settings(), get=lambda u, t: {"data": [{"id": "other"}]})
    assert "m1" in str(e2.value) and "\n" not in str(e2.value)

    with pytest.raises(qa_model.ServerNotReady):
        qa_model.check_server(_settings(), get=lambda u, t: {"unexpected": 1})
