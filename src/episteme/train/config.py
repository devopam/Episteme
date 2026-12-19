"""Training run configuration, loaded from a JSON file (``train/configs/*.json``).

Paths in a config (``train_file``, ``validation_file``, ``test_file``, ``chat_mix_file``,
``init_model``, ``output_dir``) are relative to the working directory the
operator runs ``python -m episteme.train`` from, which is the repository root.

``hub_repo`` is a Hub model repository name. A bare name (no ``/``) is created
under the namespace of the token's owner (``HF_TOKEN``, read by huggingface_hub
itself); ``<org>/<name>`` names a namespace explicitly. Each config has its own
repository: ``hub_strategy="checkpoint"`` writes ``last-checkpoint/`` at the
repository root, so two stages in one repository would resume from each other.

For CPT, ``train_file`` is the Stage A slice directory (``stage_a/part-*``) and
``chat_mix_file`` is ``cpt_chat.jsonl``. For SFT, ``test_file`` is the held-out split
(``test.jsonl``): its loss is recorded in the run manifest; ``init_model`` names the
weights to start from (the merged CPT model); ``base_model`` stays the
published checkpoint those weights derive from.
"""

from __future__ import annotations

import json
from dataclasses import MISSING, dataclass, fields
from pathlib import Path
from typing import Literal

MAX_CHECKPOINT_MINUTES = 30


@dataclass(frozen=True)
class TrainConfig:
    stage: Literal["cpt", "sft"]
    base_model: str
    train_file: str
    max_seq_len: int
    lora_rank: int
    lora_alpha: int
    learning_rate: float
    epochs: float
    per_device_batch: int
    grad_accum: int
    precision: Literal["fp16", "bf16"]
    train_embeddings: bool
    max_hours: float
    hub_repo: str
    output_dir: str
    validation_file: str | None = None
    test_file: str | None = None
    chat_mix_file: str | None = None
    init_model: str | None = None
    resume: bool = False
    checkpoint_every_minutes: int = MAX_CHECKPOINT_MINUTES
    seed: int = 7
    max_steps: int | None = None
    embedding_learning_rate: float | None = None
    lora_dropout: float = 0.0
    warmup_ratio: float = 0.03
    weight_decay: float = 0.0
    optim: str = "adamw_8bit"
    logging_steps: int = 10
    save_total_limit: int = 3
    prune_hub_history: bool = True


_STR = (str,)
_INT = (int,)
_FLOAT = (int, float)
_TYPES: dict[str, tuple[tuple[type, ...], bool]] = {
    # name: (accepted types, nullable)
    "stage": (_STR, False),
    "base_model": (_STR, False),
    "train_file": (_STR, False),
    "max_seq_len": (_INT, False),
    "lora_rank": (_INT, False),
    "lora_alpha": (_INT, False),
    "learning_rate": (_FLOAT, False),
    "epochs": (_FLOAT, False),
    "per_device_batch": (_INT, False),
    "grad_accum": (_INT, False),
    "precision": (_STR, False),
    "train_embeddings": ((bool,), False),
    "max_hours": (_FLOAT, False),
    "hub_repo": (_STR, False),
    "output_dir": (_STR, False),
    "validation_file": (_STR, True),
    "test_file": (_STR, True),
    "chat_mix_file": (_STR, True),
    "init_model": (_STR, True),
    "resume": ((bool,), False),
    "checkpoint_every_minutes": (_INT, False),
    "seed": (_INT, False),
    "max_steps": (_INT, True),
    "embedding_learning_rate": (_FLOAT, True),
    "lora_dropout": (_FLOAT, False),
    "warmup_ratio": (_FLOAT, False),
    "weight_decay": (_FLOAT, False),
    "optim": (_STR, False),
    "logging_steps": (_INT, False),
    "save_total_limit": (_INT, False),
    "prune_hub_history": ((bool,), False),
}


def _check_type(name: str, value: object) -> None:
    types, nullable = _TYPES[name]
    if value is None and nullable:
        return
    # bool is an int subclass: accept it only where bool is the declared type.
    if isinstance(value, bool) and bool not in types:
        raise ValueError(f"{name}: expected {types}, got bool")
    if not isinstance(value, types):
        raise ValueError(f"{name}: expected {types}, got {type(value).__name__}")


def _validate(cfg: TrainConfig) -> None:
    if cfg.stage not in ("cpt", "sft"):
        raise ValueError(f"stage must be 'cpt' or 'sft', got {cfg.stage!r}")
    if cfg.precision not in ("fp16", "bf16"):
        raise ValueError(f"precision must be 'fp16' or 'bf16', got {cfg.precision!r}")
    if cfg.max_hours <= 0:
        raise ValueError(f"max_hours must be greater than 0, got {cfg.max_hours}")
    if not 0 < cfg.checkpoint_every_minutes <= MAX_CHECKPOINT_MINUTES:
        raise ValueError(
            f"checkpoint_every_minutes must be 1..{MAX_CHECKPOINT_MINUTES}, "
            f"got {cfg.checkpoint_every_minutes}"
        )
    if cfg.stage == "sft" and cfg.chat_mix_file is not None:
        raise ValueError("chat_mix_file is for the cpt stage only")
    if cfg.stage == "cpt" and cfg.test_file is not None:
        raise ValueError("test_file is for the sft stage only")
    if cfg.embedding_learning_rate is not None and not cfg.train_embeddings:
        raise ValueError("embedding_learning_rate needs train_embeddings = true")
    for name in ("max_seq_len", "lora_rank", "lora_alpha", "per_device_batch", "grad_accum"):
        if getattr(cfg, name) <= 0:
            raise ValueError(f"{name} must be greater than 0")
    if cfg.learning_rate <= 0 or cfg.epochs <= 0:
        raise ValueError("learning_rate and epochs must be greater than 0")
    if not 0 <= cfg.warmup_ratio < 1:
        raise ValueError("warmup_ratio must be in [0, 1)")
    if cfg.save_total_limit <= 0:
        raise ValueError("save_total_limit must be greater than 0")
    if cfg.max_steps is not None and cfg.max_steps <= 0:
        raise ValueError("max_steps must be greater than 0 when set")


def config_from_dict(data: dict) -> TrainConfig:
    """Build a checked ``TrainConfig``. Unknown or missing keys raise ``ValueError``."""
    known = {f.name for f in fields(TrainConfig)}
    unknown = sorted(set(data) - known)
    if unknown:
        raise ValueError(f"unknown config keys: {unknown}")
    required = {
        f.name for f in fields(TrainConfig) if f.default is MISSING and f.default_factory is MISSING
    }
    missing = sorted(required - set(data))
    if missing:
        raise ValueError(f"missing config keys: {missing}")
    for name, value in data.items():
        _check_type(name, value)
    cfg = TrainConfig(**data)
    _validate(cfg)
    return cfg


def load_config(path: Path) -> TrainConfig:
    """Load and check a training config from a JSON file."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path}: a config is a JSON object")
    return config_from_dict(data)
