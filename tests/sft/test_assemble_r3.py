"""Round 3 assembly: origins, judge drops, split safety, manifest. Small
fixtures; no database, no network."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from episteme import config
from episteme.harness.qa.plan import Plan, SubQuestion
from episteme.sft import __main__ as sft_main
from episteme.sft import assemble_r3, reuse
from episteme.sft.dataset import split_key, split_of
from episteme.sft.render import prompt_digest

SETTINGS = config.get_settings()
PLAN_JSON = Plan(
    subquestions=[SubQuestion(text="q", kind="literature", tools=["search_passages"])]
).model_dump_json(indent=1)
STALE = "OLD\nFollow this plan:\n" + PLAN_JSON + "\n\nRules:\n- old"
ROUND_PLAN = {
    "seed": 1,
    "targets": {
        "medquad": 5,
        "grounded_qa": 5,
        "background": 5,
        "abstain": 5,
        "tool_use": "all",
    },
    "train_estimate": {"epochs": 1, "max_seq_len": 16384, "tokens_per_word": 1.4},
}


def row_id(prefix: str, split: str, n: int) -> str:
    i = 0
    while True:
        cand = f"{prefix}-{n}-{i}"
        if split_of(split_key(cand)) == split:
            return cand
        i += 1


def write(path: Path, records: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    reuse.write_jsonl(path, records)
    return path


def capture(path: Path, records: list[dict], digest: str | None = None) -> Path:
    """Capture records and the manifest.json next to them."""
    write(path, records)
    man = {"config": {"prompt_digest": digest or prompt_digest()}}
    (path.parent / "manifest.json").write_text(json.dumps(man), encoding="utf-8")
    return path


def tool_row(row: str, qkind: str = "db_only", answer: str = "x") -> list[dict]:
    final = {"statements": [], "gaps": [], "status": "no_supported_answer"}
    lin = {"row": row, "question_kind": qkind, "step": "plan"}
    call = {
        "id": "c",
        "type": "function",
        "function": {"name": "find_terms", "arguments": json.dumps({"text": "t"})},
    }
    fin = {
        "id": "f",
        "type": "function",
        "function": {"name": "final_result", "arguments": json.dumps(final)},
    }
    return [
        {
            "kind": "tool_use",
            "messages": [{"role": "system", "content": "PLAN"}, {"role": "user", "content": "q"}],
            "tools": [],
            "lineage": lin,
        },
        {
            "kind": "tool_use",
            "messages": [
                {"role": "system", "content": "ANS"},
                {"role": "user", "content": answer},
                {"role": "assistant", "content": None, "tool_calls": [call]},
                {"role": "tool", "tool_call_id": "c", "content": "{}"},
                {"role": "assistant", "content": None, "tool_calls": [fin]},
            ],
            "tools": [],
            "lineage": {**lin, "step": "answer"},
        },
    ]


def stage_rec(kind: str, row: str, source: str = "pmc") -> dict:
    system = [{"role": "system", "content": STALE}] if kind != "medquad" else []
    return {
        "kind": kind,
        "messages": [
            *system,
            {"role": "user", "content": "q"},
            {"role": "assistant", "content": "a"},
        ],
        "tools": [],
        "lineage": {"row": row, "source": source, "kind": kind},
    }


class World:
    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.reuse_dir = tmp / "reuse"
        self.rows = {
            s: [row_id("tq", s, n) for n in range(6)] for s in ("train", "validation", "test")
        }

    def reuse(
        self,
        rows: list[str],
        recapture: list[str] | None = None,
        digest=None,
        model_only: tuple[str, ...] = (),
        probe: dict | None = None,
    ) -> None:
        recs = [
            r
            for row in rows
            for r in tool_row(row, "model_only" if row in model_only else "db_only")
        ]
        write(self.reuse_dir / "records.jsonl", recs)
        write(self.reuse_dir / "recapture.jsonl", [{"row": r} for r in recapture or []])
        write(self.reuse_dir / "dropped.jsonl", [])
        man = {
            "prompt_digest": digest or prompt_digest(),
            "rows_in": len(rows) + 3,
            "rows_kept": len(rows),
            "dropped": {"no_answer_status": 3},
            "probe": probe or {"run": True, "limit": None},
        }
        (self.reuse_dir / "manifest.json").write_text(json.dumps(man), encoding="utf-8")

    def judge(self, dropped: list[str], skip: tuple[str, ...] = (), inputs_sha=None) -> Path:
        """A judge result for the stage B background rows and the reused model_only rows.
        ``dropped`` ids failed; ``skip`` ids have no verdict."""
        d = self.tmp / "judge"
        ids = [
            f"background/{r['lineage']['row']}"
            for r in reuse.read_jsonl(self.stage()["background"][0])
        ] + [
            f"tool_use/{r['lineage']['row']}"
            for r in reuse.read_jsonl(self.reuse_dir / "records.jsonl")
            if r["lineage"]["step"] == "answer" and r["lineage"]["question_kind"] == "model_only"
        ]
        write(d / "dropped.jsonl", [{"id": i, "reason": "judge_failed"} for i in dropped])
        write(
            d / "judged.jsonl",
            [{"id": i, "ok": i not in dropped, "tokens": 1} for i in ids if i not in skip],
        )
        man = {
            "prompt_digest": prompt_digest(),
            "inputs": [
                {
                    "path": "r",
                    "sha256": inputs_sha or reuse.file_sha256(self.reuse_dir / "records.jsonl"),
                }
            ],
        }
        (d / "manifest.json").write_text(json.dumps(man), encoding="utf-8")
        return d

    def stage(self) -> dict[str, list[Path]]:
        out: dict[str, list[Path]] = {}
        for kind in assemble_r3.STAGE_B_KINDS:
            recs = [
                stage_rec(kind, f"{kind}:{row_id(kind, s, n)}")
                for s in ("train", "validation", "test")
                for n in range(4)
            ]
            out[kind] = [write(self.tmp / "stage" / f"{kind}.jsonl", recs)]
        return out

    def run(self, **kw):
        kw.setdefault("plan", ROUND_PLAN)
        if "stage_b" not in kw:
            kw["stage_b"] = self.stage()
        return assemble_r3.assemble_round3(
            self.tmp / "out", SETTINGS, reuse_dir=self.reuse_dir, **kw
        )


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    w.reuse(w.rows["train"] + w.rows["validation"] + w.rows["test"])
    return w


def out_rows(world: World, split: str, kind: str = "tool_use") -> set[str]:
    path = world.tmp / "out" / f"{split}.jsonl"
    return {r["lineage"]["row"] for r in reuse.read_jsonl(path) if r["kind"] == kind}


def test_all_origins_merge_and_the_manifest_counts_them(world):
    cap_row = row_id("cap", "train", 0)
    f2_row = row_id("f2", "train", 0)
    world.reuse(
        world.rows["train"] + world.rows["validation"] + world.rows["test"], recapture=[cap_row]
    )
    cap = capture(world.tmp / "cap" / "records.jsonl", tool_row(cap_row))
    f2 = capture(world.tmp / "f2" / "records.jsonl", tool_row(f2_row, "no_answer_db"))
    m = world.run(recapture=cap, f2=f2)
    r3 = m["round3"]
    assert r3["prompt_digest"] == prompt_digest() == m["prompt_digest"]
    org = r3["origins"]
    assert org["reused"]["rows_chosen"] == 18
    assert org["re_captured"]["rows_chosen"] == 1
    assert org["new_f2"]["rows_chosen"] == 1
    assert "replay" not in org
    assert r3["reuse"]["dropped_by_reason"] == {"no_answer_status": 3}
    assert r3["reuse"]["recapture_missing"] == 0
    assert "replay_used" not in r3
    assert set(r3["input_sha256"]) >= {str(cap), str(f2)}
    # every tool_use question has its plan and answer in one split
    total = sum(len(out_rows(world, s)) for s in ("train", "validation", "test"))
    assert total == 20


def test_the_assembly_works_without_recapture_and_f2(world):
    m = world.run()
    assert "replay" not in m["round3"]["origins"] and "replay" not in m["counts"]
    assert m["round3"]["origins"]["re_captured"]["rows_chosen"] == 0


def test_judge_drops_remove_the_whole_tool_use_row_and_background_rows(world):
    bg = world.stage()
    bg_row = bg["background"][0]
    first_bg = reuse.read_jsonl(bg_row)[0]["lineage"]["row"]
    gone = world.rows["train"][0]
    world.reuse(
        world.rows["train"] + world.rows["validation"] + world.rows["test"], model_only=(gone,)
    )
    jd = world.judge([f"tool_use/{gone}", f"background/{first_bg}"])
    m = world.run(judge_dir=jd, stage_b=bg)
    assert gone not in out_rows(world, "train")
    assert first_bg not in out_rows(world, "train", "background") | out_rows(
        world, "validation", "background"
    ) | out_rows(world, "test", "background")
    j = m["round3"]["judge"]
    assert j["tool_use_rows_dropped"] == 1 and j["background_rows_dropped"] == 1
    assert j["dropped"] == 2


def test_a_candidate_with_no_verdict_is_refused_unless_allowed(world):
    pending = world.rows["train"][1]
    world.reuse(
        world.rows["train"] + world.rows["validation"] + world.rows["test"], model_only=(pending,)
    )
    bg = world.stage()
    unseen = reuse.read_jsonl(bg["background"][0])[0]["lineage"]["row"]
    jd = world.judge([], skip=(f"tool_use/{pending}", f"background/{unseen}"))
    with pytest.raises(assemble_r3.AssembleError, match="no verdict"):
        world.run(judge_dir=jd, stage_b=bg)
    m = world.run(judge_dir=jd, allow_unjudged=True, stage_b=bg)
    assert pending not in out_rows(world, "train")
    bg_out = set()
    for s_ in ("train", "validation", "test"):
        bg_out |= out_rows(world, s_, "background")
    assert unseen not in bg_out
    assert m["round3"]["judge"]["unjudged"] == {"tool_use": 1, "background": 1}


def test_only_model_only_rows_need_a_verdict(world):
    # db_only rows have no verdict and stay; the fixture judge saw only the background rows
    jd = world.judge([])
    world.run(judge_dir=jd)
    assert out_rows(world, "train") == set(world.rows["train"])


def test_a_judge_run_on_other_reuse_records_is_refused(world):
    jd = world.judge([], inputs_sha="0" * 64)
    with pytest.raises(assemble_r3.AssembleError, match="other reuse records"):
        world.run(judge_dir=jd)


def test_a_partial_probe_is_refused_unless_allowed(world):
    rows = world.rows["train"]
    for probe in ({"run": False}, {"run": True, "limit": 200}):
        world.reuse(rows, probe=probe)
        with pytest.raises(assemble_r3.AssembleError, match="probe"):
            world.run()
        world.run(allow_partial_probe=True)


def test_stale_prompts_refuse(world):
    world.reuse(world.rows["train"], digest="0" * 64)
    with pytest.raises(assemble_r3.AssembleError, match="prompt_digest"):
        world.run()


def test_a_row_in_two_origins_refuses(world):
    clash = capture(
        world.tmp / "f2" / "records.jsonl", tool_row(world.rows["train"][0], "no_answer_db")
    )
    with pytest.raises(assemble_r3.AssembleError, match="both reused and new_f2"):
        world.run(f2=clash)


def test_f2_rows_must_be_no_answer_db(world):
    f2 = capture(world.tmp / "f2" / "records.jsonl", tool_row(row_id("f2", "train", 0), "db_only"))
    with pytest.raises(assemble_r3.AssembleError, match="no_answer_db"):
        world.run(f2=f2)


def test_recaptured_rows_must_be_on_the_list(world):
    cap = capture(world.tmp / "cap" / "records.jsonl", tool_row(row_id("cap", "train", 0)))
    with pytest.raises(assemble_r3.AssembleError, match="re-capture list"):
        world.run(recapture=cap)


def test_a_repeated_stage_b_row_refuses(world):
    st = world.stage()
    recs = reuse.read_jsonl(st["grounded_qa"][0])
    write(st["grounded_qa"][0], [*recs, recs[0]])
    with pytest.raises(assemble_r3.AssembleError, match="appears twice"):
        world.run(stage_b=st)


def test_an_incomplete_tool_row_refuses(world):
    f2 = capture(
        world.tmp / "f2" / "records.jsonl", [tool_row(row_id("f2", "train", 0), "no_answer_db")[0]]
    )
    with pytest.raises(assemble_r3.AssembleError, match="plan and an answer"):
        world.run(f2=f2)


def test_reused_rows_keep_their_round_2_split_and_the_test_split_stays_test(world):
    r2 = world.tmp / "r2"
    write(r2 / "test.jsonl", [r for row in world.rows["test"] for r in tool_row(row)])
    m = world.run(round2_dir=r2)
    assert out_rows(world, "test") == set(world.rows["test"])
    assert m["round3"]["round2_test_leaks"] == 0
    # a round 2 test row that lands in train is a leak
    write(r2 / "test.jsonl", tool_row(world.rows["train"][0]))
    with pytest.raises(assemble_r3.AssembleError, match="round 2 test rows"):
        world.run(round2_dir=r2)


def test_stage_b_records_get_the_current_system_message(world):
    world.run()
    out = world.tmp / "out"
    seen = []
    for split in ("train", "validation", "test"):
        for r in reuse.read_jsonl(out / f"{split}.jsonl"):
            if r["kind"] != "tool_use" and r["messages"][0]["role"] == "system":
                seen.append(r["messages"][0]["content"])
    assert seen and all("- old" not in s and PLAN_JSON in s for s in seen)
    # MedQuAD has no system message and stays as it is
    med = [r for r in reuse.read_jsonl(out / "train.jsonl") if r["kind"] == "medquad"]
    assert med and all(r["messages"][0]["role"] == "user" for r in med)


def test_an_eval_only_source_in_stage_b_is_refused(world):
    st = world.stage()
    recs = reuse.read_jsonl(st["grounded_qa"][0])
    recs[0]["lineage"]["source"] = "pubmedqa"
    write(st["grounded_qa"][0], recs)
    with pytest.raises(ValueError, match="evaluation-only"):
        world.run(stage_b=st)


def test_there_is_no_replay_input_or_origin(world):
    with pytest.raises(TypeError):
        world.run(replay=world.tmp / "r.jsonl")
    assert "replay" not in assemble_r3.ORIGINS
    with pytest.raises(SystemExit):
        sft_main.main(["assemble-r3", "--reuse-dir", "x", "--out", "y", "--replay", "z"])


def test_stale_capture_manifests_refuse(world):
    cap_row = row_id("cap", "train", 0)
    world.reuse(world.rows["train"], recapture=[cap_row])
    cap = capture(world.tmp / "cap" / "records.jsonl", tool_row(cap_row), digest="0" * 64)
    with pytest.raises(assemble_r3.AssembleError, match="re-capture manifest"):
        world.run(recapture=cap)
    f2_row = row_id("f2", "train", 0)
    f2 = capture(world.tmp / "f2" / "records.jsonl", tool_row(f2_row, "no_answer_db"), "1")
    with pytest.raises(assemble_r3.AssembleError, match="F2 capture manifest"):
        world.run(f2=f2)
    old = cap.parent / "manifest.run-1.json"
    old.write_text(json.dumps({"config": {"prompt_digest": "2"}}), encoding="utf-8")
    ok_cap = capture(world.tmp / "cap2" / "records.jsonl", tool_row(cap_row))
    (ok_cap.parent / "manifest.run-1.json").write_text(
        json.dumps({"config": {"prompt_digest": "2"}}), encoding="utf-8"
    )
    with pytest.raises(assemble_r3.AssembleError, match="manifest.run-1.json"):
        world.run(recapture=ok_cap)
    bare = write(world.tmp / "bare" / "records.jsonl", tool_row(f2_row, "no_answer_db"))
    with pytest.raises(assemble_r3.AssembleError, match="no manifest.json"):
        world.run(f2=bare)


def test_a_missing_stage_b_kind_refuses_unless_allowed(world):
    st = world.stage()
    del st["abstain"]
    with pytest.raises(assemble_r3.AssembleError, match="abstain"):
        world.run(stage_b=st)
    assert not (world.tmp / "out" / "train.jsonl").exists()
    m = world.run(stage_b=st, allow_missing_stage_b=True)
    assert "abstain" not in m["counts"]


def test_plan_file_is_valid_and_keeps_the_round_2_limits():
    plan = assemble_r3.load_plan()
    assert plan["max_share"] == {"abstain": 0.08} and plan["min_lookup_share"] == 0.3
    assert plan["targets"]["tool_use"] == "all"
    with pytest.raises(assemble_r3.AssembleError):
        bad = Path(__file__).parent / "_bad_plan.json"
        bad.write_text(
            '{"seed": 1, "targets": {"tool_use": 0}, "train_estimate": {"tokens_per_word": 1}}'
        )
        try:
            assemble_r3.load_plan(bad)
        finally:
            bad.unlink()


def test_the_mix_limit_still_applies(world):
    plan = {**ROUND_PLAN, "max_share": {"abstain": 0.0001}}
    with pytest.raises(ValueError, match="abstain share"):
        world.run(plan=plan)
    assert not (world.tmp / "out" / "train.jsonl").exists()


def test_cli_assemble_r3(world, capsys):
    st = world.stage()
    plan_path = world.tmp / "plan.json"
    plan_path.write_text(json.dumps(ROUND_PLAN), encoding="utf-8")
    args = [
        "assemble-r3",
        "--reuse-dir",
        str(world.reuse_dir),
        "--out",
        str(world.tmp / "cli_out"),
        "--plan",
        str(plan_path),
    ]
    for kind, paths in st.items():
        args += ["--stage-b", f"{kind}={paths[0]}"]
    assert sft_main.main(args) == 0
    assert (world.tmp / "cli_out" / "manifest.json").exists()
    assert (
        sft_main.main(
            ["assemble-r3", "--reuse-dir", str(world.tmp / "none"), "--out", str(world.tmp / "o2")]
        )
        == 2
    )
    assert "assemble-r3:" in capsys.readouterr().err
