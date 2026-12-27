"""Reuse of round 2 records under the round 3 rules: the filter, the current system
prompts and the close-twin probe. No database, no network."""

from __future__ import annotations

import json
from pathlib import Path

from episteme import config
from episteme.harness.qa import run as qa_run
from episteme.harness.qa.plan import Plan, SubQuestion
from episteme.sft import __main__ as sft_main
from episteme.sft import reuse
from episteme.sft.render import prompt_digest

SETTINGS = config.get_settings()
QUESTION = "What is the Gene Ontology term for beta-D-fucosidase activity?"
TERM_REPLY = {
    "tool": "find_terms",
    "terms": [
        {
            "element_id": "GO:0033907",
            "system": "go",
            "label": "beta-D-fucosidase activity",
            "n": 1,
            "id": "term:GO:0033907",
        }
    ],
    "conclusive": True,
    "notes": [],
}
PLAN = Plan(
    subquestions=[SubQuestion(text="Find the term.", kind="ontology", tools=["find_terms"])]
)


def _call(name: str, args: dict, cid: str) -> dict:
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": cid,
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)},
            }
        ],
    }


def make_row(
    row: str = "tq-1",
    *,
    kind: str = "db_only",
    statements: list[dict] | None = None,
    gaps: list[str] | None = None,
    status: str = "answered",
    reasoning: str = "",
    find_text: str = "beta-D-fucosidase activity",
    systems: list[str] | None = None,
) -> list[dict]:
    """The plan and answer records of one row, in the stored (old prompt) form."""
    if statements is None:
        statements = [
            {"text": "The term is beta-D-fucosidase activity.", "cites": ["term:GO:0033907"]}
        ]
    final = {"statements": statements, "gaps": gaps or [], "status": status}
    args = {"text": find_text, "systems": systems or ["go"]}
    lineage = {"row": row, "question_kind": kind, "step": "plan", "seed": "seed topic"}
    plan_msgs = [
        {"role": "system", "content": "OLD PLAN PROMPT"},
        {"role": "user", "content": QUESTION},
        _call("final_result", {"subquestions": []}, "p1"),
    ]
    old_answer_system = (
        "OLD\nFollow this plan:\n" + PLAN.model_dump_json(indent=1) + "\n\nRules:\n- old"
    )
    answer_msgs = [
        {"role": "system", "content": old_answer_system},
        {"role": "user", "content": QUESTION},
        {**_call("find_terms", args, "c1"), "reasoning_content": reasoning},
        {"role": "tool", "tool_call_id": "c1", "content": json.dumps(TERM_REPLY)},
        _call("final_result", final, "c2"),
    ]
    return [
        {"kind": "tool_use", "messages": plan_msgs, "tools": [], "lineage": lineage},
        {
            "kind": "tool_use",
            "messages": answer_msgs,
            "tools": [],
            "lineage": {**lineage, "step": "answer"},
        },
    ]


def reason_of(**kw) -> str | None:
    rows = reuse.group_rows(make_row(**kw))["tq-1"]
    verdict = reuse.reuse_reason(rows)
    return verdict[0] if verdict else None


def test_a_clean_row_is_kept():
    assert reason_of() is None


def test_checker_text_in_a_gap_drops_the_row():
    gap = 'statement 1 ("x"): not supported (word overlap 0.10, needs 0.50)'
    assert reason_of(gaps=[gap]) == "checker_text_in_gap"


def test_no_answer_db_must_end_no_supported_answer():
    assert reason_of(kind="no_answer_db", status="answered") == "no_answer_status"
    ok = reason_of(kind="no_answer_db", status="no_supported_answer", statements=[])
    assert ok is None


def test_old_check_retries_are_found_in_the_reasoning():
    assert reason_of(reasoning='error "tool value in background" again') == "old_check_retry"
    assert reason_of(reasoning='background 1 ("x"): value in background') == "old_check_retry"
    msg = "statement 1: not supported (word overlap 0.10, needs 0.50)"
    assert reason_of(reasoning=msg) == "old_check_retry"
    # The bare words are the rule text, not the checker message.
    assert reason_of(reasoning="statements need higher word overlap") is None
    # The rule text is not a retry.
    assert reason_of(reasoning="background gives no exact value in background") is None


