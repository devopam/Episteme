"""The Colab rehearsal notebook: clean JSON, no outputs, no token, real config paths."""

from __future__ import annotations

import json
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
NOTEBOOK = REPO / "train" / "notebooks" / "r1_rehearsal.ipynb"
_TOKEN = re.compile(r"hf_[A-Za-z0-9]{20,}")
_CONFIG = re.compile(r"train/configs/[\w.-]+\.json")


def _notebook() -> dict:
    return json.loads(NOTEBOOK.read_text(encoding="utf-8"))


def _sources() -> list[str]:
    return ["".join(cell.get("source", [])) for cell in _notebook()["cells"]]


def test_notebook_is_valid_json_without_outputs():
    nb = _notebook()
    assert nb["nbformat"] == 4
    assert nb["cells"]
    for cell in nb["cells"]:
        assert cell["cell_type"] in {"code", "markdown"}
        if cell["cell_type"] == "code":
            assert cell["outputs"] == []
            assert cell["execution_count"] is None


def test_no_cell_holds_a_token():
    for text in _sources():
        assert not _TOKEN.search(text)


def test_every_config_path_exists():
    named = {m for text in _sources() for m in _CONFIG.findall(text)}
    assert named, "the notebook names no config"
    for path in sorted(named):
        assert (REPO / path).is_file(), path


def test_notebook_uses_the_rehearsal_configs_and_the_pins():
    text = "\n".join(_sources())
    assert "train/configs/r1-rehearsal-0.6b-cpt.json" in text
    assert "train/configs/r1-rehearsal-0.6b-sft.json" in text
    assert "src/episteme/train/requirements-r1.txt" in text
    assert "userdata" in text and "HF_TOKEN" in text
    for command in ("cpt", "sft", "export", "mcq"):
        assert f"-m episteme.train {command}" in text, command
    assert "--resume" in text and "--limit 20" in text
