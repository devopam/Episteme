"""The round 2 plan: all five kinds and three topics, pilot sizing, token estimate."""

from __future__ import annotations

import json
import math

import pytest

from episteme.sft.dataset import assemble, estimate_train_tokens
from episteme.sft.examples import (
    PROMPTS,
    TOOL_QUESTION_KINDS,
    ToolQuestion,
    build_messages,
    check_input,
)
from episteme.sft.round2 import (
    FIVE_KINDS,
    TOPIC_KINDS,
    load_round2,
    no_answer_model_seeds,
    question_counts,
    size_from_pilot,
)
from episteme.sft.round2 import main as round2_main
from episteme.sft.trajectories import onto_seed_rows_for_counts

from .test_trajectories_r2 import R2_VERIFICATION, FakeDb


def test_plan_counts_every_kind_and_every_topic():
    plan = load_round2()
    counts = question_counts(plan)
    assert all(counts[k] > 0 for k in FIVE_KINDS), counts
    # drug, literature and ontology are all in (spec 8)
    for topic, kinds in TOPIC_KINDS.items():
        assert any(counts.get(k, 0) > 0 for k in kinds), topic
    assert counts["drug_fact"] > 0 and counts["literature"] > 0
    assert set(counts) == set(FIVE_KINDS) | {"drug_fact", "literature"}
    assert set(counts) <= set(TOOL_QUESTION_KINDS)


FULL_SEEDS = {
    "both": 869,
    "db_only": 567,
    "no_answer_db": 418,
    "model_only": 637,
    "no_answer_model": 478,
    "drug_fact": 637,
    "literature": 425,
}


def _write_plan(tmp_path, **changes):
    data = json.loads(json.dumps(load_round2()))
    data.pop("full_seeds", None)
    data.update(changes)
    path = tmp_path / "p.json"
    path.write_text(json.dumps(data), "utf-8")
    return path


def test_real_plan_gives_the_sized_seed_counts():
    plan = load_round2()
    assert plan["full_seeds"] == FULL_SEEDS
    assert question_counts(plan) == FULL_SEEDS
    assert question_counts(plan) != {k: int(v) for k, v in plan["questions"].items()}


def test_question_counts_falls_back_to_the_mix_without_full_seeds(tmp_path):
    plan = load_round2(_write_plan(tmp_path))
    assert "full_seeds" not in plan
    assert question_counts(plan) == plan["questions"]
    assert set(question_counts(plan, pilot=True).values()) == {50}


def test_question_counts_pilot_ignores_full_seeds(tmp_path):
    plan = load_round2(_write_plan(tmp_path, full_seeds=FULL_SEEDS))
    assert question_counts(plan) == FULL_SEEDS
    assert question_counts(plan, pilot=True) == dict.fromkeys(FULL_SEEDS, 50)


def _bad_full_seeds():
    missing = dict(FULL_SEEDS)
    del missing["literature"]
    return [
        missing,
        {**FULL_SEEDS, "bogus": 5},
        {**FULL_SEEDS, "both": 0},
        {**FULL_SEEDS, "both": -3},
        {**FULL_SEEDS, "both": True},
    ]


@pytest.mark.parametrize("block", _bad_full_seeds())
def test_load_round2_rejects_a_bad_full_seeds_block(tmp_path, block):
    with pytest.raises(ValueError, match="full_seeds"):
        load_round2(_write_plan(tmp_path, full_seeds=block))


def test_size_from_pilot_reads_the_mix_not_full_seeds(tmp_path):
    results = {k: {"runs": 50, "kept": 40, "mean_tokens": 20000.0} for k in FULL_SEEDS}
    base = load_round2(_write_plan(tmp_path))
    skewed = load_round2(
        _write_plan(tmp_path, full_seeds={**FULL_SEEDS, "both": 5000, "literature": 7})
    )
    assert size_from_pilot(skewed, results) == size_from_pilot(base, results)


def test_plan_budget_follows_the_teacher_spend():
    plan = load_round2()
    assert 50 <= plan["teacher_budget_usd"] <= 60  # spec 9
    cap = plan["teacher_budget_usd"] / plan["teacher_usd_per_m_tokens"] * 1e6
    assert 0 < plan["budget_tokens"] <= cap


def test_pilot_draws_the_pilot_counts():
    plan = load_round2()
    assert plan["pilot"]["per_kind"] == 50
    pilot = question_counts(plan, pilot=True)
    assert set(pilot) == set(question_counts(plan))
    assert set(pilot.values()) == {50}


@pytest.mark.parametrize("drop", ["questions", "pilot", "budget_tokens", "onto_systems"])
def test_load_round2_rejects_a_missing_block(tmp_path, drop):
    data = json.loads(json.dumps(load_round2()))
    del data[drop]
    path = tmp_path / "p.json"
    path.write_text(json.dumps(data), "utf-8")
    with pytest.raises(ValueError):
        load_round2(path)


