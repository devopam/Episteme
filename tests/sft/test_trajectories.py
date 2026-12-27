"""Trajectory capture (``tool_use``): scripted harness runs, no model server, no database."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from datetime import date

import pytest
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import FunctionModel

import episteme.config as cfg
from episteme.config import LOOKUP_SOURCE_SUBSETS
from episteme.harness.qa.answer import REMOVED_GAP, FinalAnswer
from episteme.harness.qa.capture import harness_tool_schemas
from episteme.harness.qa.tools import QATools
from episteme.sft.examples import ToolQuestion
from episteme.sft.render import RENDER_MODEL, prompt_digest
from episteme.sft.trajectories import (
    capture_trajectories,
    checked_answer_messages,
    names_substance,
    question_id,
    too_close,
)

TODAY = date(2026, 12, 8)
PASSAGE = "Metformin reduced liver fat in adults with steatosis."
GOOD = {"text": "Metformin reduced liver fat in adults.", "cites": ["pmcid:PMC1#2"]}
UNKNOWN = {"text": "Metformin lowered liver fat in adults.", "cites": ["pmcid:PMC9#1"]}
VERIFICATION = [
    {"id": "lit-01", "kind": "literature", "question": "SJS", "expected_terms": ["D013262"]},
    {
        "id": "drug-01",
        "kind": "drug_fact",
        "question": "What is the approval status of metformin?",
        "substance": "metformin",
    },
    {
        "id": "drug-08",
        "kind": "drug_fact",
        "question": "Valproic acid?",
        "substance": "valproic acid",
    },
]
PLAN = {
    "subquestions": [
        {
            "text": "liver fat",
            "kind": "literature",
            "tools": ["translate_question", "search_passages"],
        }
    ]
}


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
        qa_answer_retries=0,
        qa_support_min_overlap=0.5,
        qa_max_descriptors=3,
        qa_min_articles=1,
        qa_tool_result_chars=6000,
        qa_hmac_key=None,
    )
    return dataclasses.replace(base, **kw)


def _article(source: str = "pmc", license: str | None = "CC BY") -> dict:
    return {
        "article_id": "pmcid:PMC1",
        "source": source,
        "license": license,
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
    def __init__(self, source: str = "pmc", license: str | None = "CC BY", notes=None):
        self.source = source
        self.license = license
        self.notes = list(notes or [])

    def translate_question(self, question):
        return {
            "terms": [
                {"descriptor_ui": "D1", "descriptor_name": "Fatty Liver", "basis": "exact"},
            ],
            "notes": list(self.notes),
        }

    def _search_passages_for(self, uis, question, include_narrower, max_articles):
        return {
            "status": "searched",
            "articles": [_article(self.source, self.license)],
            "provenance": {"notes": [], "rerank_model": "m"},
        }


def _claim_row(text, value, record_key, source):
    return (
        "claim",
        1,
        0,
        text,
        value,
        "mapped",
        1.0,
        "b",
        source,
        "r1",
        "f.json",
        record_key,
        "US",
        "lic",
    )


class FakeReader:
    def __init__(self, rows=None):
        self.rows = rows or {}

    def call(self, function, *args):
        return list(self.rows.get(function, []))


def _factory(settings, source="pmc", license="CC BY", rows=None, notes=None):
    def make(store):
        service = FakeService(source, license, notes)
        return QATools(FakeReader(rows), service, store, settings, TODAY)

    return make


def _final(**args):
    def turn(messages, info):
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, args)])

    return turn


def _call(name, args):
    return ModelResponse(parts=[ToolCallPart(name, args)])


def _clean_turns(answer=None):
    return [
        _final(**PLAN),
        _call("translate_question", {"question": "q"}),
        _call("search_passages", {"descriptor_uis": ["D1"]}),
        _final(**(answer or {"statements": [GOOD], "gaps": [], "status": "answered"})),
    ]


class Turns:
    """A scripted model: each question takes the next list of turns."""

    def __init__(self, *runs):
        self.turns = [t for run in runs for t in run]
        self.requests = 0

    def __call__(self, messages, info):
        self.requests += 1
        turn = self.turns.pop(0)
        return turn(messages, info) if callable(turn) else turn

    def model(self):
        return FunctionModel(self, model_name="teacher-x")


def _questions(*texts):
    return [ToolQuestion(t, "literature", f"seed {i}") for i, t in enumerate(texts)]


def _capture(
    tmp_path,
    questions,
    turns,
    *,
    source="pmc",
    license="CC BY",
    rows=None,
    notes=None,
    budget=10**9,
    settings=None,
):
    settings = settings or _settings()
    return capture_trajectories(
        questions,
        tmp_path,
        settings=settings,
        model_factory=turns.model,
        tools_factory=_factory(settings, source, license, rows, notes),
        verification=VERIFICATION,
        budget_tokens=budget,
        today=TODAY,
    )


def _lines(path):
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text("utf-8").splitlines() if line.strip()]


# -- too_close ---------------------------------------------------------------------------
def test_too_close_substance():
    q = ToolQuestion("Is Metformin approved in the EU?", "drug_fact", "metformin")
    assert too_close(q, VERIFICATION) is True
    lit = ToolQuestion("What do trials say about metformin and liver fat?", "literature", "x")
    assert too_close(lit, VERIFICATION) is True  # a substance match counts for any kind
    two_words = ToolQuestion("Does valproic acid cause pancreatitis?", "drug_fact", "x")
    assert too_close(two_words, VERIFICATION) is True
    assert too_close(ToolQuestion("Is metformins a word?", "drug_fact", "x"), VERIFICATION) is False
    other = ToolQuestion("Is lisinopril approved in the US?", "drug_fact", "lisinopril")
    assert too_close(other, VERIFICATION) is False


def test_too_close_descriptor_same_kind():
    lit = ToolQuestion("Papers indexed with D013262 on skin reactions?", "literature", "x")
    assert too_close(lit, VERIFICATION) is True
    drug = ToolQuestion("Labels indexed with D013262 on skin reactions?", "drug_fact", "x")
    assert too_close(drug, VERIFICATION) is False  # the descriptor belongs to a literature entry
    other_ui = ToolQuestion("Papers indexed with D000001?", "literature", "x")
    assert too_close(other_ui, VERIFICATION) is False


# -- capture -----------------------------------------------------------------------------
def test_capture_keeps_clean_run(tmp_path):
    q = _questions("Does it reduce liver fat in adults with steatosis?")
    out = _capture(tmp_path, q, Turns(_clean_turns()))
    assert out["kept"] == 1 and out["stopped"] is None
    records = _lines(tmp_path / "examples.jsonl")
    assert [r["lineage"]["step"] for r in records] == ["plan", "answer"]
    qid = question_id(q[0])
    for r in records:
        assert r["kind"] == "tool_use"
        assert set(r) == {"kind", "messages", "tools", "lineage"}
        lin = r["lineage"]
        assert lin["row"] == qid and lin["source"] == "tool_use"
        assert lin["teacher"] == "teacher-x"
        assert lin["sources"] == ["pmc"]
        assert lin["question_kind"] == "literature" and lin["seed"] == "seed 0"
        assert r["messages"][0]["role"] == "system"
        assert r["messages"][-1]["role"] == "assistant"
        assert any(t["function"]["name"] == "final_result" for t in r["tools"])
    for r in records:
        step = r["lineage"]["step"]
        assert r["tools"] == harness_tool_schemas(step, model_name=RENDER_MODEL)
    names = {t["function"]["name"] for t in records[1]["tools"]}
    assert {"translate_question", "search_passages"} <= names
    plan_names = {t["function"]["name"] for t in records[0]["tools"]}
    assert plan_names == {"final_result"}
    assert PASSAGE in json.dumps(records[1]["messages"])
    ledger = _lines(tmp_path / "requests.jsonl")
    paid = [e for e in ledger if e["event"] == "paid"]
    assert len(paid) == 1 and paid[0]["id"] == qid
    assert paid[0]["input_tokens"] > 0 and paid[0]["output_tokens"] > 0
    assert [e["outcome"] for e in ledger if e["event"] == "outcome"] == ["kept"]
    manifest = json.loads((tmp_path / "manifest.json").read_text("utf-8"))
    assert manifest["kind"] == "batch" and manifest["teacher"] == "teacher-x"
    assert manifest["budget_used"] == paid[0]["tokens"] > 0
    assert manifest["counts"]["kept"] == 1
    assert manifest["config"]["prompt_digest"] == prompt_digest()


def test_capture_builds_a_model_per_run(tmp_path):
    # A real model's HTTP client is bound to the event loop of its first request; each
    # run has its own loop, so a model used for a second run fails ("Event loop is
    # closed"). This model fails in the same way when it sees a second loop.
    turns = Turns(_clean_turns(), _clean_turns())
    built = []

    def factory():
        loops = []  # loop objects, not ids: a closed loop's id can be reused

        async def call(messages, info):  # async: a sync function runs in a thread
            loop = asyncio.get_running_loop()
            if loops and loops[0] is not loop:
                raise RuntimeError("Event loop is closed")
            loops.append(loop)
            return turns(messages, info)

        built.append(loops)
        return FunctionModel(call, model_name="teacher-x")

    settings = _settings()
    qs = _questions("Does it reduce liver fat?", "Does it lower the HbA1c?")
    out = capture_trajectories(
        qs,
        tmp_path,
        settings=settings,
        model_factory=factory,
        tools_factory=_factory(settings, "pmc", "CC BY", None, None),
        verification=VERIFICATION,
        budget_tokens=10**9,
        today=TODAY,
    )
    assert out["kept"] == 2 and out["rejected"]["status_error"] == 0
    assert sum(1 for loops in built if loops) == 2  # one model per run (plus the name probe)


DRUG_PLAN = {"subquestions": [{"text": "x", "kind": "drug_fact", "tools": ["resolve_entity"]}]}


def test_capture_drops_non_commercial_source(tmp_path, monkeypatch):
    # A reference lookup keeps the LOOKUP_SOURCE_SUBSETS rule: "faers" is not commercial.
    monkeypatch.setitem(LOOKUP_SOURCE_SUBSETS, "faers", "pending")
    rows = {"resolve_entity": [_claim_row("Liver drug", "1", "unii:U1", "faers")]}
    turns = Turns(
        [
            _final(**DRUG_PLAN),
            _call("resolve_entity", {"text": "liver drug"}),
            _final(statements=[], gaps=["unverified: no source"], status="no_supported_answer"),
        ]
    )
    out = _capture(tmp_path, _questions("Liver fat?"), turns, rows=rows)
    assert out["kept"] == 0 and out["rejected"]["licence"] == 1
    assert _lines(tmp_path / "examples.jsonl") == []
    outcome = [e for e in _lines(tmp_path / "requests.jsonl") if e["event"] == "outcome"]
    assert outcome[0]["reason"] == "licence"


def test_capture_drops_lookup_source_missing_from_subsets(tmp_path):
    assert "nowhere_src" not in LOOKUP_SOURCE_SUBSETS
    rows = {"resolve_entity": [_claim_row("Liver drug", "1", "unii:U1", "nowhere_src")]}
    turns = Turns(
        [
            _final(**DRUG_PLAN),
            _call("resolve_entity", {"text": "liver drug"}),
            _final(statements=[], gaps=["unverified: no source"], status="no_supported_answer"),
        ]
    )
    out = _capture(tmp_path, _questions("Liver fat?"), turns, rows=rows)
    assert out["rejected"]["licence"] == 1 and out["kept"] == 0


def test_capture_literature_licence_is_per_row(tmp_path):
    # "pmc" is not in LOOKUP_SOURCE_SUBSETS: article evidence is licensed by its row licence.
    assert "pmc" not in LOOKUP_SOURCE_SUBSETS
    out = _capture(tmp_path, _questions("Liver fat?"), Turns(_clean_turns()), license="CC0")
    assert out["kept"] == 1
    lineage = _lines(tmp_path / "examples.jsonl")[0]["lineage"]
    assert lineage["licenses"] == ["CC0"]


def test_capture_drops_open_metadata_abstract(tmp_path):
    out = _capture(
        tmp_path, _questions("Liver fat?"), Turns(_clean_turns()), source="pubmed", license="NLM"
    )
    assert out["rejected"]["licence"] == 1 and out["kept"] == 0


def test_capture_drops_non_commercial_passage_licence(tmp_path):
    out = _capture(tmp_path, _questions("Liver fat?"), Turns(_clean_turns()), license="CC BY-NC")
    assert out["rejected"]["licence"] == 1 and out["kept"] == 0


@pytest.mark.parametrize("license", [None, "", "unknown", "Unknown"])
def test_capture_keeps_passage_with_no_marked_licence(tmp_path, license):
    # Owner 2026-12-18: a licence that marks no rights is accepted with commercial.
    out = _capture(tmp_path, _questions("Liver fat?"), Turns(_clean_turns()), license=license)
    assert out["kept"] == 1 and out["rejected"]["licence"] == 0
    lineage = _lines(tmp_path / "examples.jsonl")[0]["lineage"]
    assert lineage["licenses"] == [str(license)]


@pytest.mark.parametrize("license", ["CC BY-NC", "CC BY-NC-SA", "text_mining", "NLM", "other"])
def test_capture_drops_passage_with_a_marked_non_commercial_licence(tmp_path, license):
    out = _capture(tmp_path, _questions("Liver fat?"), Turns(_clean_turns()), license=license)
    assert out["rejected"]["licence"] == 1 and out["kept"] == 0


def _final_args(record):
    calls = [
        c
        for m in record["messages"]
        if m["role"] == "assistant"
        for c in m.get("tool_calls") or []
        if c["function"]["name"] == "final_result"
    ]
    return json.loads(calls[-1]["function"]["arguments"])


def test_capture_keeps_checked_answer_when_a_statement_is_removed(tmp_path):
    # qa_answer_retries=0: the failing answer is accepted and finalize removes the statement.
    answer = {"statements": [GOOD, UNKNOWN], "gaps": [], "status": "answered"}
    out = _capture(tmp_path, _questions("Liver fat?"), Turns(_clean_turns(answer)))
    assert out["kept"] == 1 and out["kept_trimmed"] == 1
    assert out["rejected"]["statements_removed"] == 0
    plan, ans = _lines(tmp_path / "examples.jsonl")
    args = _final_args(ans)
    assert args["statements"] == [GOOD] and args["status"] == "answered"
    assert args["gaps"] == [] and REMOVED_GAP not in json.dumps(ans["messages"])
    assert UNKNOWN["cites"][0] not in json.dumps(args)
    assert ans["lineage"]["trimmed"] == {"statements": 1, "gaps": 0, "background": 0}
    assert plan["lineage"]["trimmed"] == ans["lineage"]["trimmed"]
    manifest = json.loads((tmp_path / "manifest.json").read_text("utf-8"))
    assert manifest["counts"]["kept_trimmed"] == 1


def test_capture_clean_run_has_no_trimmed_lineage(tmp_path):
    out = _capture(tmp_path, _questions("Liver fat?"), Turns(_clean_turns()))
    assert out["kept"] == 1 and out["kept_trimmed"] == 0
    assert all("trimmed" not in r["lineage"] for r in _lines(tmp_path / "examples.jsonl"))


def test_capture_drops_run_with_every_statement_removed(tmp_path):
    answer = {"statements": [UNKNOWN], "gaps": [], "status": "answered"}
    out = _capture(tmp_path, _questions("Liver fat?"), Turns(_clean_turns(answer)))
    assert out["kept"] == 0 and out["rejected"]["statements_removed"] == 1
    assert _lines(tmp_path / "examples.jsonl") == []


def _answer_messages(args):
    call = {"id": "c1", "type": "function"}
    call["function"] = {"name": "final_result", "arguments": json.dumps(args)}
    return [
        {"role": "system", "content": "s"},
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": None, "tool_calls": [call]},
    ]


def _checked(statements, removed=(), gaps=(), gaps_removed=(), background=(), bg_removed=()):
    """A FinalAnswer as finalize builds it: ``gaps`` are the model's own kept gaps."""
    return FinalAnswer(
        statements=[{"text": t} for t in statements],
        removed=[{"index": i} for i in removed],
        gaps=list(gaps),
        status="answered" if statements else "no_supported_answer",
        gaps_removed=[{"index": i} for i in gaps_removed],
        background=list(background),
        background_removed=[{"index": i} for i in bg_removed],
    )


