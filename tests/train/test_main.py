"""CLI dispatch with the runners replaced."""

from __future__ import annotations

from pathlib import Path

import episteme.train.__main__ as cli


def test_cpt_and_sft_keep_their_arguments(monkeypatch, capsys):
    calls = []

    def fake_run(config_path, *, resume=None):
        calls.append((config_path, resume))
        return {"stage": "sft", "hub_repo_id": "u/r", "counts": {}, "stopped": "done"}

    import episteme.train.cpt as cpt
    import episteme.train.sft as sft

    monkeypatch.setattr(cpt, "run", fake_run)
    monkeypatch.setattr(sft, "run", fake_run)
    assert cli.main(["cpt", "--config", "a.json"]) == 0
    assert cli.main(["sft", "--config", "b.json", "--resume"]) == 0
    assert calls == [(Path("a.json"), None), (Path("b.json"), True)]
    assert '"stopped": "done"' in capsys.readouterr().out


def test_export_dispatch(monkeypatch, tmp_path):
    seen = {}
    import episteme.train.export as export

    def fake(sft_run, card_path, *, out_dir, quants, card_only):
        seen.update(
            sft_run=sft_run,
            card_path=card_path,
            out_dir=out_dir,
            quants=quants,
            card_only=card_only,
        )
        return {"repo_id": "u/r", "files": []}

    monkeypatch.setattr(export, "export_run", fake)
    assert (
        cli.main(["export", "--sft-run", "s.json", "--card", "c.json", "--quants", "q4_k_m"]) == 0
    )
    assert seen == {
        "sft_run": Path("s.json"),
        "card_path": Path("c.json"),
        "out_dir": None,
        "quants": ("q4_k_m",),
        "card_only": False,
    }


def test_mcq_dispatch(monkeypatch):
    seen = {}
    import episteme.train.mcq as mcq

    def fake(model_path, benchmark, data_path, out, *, limit, cop_base, revision):
        seen.update(
            model_path=model_path,
            benchmark=benchmark,
            data_path=data_path,
            out=out,
            limit=limit,
            cop_base=cop_base,
            revision=revision,
        )
        return {"benchmark": benchmark, "n": 2, "correct": 1, "accuracy": 0.5}

    monkeypatch.setattr(mcq, "run_mcq", fake)
    argv = [
        "mcq",
        "--model",
        "Qwen/Qwen3-4B",
        "--benchmark",
        "medqa",
        "--data",
        "t.jsonl",
        "--out",
        "o.json",
        "--limit",
        "20",
        "--revision",
        "abc123",
    ]
    assert cli.main(argv) == 0
    assert seen == {
        "model_path": "Qwen/Qwen3-4B",
        "benchmark": "medqa",
        "data_path": Path("t.jsonl"),
        "out": Path("o.json"),
        "limit": 20,
        "cop_base": 1,
        "revision": "abc123",
    }
