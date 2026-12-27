"""Dataset assembly: row-level splits, targets, the CPT chat share and the eval-only
guard; conversion of batch and MedQuAD records to training records. No database."""

from __future__ import annotations

import hashlib
import json
import random
from pathlib import Path

import pytest

from episteme.sft.dataset import (
    DEFAULT_TARGETS,
    EVAL_ONLY_SOURCES,
    NoTerms,
    assemble,
    convert,
    record_from_batch,
    split_key,
    split_of,
)
from episteme.sft.render import prompt_digest

TERMS_REPLY = {
    "tool": "translate_question",
    "terms": [
        {"descriptor_ui": "D000001", "name": "A", "basis": "exact", "score": 1.0},
        {"descriptor_ui": "D000002", "name": "B", "basis": "exact", "score": 1.0},
        {"descriptor_ui": "D000002", "name": "B again", "basis": "exact", "score": 1.0},
        {"descriptor_ui": "D000003", "name": "C", "basis": "exact", "score": 1.0},
        {"descriptor_ui": "D000004", "name": "D", "basis": "exact", "score": 1.0},
    ],
    "notes": [],
}
EMPTY_REPLY = {"tool": "translate_question", "terms": [], "notes": []}


def _rec(kind: str, row: str, source: str = "pmc_oa", **extra) -> dict:
    return {
        "kind": kind,
        "messages": [
            {"role": "user", "content": f"question {row}"},
            {"role": "assistant", "content": "word " * 9 + "end"},
        ],
        "tools": [],
        "lineage": {"row": row, "source": source, **extra},
    }