def test_load_round2_rejects_a_target_with_no_source(tmp_path):
    data = json.loads(json.dumps(load_round2()))
    data["assemble"]["from_round_1"].remove("abstain")
    path = tmp_path / "p.json"
    path.write_text(json.dumps(data), "utf-8")
    with pytest.raises(ValueError, match="abstain"):
        load_round2(path)


# -- pilot sizing --------------------------------------------------------------------------
def _pilot(rate=0.5, tokens=12_000, **over):
    out = {
        k: {"runs": 50, "kept": int(50 * rate), "mean_tokens": tokens}
        for k in question_counts(load_round2())
    }
    for k, v in over.items():
        out[k] = {**out[k], **v}
    return out


def test_size_from_pilot_hits_the_shares_within_budget():
    plan = load_round2()
    res = size_from_pilot(plan, _pilot())
    kept = res["kept_rows"]
    assert kept == plan["assemble"]["targets"]["tool_use"]
    assert res["lookup_share"] >= 0.30 and res["abstain_share"] <= 0.08
    assert res["expected_tokens"] <= plan["budget_tokens"]
    # kept rate 0.5: about twice as many seeds as kept rows, in the mix of the plan
    assert sum(res["seeds"].values()) == pytest.approx(2 * kept, rel=0.02)
    q = plan["questions"]
    assert res["seeds"]["both"] / res["seeds"]["literature"] == pytest.approx(
        q["both"] / q["literature"], rel=0.05
    )


def test_size_from_pilot_scales_down_to_the_budget_but_keeps_the_shares():
    plan = load_round2()
    # at kept rate 0.5 and 22,000 tokens a run, 100M tokens pay for 2,272 kept rows, not
    # 3,000 (the lookup floor is about 2,182 rows).
    res = size_from_pilot(plan, _pilot(tokens=22_000))
    assert res["kept_rows"] < plan["assemble"]["targets"]["tool_use"]
    assert res["expected_tokens"] <= plan["budget_tokens"]
    assert res["lookup_share"] >= 0.30 and res["abstain_share"] <= 0.08


def test_size_from_pilot_floor_counts_the_lookup_kinds_only():
    plan = load_round2()
    # 25,000 tokens a run pay for 2,000 kept rows: all tool_use records are 35 % of the
    # train records, but the lookup records (80 % of the mix) are only 28 %.
    with pytest.raises(ValueError, match="budget"):
        size_from_pilot(plan, _pilot(tokens=25_000))
    res = size_from_pilot(plan, _pilot())
    q = plan["questions"]
    mix = sum(v for k, v in q.items() if k not in ("model_only", "no_answer_model")) / sum(
        q.values()
    )
    assert res["lookup_share"] == pytest.approx(res["tool_use_share"] * mix)


def test_size_from_pilot_raises_when_the_lookup_mix_is_below_the_share():
    plan = json.loads(json.dumps(load_round2()))
    for k in ("both", "db_only", "no_answer_db", "drug_fact", "literature"):
        plan["questions"][k] = 1
    with pytest.raises(ValueError, match="lookup"):
        size_from_pilot(plan, _pilot())


def test_size_from_pilot_raises_when_the_budget_cannot_reach_the_shares():
    plan = load_round2()
    with pytest.raises(ValueError, match="budget"):
        size_from_pilot(plan, _pilot(tokens=400_000))


def test_size_from_pilot_raises_when_a_kind_is_never_kept():
    plan = load_round2()
    with pytest.raises(ValueError, match="no_answer_model"):
        size_from_pilot(plan, _pilot(no_answer_model={"kept": 0}))


def test_size_from_pilot_raises_when_the_other_targets_cannot_meet_the_shares():
    plan = json.loads(json.dumps(load_round2()))
    plan["assemble"]["targets"]["tool_use"] = 100  # 200 records of 7,500
    with pytest.raises(ValueError, match="share"):
        size_from_pilot(plan, _pilot())


def test_round2_cli_counts_and_size(tmp_path, capsys):
    assert round2_main(["counts", "--pilot"]) == 0
    assert set(json.loads(capsys.readouterr().out).values()) == {50}
    path = tmp_path / "pilot.json"
    path.write_text(json.dumps(_pilot()), "utf-8")
    assert round2_main(["size", "--pilot-results", str(path)]) == 0
    assert json.loads(capsys.readouterr().out)["kept_rows"] == 3000