def _args_of(messages):
    return json.loads(messages[-1]["tool_calls"][0]["function"]["arguments"])


def test_checked_answer_messages_drops_indexed_items():
    args = {
        "statements": [{"text": "a", "cites": ["x"]}, {"text": "b", "cites": ["y"]}],
        "gaps": ["g1", "g2"],
        "status": "answered",
        "background": ["k1", "k2"],
    }
    msgs = _answer_messages(args)
    final = _checked(["a"], [2], gaps=["g2"], gaps_removed=[1], background=["k2"], bg_removed=[1])
    out, changed = checked_answer_messages(msgs, final)
    assert changed is True
    assert _args_of(out) == {
        "statements": [{"text": "a", "cites": ["x"]}],
        "gaps": ["g2"],
        "status": "answered",
        "background": ["k2"],
    }
    assert ", " not in out[-1]["tool_calls"][0]["function"]["arguments"]  # compact JSON
    assert _args_of(msgs) == args  # the input is not changed


def test_checked_answer_messages_keeps_a_clean_call_unchanged():
    args = {"statements": [{"text": "a", "cites": ["x"]}], "gaps": [], "status": "answered"}
    msgs = _answer_messages(args)
    out, changed = checked_answer_messages(msgs, _checked(["a"]))
    assert changed is False and out == msgs


