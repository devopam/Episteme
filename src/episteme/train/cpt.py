"""Stage A: continued pre-training (LoRA with trainable embeddings) on the slice.

``python -m episteme.train cpt --config train/configs/<name>.json [--resume]``

Data: the slice texts with the 5% chat mix interleaved (``data.cpt_texts``),
tokenized with an EOS after each text and packed into blocks of exactly
``max_seq_len`` tokens, so long articles are cut into blocks, not truncated.

Outputs in ``output_dir``: the adapter (also pushed to ``hub_repo``) and
``manifest.json``. The merged 16-bit model goes to ``<output_dir>-merged``: the
SFT configs start from it (``init_model``).
"""

from __future__ import annotations

import logging
import time
from pathlib import Path

from episteme.sft.manifest import config_hash
from episteme.train.callbacks import make_timed_callback
from episteme.train.common import (
    check_pushes,
    fetch_last_checkpoint,
    hash_inputs,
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
from episteme.train.data import cpt_texts, make_renderer, pack_token_ids, slice_parts

logger = logging.getLogger(__name__)


def run(config_path: Path, *, resume: bool | None = None) -> dict:
    """Run Stage A for one config; return the run manifest."""
    started = time.monotonic()
    cfg = load_stage_config(config_path, "cpt", resume)
    out = Path(cfg.output_dir)
    out.mkdir(parents=True, exist_ok=True)
    slice_dir = Path(cfg.train_file)
    chat = Path(cfg.chat_mix_file) if cfg.chat_mix_file else None
    inputs = hash_inputs(slice_parts(slice_dir) + ([chat] if chat else []))
    # The tokenized blocks depend on the data, the tokenizer and the block size.
    data_key = config_hash(
        {
            "inputs": [i["sha256"] for i in inputs],
            "model": cfg.init_model or cfg.base_model,
            "max_seq_len": cfg.max_seq_len,
        }
    )[:16]

    repo_id = resolve_repo(cfg.hub_repo)
    ckpt = fetch_last_checkpoint(repo_id, out) if cfg.resume else None

    # Unsloth patches transformers and trl: import it before them.
    from unsloth import UnslothTrainer

    # isort: split
    from datasets import Dataset
    from trl import SFTConfig

    model, tokenizer = load_model(cfg)
    render = make_renderer(tokenizer)
    eos = tokenizer.eos_token_id

    def blocks():
        ids = (
            tokenizer(text, add_special_tokens=False)["input_ids"] + [eos]
            for text in cpt_texts(slice_dir, chat, render)
        )
        for block in pack_token_ids(ids, cfg.max_seq_len):
            yield {"input_ids": block, "attention_mask": [1] * len(block)}

    train_ds = Dataset.from_generator(blocks, cache_dir=str(out / "_datasets_cache" / data_key))
    timer = make_timed_callback(
        every_s=cfg.checkpoint_every_minutes * 60, max_s=cfg.max_hours * 3600
    )
    # An SFTConfig, not UnslothTrainingArguments (a plain TrainingArguments): trl
    # rebuilds a plain one from to_dict(), which drops embedding_learning_rate and
    # resets max_length to its default. UnslothTrainer reads the attribute.
    args = SFTConfig(**training_kwargs(cfg, repo_id), max_length=cfg.max_seq_len, packing=False)
    args.embedding_learning_rate = cfg.embedding_learning_rate
    trainer = UnslothTrainer(
        model=model,
        processing_class=tokenizer,
        train_dataset=train_ds,  # pre-tokenized: trl skips its own tokenization
        args=args,
        callbacks=[timer],
    )
    push_jobs = track_pushes(
        trainer, on_idle=(lambda: prune_hub_history(repo_id)) if cfg.prune_hub_history else None
    )
    trainer.train(resume_from_checkpoint=str(ckpt) if ckpt else None)
    pushes = check_pushes(push_jobs)
    trainer.save_model()  # adapter to output_dir; pushes to the Hub repository
    model.save_pretrained_merged(f"{cfg.output_dir}-merged", tokenizer, save_method="merged_16bit")

    manifest = write_run_manifest(
        cfg,
        inputs=inputs,
        counts={"steps": trainer.state.global_step, "blocks": len(train_ds)},
        wall_hours=(time.monotonic() - started) / 3600,
        stopped="time_limit" if timer.stopped else "done",
        versions=package_versions(),
        repo_id=repo_id,
        pushes=pushes,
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
