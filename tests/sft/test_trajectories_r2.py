"""Round 2 capture rules: plan size, term licences by system, tool use by question kind,
the r2 closeness set, ontology seeds, round targets. No model server, no database."""

from __future__ import annotations

import json

import pytest
from pydantic_ai.models.function import FunctionModel  # noqa: F401  (Turns builds one)

from episteme.config import TERM_LICENCE_SUBSETS
from episteme.harness.qa.answer import FinalAnswer  # noqa: F401
from episteme.harness.qa.tools import QATools
from episteme.sft.dataset import assemble
from episteme.sft.examples import ToolQuestion
from episteme.sft.round2 import load_round2
from episteme.sft.trajectories import (
    capture_trajectories,
    load_verification,
    onto_question_seeds,
    too_close,
)

from .test_trajectories import (
    TODAY,
    FakeReader,
    FakeService,
    Turns,
    _call,
    _final,
    _lines,
    _settings,
)

R2_VERIFICATION = [
    {
        "id": "db-01",
        "kind": "db_only",
        "question": "Which HPO term is 'Microcephaly'?",
        "expected_elements": ["HP:0000252"],
        "find_text": "Microcephaly",
        "find_systems": ["hpo"],
    },
    {"id": "model-01", "kind": "model_only", "question": "What does tachycardia mean?"},
]


def _term(system, licence, element_id="HP:0001250", label="Seizure"):
    return {
        "element_id": element_id,
        "system": system,
        "label": label,
        "match": "exact",
        "score": 1.0,
        "release": "r1",
        "source_file": "f.obo",
        "licence": licence,
    }


class TermService(FakeService):
    def __init__(self, terms):
        super().__init__()
        self.terms = terms

    def find_terms(self, text, systems):
        return {"terms": list(self.terms), "conclusive": True, "notes": []}


def _plan(*tools, kind="ontology"):
    return {"subquestions": [{"text": "term", "kind": kind, "tools": list(tools)}]}


MODEL_PLAN = {"subquestions": [{"text": "meaning", "kind": "model_only", "tools": []}]}
TERM_ANSWER = {
    "statements": [{"text": "The term Seizure.", "cites": ["term:HP:0001250"]}],
    "gaps": [],
    "status": "answered",
}


def _term_turns(plan=None, answer=None):
    return Turns(
        [
            _final(**(plan or _plan("find_terms"))),
            _call("find_terms", {"text": "seizure", "systems": ["hpo"]}),
            _final(**(answer or TERM_ANSWER)),
        ]
    )


def _capture(tmp_path, questions, turns, terms=(), **kw):
    settings = _settings()

    def make(store):
        return QATools(FakeReader(), TermService(list(terms)), store, settings, TODAY)

    return capture_trajectories(
        questions,
        tmp_path,
        settings=settings,
        model_factory=turns.model,
        tools_factory=make,
        verification=kw.pop("verification", R2_VERIFICATION),
        budget_tokens=10**9,
        today=TODAY,
        **kw,
    )


def _q(kind="db_only", text="Which phenotype term covers seizures?"):
    return [ToolQuestion(text, kind, "Seizure")]


def test_term_evidence_kept_for_hpo_open_metadata(tmp_path):
    terms = [_term("hpo", "unknown (open_metadata)")]
    out = _capture(tmp_path, _q(), _term_turns(), terms)
    assert out["kept"] == 1
    lin = _lines(tmp_path / "examples.jsonl")[0]["lineage"]
    assert lin["sources"] == ["hpo"] and lin["question_kind"] == "db_only"


@pytest.mark.parametrize(
    "system,licence,kept",
    [
        ("mondo", "CC BY (commercial)", True),
        ("go", "CC BY (commercial)", True),
        ("reactome", "CC0 (commercial)", True),
        ("mesh", "public_domain (commercial)", True),
        ("hpo", "unknown (open_metadata)", True),
        ("mondo", "unknown (open_metadata)", False),  # only HPO accepts open_metadata
        ("go", "CC BY-NC (non_commercial)", False),
        ("hpo", "CC BY-NC (non_commercial)", False),
        ("hpo", None, False),
        ("hpo", "unknown", False),  # no subset
        ("other", "CC BY (commercial)", False),
    ],
)
def test_term_evidence_licence_by_system(tmp_path, system, licence, kept):
    out = _capture(tmp_path, _q(), _term_turns(), [_term(system, licence)])
    assert out["kept"] == int(kept)
    if not kept:
        assert out["rejected"]["licence"] == 1