def _write(path: Path, records: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        for r in records:
            fh.write(json.dumps(r) + "\n")
    return path


def _read(path: Path) -> list[dict]:
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


# --- split_of ----------------------------------------------------------------------


def test_split_of_rule():
    for rid in ("a", "pmcid:PMC1#2", "medquad:x/y#1"):
        v = int(hashlib.sha256(rid.encode("utf-8")).hexdigest()[:8], 16) % 100
        want = "train" if v < 90 else "validation" if v < 95 else "test"
        assert split_of(rid) == want


def test_split_shares():
    ids = [f"row-{i}" for i in range(10_000)]
    got = [split_of(i) for i in ids]
    share = {s: got.count(s) / len(ids) for s in ("train", "validation", "test")}
    assert 0.88 <= share["train"] <= 0.92
    assert 0.04 <= share["validation"] <= 0.06
    assert 0.04 <= share["test"] <= 0.06


def test_split_by_row_not_example(tmp_path):
    rows = [f"q{i}" for i in range(200)]
    recs = []
    for r in rows:
        recs.append(_rec("tool_use", r, "tool_use", step="plan"))
        recs.append(_rec("tool_use", r, "tool_use", step="answer"))
    src = _write(tmp_path / "in" / "tool_use.jsonl", recs)
    out = tmp_path / "out"
    assemble({"tool_use": src}, out, targets={"tool_use": 1000}, seed=1)
    where: dict[str, set[str]] = {}
    for split in ("train", "validation", "test"):
        for r in _read(out / f"{split}.jsonl"):
            where.setdefault(r["lineage"]["row"], set()).add(split)
    assert len(where) == 200
    assert all(len(s) == 1 for s in where.values())
    for split in ("train", "validation", "test"):
        steps: dict[str, list[str]] = {}
        for r in _read(out / f"{split}.jsonl"):
            steps.setdefault(r["lineage"]["row"], []).append(r["lineage"]["step"])
        assert all(sorted(v) == ["answer", "plan"] for v in steps.values())


def test_same_row_across_kinds_lands_in_one_split(tmp_path):
    rows = [f"pmcid:PMC{i}#1" for i in range(100)]
    a = _write(tmp_path / "gqa.jsonl", [_rec("grounded_qa", r) for r in rows])
    b = _write(tmp_path / "bg.jsonl", [_rec("background", r) for r in rows])
    out = tmp_path / "out"
    assemble({"grounded_qa": a, "background": b}, out, targets=DEFAULT_TARGETS, seed=0)
    for split in ("train", "validation", "test"):
        for r in _read(out / f"{split}.jsonl"):
            assert split_of(split_key(r["lineage"]["row"])) == split


def test_passages_of_one_article_land_in_its_split(tmp_path):
    from episteme.sft.dataset import split_key

    assert split_key("pmcid:PMC7#12") == "pmcid:PMC7" and split_key("q-1") == "q-1"
    arts = [f"pmcid:PMC{i}" for i in range(300)]
    a = _write(
        tmp_path / "gqa.jsonl", [_rec("grounded_qa", f"{r}#{i % 7}") for i, r in enumerate(arts)]
    )
    b = _write(tmp_path / "bg.jsonl", [_rec("background", r) for r in arts])
    out = tmp_path / "out"
    assemble({"grounded_qa": a, "background": b}, out, targets=DEFAULT_TARGETS, seed=0)
    where: dict[str, set[str]] = {}
    for split in ("train", "validation", "test"):
        for r in _read(out / f"{split}.jsonl"):
            where.setdefault(split_key(r["lineage"]["row"]), set()).add(split)
    assert len(where) == 300 and all(len(s) == 1 for s in where.values())


# --- targets ------------------------------------------------------------------------


def test_default_targets():
    assert DEFAULT_TARGETS == {
        "medquad": 3000,
        "grounded_qa": 5000,
        "background": 2000,
        "abstain": 2000,
        "tool_use": 1000,
    }


def test_targets_and_shortfall(tmp_path):
    gqa = _write(tmp_path / "gqa.jsonl", [_rec("grounded_qa", f"g{i}") for i in range(50)])
    ab = _write(tmp_path / "ab.jsonl", [_rec("abstain", f"a{i}") for i in range(5)])
    out = tmp_path / "out"
    result = assemble(
        {"grounded_qa": gqa, "abstain": ab},
        out,
        targets={"grounded_qa": 20, "abstain": 10, "background": 3},
        seed=7,
    )
    all_recs = [r for s in ("train", "validation", "test") for r in _read(out / f"{s}.jsonl")]
    assert sum(r["kind"] == "grounded_qa" for r in all_recs) == 20
    assert sum(r["kind"] == "abstain" for r in all_recs) == 5
    assert result["shortfall"] == {"abstain": 5, "background": 3}
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["kind"] == "round"
    assert manifest["shortfall"] == {"abstain": 5, "background": 3}
    assert manifest["counts"]["grounded_qa"] == 20
    assert manifest["counts"]["abstain"] == 5
    per_split = sum(manifest["counts"][f"grounded_qa_{s}"] for s in ("train", "validation", "test"))
    assert per_split == 20
    paths = {i["kind"]: i for i in manifest["inputs"]}
    assert paths["grounded_qa"]["sha256"] == hashlib.sha256(gqa.read_bytes()).hexdigest()
    assert paths["grounded_qa"]["path"] == str(gqa)


def test_sampling_is_deterministic_and_independent_of_file_order(tmp_path):
    recs = [_rec("grounded_qa", f"g{i}") for i in range(300)]
    shuffled = list(recs)
    random.Random(3).shuffle(shuffled)
    a = _write(tmp_path / "a.jsonl", recs)
    b = _write(tmp_path / "b.jsonl", shuffled)
    assemble({"grounded_qa": a}, tmp_path / "o1", targets={"grounded_qa": 40}, seed=5)
    assemble({"grounded_qa": b}, tmp_path / "o2", targets={"grounded_qa": 40}, seed=5)
    assemble({"grounded_qa": a}, tmp_path / "o3", targets={"grounded_qa": 40}, seed=6)
    for name in ("train.jsonl", "validation.jsonl", "test.jsonl", "cpt_chat.jsonl"):
        assert (tmp_path / "o1" / name).read_bytes() == (tmp_path / "o2" / name).read_bytes()

    def rows(d: str) -> set:
        return {
            r["lineage"]["row"]
            for s in ("train", "validation", "test")
            for r in _read(tmp_path / d / f"{s}.jsonl")
        }

    assert rows("o1") != rows("o3")


def test_kind_without_target_is_refused(tmp_path):
    src = _write(tmp_path / "x.jsonl", [_rec("grounded_qa", "g1")])
    with pytest.raises(ValueError, match="target"):
        assemble({"grounded_qa": src}, tmp_path / "out", targets={"abstain": 1}, seed=0)


def test_record_of_another_kind_is_refused(tmp_path):
    src = _write(tmp_path / "x.jsonl", [_rec("abstain", "g1")])
    with pytest.raises(ValueError, match="kind"):
        assemble({"grounded_qa": src}, tmp_path / "out", targets={"grounded_qa": 1}, seed=0)


def test_record_without_row_is_refused(tmp_path):
    bad = _rec("grounded_qa", "g1")
    del bad["lineage"]["row"]
    src = _write(tmp_path / "x.jsonl", [bad])
    with pytest.raises(ValueError, match="row"):
        assemble({"grounded_qa": src}, tmp_path / "out", targets={"grounded_qa": 1}, seed=0)


# --- cpt chat -----------------------------------------------------------------------


def test_cpt_chat_from_train_only(tmp_path):
    src = _write(tmp_path / "g.jsonl", [_rec("grounded_qa", f"g{i}") for i in range(400)])
    out = tmp_path / "out"
    result = assemble(
        {"grounded_qa": src}, out, targets={"grounded_qa": 400}, seed=2, cpt_chat_share=0.1
    )
    train = _read(out / "train.jsonl")
    cpt = _read(out / "cpt_chat.jsonl")
    assert len(cpt) == round(0.1 * len(train))
    train_rows = {r["lineage"]["row"] for r in train}
    assert all(r["lineage"]["row"] in train_rows for r in cpt)
    assert result["counts"]["cpt_chat"] == len(cpt)


def test_cpt_chat_count_from_cpt_tokens(tmp_path):
    # Each record: "question gN" (2 words) + 10 words = 12 tokens by whitespace words.
    src = _write(tmp_path / "g.jsonl", [_rec("grounded_qa", f"g{i}") for i in range(400)])
    out = tmp_path / "out"
    assemble(
        {"grounded_qa": src},
        out,
        targets={"grounded_qa": 400},
        seed=2,
        cpt_chat_share=0.05,
        cpt_tokens=12_000,
    )
    assert len(_read(out / "cpt_chat.jsonl")) == 50  # 0.05 * 12000 / 12


def test_cpt_chat_capped_at_train(tmp_path):
    src = _write(tmp_path / "g.jsonl", [_rec("grounded_qa", f"g{i}") for i in range(20)])
    out = tmp_path / "out"
    assemble(
        {"grounded_qa": src},
        out,
        targets={"grounded_qa": 20},
        seed=2,
        cpt_tokens=10**9,
    )
    assert len(_read(out / "cpt_chat.jsonl")) == len(_read(out / "train.jsonl"))


def test_empty_inputs_write_empty_files(tmp_path):
    src = _write(tmp_path / "g.jsonl", [])
    out = tmp_path / "out"
    result = assemble({"grounded_qa": src}, out, targets={"grounded_qa": 5}, seed=0, cpt_tokens=99)
    for name in ("train.jsonl", "validation.jsonl", "test.jsonl", "cpt_chat.jsonl"):
        assert (out / name).read_text(encoding="utf-8") == ""
    assert result["shortfall"] == {"grounded_qa": 5}


# --- eval-only guard ----------------------------------------------------------------


@pytest.mark.parametrize("source", EVAL_ONLY_SOURCES)
def test_no_eval_only_source(tmp_path, source):
    assert EVAL_ONLY_SOURCES == ("medqa", "medmcqa", "pubmedqa")
    recs = [_rec("grounded_qa", f"g{i}") for i in range(5)] + [_rec("grounded_qa", "x", source)]
    src = _write(tmp_path / "g.jsonl", recs)
    out = tmp_path / "out"
    with pytest.raises(ValueError, match=source):
        assemble({"grounded_qa": src}, out, targets={"grounded_qa": 1}, seed=0)
    assert not (out / "train.jsonl").exists()


@pytest.mark.parametrize("source", ["MedQA", " PubMedQA "])
def test_eval_only_source_match_ignores_case(tmp_path, source):
    src = _write(tmp_path / "g.jsonl", [_rec("grounded_qa", "x", source)])
    with pytest.raises(ValueError, match="evaluation-only"):
        assemble({"grounded_qa": src}, tmp_path / "out", targets={"grounded_qa": 1}, seed=0)


def test_eval_only_source_in_tool_use_sources(tmp_path):
    rec = _rec("tool_use", "q1", "tool_use", sources=["pmc_oa", "pubmedqa"])
    src = _write(tmp_path / "t.jsonl", [rec])
    with pytest.raises(ValueError, match="pubmedqa"):
        assemble({"tool_use": src}, tmp_path / "out", targets={"tool_use": 1}, seed=0)


# --- record_from_batch --------------------------------------------------------------

SOURCE_ROW = {"id": "pmcid:PMC9#3", "source": "pmc_oa", "subset": "commercial", "content_hash": "h"}


def _batch(kind: str, example: dict) -> dict:
    return {
        "kind": kind,
        "example": example,
        "messages": [],
        "source_row": dict(SOURCE_ROW),
        "teacher": "teacher-x",
        "tools_sha256": "abc",
    }


GQA = {
    "question": "Does X help?",
    "passage": "X helped.",
    "passage_ref": "pmcid:PMC9#3",
    "answer": '"X helped." [pmcid:PMC9#3]',
}


def _search_args(rec: dict) -> dict:
    for m in rec["messages"]:
        for call in m.get("tool_calls") or []:
            if call["function"]["name"] == "search_passages":
                return json.loads(call["function"]["arguments"])
    raise AssertionError("no search_passages call")


def test_record_from_batch_grounded_qa_takes_first_three_uis_in_order():
    seen = []

    def translate(q):
        seen.append(q)
        return TERMS_REPLY

    rec = record_from_batch(_batch("grounded_qa", GQA), "grounded_qa", translate=translate)
    assert seen == ["Does X help?"]
    assert rec["kind"] == "grounded_qa"
    assert _search_args(rec)["descriptor_uis"] == ["D000001", "D000002", "D000003"]
    lin = rec["lineage"]
    assert lin["row"] == "pmcid:PMC9#3" and lin["source"] == "pmc_oa"
    assert lin["teacher"] == "teacher-x" and lin["subset"] == "commercial"
    assert rec["tools"]


def test_record_from_batch_reply_as_json_text():
    text = json.dumps(TERMS_REPLY)
    rec = record_from_batch(_batch("grounded_qa", GQA), "grounded_qa", translate=lambda q: text)
    assert _search_args(rec)["descriptor_uis"] == ["D000001", "D000002", "D000003"]
    replies = [m["content"] for m in rec["messages"] if m["role"] == "tool"]
    assert text in replies


def test_record_from_batch_grounded_qa_without_ui_raises_no_terms():
    with pytest.raises(NoTerms):
        record_from_batch(
            _batch("grounded_qa", GQA), "grounded_qa", translate=lambda q: EMPTY_REPLY
        )


@pytest.mark.parametrize(
    ("kind", "example"),
    [
        ("abstain", {"question": "What are the sales?", "reason": "unverified"}),
        ("background", {"question": "What is X?", "background": ["X is Y."], "passage_ref": "p#1"}),
    ],
)
def test_record_from_batch_abstain_and_background(kind, example):
    rec = record_from_batch(_batch(kind, example), kind, translate=lambda q: EMPTY_REPLY)
    assert rec["kind"] == kind
    assert rec["lineage"]["row"] == SOURCE_ROW["id"]
    names = [c["function"]["name"] for m in rec["messages"] for c in (m.get("tool_calls") or [])]
    assert names[0] == "translate_question"


def test_record_from_batch_medquad_needs_no_translate():
    raw = {
        "question": "What is gout?",
        "answer": "A kind of arthritis.",
        "source_ref": "medquad:1_CancerGov_QA/0001#1",
        "collection": "1_CancerGov_QA",
        "kind": "medquad",
        "source_row": "medquad:1_CancerGov_QA/0001#1",
    }
    rec = record_from_batch(raw, "medquad")
    assert rec["messages"] == [
        {"role": "user", "content": "What is gout?"},
        {"role": "assistant", "content": "A kind of arthritis."},
    ]
    assert rec["tools"] == []
    assert rec["lineage"]["source"] == "medquad"
    assert rec["lineage"]["row"] == "medquad:1_CancerGov_QA/0001#1"


def test_record_from_batch_refuses_missing_translate_and_other_kinds():
    with pytest.raises(ValueError, match="translate"):
        record_from_batch(_batch("grounded_qa", GQA), "grounded_qa")
    with pytest.raises(ValueError, match="kind"):
        record_from_batch(_batch("grounded_qa", GQA), "abstain", translate=lambda q: EMPTY_REPLY)
    with pytest.raises(ValueError):
        record_from_batch(_batch("tool_draft", {}), "tool_draft", translate=lambda q: EMPTY_REPLY)


# --- convert ------------------------------------------------------------------------


def test_convert_counts_no_terms_and_feeds_assemble(tmp_path):
    no_ui = dict(GQA, question="no ui")
    raw = _write(
        tmp_path / "raw" / "gqa.jsonl",
        [_batch("grounded_qa", GQA), _batch("grounded_qa", no_ui)],
    )

    def translate(q):
        return EMPTY_REPLY if q == "no ui" else TERMS_REPLY

    out = tmp_path / "conv"
    paths = convert({"grounded_qa": raw}, out, translate=translate)
    assert set(paths) == {"grounded_qa"}
    recs = _read(paths["grounded_qa"])
    assert len(recs) == 1 and recs[0]["kind"] == "grounded_qa"
    manifest = json.loads((out / "convert_manifest.json").read_text(encoding="utf-8"))
    assert manifest["counts"]["grounded_qa_kept"] == 1
    assert manifest["config"]["prompt_digest"] == prompt_digest(teacher=True)
    assert manifest["counts"]["grounded_qa_no_terms"] == 1
    assert manifest["counts"]["grounded_qa_invalid"] == 0
    result = assemble(paths, tmp_path / "round", targets={"grounded_qa": 1}, seed=0)
    assert result["counts"]["grounded_qa"] == 1


def test_convert_counts_invalid_records(tmp_path):
    bad = _batch("abstain", {"question": "q", "reason": "not-a-reason"})
    raw = _write(tmp_path / "ab.jsonl", [bad])
    paths = convert({"abstain": raw}, tmp_path / "conv", translate=lambda q: EMPTY_REPLY)
    assert _read(paths["abstain"]) == []
    manifest = json.loads((tmp_path / "conv" / "convert_manifest.json").read_text("utf-8"))
    assert manifest["counts"]["abstain_invalid"] == 1


ERROR_REPLY = {
    "tool": "translate_question",
    "error": "connection refused",
    "notes": ["tool error: translate_question: connection refused"],
}


@pytest.mark.parametrize(("kind", "example"), [("grounded_qa", GQA), ("background", None)])
def test_record_from_batch_refuses_an_error_reply(kind, example):
    from episteme.sft.dataset import ToolError

    if example is None:
        example = {"question": "Why?", "background": ["B."], "passage_ref": "pmc:1"}
    with pytest.raises(ToolError):
        record_from_batch(_batch(kind, example), kind, translate=lambda q: ERROR_REPLY)
    with pytest.raises(ToolError):
        record_from_batch(_batch(kind, example), kind, translate=lambda q: json.dumps(ERROR_REPLY))


def test_convert_counts_tool_errors(tmp_path):
    raw = _write(tmp_path / "gqa.jsonl", [_batch("grounded_qa", GQA)])
    paths = convert({"grounded_qa": raw}, tmp_path / "conv", translate=lambda q: ERROR_REPLY)
    assert _read(paths["grounded_qa"]) == []
    manifest = json.loads((tmp_path / "conv" / "convert_manifest.json").read_text("utf-8"))
    assert manifest["counts"]["grounded_qa_tool_error"] == 1
    assert manifest["counts"]["grounded_qa_invalid"] == 0


def test_convert_lets_translate_exceptions_propagate(tmp_path):
    raw = _write(tmp_path / "gqa.jsonl", [_batch("grounded_qa", GQA)])

    def translate(q):
        raise ValueError("database gone")

    from episteme.sft.dataset import TranslateError

    with pytest.raises(TranslateError, match="database gone"):
        convert({"grounded_qa": raw}, tmp_path / "conv", translate=translate)
