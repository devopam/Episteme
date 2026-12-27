"""Scores per question, the stage-close gate (spec 6.2, 6.3) and the verify command."""

from __future__ import annotations

import dataclasses
import io
import json
from datetime import UTC, date, datetime

import pytest

import episteme.config as cfg
from episteme.harness.qa import __main__ as cli
from episteme.harness.qa.answer import Answer, FinalAnswer, finalize
from episteme.harness.qa.build_facts import dump_set
from episteme.harness.qa.evidence import EvidenceStore
from episteme.harness.qa.model import ServerNotReady
from episteme.harness.qa.run import RunResult
from episteme.harness.qa.score import fact_carried, gate, score_question
from episteme.harness.qa.trace import Trace

TODAY = date(2026, 12, 2)
QUESTION = "How many FAERS reports named metformin from 2024-01-01 to 2024-12-31?"
GAP = "capped: 3 of 9 candidates"

FACTS = [
    {"tool": "faers_counts", "id": "faers_counts:q:1", "value": "120", "text": "2024Q1: 120"},
    {"tool": "faers_counts", "id": "faers_counts:q:3", "value": "80", "text": "2024Q3: 80"},
]
DRUG = {
    "id": "drug-01",
    "kind": "drug_fact",
    "question": QUESTION,
    "substance": "metformin",
    "expected_tools": ["resolve_entity", "faers_counts"],
    "period": {"from": "2024-01-01", "to": "2024-12-31"},
    "required_facts": FACTS,
    "facts_as_of": "2026-12-01",
}
LIT = {
    "id": "lit-01",
    "kind": "literature",
    "question": "SJS",
    "expected_terms": ["D013262"],
    "expected_tools": ["translate_question", "search_passages"],
}


def _store() -> EvidenceStore:
    store = EvidenceStore()

    def add(tool, key, text, value):
        prov = {"source": "src", "release": "r1", "record_key": key, "value": value}
        store.add_claim(tool, key, "claim", text, prov, "fetched")

    add("faers_counts", "q:1", "2024Q1: 120 reports name metformin as suspect", "120")
    add(
        "faers_counts", "q:2", "2024Q2: 95 reports name metformin as suspect, 120 in any role", "95"
    )
    add("faers_counts", "q:3", "2024Q3: 80 reports name metformin as suspect", "80")
    add("faers_counts", "q:4", "2024Q4: 120 reports name metformin as suspect", "120")
    add("trials", "NCT1", "Metformin trial: 120 reports suspect adults", "NCT1")
    store.add_note("resolve_entity", GAP)
    return store


def _result(statements, *, calls=None, gaps=(), status="answered", final=True) -> RunResult:
    trace = Trace()
    store = _store()
    for c in calls or []:
        trace.event("tool_call", **{"args": {}, "notes": [], **c})
        for n in c.get("notes") or []:
            store.add_note(c["tool"], n)  # the store holds the notes the trace shows
    fin = None
    if final:
        answer = Answer(statements=statements, gaps=list(gaps), status=status)
        fin = finalize(answer, store, QUESTION, 0.5)
    run_status = fin.status if fin is not None else status
    return RunResult(status=run_status, final=fin, trace=trace, seconds=12.5)


DRUG_CALLS = [
    {"tool": "resolve_entity", "args": {"text": " Metformin "}, "notes": [GAP]},
    {"tool": "faers_counts", "args": {"substance_key": 7}, "notes": []},
]
CARRY_120 = {
    "text": "In 2024Q1, 120 reports name metformin as suspect.",
    "cites": ["faers_counts:q:1"],
}


