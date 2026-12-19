"""Helpers shared by the CPT and SFT runs.

Run-directory layout (``output_dir``): Trainer checkpoints ``checkpoint-*``, the
final adapter, ``manifest.json``; ``_resume/`` (the Hub ``last-checkpoint`` on a
resumed run) and ``_datasets_cache/``. Trainer's Hub push skips ``_*`` and
``checkpoint-*``, so neither the cache nor a stale downloaded checkpoint is
pushed over the live ``last-checkpoint``.
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import importlib.metadata
import json
import logging
from collections.abc import Callable, Iterable
from dataclasses import asdict, replace
from pathlib import Path

from episteme.sft.manifest import write_manifest
from episteme.train.config import TrainConfig, load_config

logger = logging.getLogger(__name__)

PINNED_PACKAGES = (
    "unsloth",
    "unsloth_zoo",
    "transformers",
    "trl",
    "peft",
    "accelerate",
    "datasets",
    "huggingface_hub",
    "torch",
)
# LoRA targets of the Qwen3 dense models; CPT adds the embedding and output layers.
LORA_TARGETS = ("q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj")
EMBEDDING_TARGETS = ("embed_tokens", "lm_head")
STOPPED = ("done", "time_limit")


def load_stage_config(config_path: Path, stage: str, resume: bool | None) -> TrainConfig:
    """Load a config, check its stage, and apply a ``--resume`` override."""
    cfg = load_config(config_path)
    if cfg.stage != stage:
        raise ValueError(f"{config_path}: stage is {cfg.stage!r}, not {stage!r}")
    return cfg if resume is None else replace(cfg, resume=resume)


def package_versions(
    names: Iterable[str] = PINNED_PACKAGES,
    version: Callable[[str], str] = importlib.metadata.version,
) -> dict[str, str | None]:
    """Resolved versions of the training stack; ``None`` for a package not installed."""
    out: dict[str, str | None] = {}
    for name in names:
        try:
            out[name] = version(name)
        except importlib.metadata.PackageNotFoundError:
            out[name] = None
    return out


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def hash_inputs(paths: Iterable[Path]) -> list[dict]:
    """``[{path, sha256}]`` for each input file."""
    return [{"path": str(p), "sha256": sha256_file(p)} for p in paths]


def resolve_repo(name: str, whoami: Callable[[], dict] | None = None) -> str:
    """Return ``<namespace>/<name>``; a bare name takes the token owner's namespace."""
    if "/" in name:
        return name
    if whoami is None:
        from huggingface_hub import whoami
    return f"{whoami()['name']}/{name}"


def fetch_last_checkpoint(repo_id: str, output_dir: Path, download: Callable | None = None) -> Path:
    """Download the Hub ``last-checkpoint/`` into ``output_dir/_resume`` and return it.

    Raises ``FileNotFoundError`` when the repository holds no checkpoint.
    """
    if download is None:
        from huggingface_hub import snapshot_download as download
    local = Path(output_dir) / "_resume"
    # The branch Trainer pushes to (hub_revision unset): resume wants its newest
    # checkpoint of our own private repository, so a commit pin would be wrong here.
    download(  # nosec B615 - own run's moving last-checkpoint, not third-party code
        repo_id=repo_id,
        revision="main",
        allow_patterns=["last-checkpoint/*"],
        local_dir=str(local),
    )
    ckpt = local / "last-checkpoint"
    if not ckpt.is_dir():
        raise FileNotFoundError(f"no last-checkpoint in Hub repository {repo_id}")
    return ckpt


