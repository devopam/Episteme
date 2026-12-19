"""Shared run helpers that need no GPU stack."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from episteme.train.common import (
    PINNED_PACKAGES,
    check_pushes,
    fetch_last_checkpoint,
    name_hub_base,
    package_versions,
    prune_hub_history,
    raise_on_failed_pushes,
    resolve_repo,
    track_pushes,
    training_kwargs,
    write_run_manifest,
)
from episteme.train.config import config_from_dict


def _cfg(**over):
    data = {
        "stage": "sft",
        "base_model": "Qwen/Qwen3-0.6B",
        "train_file": "data/train.jsonl",
        "max_seq_len": 1024,
        "lora_rank": 8,
        "lora_alpha": 8,
        "learning_rate": 1e-4,
        "epochs": 2,
        "per_device_batch": 2,
        "grad_accum": 4,
        "precision": "fp16",
        "train_embeddings": False,
        "max_hours": 1,
        "hub_repo": "episteme-test",
        "output_dir": "data/out",
    }
    data.update(over)
    return config_from_dict(data)


def test_package_versions_records_missing_as_none():
    def fake_version(name):
        if name == "torch":
            raise __import__("importlib.metadata").metadata.PackageNotFoundError(name)
        return "1.0"

    got = package_versions(version=fake_version)
    assert list(got) == list(PINNED_PACKAGES)
    assert got["torch"] is None and got["unsloth"] == "1.0"


def test_resolve_repo_prefixes_token_owner():
    assert resolve_repo("org/name", whoami=lambda: pytest.fail("no lookup")) == "org/name"
    assert resolve_repo("name", whoami=lambda: {"name": "owner"}) == "owner/name"


def test_training_kwargs_hub_and_time_based_saves():
    kw = training_kwargs(_cfg(), "owner/episteme-test")
    assert kw["push_to_hub"] is True and kw["hub_model_id"] == "owner/episteme-test"
    assert kw["hub_private_repo"] is True and kw["hub_strategy"] == "checkpoint"
    assert kw["save_strategy"] == "no"  # saves come from the timed callback only
    assert kw["hub_always_push"] is True  # a save never skips its push
    assert kw["save_total_limit"] == 3
    # transformers 5 has no warmup_ratio: a float warmup_steps below 1 is the ratio
    assert kw["warmup_steps"] == 0.03 and "warmup_ratio" not in kw
    assert kw["fp16"] is True and kw["bf16"] is False
    assert kw["max_steps"] == -1 and kw["num_train_epochs"] == 2
    assert kw["per_device_train_batch_size"] == 2 and kw["gradient_accumulation_steps"] == 4
    kw = training_kwargs(_cfg(precision="bf16", max_steps=5), "o/r")
    assert kw["bf16"] is True and kw["fp16"] is False and kw["max_steps"] == 5


def test_fetch_last_checkpoint(tmp_path):
    seen = {}

    def fake_download(repo_id, revision, allow_patterns, local_dir):
        seen.update(repo_id=repo_id, revision=revision, allow_patterns=allow_patterns)
        (Path(local_dir) / "last-checkpoint").mkdir(parents=True)
        return local_dir

    path = fetch_last_checkpoint("o/r", tmp_path, download=fake_download)
    assert path == tmp_path / "_resume" / "last-checkpoint" and path.is_dir()
    assert seen == {"repo_id": "o/r", "revision": "main", "allow_patterns": ["last-checkpoint/*"]}


def test_fetch_last_checkpoint_missing_raises(tmp_path):
    with pytest.raises(FileNotFoundError, match="last-checkpoint"):
        fetch_last_checkpoint("o/r", tmp_path, download=lambda **kw: kw["local_dir"])


def test_write_run_manifest(tmp_path):
    data = tmp_path / "train.jsonl"
    data.write_bytes(b"x\n")
    cfg = _cfg(output_dir=str(tmp_path / "out"))
    doc = write_run_manifest(
        cfg,
        inputs=[data],
        counts={"steps": 12, "train_rows": 3},
        wall_hours=0.5,
        stopped="time_limit",
        versions={"unsloth": "1.0"},
        repo_id="o/r",
    )
    on_disk = json.loads((tmp_path / "out" / "manifest.json").read_text(encoding="utf-8"))
    assert doc == on_disk
    assert doc["kind"] == "round" and doc["stage"] == "sft"
    assert doc["config"]["hub_repo"] == "episteme-test" and doc["hub_repo_id"] == "o/r"
    assert doc["inputs"] == [{"path": str(data), "sha256": hashlib.sha256(b"x\n").hexdigest()}]
    assert doc["counts"] == {"steps": 12, "train_rows": 3}
    assert doc["versions"] == {"unsloth": "1.0"}
    assert doc["wall_hours"] == 0.5 and doc["stopped"] == "time_limit"
    with pytest.raises(ValueError, match="stopped"):
        write_run_manifest(
            cfg, inputs=[], counts={}, wall_hours=0, stopped="crash", versions={}, repo_id="o/r"
        )


class _Future:
    def __init__(self, exc=None):
        self._exc = exc

    def exception(self):
        return self._exc


class _Push:
    def __init__(self, jobs):
        self.jobs = jobs


class _FakeTrainer:
    """Mimics transformers: a finished push is replaced by a new PushInProgress,
    a running one is extended."""

    def __init__(self, jobs_per_push):
        self._queue = list(jobs_per_push)
        self.push_in_progress = None
        self.pushed = []

    def _push_from_checkpoint(self, folder):
        self.pushed.append(folder)
        self.push_in_progress = _Push(self._queue.pop(0))


def test_track_pushes_collects_every_job_across_pushes():
    a, b, c = _Future(), _Future(), _Future()
    trainer = _FakeTrainer([[a, b], [c]])
    jobs = track_pushes(trainer)
    trainer._push_from_checkpoint("checkpoint-1")
    trainer._push_from_checkpoint("checkpoint-2")
    assert trainer.pushed == ["checkpoint-1", "checkpoint-2"]
    assert jobs == [a, b, c]


def test_track_pushes_needs_the_trainer_hook():
    with pytest.raises(RuntimeError, match="_push_from_checkpoint"):
        track_pushes(object())


def test_check_pushes_waits_and_reports():
    waited = []
    ok = check_pushes([_Future(), _Future()], wait=waited.append)
    assert ok == {"checkpoint_jobs": 2, "failed": []}
    assert len(waited) == 1 and len(waited[0]) == 2
    bad = check_pushes([_Future(), _Future(OSError("folder gone"))], wait=lambda jobs: None)
    assert bad == {"checkpoint_jobs": 2, "failed": ["OSError: folder gone"]}


def test_write_run_manifest_records_pushes(tmp_path):
    cfg = _cfg(output_dir=str(tmp_path / "out"))
    pushes = {"checkpoint_jobs": 3, "failed": []}
    doc = write_run_manifest(
        cfg,
        inputs=[],
        counts={},
        wall_hours=0,
        stopped="done",
        versions={},
        repo_id="o/r",
        pushes=pushes,
    )
    assert doc["pushes"] == pushes


def test_raise_on_failed_pushes():
    raise_on_failed_pushes({"checkpoint_jobs": 2, "failed": []}, "o/r")
    with pytest.raises(RuntimeError, match="1 of 2 checkpoint pushes to o/r failed.*folder gone"):
        raise_on_failed_pushes({"checkpoint_jobs": 2, "failed": ["OSError: folder gone"]}, "o/r")


def test_name_hub_base_sets_every_adapter_config():
    local = "data/runs/x-cpt-merged"
    inner = SimpleNamespace(config=SimpleNamespace(_name_or_path=local), name_or_path=local)
    tuner = SimpleNamespace(name_or_path=local)
    model = SimpleNamespace(
        peft_config={
            "default": SimpleNamespace(base_model_name_or_path=local),
            "other": SimpleNamespace(base_model_name_or_path="/abs/path"),
        },
        get_base_model=lambda: inner,
        base_model=tuner,
    )
    name_hub_base(model, "Qwen/Qwen3-4B")
    assert {c.base_model_name_or_path for c in model.peft_config.values()} == {"Qwen/Qwen3-4B"}
    # PEFT's checkpoint README reads these two: base_model and the adapter tag.
    assert inner.config._name_or_path == "Qwen/Qwen3-4B"
    assert inner.name_or_path == "Qwen/Qwen3-4B"
    assert tuner.name_or_path == "Qwen/Qwen3-4B"


def test_name_hub_base_needs_a_peft_model():
    with pytest.raises(AttributeError):
        name_hub_base(SimpleNamespace(), "Qwen/Qwen3-4B")


class _Lfs:
    def __init__(self, sha):
        self.sha256 = sha


class _TreeFile:
    def __init__(self, sha=None):
        self.lfs = _Lfs(sha) if sha else None


class _LfsInfo:
    def __init__(self, oid):
        self.file_oid = oid


class _FakeApi:
    def __init__(self, head_shas, all_shas, plain_files=0):
        self._tree = [_TreeFile(s) for s in head_shas] + [_TreeFile() for _ in range(plain_files)]
        self._lfs = [_LfsInfo(s) for s in all_shas]
        self.deleted = None

    def list_repo_tree(self, repo_id, recursive=False):
        assert recursive
        return iter(self._tree)

    def list_lfs_files(self, repo_id):
        return iter(self._lfs)

    def permanently_delete_lfs_files(self, repo_id, lfs_files, *, rewrite_history=True, **kw):
        self.deleted = (repo_id, list(lfs_files), rewrite_history)


def test_prune_deletes_only_lfs_files_the_head_tree_does_not_use():
    api = _FakeApi(["a"], ["a", "b", "c"])
    assert prune_hub_history("o/r", api=api) == 2
    repo, files, rewrite = api.deleted
    assert repo == "o/r" and rewrite is True
    assert sorted(f.file_oid for f in files) == ["b", "c"]


def test_prune_deletes_nothing_when_the_head_tree_has_no_lfs_file():
    api = _FakeApi([], ["a", "b"], plain_files=2)
    assert prune_hub_history("o/r", api=api) == 0
    assert api.deleted is None


def test_prune_deletes_nothing_when_nothing_is_stale():
    api = _FakeApi(["a", "b"], ["a", "b"])
    assert prune_hub_history("o/r", api=api) == 0
    assert api.deleted is None


class _DoneJob:
    def __init__(self, done):
        self._done = done

    def done(self):
        return self._done


class _JobTrainer:
    def __init__(self, jobs):
        self._jobs = list(jobs)
        self.push_in_progress = None
        self.pushed = []

    def _push_from_checkpoint(self, folder):
        self.pushed.append(folder)
        self.push_in_progress = _Push([self._jobs.pop(0)])


def test_track_pushes_calls_on_idle_only_when_every_push_is_done():
    job1, job2, job3 = _DoneJob(False), _DoneJob(False), _DoneJob(False)
    trainer = _JobTrainer([job1, job2, job3])
    calls = []
    track_pushes(trainer, on_idle=lambda: calls.append(1))
    trainer._push_from_checkpoint("c1")
    assert calls == []  # no job tracked yet
    trainer._push_from_checkpoint("c2")
    assert calls == []  # job 1 still running
    job1._done = job2._done = True
    trainer._push_from_checkpoint("c3")
    assert calls == [1]
    assert trainer.pushed == ["c1", "c2", "c3"]


def test_track_pushes_logs_and_continues_when_on_idle_raises(caplog):
    job1 = _DoneJob(True)
    trainer = _JobTrainer([job1, _DoneJob(False)])

    def boom():
        raise OSError("hub down")

    track_pushes(trainer, on_idle=boom)
    trainer._push_from_checkpoint("c1")
    with caplog.at_level("WARNING"):
        trainer._push_from_checkpoint("c2")
    assert trainer.pushed == ["c1", "c2"]
    assert "hub down" in caplog.text