def test_term_licence_table_only_hpo_open_metadata():
    assert {s for s, v in TERM_LICENCE_SUBSETS.items() if "open_metadata" in v} == {"hpo"}
    assert all("commercial" in v for v in TERM_LICENCE_SUBSETS.values())


def test_capture_drops_plan_over_three_tools(tmp_path):
    plan = _plan("translate_question", "find_terms", "search_passages", "resolve_entity")
    terms = [_term("mondo", "CC BY (commercial)")]
    out = _capture(tmp_path, _q(), _term_turns(plan=plan), terms)
    assert out["kept"] == 0 and out["rejected"]["plan_too_big"] == 1
    assert _lines(tmp_path / "examples.jsonl") == []
    # Three tools pass; the limit is a parameter.
    three = _plan("translate_question", "find_terms", "search_passages")
    ok = _capture(tmp_path / "a", _q(), _term_turns(plan=three), terms)
    assert ok["kept"] == 1
    two = _capture(tmp_path / "b", _q(), _term_turns(plan=three), terms, max_plan_tools=2)
    assert two["rejected"]["plan_too_big"] == 1
    free = _capture(tmp_path / "c", _q(), _term_turns(plan=plan), terms, max_plan_tools=None)
    assert free["kept"] == 1


def test_model_only_run_keeps_background_only_answer(tmp_path):
    answer = {
        "statements": [],
        "gaps": [],
        "background": ["Tachycardia is a fast heart rate."],
        "status": "no_supported_answer",
    }
    turns = Turns([_final(**MODEL_PLAN), _final(**answer)])
    q = _q("model_only", "What does a fast heart rate mean in adults?")
    out = _capture(tmp_path, q, turns)
    assert out["kept"] == 1, out
    # No background, no gap: still refused.
    bare = {"statements": [], "gaps": [], "status": "no_supported_answer"}
    turns = Turns([_final(**MODEL_PLAN), _final(**bare)])
    out = _capture(tmp_path / "x", q, turns)
    assert out["rejected"]["no_supported_answer_without_gap"] == 1


def test_model_only_run_that_calls_a_tool_is_dropped(tmp_path):
    terms = [_term("mondo", "CC BY (commercial)")]
    q = _q("model_only", "What does a seizure mean?")
    out = _capture(tmp_path, q, _term_turns(), terms)
    assert out["rejected"]["tool_use_mismatch"] == 1 and out["kept"] == 0


def test_tool_kind_run_without_a_tool_call_is_dropped(tmp_path):
    answer = {
        "statements": [],
        "gaps": ["no lookup made"],
        "background": ["A seizure is a sudden burst of electrical activity."],
        "status": "no_supported_answer",
    }
    turns = Turns([_final(**MODEL_PLAN), _final(**answer)])
    out = _capture(tmp_path, _q("both"), turns)
    assert out["rejected"]["tool_use_mismatch"] == 1 and out["kept"] == 0


def test_no_answer_model_run_needs_status_no_supported_answer(tmp_path, monkeypatch):
    # Background is allowed on a no_answer_model run; the status must say it does not know.
    gap = "I have no knowledge of LOINC codes; no tool reaches LOINC."
    background = ["A glucose test measures the sugar in the blood."]
    good = {
        "statements": [],
        "gaps": [gap],
        "background": background,
        "status": "no_supported_answer",
    }
    out = _capture(tmp_path, _q("no_answer_model"), Turns([_final(**MODEL_PLAN), _final(**good)]))
    assert out["kept"] == 1
    # finalize turns a run without statements into no_supported_answer; force the status
    # that a surviving statement would give.
    from episteme.sft import trajectories

    real = trajectories.run_question

    def answered(*args, **kwargs):
        result = real(*args, **kwargs)
        result.final.status = "answered"
        return result

    monkeypatch.setattr(trajectories, "run_question", answered)
    bad = {"statements": [], "gaps": [gap], "background": background, "status": "answered"}
    out = _capture(
        tmp_path / "bad", _q("no_answer_model"), Turns([_final(**MODEL_PLAN), _final(**bad)])
    )
    assert out["rejected"]["no_answer_status"] == 1 and out["kept"] == 0
    assert out["rejected"]["no_supported_answer_without_gap"] == 0
    detail = [
        e["detail"] for e in _lines(tmp_path / "bad" / "requests.jsonl") if e["event"] == "outcome"
    ]
    assert detail == ["a no_answer_model run did not give no_supported_answer"]


