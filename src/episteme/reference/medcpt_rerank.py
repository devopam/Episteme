"""MedCPT cross-encoder (NCBI): scores (question, passage) pairs for passage re-rank.

Construction never downloads or contacts the Hub: the model loads from the local Hugging
Face cache at a pinned revision (``local_files_only``, ``use_safetensors=False`` because the
snapshot has ``pytorch_model.bin`` only, and ``config.hf_offline_load()`` so transformers
starts no safetensors auto-conversion). Only ``medcpt.download_models("cross")``
downloads. The score is the single logit of the model; a higher score means a more
relevant passage. A pair is cut to ``rerank_max_tokens`` tokens: the question side first
to ``rerank_question_max_tokens`` (``question_truncated`` records the cut), then the
passage side.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

import torch
from transformers import AutoModelForSequenceClassification, AutoTokenizer

from episteme import config


class CrossEncoderScorer:
    def __init__(self, tokenizer: Any, model: Any, model_id: str, revision: str) -> None:
        self._tokenizer = tokenizer
        self._model = model
        self.model = model_id
        self.revision = revision
        self.question_truncated = False  # set by score / score_batches
        if hasattr(model, "eval"):
            model.eval()

    @classmethod
    def load(cls) -> CrossEncoderScorer:
        model_id, revision = config.MEDCPT_CROSS_MODEL, config.MEDCPT_CROSS_REVISION
        try:
            with config.hf_offline_load():
                tokenizer = AutoTokenizer.from_pretrained(
                    model_id, revision=revision, local_files_only=True
                )
                model = AutoModelForSequenceClassification.from_pretrained(
                    model_id, revision=revision, local_files_only=True, use_safetensors=False
                )
        except OSError as exc:
            raise RuntimeError(
                f"model {model_id}@{revision} is not in the Hugging Face cache; run "
                "`python -m episteme.reference.medcpt download --model cross` "
                "(runbook 5.20.2)"
            ) from exc
        return cls(tokenizer, model, model_id, revision)

    def _cut_question(self, question: str) -> str:
        """The question cut to ``rerank_question_max_tokens`` tokens. A question that
        fills the whole pair would leave no room for the passage (the tokenizer raises
        with ``only_second``). Sets ``question_truncated``."""
        limit = config.get_settings().rerank_question_max_tokens
        ids = self._tokenizer(question, add_special_tokens=False)["input_ids"]
        self.question_truncated = len(ids) > limit
        if not self.question_truncated:
            return question
        return self._tokenizer.decode(ids[:limit], skip_special_tokens=True)

    def _score_batch(self, question: str, passages: list[str]) -> list[float]:
        settings = config.get_settings()
        torch.set_num_threads(settings.medcpt_threads)
        with torch.no_grad():
            enc = self._tokenizer(
                [question] * len(passages),
                passages,
                truncation="only_second",
                padding=True,
                max_length=settings.rerank_max_tokens,
                return_tensors="pt",
            )
            logits = self._model(**enc).logits
        return [float(x) for x in logits.reshape(-1).tolist()]

    def score(self, question: str, passages: list[str]) -> list[float]:
        """One score per passage, in the order of ``passages``."""
        self.question_truncated = False
        if not passages:
            return []
        question = self._cut_question(question)
        step = config.get_settings().medcpt_batch
        out: list[float] = []
        for start in range(0, len(passages), step):
            out.extend(self._score_batch(question, passages[start : start + step]))
        return out

    def score_batches(
        self,
        question: str,
        passages: list[str],
        deadline: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> list[float] | None:
        """Like ``score``, but ``None`` when a batch would start after ``deadline``
        (a ``clock()`` value): never a partial list."""
        self.question_truncated = False
        if not passages:
            return []
        question = self._cut_question(question)
        step = config.get_settings().medcpt_batch
        out: list[float] = []
        for start in range(0, len(passages), step):
            if clock() > deadline:
                return None
            out.extend(self._score_batch(question, passages[start : start + step]))
        return out
