"""Stage B run with fake GPU modules: per-turn examples with the real Qwen3 template,
the over-length drop count and the held-out test loss in the run manifest."""

from __future__ import annotations

import json
import sys
import types

import episteme.train.sft as sft

from ._qwen3_template import GENERATION_PROMPT, Qwen3TemplateTokenizer
from .test_data import _harness_records


class _Dataset(list):
    @classmethod
    def from_list(cls, rows):
        return cls(rows)


class _Trainer:
    instances: list[_Trainer] = []

    def __init__(self, *, model, processing_class, train_dataset, eval_dataset, args, callbacks):
        self.train_dataset, self.eval_dataset, self.args = train_dataset, eval_dataset, args
        self.state = types.SimpleNamespace(global_step=5)
        self.evaluated = []
        _Trainer.instances.append(self)

    def train(self, resume_from_checkpoint=None):
        pass

    def save_model(self):
        pass

    def evaluate(self, eval_dataset=None, metric_key_prefix="eval"):
        self.evaluated.append((eval_dataset, metric_key_prefix))
        return {f"{metric_key_prefix}_loss": 0.75}


def _install_fakes(monkeypatch, tok):
    monkeypatch.setitem(sys.modules, "unsloth", types.ModuleType("unsloth"))
    datasets = types.ModuleType("datasets")
    datasets.Dataset = _Dataset
    monkeypatch.setitem(sys.modules, "datasets", datasets)
    trl = types.ModuleType("trl")
    trl.SFTConfig = lambda **kw: kw
    trl.SFTTrainer = _Trainer
    monkeypatch.setitem(sys.modules, "trl", trl)
    monkeypatch.setattr(sft, "load_model", lambda cfg: (object(), tok))
    monkeypatch.setattr(sft, "resolve_repo", lambda name: f"o/{name}")
    monkeypatch.setattr(sft, "track_pushes", lambda trainer, on_idle=None: [])
    monkeypatch.setattr(sft, "check_pushes", lambda jobs: {"checkpoint_jobs": 0, "failed": []})
    monkeypatch.setattr(sft, "push_manifest", lambda repo, path: None)
    monkeypatch.setattr(sft, "prune_hub_history", lambda repo: 0)
    monkeypatch.setattr(sft, "package_versions", lambda: {})


def _write(path, recs):
    path.write_text("".join(json.dumps(r) + "\n" for r in recs), encoding="utf-8")
    return path


def _config(tmp_path, max_seq_len):
    recs = _harness_records()
    cfg = {
        "stage": "sft",
        "base_model": "Qwen/Qwen3-0.6B",
        "train_file": str(_write(tmp_path / "train.jsonl", recs)),
        "validation_file": str(_write(tmp_path / "validation.jsonl", recs[2:])),
        "test_file": str(_write(tmp_path / "test.jsonl", recs[1:])),
        "max_seq_len": max_seq_len,
        "lora_rank": 8,
        "lora_alpha": 8,
        "learning_rate": 1e-4,
        "epochs": 1,
        "per_device_batch": 1,
        "grad_accum": 1,
        "precision": "fp16",
        "train_embeddings": False,
        "max_hours": 1,
        "hub_repo": "episteme-test",
        "output_dir": str(tmp_path / "out"),
    }
    path = tmp_path / "sft.json"
    path.write_text(json.dumps(cfg), encoding="utf-8")
    return path


def test_sft_run_trains_per_turn_and_records_test_loss(tmp_path, monkeypatch):
    tok = Qwen3TemplateTokenizer()
    _install_fakes(monkeypatch, tok)
    _Trainer.instances.clear()
    manifest = sft.run(_config(tmp_path, 100_000))
    (trainer,) = _Trainer.instances
    # 3 records: 3 + 2 + 1 assistant turns, each its own example.
    assert len(trainer.train_dataset) == 6
    for ex in trainer.train_dataset:
        n_prompt = ex["labels"].count(-100)
        assert "".join(map(chr, ex["input_ids"][:n_prompt])).endswith(GENERATION_PROMPT)
    assert "dataset_text_field" not in trainer.args
    ((test_ds, prefix),) = trainer.evaluated
    assert prefix == "test" and len(test_ds) == 3
    assert manifest["metrics"] == {"test_loss": 0.75}
    assert manifest["counts"]["test_rows"] == 3
    assert manifest["counts"]["dropped_over_length"] == 0
    assert any(i["path"].endswith("test.jsonl") for i in manifest["inputs"])


def test_sft_run_drops_and_counts_over_length(tmp_path, monkeypatch):
    tok = Qwen3TemplateTokenizer()
    _install_fakes(monkeypatch, tok)
    _Trainer.instances.clear()
    # Long enough for the plain-chat example only: every tool turn is dropped.
    manifest = sft.run(_config(tmp_path, 200))
    counts = manifest["counts"]
    assert counts["train_rows"] == 1
    assert counts["train_dropped_over_length"] == 5
    assert counts["train_dropped_over_length_grounded_qa"] == 3
    assert counts["test_dropped_over_length_background"] == 2
    assert counts["dropped_over_length"] == 5 + 0 + 2