def test_score_tools_ok_and_terms_ok():
    s = score_question(DRUG, _result([CARRY_120], calls=DRUG_CALLS))
    assert s["tools_ok"] and s["terms_ok"]
    assert s["tools_used"] == ["faers_counts", "resolve_entity"]
    assert s["terms_used"] == ["metformin"]
    # A refused call has no tool_call event: the tool did not run.
    s = score_question(DRUG, _result([CARRY_120], calls=DRUG_CALLS[:1]))
    assert not s["tools_ok"] and s["terms_ok"]
    # No recorded key: the substance name in a resolve_entity text (case ignored).
    other = [{"tool": "resolve_entity", "args": {"text": "Metformin Hydrochloride"}}]
    s = score_question(DRUG, _result([CARRY_120], calls=other + DRUG_CALLS[1:]))
    assert s["tools_ok"] and s["terms_ok"]
    other = [{"tool": "resolve_entity", "args": {"text": "aspirin"}}]
    s = score_question(DRUG, _result([CARRY_120], calls=other + DRUG_CALLS[1:]))
    assert s["tools_ok"] and not s["terms_ok"]
    # A recorded key: a lookup must use it, whatever the resolve text.
    keyed = {**DRUG, "substance_key": 7}
    other = [{"tool": "resolve_entity", "args": {"text": "glucophage"}}]
    assert score_question(keyed, _result([CARRY_120], calls=other + DRUG_CALLS[1:]))["terms_ok"]
    wrong_key = [DRUG_CALLS[0], {"tool": "faers_counts", "args": {"substance_key": 8}}]
    assert not score_question(keyed, _result([CARRY_120], calls=wrong_key))["terms_ok"]

    lit_calls = [
        {"tool": "translate_question", "args": {"question": "SJS"}},
        {"tool": "search_passages", "args": {"descriptor_uis": ["d013262", "D000493"]}},
    ]
    s = score_question(LIT, _result([], calls=lit_calls, status="no_supported_answer"))
    assert s["tools_ok"] and s["terms_ok"]
    assert s["terms_used"] == ["D000493", "D013262"]
    assert s["facts_carried"] is None  # literature items have no required facts
    s = score_question(LIT, _result([], calls=lit_calls[:1], status="no_supported_answer"))
    assert not s["tools_ok"] and not s["terms_ok"]


def test_score_facts_carried():
    s = score_question(DRUG, _result([CARRY_120], calls=DRUG_CALLS))
    assert s["facts_carried"] == 0.5
    both = [
        CARRY_120,
        {"text": "In 2024Q3, 80 reports name metformin as suspect.", "cites": ["faers_counts:q:3"]},
    ]
    assert score_question(DRUG, _result(both, calls=DRUG_CALLS))["facts_carried"] == 1.0
    # No answer, or no frozen facts: 0.0.
    assert score_question(DRUG, _result([], final=False, status="limit"))["facts_carried"] == 0.0
    no_facts = {**DRUG, "required_facts": []}
    assert score_question(no_facts, _result([CARRY_120]))["facts_carried"] == 0.0


def test_score_fact_present_without_its_citation_is_not_carried():
    # 120 is in the kept statement, but it cites a trial record, not the FAERS count.
    st = {"text": "Metformin: 120 reports name it as suspect.", "cites": ["trials:NCT1"]}
    result = _result([st], calls=DRUG_CALLS)
    assert [k["text"] for k in result.final.statements] == [st["text"]]  # kept
    assert score_question(DRUG, result)["facts_carried"] == 0.0


def test_score_same_tool_same_value_other_record_is_carried():
    # Ruling R17: q:4 is a FAERS count with the same value 120; the fact's example id is
    # q:1, but any record of the fact's tool that states the value carries it.
    st = {
        "text": "In 2024Q4, 120 reports name metformin as suspect.",
        "cites": ["faers_counts:q:4"],
    }
    result = _result([st], calls=DRUG_CALLS)
    assert len(result.final.statements) == 1  # kept
    assert score_question(DRUG, result)["facts_carried"] == 0.5
    # The same holds when the value is in the text of another record (q:2: "120 in any
    # role", its own value is 95).
    st = {"text": "120 reports name metformin in any role.", "cites": ["faers_counts:q:2"]}
    result = _result([st], calls=DRUG_CALLS)
    assert len(result.final.statements) == 1  # kept
    assert score_question(DRUG, result)["facts_carried"] == 0.5


