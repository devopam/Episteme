"""The shipped round 2 SFT configs."""

from __future__ import annotations

from pathlib import Path

import pytest

from episteme.train.config import load_config

CONFIG_DIR = Path(__file__).resolve().parents[2] / "train" / "configs"


@pytest.mark.parametrize("size,hours", [("4b", 5), ("1.7b", 3)])
def test_r2_configs_point_at_r1_cpt_and_r2_repos(size, hours):
    r1_cpt = load_config(CONFIG_DIR / f"r1-qwen3-{size}-cpt.json")
    r1_sft = load_config(CONFIG_DIR / f"r1-qwen3-{size}-sft.json")
    cfg = load_config(CONFIG_DIR / f"r2-qwen3-{size}-sft.json")
    assert cfg.stage == "sft" and cfg.base_model == r1_sft.base_model
    # Starts from the merged round 1 CPT weights of the same size, as round 1 SFT did.
    assert cfg.init_model == r1_cpt.output_dir + "-merged" == r1_sft.init_model
    assert cfg.hub_repo == f"episteme-qwen3-{size}-r2"
    assert cfg.hub_repo != r1_sft.hub_repo
    assert (cfg.max_seq_len, cfg.per_device_batch, cfg.grad_accum) == (16384, 2, 8)
    assert cfg.max_hours == hours and cfg.max_steps is None
    assert cfg.precision == "bf16" and cfg.chat_mix_file is None
    assert cfg.epochs == 2 and not cfg.train_embeddings
    assert (cfg.lora_rank, cfg.lora_alpha, cfg.learning_rate) == (32, 32, 1e-4)
    assert cfg.checkpoint_every_minutes <= 30 and cfg.save_total_limit >= 3
    # Round 2 data and output never overlap with round 1.
    for path in (cfg.train_file, cfg.validation_file, cfg.test_file, cfg.output_dir):
        assert "sft_r2" in path
    assert cfg.output_dir != r1_sft.output_dir