def test_checked_answer_messages_rewrites_a_status_that_differs():
    args = {
        "statements": [{"text": "a", "cites": ["x"]}],
        "gaps": ["g"],
        "status": "no_supported_answer",
    }
    out, changed = checked_answer_messages(_answer_messages(args), _checked(["a"], gaps=["g"]))
    assert changed is True and _args_of(out)["status"] == "answered"


@pytest.mark.parametrize(
    "args, final",
    [
        # counts that do not match
        (
            {"statements": [{"text": "a", "cites": ["x"]}], "gaps": [], "status": "answered"},
            _checked(["a"], [2]),
        ),
        # same count, other text (another call than the one finalize saw)
        (
            {"statements": [{"text": "b", "cites": ["x"]}], "gaps": [], "status": "answered"},
            _checked(["a"]),
        ),
        # the kept gaps are not the model's own gaps of finalize
        (
            {
                "statements": [{"text": "a", "cites": ["x"]}],
                "gaps": ["g1", "g2"],
                "status": "answered",
            },
            _checked(["a"], gaps=[], gaps_removed=[1]),
        ),
        # background that does not match
        (
            {"statements": [], "gaps": ["g"], "status": "no_supported_answer", "background": ["k"]},
            _checked([], gaps=["g"]),
        ),
        # a statement without text
        ({"statements": [{"cites": ["x"]}], "gaps": [], "status": "answered"}, _checked(["a"])),
    ],
)
def test_checked_answer_messages_refuses_a_mismatch(args, final):
    assert checked_answer_messages(_answer_messages(args), final) is None