def test_word_overlap_counts_only_for_a_term_only_answer():
    passage = [{"text": "Metformin lowers glucose.", "cites": ["pmcid:PMC1#1"]}]
    assert reason_of(reasoning="word overlap 0.10", statements=passage) is None
    # An answer with no cited statement is not a term-only answer.
    assert reason_of(reasoning="word overlap 0.10", statements=[]) is None


def test_partial_label_id_gap_drops_the_row():
    gap = "partial: find_terms gave only the label and id, no definition"
    assert reason_of(gaps=[gap]) == "partial_term"
    assert reason_of(gaps=["partial: no dose is stated"]) is None


def test_term_statement_must_name_label_or_id():
    bad = [{"text": "The ontology has a matching entry.", "cites": ["term:GO:0033907"]}]
    assert reason_of(statements=bad) == "term_not_named"
    by_id = [{"text": "It is GO:0033907, an exact match.", "cites": ["term:GO:0033907"]}]
    assert reason_of(statements=by_id) is None


def test_term_statement_without_a_label_in_the_tools_is_not_checked():
    unknown = [{"text": "Some words only.", "cites": ["term:GO:9999999"]}]
    assert reason_of(statements=unknown) is None


def test_filter_drops_both_records_of_a_row_and_counts():
    records = make_row("a") + make_row("b", status="answered", kind="no_answer_db")
    kept, dropped = reuse.filter_rows(records)
    assert list(kept) == ["a"]
    assert [(d["row"], d["reason"]) for d in dropped] == [("b", "no_answer_status")]


# -- current prompts --------------------------------------------------------------------
def test_current_prompts_change_only_the_system_messages():
    steps = reuse.group_rows(make_row())["tq-1"]
    new = reuse.current_prompts(steps, SETTINGS)
    for step in ("plan", "answer"):
        before, after = steps[step]["messages"], new[step]["messages"]
        assert after[0]["role"] == "system" and after[0]["content"] != before[0]["content"]
        assert after[1:] == before[1:]
        assert {k: v for k, v in new[step].items() if k != "messages"} == {
            k: v for k, v in steps[step].items() if k != "messages"
        }
    assert steps["answer"]["messages"][0]["content"].startswith("OLD")  # input untouched


def test_current_prompts_equal_what_run_sends():
    steps = reuse.group_rows(make_row())["tq-1"]
    new = reuse.current_prompts(steps, SETTINGS)
    assert new["plan"]["messages"][0]["content"] == qa_run.plan_instructions(SETTINGS)
    expected = qa_run.ANSWER_INSTRUCTIONS.format(
        plan=PLAN.model_dump_json(indent=1),
        max_descriptors=SETTINGS.qa_max_descriptors,
        gaps=", ".join(qa_run.GAP_PREFIXES),
    )
    assert new["answer"]["messages"][0]["content"] == expected


# -- probe ------------------------------------------------------------------------------
class FakeService:
    def __init__(self, close_texts: set[str]):
        self.close_texts = close_texts
        self.calls: list[tuple[str, list[str] | None]] = []

    def find_terms(self, text, systems=None):
        self.calls.append((text, systems))
        if text == "refused":
            raise ValueError("systems must be some of mesh, mondo, hpo, go, reactome")
        notes = [f'close matches: "{text}" in go; choose'] if text in self.close_texts else []
        return {"terms": [], "notes": notes, "conclusive": False}


def _kept(*rows: list[dict]) -> dict:
    return {r: s for rows_ in rows for r, s in reuse.group_rows(rows_).items()}