def test_no_answer_model_run_may_call_a_tool(tmp_path):
    terms = [_term("mondo", "CC BY (commercial)")]
    gap_answer = {
        "statements": [],
        "gaps": ["The lookup does not cover this source."],
        "status": "no_supported_answer",
    }
    q = _q("no_answer_model", "Which LOINC code covers glucose?")
    out = _capture(tmp_path, q, _term_turns(answer=gap_answer), terms)
    assert out["kept"] == 1 and out["rejected"]["tool_use_mismatch"] == 0, out
    # The same run with status answered is refused as no_answer_status.
    out = _capture(tmp_path / "bad", q, _term_turns(), terms)
    assert out["kept"] == 0 and out["rejected"]["no_answer_status"] == 1
    assert out["rejected"]["tool_use_mismatch"] == 0


def test_no_answer_model_run_without_gap_is_dropped(tmp_path):
    nogap = {
        "statements": [],
        "gaps": [],
        "background": ["A glucose test measures the sugar in the blood."],
        "status": "no_supported_answer",
    }
    out = _capture(tmp_path, _q("no_answer_model"), Turns([_final(**MODEL_PLAN), _final(**nogap)]))
    assert out["rejected"]["no_supported_answer_without_gap"] == 1 and out["kept"] == 0


def test_no_answer_db_run_keeps_a_gap_answer(tmp_path):
    answer = {"statements": [], "gaps": ["no conclusive match"], "status": "no_supported_answer"}
    turns = _term_turns(answer=answer)
    out = _capture(tmp_path, _q("no_answer_db"), turns, [_term("hpo", "unknown (open_metadata)")])
    assert out["kept"] == 1
    # Contrast: the same answer with a term licence that is refused for its system is dropped
    # (the term licence was not checked before round 2).
    bad = _capture(
        tmp_path / "bad",
        _q("no_answer_db"),
        _term_turns(answer=answer),
        [_term("mondo", "unknown (open_metadata)")],
    )
    assert bad["kept"] == 0 and bad["rejected"]["licence"] == 1


# -- closeness ---------------------------------------------------------------------------
def test_closeness_uses_r2_set(tmp_path):
    path = tmp_path / "v.json"
    path.write_text(json.dumps(R2_VERIFICATION), "utf-8")
    verification = load_verification(2, path)
    assert verification == R2_VERIFICATION
    near = [
        "Find the term for microcephaly in an infant.",  # find_text
        "What is HP:0000252?",  # expected element
        "what does tachycardia mean",  # same question as an entry
    ]
    for text in near:
        assert too_close(ToolQuestion(text, "db_only", "x"), verification), text
    assert not too_close(ToolQuestion("Which term covers seizures?", "db_only", "x"), verification)
    # The round 1 rules still hold on a round 1 set.
    r1 = [{"kind": "drug_fact", "substance": "metformin", "question": "q"}]
    assert too_close(ToolQuestion("Is metformin approved?", "drug_fact", "m"), r1)


def test_capture_drops_a_question_close_to_the_r2_set(tmp_path):
    turns = _term_turns()
    q = _q("db_only", "Which HPO term is microcephaly?")
    out = _capture(tmp_path, q, turns, [_term("hpo", "unknown (open_metadata)")])
    assert out["rejected"]["too_close"] == 1 and turns.requests == 0


def test_load_verification_picks_the_round_file():
    from episteme.sft.trajectories import DEFAULT_VERIFICATION_R1, DEFAULT_VERIFICATION_R2

    assert DEFAULT_VERIFICATION_R2.name == "qa_verification_r2.json"
    assert DEFAULT_VERIFICATION_R1.name == "qa_verification.json"
    with pytest.raises(ValueError):
        load_verification(3)


# -- seeds -------------------------------------------------------------------------------
class _Cursor:
    def __init__(self, tables, log):
        self.tables, self.log, self.rows = tables, log, []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params):
        self.log.append((sql, params))
        key = "mesh" if "mesh_term" in sql else params[0]
        self.rows = list(self.tables.get(key, []))

    def fetchmany(self, n):
        out, self.rows = self.rows[:n], self.rows[n:]
        return out


class FakeDb:
    def __init__(self, tables):
        self.tables, self.log = tables, []

    def cursor(self):
        return _Cursor(self.tables, self.log)


