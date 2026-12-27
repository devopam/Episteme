"""Merge the SFT adapter, quantise to GGUF, write the model card, push to the Hub.

``python -m episteme.train export --sft-run <SFT config or run manifest.json>
--card <card.json> [--out-dir <dir>] [--quants q4_k_m q5_k_m] [--card-only]``

The SFT adapter was trained on ``init_model`` (the merged CPT model), so it is
merged onto ``init_model``, not onto ``base_model``; the card still names
``base_model`` (the published checkpoint) and its licence. The SFT run's config
(or its ``manifest.json``, whose ``config`` block is the same) gives the adapter
directory (``output_dir``), ``init_model``, ``base_model`` and ``hub_repo``.

``init_model`` is the CPT run's ``<output_dir>-merged`` directory. CPT writes it
to the pod's local disk only, so export runs on the pod that ran CPT, or after
the operator restores that directory.

``card.json`` holds ``round``, ``data_repo``,
``slice_manifest_hash``, ``licence_classes`` and ``scores``
(may be ``{}`` before evaluation), optionally ``round_manifest_hash``. After the
benchmarks, ``--card-only`` renders and uploads ``README.md`` alone.

Hub layout (the SFT run's private repository): the adapter and
``last-checkpoint/`` stay at the root, as the trainer pushed them; the merged
16-bit weights go to ``merged/``, the GGUF files to ``gguf/``, the card to
``README.md`` and the file list with sha256 to ``export.json``.

Unsloth builds llama.cpp on first GGUF save: the pod needs cmake and a C++
compiler.
"""

from __future__ import annotations

import json
import re
import shutil
from collections.abc import Iterable
from pathlib import Path

from episteme.train.common import resolve_repo, sha256_file
from episteme.train.config import TrainConfig, config_from_dict, load_config
from episteme.train.model_card import default_card, render

DEFAULT_QUANTS = ("q4_k_m", "q5_k_m")
_HUB_ID = re.compile(r"^[\w.-]+/[\w.-]+$")


