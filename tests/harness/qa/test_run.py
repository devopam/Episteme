"""One question run over PydanticAI ``FunctionModel`` scripted turns, and the ``ask``
command. No model server and no database."""

from __future__ import annotations

import asyncio
import builtins
import dataclasses
import hashlib
import hmac
import io
import json
import tempfile
import threading
import time
from datetime import date, datetime, timedelta, timezone

import pytest
from pydantic_ai.exceptions import ModelRequestTimeout, ModelTimeoutError
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

import episteme.config as cfg
from episteme.harness.qa import __main__ as cli
from episteme.harness.qa.answer import REMOVED_GAP
from episteme.harness.qa.evidence import EvidenceStore
from episteme.harness.qa.model import ServerNotReady
from episteme.harness.qa.run import (
    RunOverTime,
    _limit_of,
    reader_tools_factory,
    run_question,
)
from episteme.harness.qa.tools import PublicReader, QATools

TODAY = date(2026, 12, 2)
QUESTION = "Does metformin reduce liver fat in adults?"
PASSAGE = "Metformin reduced liver fat in adults with steatosis."


def _settings(**kw):
    base = dataclasses.replace(
        cfg.get_settings(),
        harness_model="m1",
        harness_base_url="http://127.0.0.1:9/v1",
        harness_max_tool_calls=24,
        harness_max_candidates=8,
        qa_max_requests=12,
        qa_question_time_s=1200,
        qa_max_subquestions=4,
        qa_max_hops=5,
        qa_answer_retries=2,
        qa_support_min_overlap=0.5,
        qa_max_descriptors=3,
        qa_min_articles=1,
        qa_tool_result_chars=6000,
        qa_hmac_key=None,
    )
    return dataclasses.replace(base, **kw)


# -- fakes -----------------------------------------------------------------------------
TERMS = [
    {"descriptor_ui": "D1", "descriptor_name": "Fatty Liver", "basis": "exact", "score": 1.0},
    {"descriptor_ui": "D2", "descriptor_name": "Metformin", "basis": "exact", "score": 1.0},
]
ARTICLE = {
    "article_id": "pmcid:PMC1",
    "source": "pmc",
    "pmid": "11",
    "pmcid": "PMC1",
    "title": "Metformin and the liver",
    "year": 2021,
    "passages": [
        {
            "ord": 2,
            "section_path": "Results",
            "kind": "paragraph",
            "text": PASSAGE,
            "score": 0.9,
            "scored_by": "cross_encoder",
        }
    ],
}


class FakeService:
    def __init__(self, terms=None, notes=None, articles=None, on_translate=None):
        self.terms = TERMS if terms is None else terms
        self.notes = notes or []
        self.articles = [ARTICLE] if articles is None else articles
        self.on_translate = on_translate
        self.questions: list[str] = []

    def translate_question(self, question):
        if self.on_translate:
            self.on_translate()
        return {"terms": [dict(t) for t in self.terms], "notes": list(self.notes)}

    def _search_passages_for(self, uis, question, include_narrower, max_articles):
        self.questions.append(question)
        return {
            "status": "searched",
            "articles": self.articles,
            "provenance": {"notes": ["terms used: " + ", ".join(uis)], "rerank_model": "m"},
        }


class FakeReader:
    def __init__(self, rows=None):
        self.rows = rows or {}

    def call(self, function, *args):
        return list(self.rows.get(function, []))


def _factory(settings, service=None, reader=None):
    def make(store):
        return QATools(reader or FakeReader(), service or FakeService(), store, settings, TODAY)

    return make


class Script:
    """Model turns in order; each is a ``ModelResponse`` or ``f(messages, info)``. Keeps
    what the model saw."""

    def __init__(self, *turns, repeat_last=False):
        self.turns = list(turns)
        self.repeat_last = repeat_last
        self.seen: list[tuple[list, AgentInfo]] = []

    def __call__(self, messages, info):
        self.seen.append((list(messages), info))
        turn = self.turns[0] if (self.repeat_last and len(self.turns) == 1) else self.turns.pop(0)
        return turn(messages, info) if callable(turn) else turn

    def model(self):
        return FunctionModel(self, model_name="scripted")

    def texts(self, i):
        """All the text the model got in request ``i`` (tool returns, retries, prompts)."""
        msgs, _ = self.seen[i]
        out = []
        for m in msgs:
            for p in getattr(m, "parts", []):
                c = getattr(p, "content", None)
                out.append(c if isinstance(c, str) else json.dumps(c, default=str))
        return "\n".join(out)


