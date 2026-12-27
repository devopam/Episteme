"""Model card rendering: required fields, licence and attribution."""

from __future__ import annotations

import pytest

from episteme.train.model_card import MEDQUAD_ATTRIBUTION, default_card, render


def _card(**over) -> dict:
    card = default_card("Qwen/Qwen3-4B", "deepseek-flash")
    card.update(
        round="r1",
        data_repo="episteme-sft-r1-data",
        slice_manifest_hash="a" * 64,
        licence_classes=["cc0", "cc-by"],
        scores={"medqa": {"base": 0.61, "tuned": 0.63}, "pubmedqa": 0.7},
    )
    card.update(over)
    return card


def test_card_requires_attribution():
    card = _card()
    del card["datasets"]
    with pytest.raises(KeyError):
        render(card)
    text = render(_card())
    assert "CC BY 4.0" in text
    assert "apache-2.0" in text
    assert MEDQUAD_ATTRIBUTION in text


def test_card_rejects_datasets_without_medquad_line():
    with pytest.raises(ValueError, match="MedQuAD"):
        render(_card(datasets=["something else"]))


@pytest.mark.parametrize(
    "key",
    [
        "base_model",
        "base_licence",
        "slice_manifest_hash",
        "licence_classes",
        "teacher",
        "scores",
        "round",
        "data_repo",
    ],
)
def test_card_missing_key_raises(key):
    card = _card()
    del card[key]
    with pytest.raises(KeyError):
        render(card)


def test_card_content():
    text = render(_card(round_manifest_hash="b" * 64))
    head, _, body = text.partition("\n---\n")
    assert head.startswith("---\n")
    assert "license: apache-2.0" in head
    assert "base_model: Qwen/Qwen3-4B" in head
    assert "CC BY" not in head  # attribution stays in the body, not in YAML
    assert "deepseek-flash" in body
    assert "r1" in body
    assert "a" * 64 in body and "b" * 64 in body
    assert "episteme-sft-r1-data" in body
    assert "cc0" in body and "cc-by" in body
    assert "| medqa | 0.61 | 0.63 |" in body
    assert "| pubmedqa |  | 0.7 |" in body


def test_card_without_scores_says_not_measured():
    assert "Not measured yet" in render(_card(scores={}))


def test_default_card_values():
    card = default_card("Qwen/Qwen3-1.7B", "deepseek-flash")
    assert card["base_licence"] == "apache-2.0"
    assert card["teacher"] == "deepseek-flash"
    assert default_card("Qwen/Qwen3-1.7B", "other-model")["teacher"] == "other-model"
    assert "round" not in card and "data_repo" not in card
    assert card["datasets"][0] == ("MedQuAD, Ben Abacha and Demner-Fushman (2019), CC BY 4.0")


def test_card_without_data_repo_raises():
    card = _card()
    del card["data_repo"]
    with pytest.raises(KeyError, match="data_repo"):
        render(card)
