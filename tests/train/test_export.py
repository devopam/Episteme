"""Export helpers that need no GPU stack."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from episteme.train.export import (
    _gguf_files,
    check_init_model,
    clear_gguf_dirs,
    load_sft_run,
    place_gguf,
    retarget_adapter,
    select_gguf,
)

CONFIG_DIR = Path(__file__).resolve().parents[2] / "train" / "configs"


def test_load_sft_run_from_config_and_manifest(tmp_path):
    cfg = load_sft_run(CONFIG_DIR / "r1-qwen3-4b-sft.json")
    assert cfg.base_model == "Qwen/Qwen3-4B"
    assert cfg.init_model == "data/sft_r1/runs/r1-qwen3-4b-cpt-merged"
    manifest = tmp_path / "manifest.json"
    raw = json.loads((CONFIG_DIR / "r1-qwen3-4b-sft.json").read_text(encoding="utf-8"))
    manifest.write_text(json.dumps({"kind": "round", "config": raw}), encoding="utf-8")
    assert load_sft_run(manifest) == cfg


def test_load_sft_run_rejects_cpt():
    with pytest.raises(ValueError, match="sft"):
        load_sft_run(CONFIG_DIR / "r1-qwen3-4b-cpt.json")


def test_check_init_model(tmp_path):
    assert check_init_model("Qwen/Qwen3-4B") == "Qwen/Qwen3-4B"
    local = tmp_path / "cpt-merged"
    local.mkdir()
    assert check_init_model(str(local)) == str(local.resolve())
    with pytest.raises(FileNotFoundError, match="CPT"):
        check_init_model("data/sft_r1/runs/missing-cpt-merged")


def test_retarget_adapter(tmp_path):
    adapter = tmp_path / "run"
    adapter.mkdir()
    (adapter / "adapter_config.json").write_text(
        json.dumps({"base_model_name_or_path": "old", "r": 32}), encoding="utf-8"
    )
    (adapter / "adapter_model.safetensors").write_bytes(b"w")
    (adapter / "tokenizer.json").write_text("{}", encoding="utf-8")
    (adapter / "checkpoint-10").mkdir()
    (adapter / "_resume").mkdir()
    dest = retarget_adapter(adapter, "/pod/cpt-merged", tmp_path / "retargeted")
    names = sorted(p.name for p in dest.iterdir())
    assert names == ["adapter_config.json", "adapter_model.safetensors", "tokenizer.json"]
    conf = json.loads((dest / "adapter_config.json").read_text(encoding="utf-8"))
    assert conf == {"base_model_name_or_path": "/pod/cpt-merged", "r": 32}


def test_retarget_adapter_needs_config(tmp_path):
    with pytest.raises(FileNotFoundError, match="adapter_config"):
        retarget_adapter(tmp_path, "x", tmp_path / "out")


def test_select_gguf():
    paths = [
        Path("o/model.F16.gguf"),
        Path("o/model.Q4_K_M.gguf"),
        Path("o/model.Q5_K_M.gguf"),
    ]
    assert select_gguf(paths, ("q4_k_m", "q5_k_m")) == {
        "q4_k_m": Path("o/model.Q4_K_M.gguf"),
        "q5_k_m": Path("o/model.Q5_K_M.gguf"),
    }
    with pytest.raises(FileNotFoundError, match="q8_0"):
        select_gguf(paths, ("q8_0",))
    with pytest.raises(ValueError, match="q4_k_m"):
        select_gguf(paths + [Path("p/other.q4_k_m.gguf")], ("q4_k_m",))


def test_check_init_model_refuses_a_missing_relative_path():
    for name in ("./cpt-merged", "../cpt-merged"):
        with pytest.raises(FileNotFoundError, match="CPT"):
            check_init_model(name)


def test_card_only_refreshes_the_readme_hash_in_export_json(tmp_path, monkeypatch):
    import hashlib
    import sys
    import types

    import episteme.train.export as export_mod

    uploads = []

    class _Api:
        def upload_file(self, *, path_or_fileobj, path_in_repo, repo_id, commit_message):
            uploads.append(path_in_repo)

    hub = types.ModuleType("huggingface_hub")
    hub.HfApi = _Api
    monkeypatch.setitem(sys.modules, "huggingface_hub", hub)
    monkeypatch.setattr(export_mod, "resolve_repo", lambda name: f"o/{name}")
    out = tmp_path / "export"
    out.mkdir()
    (out / "README.md").write_text("old card", encoding="utf-8")
    old = {"path": "README.md", "sha256": "0" * 64}
    gguf = {"path": "gguf/m.gguf", "sha256": "1" * 64}
    (out / "export.json").write_text(json.dumps({"files": [old, gguf]}), encoding="utf-8")
    card = tmp_path / "card.json"
    card_data = {
        "round": "r1",
        "data_repo": "episteme-sft-r1-data",
        "slice_manifest_hash": "abc",
        "licence_classes": ["commercial"],
        "scores": {},
    }
    card.write_text(json.dumps(card_data), encoding="utf-8")
    export_mod.export_run(CONFIG_DIR / "r1-qwen3-4b-sft.json", card, out_dir=out, card_only=True)
    readme_sha = hashlib.sha256((out / "README.md").read_bytes()).hexdigest()
    files = json.loads((out / "export.json").read_text(encoding="utf-8"))["files"]
    assert files == [{"path": "README.md", "sha256": readme_sha}, gguf]
    assert uploads == ["README.md", "export.json"]


def test_place_gguf_renames_and_tidies(tmp_path):
    gguf = tmp_path / "gguf"
    side = tmp_path / "gguf_gguf"
    gguf.mkdir()
    side.mkdir()
    (gguf / "model.safetensors").write_bytes(b"w")
    (gguf / "config.json").write_text("{}")
    q4 = gguf / "x-cpt-merged.Q4_K_M.gguf"
    q4.write_bytes(b"4")
    q5 = side / "x-cpt-merged.Q5_K_M.gguf"
    q5.write_bytes(b"5")
    out = place_gguf({"q4_k_m": q4, "q5_k_m": q5}, gguf, "episteme-qwen3-4b-r1")
    assert out == {
        "q4_k_m": gguf / "episteme-qwen3-4b-r1.Q4_K_M.gguf",
        "q5_k_m": gguf / "episteme-qwen3-4b-r1.Q5_K_M.gguf",
    }
    assert sorted(p.name for p in gguf.iterdir()) == [
        "episteme-qwen3-4b-r1.Q4_K_M.gguf",
        "episteme-qwen3-4b-r1.Q5_K_M.gguf",
    ]
    assert out["q5_k_m"].read_bytes() == b"5"
    assert not side.exists()


def test_place_gguf_keeps_a_file_already_in_place(tmp_path):
    gguf = tmp_path / "gguf"
    gguf.mkdir()
    f = gguf / "stem.Q4_K_M.gguf"
    f.write_bytes(b"4")
    assert place_gguf({"q4_k_m": f}, gguf, "stem") == {"q4_k_m": f}
    assert f.read_bytes() == b"4"


def test_clear_gguf_dirs_removes_both_folders_only(tmp_path):
    gguf = tmp_path / "gguf"
    side = tmp_path / "gguf_gguf"
    (gguf / "sub").mkdir(parents=True)
    side.mkdir()
    (gguf / "sub" / "a.gguf").write_bytes(b"a")
    (side / "b.gguf").write_bytes(b"b")
    (tmp_path / "merged").mkdir()
    (tmp_path / "merged" / "x").write_text("x")
    clear_gguf_dirs(gguf)
    assert not gguf.exists()
    assert not side.exists()
    assert (tmp_path / "merged" / "x").read_text() == "x"


def test_clear_gguf_dirs_is_a_no_op_without_folders(tmp_path):
    clear_gguf_dirs(tmp_path / "gguf")
    assert list(tmp_path.iterdir()) == []


def test_second_export_run_gives_one_file_per_quant(tmp_path):
    gguf = tmp_path / "gguf"
    quants = ["q4_k_m"]
    for _ in range(2):
        clear_gguf_dirs(gguf)
        gguf.mkdir()
        (gguf / "x-cpt-merged.Q4_K_M.gguf").write_bytes(b"4")
        place_gguf(select_gguf(_gguf_files(gguf), quants), gguf, "repo")
        assert [p.name for p in gguf.iterdir()] == ["repo.Q4_K_M.gguf"]