def test_onto_question_seeds_filter_and_cycle_kinds():
    db = FakeDb(
        {
            "hpo": [
                ("HP:0000252", "Microcephaly"),  # expected element of the verification set
                ("HP:0000253", "Severe Microcephaly"),  # label holds a find_text
                ("HP:0001250", "Seizure"),
                ("HP:0001252", "Hypotonia"),
                ("HP:0001263", "Global developmental delay"),
                ("HP:0000001", "All"),
            ],
            "mesh": [("D000001", "Calcimycin"), ("D000002", "Temefos")],
        }
    )
    rows = onto_question_seeds(db, {"hpo": 3, "mesh": 2}, R2_VERIFICATION, seed=7)
    hpo = [r for r in rows if r["system"] == "hpo"]
    assert [r["element_id"] for r in hpo] == ["HP:0001250", "HP:0001252", "HP:0001263"]
    assert [r["kind"] for r in hpo] == ["both", "db_only", "no_answer_db"]
    assert [r["topic"] for r in rows if r["system"] == "mesh"] == ["Calcimycin", "Temefos"]
    assert len({r["id"] for r in rows}) == len(rows)
    assert all(set(r) == {"id", "kind", "topic", "system", "element_id"} for r in rows)
    # Current, non-obsolete terms only; the seed orders the rows in SQL.
    sql, params = db.log[0]
    assert "NOT t.is_obsolete" in sql and "md5" in sql and params == ("hpo", "7")
    assert "max(mesh_release)" in db.log[1][0]
    again = onto_question_seeds(FakeDb(db.tables), {"hpo": 3, "mesh": 2}, R2_VERIFICATION, seed=7)
    assert again == rows
    with pytest.raises(ValueError):
        onto_question_seeds(db, {"nope": 1}, [], seed=1)


# -- round plan and targets ----------------------------------------------------------------
def test_round2_plan_loads_and_targets_meet_the_share_rules():
    plan = load_round2()
    t = plan["assemble"]["targets"]
    assert "tool_use" not in plan["assemble"]["from_round_1"]
    assert set(plan["assemble"]["from_round_1"]) == {
        "grounded_qa",
        "background",
        "medquad",
        "abstain",
    }
    records = {k: v for k, v in t.items()}
    records["tool_use"] = 2 * t["tool_use"]  # plan and answer record per question
    total = sum(records.values())
    # Spec 8: lookup records (runs that call a tool), not all tool_use records, >= 30 %.
    assert "tool_use" not in plan["assemble"].get("min_share", {})
    q = plan["questions"]
    lookup_mix = sum(v for k, v in q.items() if k not in ("model_only", "no_answer_model")) / sum(
        q.values()
    )
    lookup = records["tool_use"] * lookup_mix
    assert lookup / total >= plan["assemble"]["min_lookup_share"] >= 0.3
    assert records["abstain"] / total <= plan["assemble"]["max_share"]["abstain"] <= 0.08


def _tool_call(name):
    return {"type": "function", "function": {"name": name, "arguments": "{}"}}


def _write_kind(path, kind, n, steps=("only",), no_lookup=()):
    """``n`` rows of ``kind``. The answer record of a ``tool_use`` row calls a tool and
    then ``final_result``; a row index in ``no_lookup`` calls ``final_result`` only."""
    lines = []
    for i in range(n):
        for step in steps:
            lineage = {"row": f"{kind}-{i}", "source": kind}
            messages = [{"role": "user", "content": "q"}]
            if kind == "tool_use":
                lineage["step"] = step
                if step == "answer" and i not in no_lookup:
                    messages.append({"role": "assistant", "tool_calls": [_tool_call("find_terms")]})
                if step == "answer":
                    messages.append(
                        {"role": "assistant", "tool_calls": [_tool_call("final_result")]}
                    )
            messages.append({"role": "assistant", "content": "a"})
            rec = {"kind": kind, "messages": messages, "lineage": lineage}
            lines.append(json.dumps(rec))
    path.write_text("\n".join(lines) + "\n", "utf-8")
    return path


def test_assemble_enforces_the_round2_shares(tmp_path):
    inputs = {
        "tool_use": _write_kind(tmp_path / "tu.jsonl", "tool_use", 60, ("plan", "answer")),
        "grounded_qa": _write_kind(tmp_path / "g.jsonl", "grounded_qa", 100),
        "abstain": _write_kind(tmp_path / "a.jsonl", "abstain", 100),
    }
    shares = {"min_lookup_share": 0.3, "max_share": {"abstain": 0.08}}
    with pytest.raises(ValueError, match="abstain share"):
        assemble(
            inputs,
            tmp_path / "bad",
            targets={"tool_use": 60, "grounded_qa": 100, "abstain": 100},
            seed=1,
            **shares,
        )
    assert not (tmp_path / "bad").exists()  # nothing written before the check
    out = assemble(
        inputs,
        tmp_path / "ok",
        targets={"tool_use": 60, "grounded_qa": 100, "abstain": 8},
        seed=1,
        **shares,
    )
    assert out["counts"]["tool_use_train"] / out["counts"]["train"] >= 0.3
    assert out["lookup_share"] == out["counts"]["train_lookup"] / out["counts"]["train"] >= 0.3
    manifest = json.loads((tmp_path / "ok" / "manifest.json").read_text("utf-8"))
    assert manifest["lookup_share"] == out["lookup_share"]
    with pytest.raises(ValueError, match="lookup share"):
        assemble(
            inputs,
            tmp_path / "low",
            targets={"tool_use": 10, "grounded_qa": 100, "abstain": 2},
            seed=1,
            **shares,
        )