def test_checked_answer_messages_refuses_a_bad_call():
    final = _checked(["a"])
    assert checked_answer_messages([{"role": "user", "content": "q"}], final) is None
    msgs = _answer_messages({})
    msgs[-1]["tool_calls"][0]["function"]["arguments"] = "{not json"
    assert checked_answer_messages(msgs, final) is None
    msgs[-1]["tool_calls"][0]["function"]["arguments"] = "[1, 2]"
    assert checked_answer_messages(msgs, final) is None
    two = _answer_messages(
        {"statements": [{"text": "a", "cites": ["x"]}], "gaps": [], "status": "answered"}
    )
    two[-1]["tool_calls"].append(json.loads(json.dumps(two[-1]["tool_calls"][0])))
    assert checked_answer_messages(two, final) is None  # two final_result calls


def test_capture_drops_a_turn_with_two_final_calls(tmp_path):
    # pydantic-ai takes the first valid call; the record must not hold the other one.
    first = {"statements": [GOOD, UNKNOWN], "gaps": [], "status": "answered"}
    second = {"statements": [GOOD, GOOD], "gaps": [], "status": "answered"}

    def two_calls(messages, info):
        name = info.output_tools[0].name
        return ModelResponse(parts=[ToolCallPart(name, first), ToolCallPart(name, second)])

    turns = Turns(_clean_turns()[:3] + [two_calls])
    out = _capture(tmp_path, _questions("Liver fat?"), turns)
    assert out["kept"] == 0 and out["rejected"]["answer_mismatch"] == 1
    assert _lines(tmp_path / "examples.jsonl") == []
    ledger = _lines(tmp_path / "requests.jsonl")
    assert [e.get("reason") for e in ledger if e["event"] == "outcome"] == ["answer_mismatch"]