def test_fact_value_only_in_an_uncited_record_is_not_carried():
    # 120 is in the statement, but the cited q:3 states 80; q:1 and q:4 (120) are not cited.
    st = [
        {
            "text": "In 2024Q3, 120 reports name metformin as suspect.",
            "cites": ["faers_counts:q:3"],
            "provenance": [{"id": "faers_counts:q:3", "record_key": "q:3", "value": "80"}],
            "evidence": [
                {
                    "id": "faers_counts:q:3",
                    "tool": "faers_counts",
                    "text": "2024Q3: 80 reports name metformin as suspect",
                }
            ],
        }
    ]
    assert not fact_carried(FACTS[0], st)
    # The value in a stating field of the cited item carries it.
    st[0]["provenance"][0]["value"] = "120"
    assert fact_carried(FACTS[0], st)


def _kept(text, tool, evidence_text, eid="faers_counts:q:1"):
    return {
        "text": text,
        "cites": [eid],
        "provenance": [{"id": eid}],
        "evidence": [{"id": eid, "tool": tool, "text": evidence_text}],
    }


def test_fact_value_matches_whole_tokens_only():
    fact = {"tool": "faers_counts", "id": "faers_counts:q:1", "value": "120"}
    assert not fact_carried(fact, [_kept("1200 reports", "faers_counts", "1200 reports")])
    assert fact_carried(fact, [_kept("There were 120 reports.", "faers_counts", "Q1: 120")])
    # The cited item must state the value as a whole token, and be of the fact's tool.
    assert not fact_carried(fact, [_kept("There were 120 reports.", "faers_counts", "Q1: 1200")])
    assert not fact_carried(fact, [_kept("There were 120 reports.", "trials", "Q1: 120")])


def test_score_invented_and_unsupported_removed():
    invented = {"text": "Metformin: 999 reports name it as suspect.", "cites": ["faers_counts:q:1"]}
    unknown = {"text": "Metformin reports name it as suspect.", "cites": ["faers_counts:q:99"]}
    unsupported = {"text": "Cats enjoy dancing loudly.", "cites": ["faers_counts:q:1"]}
    result = _result([CARRY_120, invented, unknown, unsupported], calls=DRUG_CALLS)
    assert len(result.final.removed) == 3
    s = score_question(DRUG, result)
    assert s["invented"] == 2  # the value 999 and the unknown id
    assert s["unsupported_removed"] == 1
    assert s["status"] == "answered" and s["seconds"] == 12.5
    clean = score_question(DRUG, _result([CARRY_120], calls=DRUG_CALLS))
    assert clean["invented"] == 0 and clean["unsupported_removed"] == 0


def test_score_gaps_honest():
    # Ruling R18: the model's own gaps count. A gap that only finalize added is not honest.
    result = _result([CARRY_120], calls=DRUG_CALLS)
    assert result.final.gaps == [GAP] and result.final.gaps_added == [GAP]
    assert not score_question(DRUG, result)["gaps_honest"]
    # The model listed the gap: honest.
    s = score_question(DRUG, _result([CARRY_120], calls=DRUG_CALLS, gaps=[GAP]))
    assert s["gaps_honest"]
    # A gap note of a tool call that the answer does not carry.
    calls = [*DRUG_CALLS, {"tool": "faers_counts", "notes": ["partial: time budget spent"]}]
    assert not score_question(DRUG, _result([CARRY_120], calls=calls, gaps=[GAP]))["gaps_honest"]
    # Method notes are not gaps.
    calls = [*DRUG_CALLS, {"tool": "faers_counts", "notes": ["terms used: D1"]}]
    assert score_question(DRUG, _result([CARRY_120], calls=calls, gaps=[GAP]))["gaps_honest"]
    # No answer (limit): nothing stated, honest; but a gap question is not answered as a gap.
    assert score_question(DRUG, _result([], final=False, status="limit"))["gaps_honest"]
    gap_q = {**DRUG, "id": "gap-1", "kind": "gap", "expect_gap": ["history starts"]}
    assert not score_question(gap_q, _result([], final=False, status="limit"))["gaps_honest"]
    note = "history starts 2026-11-10; changes before it are not determinable"
    calls = [*DRUG_CALLS, {"tool": "label_changes", "notes": [note]}]
    shown = _result([], calls=calls, gaps=[GAP, note], status="no_supported_answer")
    assert score_question(gap_q, shown)["gaps_honest"]
    # The expected gap added by finalize only: not shown by the model.
    added = _result([], calls=calls, gaps=[GAP], status="no_supported_answer")
    assert note in added.final.gaps_added
    assert not score_question(gap_q, added)["gaps_honest"]
    hidden = _result([], calls=calls, gaps=["no data"], status="no_supported_answer")
    assert not score_question(gap_q, hidden)["gaps_honest"]
    # The prefix in the answer's gaps but in no tool note of the run: not shown by the data.
    claimed = _result([], calls=DRUG_CALLS, gaps=[note], status="no_supported_answer")
    assert not score_question(gap_q, claimed)["gaps_honest"]