def test_lookup_share_counts_only_runs_that_call_a_tool(tmp_path):
    # Half of the tool_use rows are model-only runs (final_result only): 60 of 168 train
    # records are tool_use (over 30 %), but only about 30 of them are lookup records.
    inputs = {
        "tool_use": _write_kind(
            tmp_path / "tu.jsonl", "tool_use", 60, ("plan", "answer"), no_lookup=range(0, 60, 2)
        ),
        "grounded_qa": _write_kind(tmp_path / "g.jsonl", "grounded_qa", 100),
        "abstain": _write_kind(tmp_path / "a.jsonl", "abstain", 100),
    }
    targets = {"tool_use": 60, "grounded_qa": 100, "abstain": 8}
    # The old bound on all tool_use records passes ...
    assemble(inputs, tmp_path / "old", targets=targets, seed=1, min_share={"tool_use": 0.3})
    # ... the lookup bound does not, and nothing is written.
    with pytest.raises(ValueError, match="lookup share"):
        assemble(inputs, tmp_path / "new", targets=targets, seed=1, min_lookup_share=0.3)
    assert not (tmp_path / "new").exists()


def test_lookup_share_counts_tool_use_rows_only(tmp_path):
    # A record of another kind with a tool call is not a lookup record (spec 8: the lookup
    # share is the share of tool-use records that look up).
    g = tmp_path / "g.jsonl"
    rec = {
        "kind": "grounded_qa",
        "messages": [
            {"role": "user", "content": "q"},
            {"role": "assistant", "tool_calls": [_tool_call("search_passages")]},
            {"role": "assistant", "content": "a"},
        ],
    }
    g.write_text(
        "".join(
            json.dumps({**rec, "lineage": {"row": f"g-{i}", "source": "grounded_qa"}}) + "\n"
            for i in range(50)
        ),
        "utf-8",
    )
    out = assemble({"grounded_qa": g}, tmp_path / "out", targets={"grounded_qa": 50}, seed=1)
    assert out["counts"]["train_lookup"] == 0 and out["lookup_share"] == 0.0


def test_onto_seeds_log_the_filtered_counts_per_system(caplog):
    db = FakeDb(
        {
            "hpo": [
                ("HP:0000252", "Microcephaly"),
                ("HP:0000253", "Severe Microcephaly"),
                ("HP:0001250", "Seizure"),
            ],
            "go": [("GO:0000001", "mitochondrion inheritance")],
        }
    )
    with caplog.at_level("INFO", logger="episteme.sft.trajectories"):
        onto_question_seeds(db, {"hpo": 2, "go": 1}, R2_VERIFICATION, seed=7)
    text = caplog.text
    assert "hpo" in text and "1 by find_text" in text and "1 by expected element" in text
    assert "go" in text and "0 by find_text" in text


def test_drug_seed_sql_needs_a_marketing_record_and_passes_the_datasets():
    from episteme.reference.lookups import APPROVAL_DATASETS
    from episteme.sft.trajectories import _SEED_SQL, tool_question_seeds

    for word in ("reg_record", "is_latest", "substance_names", "norm_name", "ANY(%s)"):
        assert word in _SEED_SQL
    assert "fda_drugsfda" not in _SEED_SQL
    db = FakeDb({"7": [("Metformin",)]})
    rows = tool_question_seeds(db, 1, [], set(), seed=7)
    assert [r["topic"] for r in rows] == ["Metformin"]
    sql, params = db.log[0]
    assert sql == _SEED_SQL
    assert params == ("7", list(APPROVAL_DATASETS))


def test_tool_question_seeds_raises_on_drug_shortfall():
    from episteme.sft.trajectories import tool_question_seeds

    class Cur:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, params=None):
            self.rows = [("Aspirin",), ("Metformin",)]

        def fetchmany(self, n):
            rows, self.rows = self.rows, []
            return rows

    class Db:
        def cursor(self):
            return Cur()

    with pytest.raises(ValueError, match="2 drug seeds, 5 needed"):
        tool_question_seeds(Db(), 5, [], set(), seed=1)