def final(**args):
    def turn(messages, info):
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, args)])

    return turn


def call(*calls):
    return ModelResponse(parts=[ToolCallPart(name, args) for name, args in calls])


LIT_PLAN = final(
    subquestions=[
        {
            "text": "liver fat",
            "kind": "literature",
            "tools": ["translate_question", "search_passages"],
        }
    ]
)
GOOD = {"text": "Metformin reduced liver fat in adults.", "cites": ["pmcid:PMC1#2"]}


def _run(script, settings=None, *, service=None, reader=None, mode="verify", clock=None):
    settings = settings or _settings()
    kw = {"clock": clock} if clock else {}
    return run_question(
        QUESTION,
        settings=settings,
        model=script.model(),
        tools_factory=_factory(settings, service, reader),
        today=TODAY,
        mode=mode,
        **kw,
    )


def kinds(result):
    return [e["kind"] for e in result.trace.to_json()["events"]]


# -- tests -----------------------------------------------------------------------------
def test_plan_rejected_then_accepted():
    bad = final(subquestions=[{"text": "x", "kind": "literature", "tools": ["run_sql"]}])
    script = Script(
        bad,
        LIT_PLAN,
        final(statements=[], gaps=[], status="no_supported_answer"),
    )
    result = _run(script)
    assert result.status == "no_supported_answer"
    assert "unknown tool run_sql" in script.texts(1)
    checks = result.trace.events("plan_check")
    assert [c["passed"] for c in checks] == [False, True]
    assert result.trace.events("plan")[0]["plan"]["subquestions"][0]["tools"] == [
        "translate_question",
        "search_passages",
    ]
    # The checked plan reaches the answer step as instructions.
    assert "search_passages" in script.seen[2][1].instructions
    assert '"liver fat"' in script.seen[2][1].instructions


def test_happy_path_translate_search_answer():
    service = FakeService()
    script = Script(
        LIT_PLAN,
        call(("translate_question", {"question": QUESTION})),
        call(("search_passages", {"descriptor_uis": ["D1"]})),
        final(statements=[GOOD], gaps=[], status="answered"),
    )
    result = _run(script, service=service)
    assert result.status == "answered"
    assert result.final is not None
    assert [s["cites"] for s in result.final.statements] == [["pmcid:PMC1#2"]]
    assert result.final.statements[0]["confidence_basis"] == ["retrieved: BM25 + MedCPT re-rank"]
    assert "[pmcid:PMC1#2]" in result.final.text
    assert service.questions == [QUESTION]  # passages re-ranked against the run's question
    k = kinds(result)
    for kind in ("settings", "question", "plan_check", "plan", "answer_check", "final", "status"):
        assert kind in k, kind
    assert k.count("model_request") == 4
    calls = result.trace.events("tool_call")
    assert [c["tool"] for c in calls] == ["translate_question", "search_passages"]
    assert all({"args", "digest", "notes", "tool_ms"} <= set(c) for c in calls)
    assert calls[1]["args"] == {"descriptor_uis": ["D1"], "include_narrower": False}
    snap = result.trace.events("settings")[0]
    assert snap["framework"].startswith("pydantic-ai 2.69")
    assert snap["settings"]["qa_max_requests"] == 12
    assert snap["settings"]["harness_disable_thinking"] is True
    assert snap["sampling"] == {"temperature": 0.0, "seed": 7}
    assert "qa_hmac_key" not in snap["settings"] and "api_reader_password" not in snap["settings"]
    assert snap["server"] is None  # no check_server result given
    status = result.trace.events("status")[0]
    assert status["status"] == "answered" and status["requests"] == 4
    assert status["tool_calls"] == 2
    json.dumps(result.trace.to_json(), default=str)  # serializable


def test_model_only_plan_goes_straight_to_the_answer():
    plan = final(subquestions=[{"text": "what is it", "kind": "model_only", "tools": []}])
    script = Script(
        plan,
        final(
            statements=[],
            gaps=[],
            status="no_supported_answer",
            background=["Hypertension is high blood pressure."],
        ),
    )
    result = _run(script)
    assert result.status == "no_supported_answer" and result.final is not None
    assert result.final.background == ["Hypertension is high blood pressure."]
    assert [c["passed"] for c in result.trace.events("plan_check")] == [True]
    assert result.trace.events("tool_call") == []
    assert len(script.seen) == 2  # plan, then answer: no retry, no tool turn
    assert "model_only" in script.seen[1][1].instructions