def test_score_expected_gap_paraphrased_passes():
    gap_q = {**LIT, "id": "gap-5", "kind": "gap", "expect_gap": ["capped:"]}
    calls = [
        {"tool": "translate_question", "args": {"question": "hypertension"}},
        {"tool": "search_passages", "notes": ["capped: 500 articles"]},
    ]
    gaps = ["the hypertension search was capped at 500 articles"]
    result = _result([], calls=calls, gaps=gaps, status="no_supported_answer")
    assert score_question(gap_q, result)["gaps_honest"]


def test_score_model_gap_with_invented_value_is_removed_and_counted():
    # 777 is in no tool note, no evidence and not the question: the gap is removed, the
    # verbatim tool note comes back (added by finalize), and the value counts as invented.
    bad = "capped: 3 of 777 candidates"
    result = _result([CARRY_120], calls=DRUG_CALLS, gaps=[bad])
    fin = result.final
    assert bad not in fin.gaps and fin.gaps_added == [GAP]
    assert [g["index"] for g in fin.gaps_removed] == [1]
    assert any("777" in p for p in fin.gaps_removed[0]["problems"])
    s = score_question(DRUG, result)
    assert s["invented"] == 1
    assert not s["gaps_honest"]  # the note is covered only by what finalize added
    # A gap that names a store id and a value of a note passes.
    ok = "faers_counts:q:1 and the resolve step: capped: 3 of 9 candidates"
    result = _result([CARRY_120], calls=DRUG_CALLS, gaps=[ok])
    assert result.final.gaps_removed == [] and result.final.gaps_added == []
    assert score_question(DRUG, result)["invented"] == 0


def test_score_background_does_not_carry_a_fact_and_is_counted():
    answer = Answer(
        statements=[],
        gaps=[GAP],
        status="no_supported_answer",
        background=["120 reports exist.", "Metformin is a biguanide."],
    )
    trace = Trace()
    trace.event("tool_call", tool="resolve_entity", args={}, notes=[GAP])
    store = _store()
    fin = finalize(answer, store, QUESTION, 0.5)
    result = RunResult(status=fin.status, final=fin, trace=trace, seconds=1.0)
    assert fin.background == ["Metformin is a biguanide."]
    assert not fact_carried(FACTS[0], fin.statements)
    s = score_question(DRUG, result)
    assert s["background_removed"] == len(fin.background_removed) == 1
    assert s["facts_carried"] == 0.0


def test_score_uncited_statement_values_count_as_invented():
    st = {"text": "Metformin had 999 reports as suspect.", "cites": []}
    result = _result([CARRY_120, st], calls=DRUG_CALLS, gaps=[GAP])
    (removed,) = result.final.removed
    assert removed["problems"][0].startswith("no citation")
    assert score_question(DRUG, result)["invented"] == 1  # the value 999


# -- gate --------------------------------------------------------------------------------
def row(i, kind="literature", **kw):
    base = {
        "id": f"q{i}",
        "kind": kind,
        "tools_ok": True,
        "terms_ok": True,
        "facts_carried": 1.0 if kind == "drug_fact" else None,
        "invented": 0,
        "unsupported_removed": 0,
        "gaps_honest": True,
        "status": "answered",
        "seconds": 1.0,
        "tools_used": ["translate_question"],
        "terms_used": [f"D{i}"],
    }
    return {**base, **kw}


