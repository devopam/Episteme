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


def test_build_model_sends_thinking_off_when_enabled():
    m = qa_model.build_model(_settings(harness_disable_thinking=True))
    assert m.settings["extra_body"] == {"chat_template_kwargs": {"enable_thinking": False}}
    assert m.settings["temperature"] == 0.0
    assert m.settings["seed"] == 7
    assert m.settings["timeout"] == 77.0


def test_build_model_has_no_extra_body_when_disabled():
    m = qa_model.build_model(_settings(harness_disable_thinking=False))
    assert "extra_body" not in m.settings
    assert m.settings["timeout"] == 77.0


def test_check_server_accepts_and_returns_the_server_snapshot():
    seen = []
    models = {"object": "list", "data": [{"id": "other"}, {"id": "m1"}]}

    def get(url, timeout):
        seen.append(url)
        if url.endswith("/props"):
            return {"build_info": "b12402-abc", "model_path": "q.gguf", "chat_template": "t"}
        return models

    snap = qa_model.check_server(_settings(), get=get)
    assert seen == ["http://127.0.0.1:9/v1/models", "http://127.0.0.1:9/props"]
    assert snap == {"models": models, "props": {"build_info": "b12402-abc", "model_path": "q.gguf"}}


def test_check_server_ignores_a_failing_props_page():
    def get(url, timeout):
        if url.endswith("/props"):
            raise OSError("404 Not Found")
        return {"data": [{"id": "m1"}]}

    snap = qa_model.check_server(_settings(), get=get)
    assert snap == {"models": {"data": [{"id": "m1"}]}, "props": {}}
    # A base URL without /v1: /props on the same root.
    seen = []

    def record(url, timeout):
        seen.append(url)
        return {"data": [{"id": "m1"}]}

    qa_model.check_server(_settings(harness_base_url="http://127.0.0.1:9/"), get=record)
    assert seen == ["http://127.0.0.1:9/models", "http://127.0.0.1:9/props"]


def test_check_server_refuses_a_file_url():
    # The real HTTP getter refuses any scheme but http and https, before opening anything.
    with pytest.raises(qa_model.ServerNotReady) as e:
        qa_model.check_server(_settings(harness_base_url="file:///C:/Windows/win.ini"))
    assert "http:// or https://" in str(e.value)
    assert len(str(e.value).splitlines()) == 1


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


TEACHER_KEY = "sk-teacher-secret-abcdef0123456789"


def _teacher(**kw):
    base = {
        "teacher_base_url": "http://teacher.invalid/v1",
        "teacher_api_key": TEACHER_KEY,
        "teacher_model": "t1",
        "teacher_request_timeout_s": 55,
    }
    return _settings(**{**base, **kw})


def test_build_teacher_model_needs_key():
    with pytest.raises(ValueError) as exc:
        qa_model.build_teacher_model(_teacher(teacher_api_key=None))
    assert "EPISTEME_TEACHER_API_KEY" in str(exc.value)
    with pytest.raises(ValueError) as exc:
        qa_model.build_teacher_model(_teacher(teacher_api_key=""))
    assert "EPISTEME_TEACHER_API_KEY" in str(exc.value)
    with pytest.raises(ValueError) as exc:
        qa_model.build_teacher_model(_teacher(teacher_base_url=None))
    assert "TEACHER_BASE_URL" in str(exc.value)
    assert TEACHER_KEY not in str(exc.value)


def test_build_teacher_model_no_thinking_body():
    # The harness switch must not reach the teacher: no extra_body, whatever it says.
    m = qa_model.build_teacher_model(_teacher(harness_disable_thinking=True))
    assert m.model_name == "t1"
    assert str(m.client.base_url).rstrip("/") == "http://teacher.invalid/v1"
    assert "extra_body" not in m.settings
    assert m.settings["temperature"] == 0.0
    assert m.settings["seed"] == 7
    assert m.settings["timeout"] == 55.0
    assert m.client.max_retries == 0
    assert TEACHER_KEY not in repr(m) and TEACHER_KEY not in str(m)