def test_bad_tool_args_retry_then_limit():
    def keep_failing(messages, info):
        return call(
            ("search_passages", {"descriptor_uis": ["D999"]}),  # invented UI
            ("approval_status", {"substance_key": "abc"}),  # wrong type
            ("drop_table", {"name": "x"}),  # unknown tool
        )

    script = Script(LIT_PLAN, keep_failing, repeat_last=True)
    result = _run(script, _settings(qa_max_requests=4))
    assert result.status == "limit"
    assert result.final is None
    seen = script.texts(2)
    assert "D999 did not come from translate_question" in seen
    assert "substance_key" in seen and "abc" in seen
    assert "drop_table" in seen
    limit = result.trace.events("limit")
    assert limit and limit[0]["type"] == "UsageLimitExceeded"
    assert result.trace.events("tool_refused")[0]["tool"] == "search_passages"
    retried = {e["tool"] for e in result.trace.events("retry")}
    assert {"search_passages", "approval_status", "drop_table"} <= retried
    assert "error" not in kinds(result)


def test_tool_refused_message_reaches_model():
    script = Script(
        LIT_PLAN,
        call(("label_section_text", {"article_id": "dailymed:X", "section": "34067-9"})),
        final(statements=[], gaps=[], status="no_supported_answer"),
    )
    result = _run(script)
    assert "article_id 'dailymed:X' did not come from current_label" in script.texts(2)
    refused = result.trace.events("tool_refused")
    assert refused[0]["tool"] == "label_section_text"
    assert "dailymed:X" in refused[0]["message"]  # verify keeps the full text
    assert result.status == "no_supported_answer"


def test_verify_trace_final_holds_background():
    answer = final(
        statements=[GOOD],
        gaps=[],
        status="answered",
        background=["Biguanides lower hepatic glucose output.", "See pmcid:PMC1#2 here."],
    )
    script = Script(
        LIT_PLAN,
        call(("translate_question", {"question": QUESTION})),
        call(("search_passages", {"descriptor_uis": ["D1"]})),
        answer,
        answer,
        answer,
    )
    result = _run(script)
    ev = result.trace.events("final")[0]
    assert ev["background"] == ["Biguanides lower hepatic glucose output."]
    assert [x["index"] for x in ev["background_removed"]] == [2]
    assert result.status == "answered"


def test_answer_retry_then_finalize_removes():
    bad = {"text": "Metformin causes hair loss in cats.", "cites": ["pmcid:PMC1#2"]}
    answer = final(statements=[GOOD, bad], gaps=[], status="answered")
    script = Script(
        LIT_PLAN,
        call(("translate_question", {"question": QUESTION})),
        call(("search_passages", {"descriptor_uis": ["D1"]})),
        answer,
        answer,
    )
    result = _run(script, _settings(qa_answer_retries=1))
    assert 'statement 2 ("Metformin causes hair loss in cats.")' in script.texts(4)
    assert result.status == "answered"
    assert [s["text"] for s in result.final.statements] == [GOOD["text"]]
    assert [r["index"] for r in result.final.removed] == [2]
    assert REMOVED_GAP in result.final.gaps
    checks = result.trace.events("answer_check")
    assert [(c["attempt"], c["passed"], c["accepted"]) for c in checks] == [
        (1, False, False),
        (2, False, True),
    ]
    assert result.trace.events("final")[0]["removed"][0]["text"] == bad["text"]


def test_nothing_found_gives_no_supported_answer():
    note = "no searchable terms: the question has none"
    service = FakeService(terms=[], notes=[note], articles=[])
    script = Script(
        LIT_PLAN,
        call(("translate_question", {"question": QUESTION})),
        final(statements=[], gaps=[note], status="no_supported_answer"),
    )
    result = _run(script, service=service)
    assert result.status == "no_supported_answer"
    assert result.final.statements == [] and result.final.gaps == [note]
    assert "No supported answer." in result.final.text


