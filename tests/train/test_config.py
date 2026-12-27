"""TrainConfig loading and the shipped round 1 configs."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from episteme.train.config import TrainConfig, load_config

CONFIG_DIR = Path(__file__).resolve().parents[2] / "train" / "configs"


def _base(**over) -> dict:
    cfg = {
        "stage": "sft",
        "base_model": "Qwen/Qwen3-0.6B",
        "train_file": "data/train.jsonl",
        "validation_file": None,
        "chat_mix_file": None,
        "max_seq_len": 1024,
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
        "resume": False,
        "output_dir": "data/out",
    }
    cfg.update(over)
    return cfg


def _write(tmp_path: Path, cfg: dict) -> Path:
    path = tmp_path / "c.json"
    path.write_text(json.dumps(cfg), encoding="utf-8")
    return path


def test_load_config_reads_fields_and_defaults(tmp_path):
    cfg = load_config(_write(tmp_path, _base()))
    assert isinstance(cfg, TrainConfig)
    assert cfg.stage == "sft" and cfg.max_hours == 1.0
    assert cfg.checkpoint_every_minutes == 30 and cfg.seed == 7 and cfg.max_steps is None
    with pytest.raises(AttributeError):
        cfg.seed = 8  # frozen


def test_prune_hub_history_defaults_to_true(tmp_path):
    assert load_config(_write(tmp_path, _base())).prune_hub_history is True
    assert load_config(_write(tmp_path, _base(prune_hub_history=False))).prune_hub_history is False


def test_load_config_rejects_unknown_key(tmp_path):
    with pytest.raises(ValueError, match="unknown"):
        load_config(_write(tmp_path, _base(lr_typo=1)))


def test_load_config_rejects_missing_key(tmp_path):
    cfg = _base()
    del cfg["hub_repo"]
    with pytest.raises(ValueError, match="hub_repo"):
        load_config(_write(tmp_path, cfg))


def test_checkpoint_interval_capped(tmp_path):
    with pytest.raises(ValueError, match="checkpoint_every_minutes"):
        load_config(_write(tmp_path, _base(checkpoint_every_minutes=45)))


@pytest.mark.parametrize("hours", [0, -1])
def test_max_hours_positive(tmp_path, hours):
    with pytest.raises(ValueError, match="max_hours"):
        load_config(_write(tmp_path, _base(max_hours=hours)))


@pytest.mark.parametrize(
    "over",
    [
        {"stage": "dpo"},
        {"precision": "fp32"},
        {"chat_mix_file": "data/cpt_chat.jsonl"},  # CPT only
        {"embedding_learning_rate": 5e-6},  # needs train_embeddings
        {"lora_rank": "8"},
        {"resume": "yes"},
        {"prune_hub_history": "yes"},
        {"warmup_ratio": 1.5},
        {"save_total_limit": 0},
    ],
)
def test_load_config_rejects_bad_values(tmp_path, over):
    with pytest.raises(ValueError):
        load_config(_write(tmp_path, _base(**over)))


def _all_configs() -> dict[str, TrainConfig]:
    return {p.stem: load_config(p) for p in sorted(CONFIG_DIR.glob("*.json"))}


def _configs() -> dict[str, TrainConfig]:
    """The round 1 configs (round 2 has its own test, ``test_configs_r2``)."""
    return {k: v for k, v in _all_configs().items() if k.startswith("r1-")}


def test_configs_valid():
    cfgs = _configs()
    assert sorted(cfgs) == sorted(
        f"r1-{size}-{stage}"
        for size in ("rehearsal-0.6b", "qwen3-4b", "qwen3-1.7b")
        for stage in ("cpt", "sft")
    )
    for name, cfg in cfgs.items():
        assert cfg.stage == name.rsplit("-", 1)[1]
        assert cfg.checkpoint_every_minutes <= 30
        assert cfg.save_total_limit >= 3
        if "rehearsal" in name:
            assert cfg.precision == "fp16" and cfg.base_model == "Qwen/Qwen3-0.6B"
            assert cfg.max_hours == 1 and cfg.max_steps is not None
            # several timed checkpoints within max_steps, so resume can be rehearsed,
            # and far enough apart that uploads keep up with checkpoint rotation
            assert cfg.checkpoint_every_minutes >= 3 and cfg.max_steps >= 300
        else:
            assert cfg.precision == "bf16" and cfg.max_steps is None
        if cfg.stage == "cpt":
            assert (cfg.lora_rank, cfg.lora_alpha, cfg.learning_rate) == (64, 64, 5e-5)
            assert cfg.train_embeddings and cfg.embedding_learning_rate == 5e-6
            assert cfg.epochs == 1 and cfg.max_seq_len == 4096 and cfg.chat_mix_file
        else:
            assert (cfg.lora_rank, cfg.lora_alpha, cfg.learning_rate) == (32, 32, 1e-4)
            assert not cfg.train_embeddings and cfg.chat_mix_file is None
            assert cfg.epochs == 2 and cfg.max_seq_len == 8192
            # SFT starts from the merged CPT weights of the same size.
            assert cfg.init_model == cfgs[name[: -len("sft")] + "cpt"].output_dir + "-merged"
    assert cfgs["r1-qwen3-4b-cpt"].max_hours == 12
    assert cfgs["r1-qwen3-1.7b-cpt"].max_hours == 6
    assert cfgs["r1-qwen3-4b-sft"].max_hours == 3 and cfgs["r1-qwen3-1.7b-sft"].max_hours == 3
    assert cfgs["r1-qwen3-4b-sft"].hub_repo == "episteme-qwen3-4b-r1"
    assert cfgs["r1-qwen3-1.7b-sft"].hub_repo == "episteme-qwen3-1.7b-r1"


def test_config_hub_repos_and_outputs_unique():
    """Stages never share a Hub repo: both would write ``last-checkpoint/``."""
    cfgs = _all_configs().values()
    repos = [c.hub_repo for c in cfgs]
    outs = [c.output_dir for c in cfgs]
    assert len(set(repos)) == len(repos) and len(set(outs)) == len(outs)


def test_no_heavy_import_at_module_level():
    """Runs in a fresh interpreter: the dev venv may hold torch, imported by other tests."""
    code = (
        "import importlib, sys\n"
        "for m in ('episteme.train', 'episteme.train.config', 'episteme.train.callbacks',\n"
        "          'episteme.train.data', 'episteme.train.common', 'episteme.train.cpt',\n"
        "          'episteme.train.sft', 'episteme.train.__main__', 'episteme.train.export',\n"
        "          'episteme.train.mcq', 'episteme.train.model_card'):\n"
        "    importlib.import_module(m)\n"
        "heavy = [m for m in ('unsloth', 'torch', 'transformers', 'trl', 'peft', 'datasets',\n"
        "                     'huggingface_hub', 'episteme.config') if m in sys.modules]\n"
        "assert not heavy, heavy\n"
    )
    res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


def test_test_file_is_for_sft_only(tmp_path):
    cfg = load_config(_write(tmp_path, _base(test_file="data/test.jsonl")))
    assert cfg.test_file == "data/test.jsonl"
    with pytest.raises(ValueError, match="test_file"):
        load_config(_write(tmp_path, _base(stage="cpt", test_file="data/test.jsonl")))
    for name in ("r1-qwen3-4b-sft", "r1-qwen3-1.7b-sft", "r1-rehearsal-0.6b-sft"):
        shipped = load_config(CONFIG_DIR / f"{name}.json")
        assert shipped.test_file == shipped.validation_file.replace("validation", "test")
