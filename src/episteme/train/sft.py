"""Stage B: supervised fine-tuning (LoRA) on the round's chat records.

``python -m episteme.train sft --config train/configs/<name>.json [--resume]``

Records are rendered with the chat template, thinking off (``data.make_renderer``).
The loss is on assistant turns only (Unsloth ``train_on_responses_only``); with
the Qwen3 template, tool results are ``user`` turns, so they are masked too.
Training starts from ``init_model`` (the merged CPT model) when set.
"""

from __future__ import annotations

import time
from pathlib import Path

from episteme.train.callbacks import make_timed_callback
from episteme.train.common import (
    check_pushes,
    fetch_last_checkpoint,
    load_model,
    load_stage_config,
    package_versions,
    push_manifest,
    raise_on_failed_pushes,
    resolve_repo,
    track_pushes,
    training_kwargs,
    write_run_manifest,
)
from episteme.train.data import make_renderer, sft_records

# Turn markers of the Qwen3 chat template.
QWEN3_INSTRUCTION_PART = "<|im_start|>user\n"
QWEN3_RESPONSE_PART = "<|im_start|>assistant\n"


def run(config_path: Path, *, resume: bool | None = None) -> dict:
    """Run Stage B for one config; return the run manifest."""
    started = time.monotonic()
    cfg = load_stage_config(config_path, "sft", resume)
    out = Path(cfg.output_dir)
    out.mkdir(parents=True, exist_ok=True)
    train_path = Path(cfg.train_file)
    val_path = Path(cfg.validation_file) if cfg.validation_file else None

    repo_id = resolve_repo(cfg.hub_repo)
    ckpt = fetch_last_checkpoint(repo_id, out) if cfg.resume else None

    # Unsloth patches transformers and trl: import it before them.
    from unsloth.chat_templates import train_on_responses_only

    # isort: split
    from datasets import Dataset
    from trl import SFTConfig, SFTTrainer

    model, tokenizer = load_model(cfg)
    render = make_renderer(tokenizer)

    def texts(path: Path) -> list[dict]:
        return [{"text": render(r["messages"], r["tools"])} for r in sft_records(path)]

    train_ds = Dataset.from_list(texts(train_path))
    eval_ds = Dataset.from_list(texts(val_path)) if val_path else None
    timer = make_timed_callback(
        every_s=cfg.checkpoint_every_minutes * 60, max_s=cfg.max_hours * 3600
    )
    trainer = SFTTrainer(
        model=model,
        processing_class=tokenizer,
        train_dataset=train_ds,
        eval_dataset=eval_ds,
        args=SFTConfig(
            **training_kwargs(cfg, repo_id),
            dataset_text_field="text",
            max_length=cfg.max_seq_len,
            packing=False,
            eval_strategy="epoch" if eval_ds is not None else "no",
        ),
        callbacks=[timer],
    )
    trainer = train_on_responses_only(
        trainer,
        instruction_part=QWEN3_INSTRUCTION_PART,
        response_part=QWEN3_RESPONSE_PART,
    )
    push_jobs = track_pushes(trainer)
    trainer.train(resume_from_checkpoint=str(ckpt) if ckpt else None)
    pushes = check_pushes(push_jobs)
    trainer.save_model()  # adapter to output_dir; pushes to the Hub repository

    manifest = write_run_manifest(
        cfg,
        inputs=[train_path] + ([val_path] if val_path else []),
        counts={
            "steps": trainer.state.global_step,
            "train_rows": len(train_ds),
            "validation_rows": len(eval_ds) if eval_ds is not None else 0,
        },
        wall_hours=(time.monotonic() - started) / 3600,
        stopped="time_limit" if timer.stopped else "done",
        versions=package_versions(),
        repo_id=repo_id,
        pushes=pushes,
    )
    push_manifest(repo_id, out / "manifest.json")
    # Recorded first, then raised: the adapter and manifest are saved either way.
    raise_on_failed_pushes(pushes, repo_id)
    return manifest