def test_nothing_found_missing_gap_is_retried_then_added():
    note = "no searchable terms: the question has none"
    service = FakeService(terms=[], notes=[note], articles=[])
    empty = final(statements=[], gaps=[], status="no_supported_answer")
    script = Script(
        LIT_PLAN, call(("translate_question", {"question": QUESTION})), empty, empty, empty
    )
    result = _run(script, service=service)
    assert "is missing; list it in gaps" in script.texts(3)
    assert result.status == "no_supported_answer"
    assert result.final.gaps == [note]


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def test_wall_clock_limit():
    clock = FakeClock()

    def late(messages, info):
        clock.t = 5000.0  # the plan step took too long
        return LIT_PLAN(messages, info)

    script = Script(late, final(statements=[], gaps=[], status="no_supported_answer"))
    result = _run(script, _settings(qa_question_time_s=100), clock=clock)
    assert result.status == "limit" and result.final is None
    assert result.trace.events("limit")[0]["type"] == "RunOverTime"
    assert len(script.seen) == 1  # no answer step after the limit
    assert result.seconds == 5000.0


def test_wall_clock_checked_in_each_tool():
    # Tools run in worker threads; the checks between nodes run in the event loop thread.
    # A clock that is past the deadline only in worker threads proves the check in the tool.
    main = threading.main_thread()

    def clock():
        return 0.0 if threading.current_thread() is main else 5000.0

    translated = []
    service = FakeService(on_translate=lambda: translated.append(1))
    script = Script(
        LIT_PLAN,
        call(
            ("translate_question", {"question": QUESTION}),
            ("translate_question", {"question": "liver"}),
        ),
        final(statements=[], gaps=[], status="no_supported_answer"),
    )
    result = _run(script, _settings(qa_question_time_s=100), service=service, clock=clock)
    assert result.status == "limit"
    assert result.trace.events("limit")[0]["type"] == "RunOverTime"
    assert translated == []  # no tool ran
    assert result.trace.events("tool_call") == []
    assert len(script.seen) == 2  # the model got no further request


def test_slow_model_request_is_cut_at_the_wall_clock():
    async def slow(messages, info):
        await asyncio.sleep(10)
        return LIT_PLAN(messages, info)

    settings = _settings(qa_question_time_s=1)
    t0 = time.perf_counter()
    result = run_question(
        QUESTION,
        settings=settings,
        model=FunctionModel(slow, model_name="slow"),
        tools_factory=_factory(settings),
        today=TODAY,
        mode="verify",
    )
    elapsed = time.perf_counter() - t0
    assert result.status == "limit" and result.final is None
    assert result.trace.events("limit")[0]["type"] == "RunOverTime"
    assert elapsed < 3.0


def test_tool_wrapper_checks_clock_before_the_call():
    from episteme.harness.qa.run import _Run
    from episteme.harness.qa.trace import Trace

    clock = FakeClock()
    settings = _settings(qa_question_time_s=100)
    r = _Run(QUESTION, settings, "verify", clock, Trace())
    service = FakeService()
    tools = _factory(settings, service)(r.store)
    tool = r.tool(tools, "search_passages")
    assert tool.name == "search_passages"
    clock.t = 101.0
    tools.store.allow_descriptors(["D1"])
    with pytest.raises(RunOverTime):
        tool.function(descriptor_uis=["D1"])
    assert service.questions == []  # the tool did not run


def test_limit_found_inside_an_exception_group():
    group_type = getattr(builtins, "BaseExceptionGroup", None)
    if group_type is None:
        pytest.skip("exception groups need Python 3.11")
    group = group_type("tools", [ValueError("x"), RunOverTime("limit: wall clock")])
    assert isinstance(_limit_of(group), RunOverTime)
    assert _limit_of(ValueError("x")) is None


@pytest.mark.parametrize("kind", ["transport", "request_timeout"])
def test_model_request_timeout_is_limit(kind):
    def timed_out(messages, info):
        if kind == "transport":
            raise ModelTimeoutError("scripted", "Request timed out.", phase="read")
        raise ModelRequestTimeout("scripted", 300.0)

    script = Script(timed_out)
    result = _run(script)
    assert result.status == "limit" and result.final is None
    expected = "ModelTimeoutError" if kind == "transport" else "ModelRequestTimeout"
    assert result.trace.events("limit")[0]["type"] == expected
    assert "error" not in kinds(result)
    assert isinstance(_limit_of(ModelRequestTimeout("m", 1.0)), ModelRequestTimeout)


