"""Live smoke test: one literature question against the model server and the database.

Skipped unless the model server serves the configured model and the reader role can
connect. The operator starts the server (spec 5.7)."""

from __future__ import annotations

import json
from datetime import date

import pytest

import episteme.config as cfg
from episteme.harness.qa.model import ServerNotReady, build_model, check_server
from episteme.harness.qa.run import reader_tools_factory, run_question

pytestmark = pytest.mark.live


def test_live_one_question(tmp_path):
    settings = cfg.get_settings()
    try:
        server = check_server(settings)
    except ServerNotReady as exc:
        pytest.skip(str(exc))
    from episteme.reference.question_mcp import ReaderDB, reader_conninfo

    try:
        conninfo = reader_conninfo(settings)
    except cfg.ConfigError as exc:
        pytest.skip(str(exc))
    db = ReaderDB(conninfo, settings.passage_statement_timeout_s)
    today = date.today()
    try:
        result = run_question(
            "metformin and lactic acidosis",
            settings=settings,
            model=build_model(settings),
            tools_factory=reader_tools_factory(db, settings, today, tmp_path / "question_log"),
            today=today,
            mode="verify",
            server=server,
        )
    finally:
        db.close()
    path = result.trace.write(tmp_path / "trace.json")
    trace = json.loads(path.read_text(encoding="utf-8"))
    kinds = [e["kind"] for e in trace["events"]]
    assert result.status in ("answered", "no_supported_answer"), trace["events"][-3:]
    for kind in ("settings", "question", "plan", "model_request", "final", "status"):
        assert kind in kinds, kind
    assert result.final is not None
    for s in result.final.statements:
        assert s["cites"] and all(s["confidence_basis"])
