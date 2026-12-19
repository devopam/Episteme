"""Stage B: supervised fine-tuning (LoRA) on the round's chat records.

``python -m episteme.train sft --config train/configs/<name>.json [--resume]``

Each record gives one training example per assistant turn (``data.make_turn_renderer``):
the prompt is the messages before the turn, rendered exactly as the server renders them
at inference (generation prompt, thinking off: with Qwen3 it ends with the empty think
block); the completion is the turn. The examples are tokenized here
(``data.sft_examples``) with labels ``-100`` on the prompt, so the loss is on the
completion only. An example longer than ``max_seq_len`` tokens is dropped and counted
(``dropped_over_length`` in the run manifest), never truncated. Training starts from
``init_model`` (the merged CPT model) when set. After training, the loss on
``test_file`` (the held-out split, spec 7.2) goes into the manifest (``metrics``).
"""

from __future__ import annotations

import logging
import time
from pathlib import Path

from episteme.train.callbacks import make_timed_callback
from episteme.train.common import (
    check_pushes,
    fetch_last_checkpoint,
    load_model,
    load_stage_config,
    package_versions,
    prune_hub_history,
    push_manifest,
    raise_on_failed_pushes,
    resolve_repo,
    track_pushes,
    training_kwargs,
    write_run_manifest,
)
from episteme.train.data import make_turn_renderer, sft_examples, sft_records

logger = logging.getLogger(__name__)


def _split_counts(split: str, counts: dict[str, int]) -> dict[str, int]:
    return {f"{split}_{k}": v for k, v in counts.items()}


def run(config_path: Path, *, resume: bool | None = None) -> dict:
    """Run Stage B for one config; return the run manifest."""
    started = time.monotonic()
    cfg = load_stage_config(config_path, "sft", resume)
    out = Path(cfg.output_dir)
    out.mkdir(parents=True, exist_ok=True)
    train_path = Path(cfg.train_file)
    val_path = Path(cfg.validation_file) if cfg.validation_file else None
    test_path = Path(cfg.test_file) if cfg.test_file else None

    repo_id = resolve_repo(cfg.hub_repo)
    ckpt = fetch_last_checkpoint(repo_id, out) if cfg.resume else None

    # Unsloth patches transformers and trl: import it before them.
    import unsloth  # noqa: F401

    # isort: split
    from datasets import Dataset
    from trl import SFTConfig, SFTTrainer

    model, tokenizer = load_model(cfg)
    turns = make_turn_renderer(tokenizer)
    counts: dict[str, int] = {}

    def dataset(split: str, path: Path | None):
        if path is None:
            return None
        rows, split_counts = sft_examples(sft_records(path), turns, tokenizer, cfg.max_seq_len)
        counts.update(_split_counts(split, split_counts))
        if not rows:
            raise ValueError(f"{path}: no {split} example within max_seq_len {cfg.max_seq_len}")
        return Dataset.from_list(rows)

    train_ds = dataset("train", train_path)
    eval_ds = dataset("validation", val_path)
    test_ds = dataset("test", test_path)
    counts["dropped_over_length"] = sum(
        counts.get(f"{s}_dropped_over_length", 0) for s in ("train", "validation", "test")
    )
    timer = make_timed_callback(
        every_s=cfg.checkpoint_every_minutes * 60, max_s=cfg.max_hours * 3600
    )
    trainer = SFTTrainer(
        model=model,
        processing_class=tokenizer,
        train_dataset=train_ds,  # pre-tokenized with labels: trl keeps them as they are
        eval_dataset=eval_ds,
        args=SFTConfig(
            **training_kwargs(cfg, repo_id),
            max_length=cfg.max_seq_len,
            packing=False,
            eval_strategy="epoch" if eval_ds is not None else "no",
        ),
        callbacks=[timer],
    )
    push_jobs = track_pushes(
        trainer, on_idle=(lambda: prune_hub_history(repo_id)) if cfg.prune_hub_history else None
    )
    trainer.train(resume_from_checkpoint=str(ckpt) if ckpt else None)
    pushes = check_pushes(push_jobs)
    trainer.save_model()  # adapter to output_dir; pushes to the Hub repository
    # After the save: a failure here does not lose the adapter.
    metrics: dict[str, float] = {}
    if test_ds is not None:
        result = trainer.evaluate(eval_dataset=test_ds, metric_key_prefix="test")
        metrics["test_loss"] = float(result["test_loss"])

    manifest = write_run_manifest(
        cfg,
        inputs=[p for p in (train_path, val_path, test_path) if p is not None],
        counts={
            "steps": trainer.state.global_step,
            "train_rows": len(train_ds),
            "validation_rows": len(eval_ds) if eval_ds is not None else 0,
            "test_rows": len(test_ds) if test_ds is not None else 0,
            **counts,
        },
        wall_hours=(time.monotonic() - started) / 3600,
        stopped="time_limit" if timer.stopped else "done",
        versions=package_versions(),
        repo_id=repo_id,
        pushes=pushes,
        metrics=metrics,
    )
    push_manifest(repo_id, out / "manifest.json")
    if cfg.prune_hub_history:
        try:
            logger.info("pruned %d old Hub uploads of %s", prune_hub_history(repo_id), repo_id)
        except Exception as exc:
            logger.warning(
                "could not prune Hub uploads of %s: %s: %s", repo_id, type(exc).__name__, exc
            )
    # Recorded first, then raised: the adapter and manifest are saved either way.
    raise_on_failed_pushes(pushes, repo_id)
    return manifest