def test_probe_lists_rows_with_close_matches_and_dedups_calls():
    kept = _kept(
        make_row("a", find_text="x"), make_row("b", find_text="x"), make_row("c", find_text="y")
    )
    service = FakeService({"x"})
    recapture, counts = reuse.probe_close_twins(kept, service)
    assert [r["row"] for r in recapture] == ["a", "b"]
    assert recapture[0]["question"] == QUESTION and recapture[0]["question_kind"] == "db_only"
    assert service.calls == [("x", ["go"]), ("y", ["go"])]
    assert counts["calls_total"] == 3 and counts["calls_distinct"] == 2
    assert counts["calls_close"] == 1


def test_probe_limit_and_progress():
    kept = _kept(*(make_row(f"r{i}", find_text=f"t{i}") for i in range(5)))
    service = FakeService({"t4"})
    lines: list[str] = []
    recapture, counts = reuse.probe_close_twins(kept, service, limit=2, progress=lines.append)
    assert len(service.calls) == 2 and recapture == []
    assert counts["calls_probed"] == 2 and counts["calls_distinct"] == 5
    assert lines and lines[-1].startswith("probe: 2/2")


def test_probe_counts_a_refused_call_and_goes_on():
    kept = _kept(make_row("a", find_text="refused"), make_row("b", find_text="x"))
    service = FakeService({"x"})
    recapture, counts = reuse.probe_close_twins(kept, service)
    assert [r["row"] for r in recapture] == ["b"]
    assert counts["calls_refused"] == 1 and counts["calls_close"] == 1


# -- the step and the CLI ---------------------------------------------------------------
def _write(path: Path, rows: list[dict]) -> None:
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def test_run_reuse_writes_the_outputs(tmp_path):
    src = tmp_path / "in.jsonl"
    _write(
        src, make_row("a") + make_row("b", find_text="close") + make_row("c", kind="no_answer_db")
    )
    out = tmp_path / "out"
    manifest = reuse.run_reuse(src, out, SETTINGS, service=FakeService({"close"}))
    assert manifest["rows_in"] == 3 and manifest["rows_kept"] == 1
    assert manifest["dropped"]["no_answer_status"] == 1 and manifest["recapture"] == 1
    assert manifest["prompt_digest"] == prompt_digest()
    assert manifest["input_sha256"] == reuse.file_sha256(src)
    kept = reuse.read_jsonl(out / "records.jsonl")
    assert [r["lineage"]["row"] for r in kept] == ["a", "a"]
    assert kept[0]["messages"][0]["content"] == qa_run.plan_instructions(SETTINGS)
    dropped = reuse.read_jsonl(out / "dropped.jsonl")
    assert {(d["row"], d["reason"]) for d in dropped} == {
        ("c", "no_answer_status"),
        ("b", "close_twin"),
    }
    assert reuse.read_jsonl(out / "recapture.jsonl")[0]["row"] == "b"
    assert json.loads((out / "manifest.json").read_text("utf-8")) == manifest


def test_cli_without_probe_needs_no_database(tmp_path, capsys):
    src = tmp_path / "in.jsonl"
    _write(src, make_row("a"))
    assert sft_main.main(["reuse", "--in", str(src), "--out", str(tmp_path / "o")]) == 0
    assert json.loads(capsys.readouterr().out)["rows_kept"] == 1
    assert (
        sft_main.main(["reuse", "--in", str(src), "--out", str(tmp_path / "o"), "--limit", "5"])
        == 2
    )


def test_recapture_questions_have_the_row_id_of_the_capture(tmp_path):
    from episteme.sft.examples import ToolQuestion
    from episteme.sft.trajectories import question_id

    row = question_id(ToolQuestion(question=QUESTION, kind="db_only", seed="seed topic"))
    src = tmp_path / "in.jsonl"
    _write(src, make_row(row, find_text="close"))
    out = tmp_path / "out"
    reuse.run_reuse(src, out, SETTINGS, service=FakeService({"close"}))
    (entry,) = reuse.read_jsonl(out / "recapture.jsonl")
    assert entry["seed"] == "seed topic"
    (line,) = reuse.read_jsonl(out / "recapture_questions.jsonl")
    assert line["kind"] == "tool_question"
    assert set(line["example"]) == {"question", "kind", "seed"}  # as no_such_term writes
    assert question_id(ToolQuestion(**line["example"])) == row