def test_exceed_context_gives_over_context_status():
    from pydantic_ai.exceptions import ModelHTTPError

    def too_long(messages, info):
        raise ModelHTTPError(
            400,
            "scripted",
            {"error": {"type": "exceed_context_size_error", "n_ctx": 16384}},
        )

    result = _run(Script(too_long))
    assert result.status == "over_context" and result.final is None
    assert "over_context" in kinds(result) and "error" not in kinds(result)


def test_ask_digest_is_an_hmac_of_the_result_digest():
    def script():
        return Script(
            LIT_PLAN,
            call(("translate_question", {"question": QUESTION})),
            final(statements=[], gaps=[], status="no_supported_answer"),
        )

    key = "k" * 32
    settings = _settings(qa_hmac_key=key)
    verify = _run(script(), settings)
    ask = _run(script(), settings, mode="ask")
    plain = verify.trace.events("tool_call")[0]["digest"]
    keyed = ask.trace.events("tool_call")[0]["digest"]
    assert len(plain) == 16
    assert keyed == hmac.new(key.encode(), plain.encode(), hashlib.sha256).hexdigest()


def test_request_budget_is_shared_by_plan_and_answer():
    bad = final(subquestions=[{"text": "x", "kind": "literature", "tools": ["run_sql"]}])
    script = Script(
        bad,
        bad,
        LIT_PLAN,
        call(("translate_question", {"question": QUESTION})),
        final(statements=[], gaps=[], status="no_supported_answer"),
    )
    # Plan: 3 requests; answer needs 2 more; the limit is 4 for the whole question.
    result = _run(script, _settings(qa_max_requests=4))
    assert result.status == "limit"
    assert result.trace.events("status")[0]["requests"] == 4


def test_unexpected_exception_is_error_status():
    class Broken(FakeService):
        def translate_question(self, question):
            raise AssertionError("not a db error")

    script = Script(
        LIT_PLAN,
        call(("translate_question", {"question": QUESTION})),
        final(
            statements=[],
            gaps=["tool error: translate_question: not a db error"],
            status="no_supported_answer",
        ),
    )
    result = _run(script, service=Broken())
    # A tool error is a gap (Task 2), not a run error: the run goes on.
    assert result.status == "no_supported_answer"
    assert any(g.startswith("tool error: translate_question") for g in result.final.gaps)

    def boom(store):
        raise RuntimeError("factory failed")

    settings = _settings()
    result = run_question(
        QUESTION,
        settings=settings,
        model=Script().model(),
        tools_factory=boom,
        today=TODAY,
        mode="verify",
    )
    assert result.status == "error" and result.final is None
    err = result.trace.events("error")[0]
    assert err["type"] == "RuntimeError" and err["message"] == "factory failed"


# -- wiring and the ask command ----------------------------------------------------------
class FakeDB:
    """One ReaderDB stand-in: public calls, match_terms and close."""

    def __init__(self, terms_note=None):
        self.closed = False
        self.terms_note = terms_note
        self.public: list[tuple] = []

    def call_public(self, function, *args):
        self.public.append((function, *args))
        if function == "search_terms":
            return [
                (
                    "article",
                    "pmid:11",
                    "pubmed",
                    "Metformin reduced liver fat in adults",
                    2020,
                    1.0,
                    "Fatty Liver",
                    "r1",
                    "lic",
                    None,
                    "f",
                )
            ]
        return []

    def match_terms(self, question):
        rows = [
            {
                "kind": "term",
                "descriptor_ui": "D1",
                "descriptor_name": "Fatty Liver",
                "matched_text": "liver fat",
                "basis": "exact",
                "score": 1.0,
                "mesh_release": "2026",
            }
        ]
        if self.terms_note:
            rows.append({"kind": "note", "note": self.terms_note})
        return rows

    def close(self):
        self.closed = True


def test_one_reader_db_backs_reader_and_service(tmp_path):
    db = FakeDB()
    settings = _settings()
    tools = reader_tools_factory(db, settings, TODAY, tmp_path)(EvidenceStore())
    assert isinstance(tools._reader, PublicReader)
    assert tools._reader._db is db
    assert tools._service._db is db
    tools.question = QUESTION
    tools.translate_question(QUESTION)
    tools.literature_by_terms(["D1"])
    assert db.public == [("search_terms", ["D1"], None)]
    assert list(tmp_path.glob("question-*.jsonl"))  # the log goes to the given folder