def test_capture_trims_after_a_refused_attempt(tmp_path):
    # qa_answer_retries=1: the first attempt is refused (retry prompt), the second is the
    # last allowed one and is accepted while it still fails; finalize removes UNKNOWN.
    bad = {"statements": [GOOD, UNKNOWN], "gaps": [], "status": "answered"}
    turns = Turns(_clean_turns(bad) + [_final(**bad)])
    out = _capture(
        tmp_path, _questions("Liver fat?"), turns, settings=_settings(qa_answer_retries=1)
    )
    assert out["kept"] == 1 and out["kept_trimmed"] == 1
    _plan, ans = _lines(tmp_path / "examples.jsonl")
    finals = [
        c
        for m in ans["messages"]
        if m["role"] == "assistant"
        for c in m.get("tool_calls") or []
        if c["function"]["name"] == "final_result"
    ]
    assert len(finals) == 1  # the refused attempt is gone
    assert json.loads(finals[0]["function"]["arguments"])["statements"] == [GOOD]
    assert "PMC9" not in json.dumps(ans["messages"])


def test_capture_trims_a_background_item(tmp_path):
    # A background item that holds an evidence id fails background_findings.
    answer = {
        "statements": [GOOD],
        "gaps": [],
        "status": "answered",
        "background": ["Fatty liver is common.", "See pmcid:PMC1#2 for the trial."],
    }
    out = _capture(tmp_path, _questions("Liver fat?"), Turns(_clean_turns(answer)))
    assert out["kept"] == 1 and out["kept_trimmed"] == 1
    _plan, ans = _lines(tmp_path / "examples.jsonl")
    assert _final_args(ans)["background"] == ["Fatty liver is common."]
    assert ans["lineage"]["trimmed"] == {"statements": 0, "gaps": 0, "background": 1}


