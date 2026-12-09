"""Evaluation-only benchmark loaders and scoring (no GPU stack)."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from episteme.train.mcq import (
    MCQItem,
    evaluate,
    format_prompt,
    load_items,
    load_medmcqa,
    load_medqa,
    load_pubmedqa,
    option_logprobs,
    option_token_ids,
    pick,
    score,
)

DATA = Path(__file__).parent / "data"


def test_pick_tie_breaks_by_letter():
    assert pick({"B": -1.0, "A": -1.0}) == "A"


def test_pick_argmax_and_empty():
    assert pick({"A": -3.0, "B": -0.5, "C": -2.0}) == "B"
    assert pick({"yes": -1.0, "no": -1.0, "maybe": -1.0}) == "maybe"
    with pytest.raises(ValueError):
        pick({})


def test_score():
    items = [
        MCQItem("1", "q", {"A": "a", "B": "b"}, "A"),
        MCQItem("2", "q", {"A": "a", "B": "b"}, "B"),
        MCQItem("3", "q", {"A": "a", "B": "b"}, "B"),
    ]
    assert score(items, {"1": "A", "2": "A"}) == {"n": 3, "correct": 1, "accuracy": 1 / 3}
    with pytest.raises(ValueError):
        score([], {})


def test_loaders_on_fixtures():
    medqa = load_medqa(DATA / "medqa_4opt.jsonl")
    assert [i.id for i in medqa] == ["medqa-0", "medqa-1"]
    assert medqa[0].options == {"A": "Drug A", "B": "Drug B", "C": "Drug C", "D": "Drug D"}
    assert [i.answer for i in medqa] == ["B", "C"]

    medmcqa = load_medmcqa(DATA / "medmcqa_dev.jsonl")
    assert [i.id for i in medmcqa] == ["mm-0001", "mm-0002"]
    assert medmcqa[0].options["A"] == "Axillary"
    assert [i.answer for i in medmcqa] == ["A", "D"]  # cop 1..4 (documented release)

    pubmedqa = load_pubmedqa(DATA / "pubmedqa_ori_pqal.json")
    assert [i.id for i in pubmedqa] == ["10000001", "10000002"]
    assert pubmedqa[0].options == {"yes": "yes", "no": "no", "maybe": "maybe"}
    assert [i.answer for i in pubmedqa] == ["yes", "maybe"]
    assert "Background sentence." in pubmedqa[0].question
    assert "Does drug X reduce mortality?" in pubmedqa[0].question
    assert "SECRET-LONG-ANSWER" not in pubmedqa[0].question


def test_medmcqa_zero_based(tmp_path):
    rows = [{"id": "x", "question": "q", "opa": "a", "opb": "b", "opc": "c", "opd": "d", "cop": 0}]
    path = tmp_path / "dev.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    with pytest.raises(ValueError, match="cop"):
        load_medmcqa(path)  # 0 is out of the documented 1..4 range
    assert load_medmcqa(path, cop_base=0)[0].answer == "A"


def test_medqa_rejects_five_options(tmp_path):
    row = {"question": "q", "options": dict(zip("ABCDE", "abcde", strict=True)), "answer_idx": "E"}
    path = tmp_path / "test.jsonl"
    path.write_text(json.dumps(row), encoding="utf-8")
    with pytest.raises(ValueError, match="4-option"):
        load_medqa(path)


def test_loaders_refuse_01_raw(tmp_path):
    raw = tmp_path / "01_raw" / "medqa"
    raw.mkdir(parents=True)
    path = raw / "test.jsonl"
    path.write_text((DATA / "medqa_4opt.jsonl").read_text(encoding="utf-8"), encoding="utf-8")
    with pytest.raises(ValueError, match="01_raw"):
        load_medqa(path)


def test_load_items_dispatch_and_unknown():
    assert len(load_items("medqa", DATA / "medqa_4opt.jsonl")) == 2
    with pytest.raises(ValueError, match="benchmark"):
        load_items("mmlu", DATA / "medqa_4opt.jsonl")


def test_format_prompt():
    item = load_medqa(DATA / "medqa_4opt.jsonl")[0]
    prompt = format_prompt(item)
    assert "A. Drug A" in prompt and "D. Drug D" in prompt
    assert prompt.rstrip().endswith("Answer with the letter of the correct option only.")
    pq = load_pubmedqa(DATA / "pubmedqa_ori_pqal.json")[0]
    assert format_prompt(pq).rstrip().endswith("Answer with yes, no or maybe only.")


class FakeTokenizer:
    def __init__(self, vocab):
        self.vocab = vocab

    def encode(self, text, add_special_tokens=False):
        assert add_special_tokens is False
        return [self.vocab[text]]


def test_option_token_ids_case_variants():
    tok = FakeTokenizer(
        {"A": 1, "B": 2, "yes": 10, "Yes": 11, "no": 12, "No": 12, "maybe": 13, "Maybe": 14}
    )
    assert option_token_ids(tok, ["A", "B"]) == {"A": [1], "B": [2]}
    assert option_token_ids(tok, ["yes", "no", "maybe"]) == {
        "yes": [10, 11],
        "no": [12],
        "maybe": [13, 14],
    }


def test_option_token_ids_must_be_distinct():
    tok = FakeTokenizer({"A": 1, "B": 1})
    with pytest.raises(ValueError, match="token"):
        option_token_ids(tok, ["A", "B"])


def test_option_logprobs_logsumexp():
    lp = {10: math.log(0.2), 11: math.log(0.3), 12: math.log(0.1)}
    out = option_logprobs(lp.__getitem__, {"yes": [10, 11], "no": [12]})
    assert out["yes"] == pytest.approx(math.log(0.5))
    assert out["no"] == pytest.approx(math.log(0.1))


def test_evaluate_records_items_and_unit():
    items = load_medqa(DATA / "medqa_4opt.jsonl")
    fake = {
        "medqa-0": {"A": -2.0, "B": -0.1, "C": -3.0, "D": -3.0},
        "medqa-1": {"A": -0.1, "B": -2.0, "C": -3.0, "D": -3.0},
    }
    result = evaluate(items, lambda item: fake[item.id])
    assert result["n"] == 2 and result["correct"] == 1
    assert result["accuracy"] == 0.5
    assert result["accuracy_unit"] == "fraction"
    assert result["items"][0] == {
        "id": "medqa-0",
        "answer": "B",
        "prediction": "B",
        "logprobs": fake["medqa-0"],
    }