def training_kwargs(cfg: TrainConfig, repo_id: str) -> dict:
    """Keyword arguments for ``TrainingArguments`` (and its subclasses).

    Saves come only from the timed callback (``save_strategy="no"``); each save
    pushes the checkpoint to the Hub as ``last-checkpoint``, also while an earlier
    push still runs (``hub_always_push``). transformers 5 has no ``warmup_ratio``:
    a float ``warmup_steps`` below 1 is the ratio of total steps.
    """
    return {
        "output_dir": cfg.output_dir,
        "num_train_epochs": cfg.epochs,
        "max_steps": cfg.max_steps if cfg.max_steps is not None else -1,
        "per_device_train_batch_size": cfg.per_device_batch,
        "gradient_accumulation_steps": cfg.grad_accum,
        "learning_rate": cfg.learning_rate,
        "warmup_steps": cfg.warmup_ratio,
        "weight_decay": cfg.weight_decay,
        "optim": cfg.optim,
        "logging_steps": cfg.logging_steps,
        "seed": cfg.seed,
        "fp16": cfg.precision == "fp16",
        "bf16": cfg.precision == "bf16",
        "save_strategy": "no",
        "save_total_limit": cfg.save_total_limit,
        "report_to": "none",
        "push_to_hub": True,
        "hub_model_id": repo_id,
        "hub_private_repo": True,
        "hub_strategy": "checkpoint",
        "hub_always_push": True,
    }


def prune_hub_history(repo_id: str, api=None) -> int:
    """Delete the LFS files that the current ``main`` tree of ``repo_id`` does not use.

    The Hub keeps every old upload of ``last-checkpoint/``; this removes them and
    rewrites the history. Returns the number of files deleted. When the current tree
    has no LFS file, nothing is deleted: a failed or empty listing must never delete
    everything. Only files of the ``main`` tree are kept: files used only by another
    branch are deleted. Call it only when no push to ``repo_id`` is in flight, from
    this process or another.
    """
    if api is None:
        from huggingface_hub import HfApi

        api = HfApi()
    in_use = {
        item.lfs.sha256
        for item in api.list_repo_tree(repo_id, recursive=True)
        if getattr(item, "lfs", None) is not None
    }
    if not in_use:
        return 0
    stale = [f for f in api.list_lfs_files(repo_id) if f.file_oid not in in_use]
    if not stale:
        return 0
    api.permanently_delete_lfs_files(repo_id, stale, rewrite_history=True)
    return len(stale)


def track_pushes(trainer, on_idle: Callable[[], object] | None = None) -> list:
    """Collect every checkpoint push job (a ``Future``) the trainer starts.

    transformers queues each checkpoint upload as a ``Future`` and replaces its
    ``push_in_progress`` once a push is done, so failed jobs are not kept; its own
    wait never re-raises them. This wraps ``trainer._push_from_checkpoint`` to keep
    every job. Raises ``RuntimeError`` if the trainer has no such hook.

    ``on_idle`` runs before a new push starts, when at least one push is tracked and
    all are done (nothing is in flight). An exception from it is logged as a warning
    and does not stop training.
    """
    original = getattr(trainer, "_push_from_checkpoint", None)
    if original is None:
        raise RuntimeError("trainer has no _push_from_checkpoint: cannot check Hub pushes")
    jobs: list = []

    def push_and_track(checkpoint_folder):
        if on_idle is not None and jobs and all(job.done() for job in jobs):
            try:
                on_idle()
            except Exception as exc:
                logger.warning(
                    "on_idle after checkpoint pushes failed: %s: %s", type(exc).__name__, exc
                )
        result = original(checkpoint_folder)
        push = getattr(trainer, "push_in_progress", None)
        for job in getattr(push, "jobs", None) or []:
            if not any(job is seen for seen in jobs):
                jobs.append(job)
        return result

    trainer._push_from_checkpoint = push_and_track
    return jobs


def check_pushes(jobs: list, wait: Callable[[list], object] = concurrent.futures.wait) -> dict:
    """Wait for the push jobs; return ``{"checkpoint_jobs": n, "failed": [errors]}``."""
    if jobs:
        wait(jobs)
    failed = [f"{type(exc).__name__}: {exc}" for job in jobs if (exc := job.exception())]
    return {"checkpoint_jobs": len(jobs), "failed": failed}