def test_capture_removed_statement_does_not_hide_a_missing_tool_note(tmp_path):
    answer = {"statements": [GOOD, UNKNOWN], "gaps": [], "status": "answered"}
    out = _capture(
        tmp_path,
        _questions("Liver fat?"),
        Turns(_clean_turns(answer)),
        notes=["unmatched: steatosis"],
    )
    assert out["kept"] == 0 and out["rejected"]["gaps_missing"] == 1


def test_capture_manifest_names_the_answer_policy(tmp_path):
    _capture(tmp_path, _questions("Liver fat?"), Turns(_clean_turns()))
    manifest = json.loads((tmp_path / "manifest.json").read_text("utf-8"))
    assert manifest["config"]["answer_policy"] == "checked_answer"


def test_capture_drops_no_supported_answer_without_gap(tmp_path):
    answer = {"statements": [], "gaps": [], "status": "no_supported_answer"}
    out = _capture(tmp_path, _questions("Liver fat?"), Turns(_clean_turns(answer)))
    assert out["rejected"]["no_supported_answer_without_gap"] == 1 and out["kept"] == 0


def test_capture_too_close_runs_nothing(tmp_path):
    turns = Turns(_clean_turns())
    q = [ToolQuestion("Is metformin approved?", "drug_fact", "metformin")]
    out = _capture(tmp_path, q, turns)
    assert out["rejected"]["too_close"] == 1 and turns.requests == 0
    assert not any(e["event"] == "paid" for e in _lines(tmp_path / "requests.jsonl"))


def test_capture_status_limit(tmp_path):
    settings = _settings(qa_max_requests=2)
    turns = Turns(
        [
            _final(**PLAN),
            _call("translate_question", {"question": "q"}),
            _call("search_passages", {"descriptor_uis": ["D1"]}),
        ]
    )
    out = _capture(tmp_path, _questions("Liver fat?"), turns, settings=settings)
    assert out["rejected"]["status_limit"] == 1 and out["kept"] == 0
    paid = [e for e in _lines(tmp_path / "requests.jsonl") if e["event"] == "paid"]
    assert paid[0]["limit"]["type"] == "UsageLimitExceeded" and paid[0]["limit"]["reason"]
    outcome = [e for e in _lines(tmp_path / "requests.jsonl") if e["event"] == "outcome"]
    assert outcome[0]["reason"] == "status_limit"
    assert outcome[0]["detail"] == "the run ended at a limit"


def test_capture_over_context_has_its_own_reason(tmp_path):
    from pydantic_ai.exceptions import ModelHTTPError

    def too_long(messages, info):
        raise ModelHTTPError(400, "teacher-x", {"error": {"type": "exceed_context_size_error"}})

    turns = Turns([_final(**PLAN), too_long])
    out = _capture(tmp_path, _questions("Liver fat?"), turns)
    assert out["rejected"]["over_context"] == 1 and out["rejected"]["status_error"] == 0
    assert out["kept"] == 0