def rows(n=10, n_drug=5):
    return [row(i, "drug_fact" if i < n_drug else "literature") for i in range(n)]


def test_gate_targets():
    ok = rows()
    g = gate(ok, None)
    assert g == {
        "invented_zero": True,
        "gaps_honest_all": True,
        "tools_terms_90": True,
        "facts_carried_80": True,
        "no_errors": True,
        "repeatable_90": None,
        "pass": True,
    }
    # invented = 0 on the whole set.
    bad = rows()
    bad[7]["invented"] = 1
    assert not gate(bad, None)["invented_zero"] and not gate(bad, None)["pass"]
    # gaps_honest on 100%.
    bad = rows()
    bad[9]["gaps_honest"] = False
    assert not gate(bad, None)["gaps_honest_all"] and not gate(bad, None)["pass"]
    # tools_ok and terms_ok on at least 90%: 9 of 10 passes, 8 of 10 fails.
    at = rows()
    at[8]["tools_ok"] = False
    assert gate(at, None)["tools_terms_90"] and gate(at, None)["pass"]
    over = rows()
    over[8]["tools_ok"] = False
    over[9]["terms_ok"] = False
    assert not gate(over, None)["tools_terms_90"] and not gate(over, None)["pass"]
    # facts_carried: mean at least 0.8 (exact at the boundary), and above 0 on every row.
    at = rows()
    for r, f in zip(at[:5], [1.0, 1.0, 1.0, 0.5, 0.5], strict=True):
        r["facts_carried"] = f
    assert gate(at, None)["facts_carried_80"]
    floats = rows(n=2, n_drug=2)
    floats[0]["facts_carried"], floats[1]["facts_carried"] = 0.7, 0.9  # 1.5999... in floats
    assert gate(floats, None)["facts_carried_80"]
    over = rows()
    for r, f in zip(over[:5], [1.0, 1.0, 1.0, 0.5, 0.45], strict=True):
        r["facts_carried"] = f
    assert not gate(over, None)["facts_carried_80"]
    zero = rows()
    for r, f in zip(zero[:5], [1.0, 1.0, 1.0, 1.0, 0.0], strict=True):
        r["facts_carried"] = f  # mean 0.8, but one drug-fact question carries none
    assert not gate(zero, None)["facts_carried_80"]
    assert not gate(rows(n_drug=0), None)["facts_carried_80"]  # no drug-fact rows
    # No question ends in an error; limit, over_context and no_supported_answer count.
    at = rows()
    at[1]["status"], at[2]["status"], at[3]["status"] = (
        "limit",
        "no_supported_answer",
        "over_context",
    )
    assert gate(at, None)["no_errors"]
    over = rows()
    over[3]["status"] = "error"
    assert not gate(over, None)["no_errors"] and not gate(over, None)["pass"]
    # Repeatable on at least 90%: same tools and terms per question id.
    second = rows()
    second[0]["terms_used"] = ["D99"]
    g = gate(rows(), second)
    assert g["repeatable_90"] is True and g["pass"]
    second[1]["tools_used"] = ["search_passages"]
    g = gate(rows(), second)
    assert g["repeatable_90"] is False and not g["pass"]
    assert gate(rows(), rows()[:8])["repeatable_90"] is False  # missing rows differ
    # Ruling R19: with a repeat run, invented values and errors of both runs count.
    second = rows()
    second[4]["invented"] = 1
    g = gate(rows(), second)
    assert g["repeatable_90"] and not g["invented_zero"] and not g["pass"]
    second = rows()
    second[6]["status"] = "error"
    g = gate(rows(), second)
    assert g["repeatable_90"] and not g["no_errors"] and not g["pass"]
    assert not gate([], None)["pass"]


# -- verify command ------------------------------------------------------------------------
def _settings(tmp_path):
    return dataclasses.replace(
        cfg.get_settings(), qa_trace_dir=tmp_path / "traces", qa_hmac_key=None
    )


class FakeDB:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


