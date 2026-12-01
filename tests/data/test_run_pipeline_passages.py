"""run_pipeline.sh wiring of `pmc passages` (shell only; no database, no network).

`pmc passages` writes the database, so --dry-run is refused like every write stage
(DR-1). The dispatch to the wrapper is shown with a stand-in python that records its
arguments, as for `mesh embed`.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "data" / "run_pipeline.sh"
TIMEOUT = 240


def _find_bash() -> str:
    for cand in (
        r"C:\Program Files\Git\bin\bash.exe",
        r"C:\Program Files\Git\usr\bin\bash.exe",
        "/usr/bin/bash",
        "/bin/bash",
    ):
        if Path(cand).exists():
            return cand
    found = shutil.which("bash")
    if found and "System32" not in found and "WindowsApps" not in found:
        return found
    return ""


BASH = _find_bash()
if not BASH:  # pragma: no cover - environment dependent
    pytest.skip("no usable POSIX bash", allow_module_level=True)


def _run(args: list[str], tmp_path: Path, **env_over: str) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        "EPISTEME_ACTOR": "episteme_sys_admin",
        "PGDATABASE": "episteme_test",
        "EPISTEME_DATA_ROOT": str(tmp_path),
        "EPISTEME_RAW_ROOT": str(tmp_path / "01_raw"),
        "EPISTEME_PROCESSED_ROOT": str(tmp_path / "02_processed"),
        "EPISTEME_LOCK_DIR": str(tmp_path / "_ops" / "locks"),
        **env_over,
    }
    return subprocess.run(
        [BASH, str(SCRIPT), *args],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=TIMEOUT,
    )


def _shim(tmp_path: Path) -> Path:
    shim = tmp_path / "fakepython.sh"
    shim.write_text('#!/bin/sh\necho "FAKEPY $*" >&2\nexit 0\n', encoding="utf-8", newline="\n")
    shim.chmod(0o755)
    return shim


def test_run_pipeline_passages_dry_run(tmp_path: Path) -> None:
    # --dry-run: refused before the audit bracket (the stage writes the database).
    proc = _run(["pmc", "passages", "--dry-run"], tmp_path)
    assert proc.returncode == 3, proc.stderr[-2000:]
    assert "writes the DB" in proc.stderr
    # The wrapper resolves: the stage reaches passages_pmc.sh, which runs the module with
    # the flags given after the stage.
    proc = _run(["pmc", "passages", "--max-files", "200"], tmp_path, PYTHON=str(_shim(tmp_path)))
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert "stage: passages" in proc.stderr
    assert "FAKEPY -m episteme.data.pmc.load_passages --max-files 200" in proc.stderr
    # Wired for pmc only.
    proc = _run(["mesh", "passages"], tmp_path)
    assert proc.returncode == 3, proc.stderr[-2000:]
    assert "passages is wired for pmc only" in proc.stderr


def test_pmc_passages_is_heavy_and_not_in_all() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    assert "embed|passages) echo heavy ;;" in text
    assert "echo download extract load graph materialize enrich\n" in text