def test_capture_budget_stop(tmp_path):
    qs = _questions("Liver fat one?", "Liver fat two?", "Liver fat three?")
    first = _capture(tmp_path / "probe", qs[:1], Turns(_clean_turns()))
    one_run = first["budget_used"]
    assert one_run > 0
    # Room for one run, not for one more of the same mean size.
    turns = Turns(_clean_turns(), _clean_turns(), _clean_turns())
    out = _capture(tmp_path / "b", qs, turns, budget=one_run + one_run // 2)
    assert out["stopped"] == "budget"
    assert out["kept"] == 1
    records = _lines(tmp_path / "b" / "examples.jsonl")
    assert len(records) == 2  # one whole pair, no partial record
    assert {r["lineage"]["row"] for r in records} == {question_id(qs[0])}
    manifest = json.loads((tmp_path / "b" / "manifest.json").read_text("utf-8"))
    assert manifest["stopped"] == "budget"


def test_capture_resume_skips_ledger_ids(tmp_path):
    qs = _questions("Liver fat one?", "Liver fat two?")
    first = _capture(tmp_path, qs[:1], Turns(_clean_turns()))
    assert first["kept"] == 1
    turns = Turns(_clean_turns())
    second = _capture(tmp_path, qs, turns)
    assert second["skipped_done"] == 1 and second["kept"] == 1
    assert second["kept_before"] == 1
    records = _lines(tmp_path / "examples.jsonl")
    assert len(records) == 4
    assert [r["lineage"]["row"] for r in records] == [question_id(q) for q in qs for _ in (0, 1)]
    paid = [e for e in _lines(tmp_path / "requests.jsonl") if e["event"] == "paid"]
    assert [e["id"] for e in paid] == [question_id(q) for q in qs]
    assert (tmp_path / "manifest.run-001.json").exists()


def test_capture_refuses_out_dir_of_another_kind(tmp_path):
    (tmp_path / "examples.jsonl").write_text(json.dumps({"kind": "grounded_qa"}) + "\n", "utf-8")
    with pytest.raises(ValueError, match="grounded_qa"):
        _capture(tmp_path, _questions("Liver fat?"), Turns(_clean_turns()))


def test_question_id_is_stable():
    a = ToolQuestion("Q?", "literature", "s")
    assert question_id(a) == question_id(ToolQuestion("Q?", "literature", "s"))
    assert question_id(a) != question_id(ToolQuestion("Q?", "drug_fact", "s"))


def test_capture_drops_run_whose_model_left_out_a_gap(tmp_path):
    # The tool gives a gap note; the model's answer omits it, finalize adds it. The
    # captured messages hold the answer without it, so the run is dropped.
    out = _capture(
        tmp_path,
        _questions("Liver fat?"),
        Turns(_clean_turns()),
        notes=["unmatched: steatosis"],
    )
    assert out["rejected"]["gaps_missing"] == 1 and out["kept"] == 0
    assert _lines(tmp_path / "examples.jsonl") == []
    manifest = json.loads((tmp_path / "manifest.json").read_text("utf-8"))
    assert manifest["counts"]["rejected_gaps_missing"] == 1


def test_capture_keeps_run_whose_model_names_the_gap(tmp_path):
    answer = {"statements": [GOOD], "gaps": ["unmatched: steatosis"], "status": "answered"}
    out = _capture(
        tmp_path,
        _questions("Liver fat?"),
        Turns(_clean_turns(answer)),
        notes=["unmatched: steatosis"],
    )
    assert out["kept"] == 1


def test_no_supported_answer_with_only_added_gap_is_gaps_missing(tmp_path):
    answer = {"statements": [], "gaps": [], "status": "no_supported_answer"}
    out = _capture(
        tmp_path,
        _questions("Liver fat?"),
        Turns(_clean_turns(answer)),
        notes=["unmatched: steatosis"],
    )
    assert out["rejected"]["gaps_missing"] == 1
    assert out["rejected"]["no_supported_answer_without_gap"] == 0


def test_names_substance_whole_word():
    excluded = {"metformin", "valproic acid"}
    assert names_substance("Metformin Hydrochloride", excluded)
    assert names_substance("METFORMIN", excluded)
    assert names_substance("Valproic Acid Sodium", excluded)
    assert not names_substance("Metforminol", excluded)
    assert not names_substance("Valproic", excluded)
    assert not names_substance("Lisinopril", excluded)


def test_verification_elements_include_fallback():
    from episteme.sft.trajectories import verification_elements

    ver = [{"expected_elements": ["HP:0001319"], "fallback_elements": ["hp:0001252"]}]
    assert verification_elements(ver) == {"HP:0001319", "HP:0001252"}