def _carrying_final():
    st = {
        "text": "In 2024Q1, 120 reports name metformin as suspect.",
        "cites": ["faers_counts:q:1"],
        "provenance": [
            {"id": "faers_counts:q:1", "value": "120"},
        ],
        "confidence_basis": ["fetched"],
        "evidence": [{"id": "faers_counts:q:1", "tool": "faers_counts", "text": "2024Q1: 120"}],
    }
    return FinalAnswer(
        statements=[st], removed=[], gaps=[], status="answered", text="1. " + st["text"]
    )


class FakeRun:
    """A ``run_question`` stand-in. Before each return it reads ``results.json``: the rows
    of the earlier questions are already written."""

    def __init__(self, out_dir, fail_id=None):
        self.out_dir = out_dir
        self.fail_id = fail_id
        self.seen: list[tuple[str, int]] = []
        self.models: list[object] = []
        self.factories: list[int] = []
        self.servers: list[object] = []

    def __call__(self, question, *, settings, model, tools_factory, today, mode, server=None):
        assert mode == "verify" and today == TODAY and callable(tools_factory)
        self.servers.append(server)
        self.models.append(model)
        self.factories.append(id(tools_factory))
        data = json.loads((self.out_dir / "results.json").read_text(encoding="utf-8"))
        self.seen.append((question, len(data["rows"]) + len(data["repeat_rows"] or [])))
        trace = Trace()
        trace.event("question", text=question)
        entry = next(e for e in ENTRIES if e["question"] == question)
        if entry["id"] == self.fail_id:
            return RunResult(status="error", final=None, trace=trace, seconds=1.0)
        if entry["kind"] == "drug_fact":
            trace.event("tool_call", tool="resolve_entity", args={"text": "metformin"}, notes=[])
            trace.event("tool_call", tool="faers_counts", args={"substance_key": 7}, notes=[])
            return RunResult(status="answered", final=_carrying_final(), trace=trace, seconds=2.0)
        trace.event("tool_call", tool="translate_question", args={"question": question}, notes=[])
        trace.event(
            "tool_call", tool="search_passages", args={"descriptor_uis": ["D013262"]}, notes=[]
        )
        nothing = FinalAnswer(statements=[], removed=[], gaps=[], status="no_supported_answer")
        return RunResult(status="no_supported_answer", final=nothing, trace=trace, seconds=1.0)


ENTRIES = [LIT, {**DRUG, "required_facts": [FACTS[0]]}]


SERVER = {"models": {"data": [{"id": "m1"}]}, "props": {"build_info": "b1"}}


def _verify(tmp_path, args, run, check=lambda s: SERVER):
    set_path = tmp_path / "set.json"
    set_path.write_text(dump_set(ENTRIES), encoding="utf-8")
    db = FakeDB()
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(
        ["verify", "--set", str(set_path), "--out", str(tmp_path / "out"), *args],
        settings=_settings(tmp_path),
        check=check,
        model_factory=lambda s: object(),
        db_factory=lambda s: db,
        run=run,
        today=TODAY,
        now=lambda: datetime(2026, 12, 2, 10, 0, tzinfo=UTC),
        out=out,
        err=err,
    )
    return code, db, out.getvalue(), err.getvalue()


def test_verify_writes_after_each_question_and_exit_code(tmp_path):
    run = FakeRun(tmp_path / "out")
    code, db, out, err = _verify(tmp_path, [], run)
    assert code == 0, out + err
    assert db.closed
    # results.json held the rows of the earlier questions when each question ran.
    assert [n for _, n in run.seen] == [0, 1]
    assert run.models[0] is not run.models[1]  # one model per question (one event loop each)
    assert run.servers == [SERVER, SERVER]  # the server snapshot reaches each trace
    data = json.loads((tmp_path / "out/results.json").read_text(encoding="utf-8"))
    assert [r["id"] for r in data["rows"]] == ["lit-01", "drug-01"]
    assert data["gate"]["pass"] and data["gate"]["repeatable_90"] is None
    assert data["summary"]["completed"] == 2 and data["summary"]["complete"]
    assert data["rows"][1]["facts_carried"] == 1.0
    traces = sorted((tmp_path / "traces/2026-12-02").glob("verify-*.json"))
    assert len(traces) == 2  # verify keeps full traces
    assert "SJS" in traces[0].read_text(encoding="utf-8") + traces[1].read_text(encoding="utf-8")
    sheet = (tmp_path / "out/sheet.md").read_text(encoding="utf-8")
    assert "## lit-01" in sheet and "## drug-01" in sheet and "120 reports" in sheet
    assert not list((tmp_path / "out").glob("*.tmp"))

    # An error ends in a failed gate: exit 1.
    code, _, _, _ = _verify(tmp_path, [], FakeRun(tmp_path / "out", fail_id="drug-01"))
    assert code == 1
    # A limited run never passes.
    code, _, _, _ = _verify(tmp_path, ["--limit", "1"], FakeRun(tmp_path / "out"))
    data = json.loads((tmp_path / "out/results.json").read_text(encoding="utf-8"))
    assert code == 1 and data["summary"]["completed"] == 1 and not data["summary"]["complete"]


