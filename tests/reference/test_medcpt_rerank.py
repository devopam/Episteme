"""MedCPT cross-encoder scorer: order, batching, deadline, empty input."""

from __future__ import annotations

import pytest
import torch

from episteme import config
from episteme.reference.medcpt_rerank import CrossEncoderScorer


class FakeTokenizer:
    def __init__(self) -> None:
        self.calls: list[tuple[list, dict]] = []

    def decode(self, ids, **kwargs):
        return " ".join(f"w{i}" for i in ids)

    def __call__(self, questions, passages=None, **kwargs):
        if passages is None:  # one text alone: word-level ids (the question cut)
            return {"input_ids": list(range(len(questions.split())))}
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


def _batch(monkeypatch, size, max_tokens=256, q_tokens=64):
    fake = type(
        "S",
        (),
        {
            "medcpt_batch": size,
            "medcpt_threads": 1,
            "rerank_max_tokens": max_tokens,
            "rerank_question_max_tokens": q_tokens,
        },
    )()
    monkeypatch.setattr(config, "get_settings", lambda: fake)


def _scorer():
    tok, model = FakeTokenizer(), FakeModel()
    return CrossEncoderScorer(tok, model, "m", "r"), tok, model


def test_score_keeps_order(monkeypatch):
    _batch(monkeypatch, 32, max_tokens=123)
    scorer, tok, _ = _scorer()
    out = scorer.score("q", ["aaa", "a", "aa"])
    assert out == [3.0, 1.0, 2.0]
    (questions, passages), kw = tok.calls[0]
    assert questions == ["q", "q", "q"] and passages == ["aaa", "a", "aa"]
    assert kw["truncation"] == "only_second"
    assert kw["max_length"] == 123  # the rerank_max_tokens setting


def test_long_question_is_cut_before_pairing(monkeypatch):
    _batch(monkeypatch, 32, max_tokens=20, q_tokens=5)
    scorer, tok, _ = _scorer()
    long_q = " ".join(f"t{i}" for i in range(50))
    out = scorer.score(long_q, ["aaa", "a"])
    assert out == [3.0, 1.0]  # scored, no error
    (questions, _), kw = tok.calls[0]
    assert questions == ["w0 w1 w2 w3 w4"] * 2  # the question side is 5 tokens
    assert kw["truncation"] == "only_second"


def test_short_question_is_not_cut(monkeypatch):
    _batch(monkeypatch, 32, q_tokens=5)
    scorer, tok, _ = _scorer()
    scorer.score("what is x", ["aaa"])
    (questions, _), _kw = tok.calls[0]
    assert questions == ["what is x"]


def test_score_batches_records_the_cut(monkeypatch):
    _batch(monkeypatch, 32, q_tokens=2)
    scorer, _, _ = _scorer()
    out = scorer.score_batches("a b c d", ["x"], deadline=10.0, clock=lambda: 0.0)
    assert out == ([1.0], True)
    out = scorer.score_batches("a b", ["x"], deadline=10.0, clock=lambda: 0.0)
    assert out == ([1.0], False)  # each call has its own flag; nothing is shared


def test_attributes():
    scorer, _, _ = _scorer()
    assert (scorer.model, scorer.revision) == ("m", "r")


def test_empty_passages():
    scorer, tok, model = _scorer()
    assert scorer.score("q", []) == []
    assert scorer.score_batches("q", [], deadline=0.0) == ([], False)
    assert model.batches == 0 and tok.calls == []


def test_score_batches_all_when_in_time(monkeypatch):
    _batch(monkeypatch, 2)
    scorer, _, model = _scorer()
    passages = ["a", "bb", "ccc", "dddd", "eeeee"]
    out = scorer.score_batches("q", passages, deadline=100.0, clock=lambda: 0.0)
    assert out == (scorer.score("q", passages), False)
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


def test_load_is_offline(monkeypatch):
    # The load passes local_files_only and use_safetensors=False, and runs inside
    # config.hf_offline_load(): no Hub call, no safetensors auto-conversion thread.
    import os

    from episteme.reference import medcpt_rerank

    monkeypatch.delenv("DISABLE_SAFETENSORS_CONVERSION", raising=False)
    seen: list[tuple[str, tuple, dict, dict]] = []

    def recorder(name):
        def from_pretrained(*args, **kwargs):
            env = {k: os.environ.get(k) for k in config.HF_OFFLINE_LOAD_ENV}
            seen.append((name, args, kwargs, env))
            return FakeTokenizer() if name == "tokenizer" else FakeModel()

        return from_pretrained

    monkeypatch.setattr(medcpt_rerank.AutoTokenizer, "from_pretrained", recorder("tokenizer"))
    monkeypatch.setattr(
        medcpt_rerank.AutoModelForSequenceClassification, "from_pretrained", recorder("model")
    )
    scorer = CrossEncoderScorer.load()
    assert (scorer.model, scorer.revision) == (
        config.MEDCPT_CROSS_MODEL,
        config.MEDCPT_CROSS_REVISION,
    )
    offline = {"DISABLE_SAFETENSORS_CONVERSION": "1"}
    (tname, targs, tkw, tenv), (mname, margs, mkw, menv) = seen
    assert (tname, mname) == ("tokenizer", "model")
    assert targs == margs == (config.MEDCPT_CROSS_MODEL,)
    assert tkw == {"revision": config.MEDCPT_CROSS_REVISION, "local_files_only": True}
    assert mkw == {
        "revision": config.MEDCPT_CROSS_REVISION,
        "local_files_only": True,
        "use_safetensors": False,
    }
    assert tenv == menv == offline
    # The previous environment is back after the load.
    assert "DISABLE_SAFETENSORS_CONVERSION" not in os.environ


def test_hf_offline_load_restores_previous_values(monkeypatch):
    import os

    monkeypatch.setenv("DISABLE_SAFETENSORS_CONVERSION", "0")
    with config.hf_offline_load():
        assert os.environ["DISABLE_SAFETENSORS_CONVERSION"] == "1"
    assert os.environ["DISABLE_SAFETENSORS_CONVERSION"] == "0"
    monkeypatch.delenv("DISABLE_SAFETENSORS_CONVERSION")
    with config.hf_offline_load():
        pass
    assert "DISABLE_SAFETENSORS_CONVERSION" not in os.environ