def test_no_log_dir_keeps_no_question_log(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    tools = reader_tools_factory(FakeDB(), _settings(), TODAY, None)(EvidenceStore())
    tools.translate_question(QUESTION)
    assert tools._service._log_dir is None
    assert not any(p.is_file() for p in tmp_path.rglob("*"))


TOKEN = "zebrafinchtoken"


def test_ask_stores_hmac_not_text(tmp_path, monkeypatch):
    question = f"Does metformin {TOKEN} reduce liver fat?"
    tmp_root = tmp_path / "tmp"
    tmp_root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_root))
    logs_during_run: list[str] = []

    def peek_log(messages, info):
        logs_during_run.extend(
            p.read_text(encoding="utf-8") for p in tmp_root.rglob("question-*.jsonl")
        )
        return call(
            ("literature_by_terms", {"descriptor_uis": ["D1"]}),
            ("label_section_text", {"article_id": TOKEN, "section": TOKEN}),
            ("resolve_entity", {"text": TOKEN}),
            (f"drop_{TOKEN}", {}),  # an unknown tool name is model text
        )

    bad = {"text": f"Metformin {TOKEN} cures adults.", "cites": ["pmid:11", f"pmid:{TOKEN}"]}
    good = {"text": "Metformin reduced liver fat in adults.", "cites": ["pmid:11"]}
    note = f"partial: {TOKEN} not matched"
    invented_gap = f"partial: 4242 {TOKEN} rows"  # 4242 is stated nowhere
    answer = final(
        statements=[good, bad],
        gaps=[note, f"model gap {TOKEN}", invented_gap],
        status="answered",
        background=[f"General {TOKEN} knowledge.", "See pmid:11 for it."],
    )
    script = Script(
        final(
            subquestions=[
                {"text": f"{TOKEN} fat", "kind": "literature", "tools": ["translate_question"]}
            ]
        ),
        call(("translate_question", {"question": question})),
        peek_log,
        answer,
        answer,
        answer,
    )
    db = FakeDB(terms_note=note)
    settings = _settings(qa_hmac_key="k" * 32, qa_trace_dir=tmp_path / "traces")
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(
        ["ask", question],
        settings=settings,
        check=lambda s: {"models": {"data": [{"id": "m1"}]}, "props": {"build_info": "b9"}},
        model_factory=lambda s: script.model(),
        db_factory=lambda s: db,
        today=TODAY,
        # 00:30 at UTC+5 on 3 December is 19:30 UTC on 2 December.
        now=lambda: datetime(2026, 12, 3, 0, 30, tzinfo=timezone(timedelta(hours=5))),
        out=out,
        err=err,
    )
    assert code == 0, err.getvalue()
    assert db.closed
    # The console shows the answer; the stored trace does not.
    assert "Metformin reduced liver fat in adults. [pmid:11]" in out.getvalue()
    # No question log, and no temporary folder for one (R7).
    assert logs_during_run == []
    assert not list(tmp_root.rglob("*"))
    files = [p for p in (tmp_path / "traces").rglob("*") if p.is_file()]
    assert len(files) == 1 and files[0].parent.name == "2026-12-02"
    assert files[0].name.startswith("ask-193000-")
    text = files[0].read_text(encoding="utf-8")
    assert TOKEN not in text
    assert question not in text
    assert good["text"] not in text and "reduced liver fat" not in text
    trace = json.loads(text)
    kinds_ = [e["kind"] for e in trace["events"]]
    for kind in ("question", "plan", "tool_call", "tool_refused", "answer_check", "final"):
        assert kind in kinds_, kind
    snap = next(e for e in trace["events"] if e["kind"] == "settings")
    assert snap["server"]["props"] == {"build_info": "b9"}
    q = next(e for e in trace["events"] if e["kind"] == "question")
    assert set(q) == {"kind", "ms", "hmac"} and len(q["hmac"]) == 64
    retried = {e["tool"] for e in trace["events"] if e["kind"] == "retry"}
    assert "unknown" in retried and "label_section_text" in retried
    calls = [e for e in trace["events"] if e["kind"] == "tool_call"]
    assert calls[0]["args"]["question"]["label"] == "question"
    assert {"descriptor_uis": ["D1"]} == calls[1]["args"]  # non-text args stay
    fin = next(e for e in trace["events"] if e["kind"] == "final")
    (removed,) = fin["removed"]
    # A store id stays; a cite the model made up is a label and an HMAC.
    assert removed["cites"][0] == "pmid:11"
    assert removed["cites"][1]["label"] == "cite" and len(removed["cites"][1]["hmac"]) == 64
    assert fin["gaps_removed"] == [{"index": 3, "problems": [["value not stated"]]}]
    assert fin["background_count"] == 1 and fin["background_removed"] == 1
    assert "background" not in fin