def raise_on_failed_pushes(pushes: dict, repo_id: str) -> None:
    """Raise when a checkpoint push failed: the Hub last-checkpoint may be stale."""
    if pushes["failed"]:
        raise RuntimeError(
            f"{len(pushes['failed'])} of {pushes['checkpoint_jobs']} checkpoint pushes to "
            f"{repo_id} failed; last-checkpoint on the Hub may be stale or mixed: "
            + "; ".join(pushes["failed"])
        )


def name_hub_base(model, base_model: str) -> None:
    """Name the Hub id ``base_model`` as the base of the PEFT ``model``.

    PEFT writes a README into each checkpoint. It takes ``base_model`` from the base
    model's ``config._name_or_path`` and the ``base_model:adapter:`` tag from
    ``name_or_path``. When the run starts from a local ``init_model``, both hold the
    local path, and the Hub refuses the push ("Invalid metadata in README.md").
    This sets the adapter configs, the base model config and both ``name_or_path``
    values to ``base_model``. The weights do not change. Export re-targets the
    adapter onto ``init_model`` (``retarget_adapter``), so the merge base does not
    change.
    """
    for adapter_cfg in model.peft_config.values():
        adapter_cfg.base_model_name_or_path = base_model
    inner = model.get_base_model()
    inner.config._name_or_path = base_model
    inner.name_or_path = base_model
    model.base_model.name_or_path = base_model


def load_model(cfg: TrainConfig):
    """Load ``init_model`` (or ``base_model``) with Unsloth and add the LoRA adapter.

    4-bit loading on T4 (``precision == "fp16"``), 16-bit on A100 (``bf16``).
    When ``init_model`` is set, the adapter config names ``base_model`` for the Hub.
    """
    from unsloth import FastLanguageModel

    model, tokenizer = FastLanguageModel.from_pretrained(
        model_name=cfg.init_model or cfg.base_model,
        max_seq_length=cfg.max_seq_len,
        load_in_4bit=cfg.precision == "fp16",
        dtype=None,
    )
    targets = list(LORA_TARGETS) + (list(EMBEDDING_TARGETS) if cfg.train_embeddings else [])
    model = FastLanguageModel.get_peft_model(
        model,
        r=cfg.lora_rank,
        lora_alpha=cfg.lora_alpha,
        lora_dropout=cfg.lora_dropout,
        target_modules=targets,
        bias="none",
        use_gradient_checkpointing="unsloth",
        random_state=cfg.seed,
    )
    if cfg.init_model:
        name_hub_base(model, cfg.base_model)
    return model, tokenizer


def write_run_manifest(
    cfg: TrainConfig,
    *,
    inputs: Iterable[Path | dict],
    counts: dict[str, int],
    wall_hours: float,
    stopped: str,
    versions: dict[str, str | None],
    repo_id: str,
    pushes: dict | None = None,
    metrics: dict[str, float] | None = None,
) -> dict:
    """Write ``<output_dir>/manifest.json`` (kind ``round``) and return its content.

    ``inputs`` are paths (hashed here) or entries from ``hash_inputs``. ``metrics`` holds
    the evaluation results of the run (for SFT the held-out ``test_loss``).
    """
    if stopped not in STOPPED:
        raise ValueError(f"stopped must be one of {STOPPED}, got {stopped!r}")
    path = Path(cfg.output_dir) / "manifest.json"
    write_manifest(
        path,
        "round",
        inputs=[p if isinstance(p, dict) else hash_inputs([p])[0] for p in inputs],
        counts=counts,
        config=asdict(cfg),
        extra={
            "stage": cfg.stage,
            "hub_repo_id": repo_id,
            "versions": versions,
            "wall_hours": wall_hours,
            "stopped": stopped,
            "pushes": pushes,
            "metrics": metrics or {},
        },
    )
    return json.loads(path.read_text(encoding="utf-8"))


def push_manifest(repo_id: str, path: Path) -> None:
    """Upload the run manifest to the model repository."""
    from huggingface_hub import HfApi

    HfApi().upload_file(path_or_fileobj=str(path), path_in_repo="manifest.json", repo_id=repo_id)
