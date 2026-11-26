"""MedCPT cross-encoder scorer: order, batching, deadline, empty input."""

from __future__ import annotations

import pytest
import torch

from episteme import config
from episteme.reference.medcpt_rerank import CrossEncoderScorer


class FakeTokenizer:
    def __init__(self) -> None:
        self.calls: list[tuple[list, dict]] = []

    def __call__(self, questions, passages, **kwargs):
        self.calls.append(((list(questions), list(passages)), kwargs))
        # the score of a passage is its length: the fake model reads it back
        ids = torch.tensor([[float(len(p))] for p in passages])
        return {"input_ids": ids}


class FakeModel:
    def __init__(self) -> None:
        self.batches = 0

    def __call__(self, **inputs):
        self.batches += 1
        return type("Out", (), {"logits": inputs["input_ids"]})()


def _batch(monkeypatch, size):
    fake = type("S", (), {"medcpt_batch": size, "medcpt_threads": 1})()
    monkeypatch.setattr(config, "get_settings", lambda: fake)


def _scorer():
    tok, model = FakeTokenizer(), FakeModel()
    return CrossEncoderScorer(tok, model, "m", "r"), tok, model


def test_score_keeps_order():
    scorer, tok, _ = _scorer()
    out = scorer.score("q", ["aaa", "a", "aa"])
    assert out == [3.0, 1.0, 2.0]
    (questions, passages), kw = tok.calls[0]
    assert questions == ["q", "q", "q"] and passages == ["aaa", "a", "aa"]
    assert kw["truncation"] == "only_second"
    assert kw["max_length"] == 512


def test_attributes():
    scorer, _, _ = _scorer()
    assert (scorer.model, scorer.revision) == ("m", "r")


def test_empty_passages():
    scorer, tok, model = _scorer()
    assert scorer.score("q", []) == []
    assert scorer.score_batches("q", [], deadline=0.0) == []
    assert model.batches == 0 and tok.calls == []


def test_score_batches_all_when_in_time(monkeypatch):
    _batch(monkeypatch, 2)
    scorer, _, model = _scorer()
    passages = ["a", "bb", "ccc", "dddd", "eeeee"]
    out = scorer.score_batches("q", passages, deadline=100.0, clock=lambda: 0.0)
    assert out == scorer.score("q", passages)
    assert model.batches >= 3


def test_score_batches_none_when_deadline_passes(monkeypatch):
    _batch(monkeypatch, 2)
    scorer, _, model = _scorer()
    times = iter([0.0, 5.0, 5.0, 5.0])  # first batch starts in time, second after deadline
    out = scorer.score_batches(
        "q", ["a", "bb", "ccc", "dddd"], deadline=1.0, clock=lambda: next(times)
    )
    assert out is None
    assert model.batches == 1


@pytest.mark.slow
def test_real_model_ranks_relevant_first():
    try:
        scorer = CrossEncoderScorer.load()
    except RuntimeError:
        pytest.skip("MedCPT cross-encoder is not in the Hugging Face cache")
    good, bad = scorer.score(
        "atorvastatin muscle damage",
        [
            "Statin myopathy presents with muscle pain and raised creatine kinase.",
            "Malaria is a mosquito-borne parasitic disease caused by Plasmodium.",
        ],
    )
    assert good > bad


def test_download_cross_fetches_pinned_revision(monkeypatch, capsys):
    import huggingface_hub

    from episteme.reference import medcpt

    seen = []
    monkeypatch.setattr(huggingface_hub, "snapshot_download", lambda **kw: seen.append(kw))
    assert medcpt.main(["download", "--model", "cross"]) == 0
    assert seen == [
        {"repo_id": config.MEDCPT_CROSS_MODEL, "revision": config.MEDCPT_CROSS_REVISION}
    ]