def test_ask_with_short_hmac_key_exits_2():
    err = io.StringIO()
    ran = []
    code = cli.main(
        ["ask", QUESTION],
        settings=_settings(qa_hmac_key="k" * 31),
        check=lambda s: ran.append("check"),
        db_factory=lambda s: ran.append("db"),
        run=lambda *a, **k: ran.append("run"),
        err=err,
        out=io.StringIO(),
    )
    assert code == 2 and ran == []
    lines = err.getvalue().strip().splitlines()
    assert len(lines) == 1 and "32 characters" in lines[0]
    with pytest.raises(ValueError, match="32 characters"):
        run_question(
            QUESTION,
            settings=_settings(qa_hmac_key="k" * 31),
            model=Script().model(),
            tools_factory=_factory(_settings()),
            today=TODAY,
            mode="ask",
        )


def test_ask_without_hmac_key_exits_2():
    err = io.StringIO()
    ran = []
    code = cli.main(
        ["ask", QUESTION],
        settings=_settings(qa_hmac_key=None),
        check=lambda s: ran.append("check"),
        db_factory=lambda s: ran.append("db"),
        run=lambda *a, **k: ran.append("run"),
        err=err,
        out=io.StringIO(),
    )
    assert code == 2
    lines = err.getvalue().strip().splitlines()
    assert len(lines) == 1 and "EPISTEME_QA_HMAC_KEY" in lines[0]
    assert ran == []


def test_check_server_called_before_run(tmp_path):
    order: list[str] = []
    err = io.StringIO()

    def down(settings):
        order.append("check")
        raise ServerNotReady("model server not reachable at http://127.0.0.1:9/v1: refused")

    settings = _settings(qa_hmac_key="k" * 32, qa_trace_dir=tmp_path)
    code = cli.main(
        ["ask", QUESTION],
        settings=settings,
        check=down,
        db_factory=lambda s: order.append("db"),
        run=lambda *a, **k: order.append("run"),
        err=err,
        out=io.StringIO(),
    )
    assert code == 2 and order == ["check"]
    assert err.getvalue().count("\n") == 1 and "not reachable" in err.getvalue()

    order.clear()
    script = Script(LIT_PLAN, final(statements=[], gaps=[], status="no_supported_answer"))

    def run(*args, **kwargs):
        order.append("run")
        return run_question(*args, **kwargs)

    code = cli.main(
        ["ask", QUESTION],
        settings=settings,
        check=lambda s: order.append("check"),
        model_factory=lambda s: script.model(),
        db_factory=lambda s: order.append("db") or FakeDB(),
        run=run,
        today=TODAY,
        err=err,
        out=io.StringIO(),
    )
    assert code == 0 and order == ["check", "db", "run"]


def test_ask_limit_exits_1(tmp_path):
    out = io.StringIO()
    script = Script(LIT_PLAN, call(("translate_question", {"question": "q"})), repeat_last=True)
    code = cli.main(
        ["ask", QUESTION],
        settings=_settings(qa_hmac_key="k" * 32, qa_trace_dir=tmp_path, qa_max_requests=3),
        check=lambda s: None,
        model_factory=lambda s: script.model(),
        db_factory=lambda s: FakeDB(),
        today=TODAY,
        out=out,
        err=io.StringIO(),
    )
    assert code == 1
    assert "status limit" in out.getvalue() and "limit: " in out.getvalue()


@pytest.mark.parametrize("mode", ["ask", "other"])
def test_run_question_refuses_bad_mode_or_missing_key(mode):
    with pytest.raises(ValueError):
        run_question(
            QUESTION,
            settings=_settings(qa_hmac_key=None),
            model=Script().model(),
            tools_factory=_factory(_settings()),
            today=TODAY,
            mode=mode,
        )


def test_ask_mode_labels_background_retry_messages():
    from episteme.harness.qa.run import _Redactor

    msg = 'background 2 ("PMID 123 says x"): citation in background; quote in background'
    out = _Redactor("ask", "k" * 32).check_messages(
        [msg, 'background 1 ("x"): tool value in background']
    )
    assert out == [
        {"background": 2, "problems": ["citation in background", "quote in background"]},
        {"background": 1, "problems": ["tool value in background"]},
    ]