# -- seeds for the new kinds -----------------------------------------------------------------
def test_model_only_and_no_answer_db_seeds_use_their_own_counts():
    db = FakeDb({"hpo": [(f"HP:{i:07d}", f"Term {i}") for i in range(40)]})
    rows = onto_seed_rows_for_counts(
        db, {"model_only": 4, "db_only": 2}, {"hpo": 1}, R2_VERIFICATION, seed=7
    )
    by_kind = {k: [r for r in rows if r["kind"] == k] for k in ("model_only", "db_only")}
    assert len(by_kind["model_only"]) == 4 and len(by_kind["db_only"]) == 2
    assert len({r["id"] for r in rows}) == len(rows)


def test_no_answer_model_seeds_by_source_and_closeness():
    topics = [
        {"source": "loinc", "topic": "LOINC 2160-0"},
        {"source": "loinc", "topic": "LOINC 718-7"},
        {"source": "loinc", "topic": "LOINC 3094-0"},
        {"source": "edqm", "topic": "Film-coated tablet"},
        {"source": "after_cutoff", "topic": "a guideline update of 2026"},
    ]
    verification = [{"id": "nm-1", "kind": "no_answer_model", "question": "What is LOINC 718-7?"}]
    rows = no_answer_model_seeds(
        topics, {"loinc": 2, "edqm": 1, "after_cutoff": 1}, verification, 7
    )
    assert [r["source"] for r in rows].count("loinc") == 2
    assert "LOINC 718-7" not in [r["topic"] for r in rows]  # repeats a verify question
    assert {r["source"] for r in rows} == {"loinc", "edqm", "after_cutoff"}
    assert all(r["kind"] == "no_answer_model" and r["id"] for r in rows)
    assert rows == no_answer_model_seeds(
        topics, {"loinc": 2, "edqm": 1, "after_cutoff": 1}, verification, 7
    )
    with pytest.raises(ValueError, match="nope"):
        no_answer_model_seeds(topics, {"nope": 1}, verification, 7)
    with pytest.raises(ValueError, match="only 1"):
        no_answer_model_seeds(topics, {"edqm": 2}, verification, 7)


def test_prompt_defines_the_new_kinds():
    prompt = PROMPTS["tool_question"]
    for word in ("LOINC", "EDQM", "cut-off", "no_answer_model", "model_only"):
        assert word in prompt, word
    assert "invented study result" not in prompt
    row = {"id": "s", "kind": "no_answer_model", "topic": "LOINC 2160-0", "source": "loinc"}
    check_input("tool_question", row)
    user = json.loads(build_messages("tool_question", row)[1]["content"])
    assert user == {"kind": "no_answer_model", "topic": "LOINC 2160-0", "source": "loinc"}
    assert ToolQuestion("Q?", "no_answer_model", "x").kind == "no_answer_model"


# -- train token estimate ---------------------------------------------------------------------
def _rec(words, row="r"):
    return {
        "kind": "grounded_qa",
        "messages": [
            {"role": "user", "content": "w " * words},
            {"role": "assistant", "content": "w " * words},
        ],
        "lineage": {"row": row, "source": "x"},
    }


def test_estimate_train_tokens():
    recs = [_rec(10), _rec(100), _rec(20_000)]
    est = estimate_train_tokens(recs, epochs=2, max_seq_len=1000, tokens_per_word=1.5)
    assert est["records"] == 3 and est["epochs"] == 2 and est["max_seq_len"] == 1000
    assert est["records_over_max_seq_len"] == 1
    # 30 + 300 + capped at 1000 tokens
    assert est["tokens_per_epoch"] == 30 + 300 + 1000
    assert est["tokens_total"] == 2 * est["tokens_per_epoch"]
    assert est["words"] == 20 + 200 + 40_000
    assert est["tokens_per_word"] == 1.5


def test_assemble_manifest_reports_the_train_estimate(tmp_path):
    path = tmp_path / "g.jsonl"
    path.write_text("\n".join(json.dumps(_rec(10, f"r{i}")) for i in range(30)) + "\n", "utf-8")
    est = {"epochs": 2, "max_seq_len": 16384, "tokens_per_word": 1.4}
    out = assemble(
        {"grounded_qa": path},
        tmp_path / "o",
        targets={"grounded_qa": 30},
        seed=1,
        train_estimate=est,
    )
    manifest = json.loads((tmp_path / "o" / "manifest.json").read_text("utf-8"))
    got = manifest["train_tokens"]
    train = [
        json.loads(x) for x in (tmp_path / "o" / "train.jsonl").read_text("utf-8").splitlines()
    ]
    assert got == estimate_train_tokens(train, **est)
    assert got["records"] == out["counts"]["train"] and math.isfinite(got["tokens_total"])
    assert out["train_tokens"] == got


def test_load_round2_rejects_a_non_dict_full_seeds(tmp_path):
    with pytest.raises(ValueError, match="full_seeds"):
        load_round2(_write_plan(tmp_path, full_seeds=[1, 2]))