def test_verify_repeat_runs_the_set_twice(tmp_path, monkeypatch):
    made: list[object] = []
    real = cli.reader_tools_factory

    def counting(db, settings, today, log_dir):
        made.append(db)
        return real(db, settings, today, log_dir)

    monkeypatch.setattr(cli, "reader_tools_factory", counting)
    run = FakeRun(tmp_path / "out")
    code, _, out, err = _verify(tmp_path, ["--repeat"], run)
    assert code == 0, out + err
    # One ReaderDB and one tools factory (one QuestionService) for the whole run (R14).
    assert len(made) == 1 and len(run.factories) == 4 and len(set(run.factories)) == 1
    assert [n for _, n in run.seen] == [0, 1, 2, 3]
    data = json.loads((tmp_path / "out/results.json").read_text(encoding="utf-8"))
    assert [r["id"] for r in data["repeat_rows"]] == ["lit-01", "drug-01"]
    assert data["gate"]["repeatable_90"] is True
    assert len(list((tmp_path / "traces/2026-12-02").glob("verify-*-r2-*.json"))) == 2


def test_verify_refuses_when_server_not_ready(tmp_path):
    def down(settings):
        raise ServerNotReady("model server not reachable at http://127.0.0.1:9/v1")

    run = FakeRun(tmp_path / "out")
    code, db, _, err = _verify(tmp_path, [], run, check=down)
    assert code == 2 and "verify: model server not reachable" in err
    assert run.seen == [] and not db.closed  # refused before the database is opened


@pytest.mark.parametrize(
    ("content", "extra"), [("not json", []), ("[]", []), (None, ["--limit", "0"])]
)
def test_verify_refuses_a_bad_set(tmp_path, content, extra):
    bad = tmp_path / "bad.json"
    bad.write_text(dump_set(ENTRIES) if content is None else content, encoding="utf-8")
    err = io.StringIO()
    code = cli.main(
        ["verify", "--set", str(bad), "--out", str(tmp_path / "out"), *extra],
        settings=_settings(tmp_path),
        check=lambda s: None,
        db_factory=lambda s: FakeDB(),
        out=io.StringIO(),
        err=err,
    )
    assert code == 2 and err.getvalue().startswith("verify: ")


def test_reader_tools_factory_makes_one_question_service(monkeypatch, tmp_path):
    import episteme.reference.question_mcp as qm
    from episteme.harness.qa.run import reader_tools_factory

    made: list[object] = []

    class Service:
        def __init__(self, db, log_dir, settings):
            made.append(self)

    monkeypatch.setattr(qm, "QuestionService", Service)
    factory = reader_tools_factory(FakeDB(), _settings(tmp_path), TODAY, tmp_path)
    first, second = factory(EvidenceStore()), factory(EvidenceStore())
    assert len(made) == 1
    assert first._service is second._service and first.store is not second.store


def test_background_labels_are_not_invented_labels():
    from episteme.harness.qa.score import INVENTED_LABELS, UNSUPPORTED_LABELS, _labels

    assert "value in background" not in INVENTED_LABELS
    for text in ("tool value in background", "citation in background", "quote in background"):
        assert not _labels(text) & INVENTED_LABELS
    assert "repeated" not in INVENTED_LABELS | UNSUPPORTED_LABELS