def load_sft_run(path: Path) -> TrainConfig:
    """The SFT run's config, from its config file or its run ``manifest.json``."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    cfg = (
        config_from_dict(data["config"])
        if isinstance(data, dict) and data.get("kind") == "round"
        else load_config(path)
    )
    if cfg.stage != "sft":
        raise ValueError(f"{path}: stage is {cfg.stage!r}; export needs the sft run")
    return cfg


def check_init_model(init_model: str) -> str:
    """Return an existing local directory (resolved) or a Hub id; raise otherwise."""
    local = Path(init_model)
    if local.is_dir():
        return str(local.resolve())
    # A Hub id is <namespace>/<name>; "./x" and "../x" are relative paths.
    if _HUB_ID.match(init_model) and not init_model.startswith("."):
        return init_model
    raise FileNotFoundError(
        f"init_model {init_model!r} does not exist. It is the merged CPT model, which "
        "CPT writes to the pod's local disk only: run export on the pod that ran CPT, "
        "or restore that directory first."
    )


def retarget_adapter(adapter_dir: Path, init_model: str, dest: Path) -> Path:
    """Copy the final adapter's files (not ``checkpoint-*``, ``_resume`` or other
    directories) to ``dest`` with ``base_model_name_or_path`` set to ``init_model``."""
    adapter_dir, dest = Path(adapter_dir), Path(dest)
    config_path = adapter_dir / "adapter_config.json"
    if not config_path.is_file():
        raise FileNotFoundError(f"no adapter_config.json in {adapter_dir}")
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    for src in adapter_dir.iterdir():
        if src.is_file() and src.name != "adapter_config.json":
            shutil.copy2(src, dest / src.name)
    conf = json.loads(config_path.read_text(encoding="utf-8"))
    conf["base_model_name_or_path"] = init_model
    (dest / "adapter_config.json").write_text(json.dumps(conf, indent=2), encoding="utf-8")
    return dest


def select_gguf(paths: Iterable[Path], quants: Iterable[str]) -> dict[str, Path]:
    """One ``.gguf`` file per quant, matched on the name, case ignored."""
    paths = [Path(p) for p in paths if str(p).lower().endswith(".gguf")]
    out: dict[str, Path] = {}
    for quant in quants:
        hits = [p for p in paths if quant.lower() in p.name.lower()]
        if not hits:
            raise FileNotFoundError(f"no GGUF file for {quant} in {[p.name for p in paths]}")
        if len(hits) > 1:
            raise ValueError(f"more than one GGUF file for {quant}: {[str(p) for p in hits]}")
        out[quant] = hits[0]
    return out


def clear_gguf_dirs(gguf_dir: Path) -> None:
    """Remove ``gguf_dir`` and its ``<dir>_gguf`` sibling from an earlier export."""
    for d in (Path(gguf_dir), Path(f"{gguf_dir}_gguf")):
        if d.is_dir():
            shutil.rmtree(d)


def _gguf_files(gguf_dir: Path) -> list[Path]:
    # Unsloth versions differ: files land in the directory or in a "<dir>_gguf" sibling.
    found = []
    for d in (gguf_dir, Path(f"{gguf_dir}_gguf")):
        if d.is_dir():
            found.extend(d.rglob("*.gguf"))
    return found


def place_gguf(found: dict[str, Path], gguf_dir: Path, stem: str) -> dict[str, Path]:
    """Name the selected GGUF files after ``stem`` and remove everything else.

    Unsloth names the files after the merge base (``init_model``) and leaves a
    staging copy of the weights in ``gguf/``. Only the selected GGUF files stay.
    Each file is moved before any removal. Return quant -> new path.
    """
    gguf_dir = Path(gguf_dir)
    placed: dict[str, Path] = {}
    for quant, path in found.items():
        target = gguf_dir / f"{stem}.{quant.upper()}.gguf"
        if Path(path).resolve() != target.resolve():
            shutil.move(str(path), target)
        placed[quant] = target
    keep = {p.resolve() for p in placed.values()}
    for d in (gguf_dir, Path(f"{gguf_dir}_gguf")):
        if not d.is_dir():
            continue
        for item in list(d.iterdir()):
            if d == gguf_dir and item.resolve() in keep:
                continue
            if item.is_dir():
                shutil.rmtree(item)
            else:
                item.unlink()
    sibling = Path(f"{gguf_dir}_gguf")
    if sibling.is_dir():
        sibling.rmdir()
    return placed


def _file_list(out_dir: Path, rel_paths: Iterable[str]) -> list[dict]:
    return [{"path": rel, "sha256": sha256_file(out_dir / rel)} for rel in sorted(rel_paths)]


def export(
    adapter_dir: Path,
    base_model: str,
    out_dir: Path,
    hub_repo: str,
    quants=DEFAULT_QUANTS,
    *,
    card: dict,
    init_model: str | None = None,
    max_seq_len: int = 8192,
) -> dict:
    """Merge, quantise, write the card, push; return ``{repo_id, files: [{path, sha256}]}``.

    The adapter is merged onto ``init_model`` (default ``base_model``).
    """
    readme = render(card)  # fail before the slow merge
    merge_base = check_init_model(init_model or base_model)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    retargeted = retarget_adapter(adapter_dir, merge_base, out_dir / "_adapter")
    repo_id = resolve_repo(hub_repo)

    from unsloth import FastLanguageModel

    # 16-bit load whatever the training precision: merging onto 4-bit weights is lossy.
    model, tokenizer = FastLanguageModel.from_pretrained(
        model_name=str(retargeted), max_seq_length=max_seq_len, load_in_4bit=False, dtype=None
    )
    merged_dir, gguf_dir = out_dir / "merged", out_dir / "gguf"
    model.save_pretrained_merged(str(merged_dir), tokenizer, save_method="merged_16bit")
    clear_gguf_dirs(gguf_dir)
    model.save_pretrained_gguf(str(gguf_dir), tokenizer, quantization_method=list(quants))
    gguf_dir.mkdir(exist_ok=True)
    selected = place_gguf(
        select_gguf(_gguf_files(gguf_dir), quants), gguf_dir, repo_id.split("/")[-1]
    )

    (out_dir / "README.md").write_text(readme, encoding="utf-8")
    rel = ["README.md"]
    rel += [p.relative_to(out_dir).as_posix() for p in merged_dir.rglob("*") if p.is_file()]
    rel += [p.relative_to(out_dir).as_posix() for p in selected.values()]
    result = {
        "repo_id": repo_id,
        "base_model": base_model,
        "merged_onto": merge_base,
        "quants": list(quants),
        "files": _file_list(out_dir, rel),
    }
    (out_dir / "export.json").write_text(json.dumps(result, indent=2), encoding="utf-8")

    from huggingface_hub import HfApi

    api = HfApi()
    api.create_repo(repo_id, private=True, exist_ok=True)
    api.upload_folder(
        folder_path=str(out_dir),
        repo_id=repo_id,
        allow_patterns=rel + ["export.json"],
        commit_message="export: merged weights, GGUF, model card",
    )
    return result


def _card(cfg: TrainConfig, card_path: Path) -> dict:
    from episteme.config import get_settings  # lazy: the train modules stay light

    card = default_card(cfg.base_model, get_settings().teacher_model)
    card.update(json.loads(Path(card_path).read_text(encoding="utf-8")))
    return card


def export_run(
    sft_run: Path,
    card_path: Path,
    *,
    out_dir: Path | None,
    quants: tuple[str, ...] = DEFAULT_QUANTS,
    card_only: bool = False,
) -> dict:
    """Export the SFT run named by its config or manifest (see the module doc)."""
    cfg = load_sft_run(sft_run)
    card = _card(cfg, card_path)
    out_dir = Path(out_dir) if out_dir else Path(f"{cfg.output_dir}-export")
    if card_only:
        out_dir.mkdir(parents=True, exist_ok=True)
        readme = out_dir / "README.md"
        readme.write_text(render(card), encoding="utf-8")
        repo_id = resolve_repo(cfg.hub_repo)
        from huggingface_hub import HfApi

        api = HfApi()
        api.upload_file(
            path_or_fileobj=str(readme),
            path_in_repo="README.md",
            repo_id=repo_id,
            commit_message="model card",
        )
        files = _file_list(out_dir, ["README.md"])
        # Keep the README hash of export.json current with the new card.
        listing = out_dir / "export.json"
        if listing.is_file():
            data = json.loads(listing.read_text(encoding="utf-8"))
            data["files"] = [
                files[0] if f.get("path") == "README.md" else f for f in data.get("files") or []
            ]
            listing.write_text(json.dumps(data, indent=2), encoding="utf-8")
            api.upload_file(
                path_or_fileobj=str(listing),
                path_in_repo="export.json",
                repo_id=repo_id,
                commit_message="export.json: model card hash",
            )
        return {"repo_id": repo_id, "files": files}
    return export(
        Path(cfg.output_dir),
        cfg.base_model,
        out_dir,
        cfg.hub_repo,
        quants,
        card=card,
        init_model=cfg.init_model,
        max_seq_len=cfg.max_seq_len,
    )
