"""run_pipeline.sh wiring of `dailymed snapshot` (shell only; no database, no network).

`dailymed snapshot` writes the database, so --dry-run is refused like every write stage
(DR-1). The dispatch to the wrapper is shown with a stand-in python that records its
arguments, as for `pmc passages`.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "data" / "run_pipeline.sh"
WRAPPER = REPO / "scripts" / "data" / "dailymed" / "snapshot_dailymed.sh"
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


def test_run_pipeline_dailymed_snapshot(tmp_path: Path) -> None:
    # --dry-run: refused before the audit bracket (the stage writes the database).
    proc = _run(["dailymed", "snapshot", "--dry-run"], tmp_path)
    assert proc.returncode == 3, proc.stderr[-2000:]
    assert "writes the DB" in proc.stderr
    # The wrapper resolves: the stage reaches snapshot_dailymed.sh, which runs the module
    # with the flags given after the stage (--release-id rides the passthrough list).
    shim = str(_shim(tmp_path))
    proc = _run(["dailymed", "snapshot", "--release-id", "2026-11-10"], tmp_path, PYTHON=shim)
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert "stage: snapshot" in proc.stderr
    assert "FAKEPY -m episteme.data.dailymed.snapshot --release-id 2026-11-10" in proc.stderr
    # --force --reason reaches the module.
    proc = _run(["dailymed", "snapshot", "--force", "--reason", "known gap"], tmp_path, PYTHON=shim)
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert "FAKEPY -m episteme.data.dailymed.snapshot --force --reason known gap" in proc.stderr
    # Wired for dailymed only.
    proc = _run(["mesh", "snapshot"], tmp_path)
    assert proc.returncode == 3, proc.stderr[-2000:]
    assert "snapshot is wired for dailymed only" in proc.stderr
    proc = _run(["pmc", "snapshot"], tmp_path)
    assert proc.returncode == 3, proc.stderr[-2000:]
    assert "pmc: snapshot is not wired (early validation)" in proc.stderr


def test_dailymed_snapshot_is_heavy_and_not_in_all() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    assert "snapshot) echo heavy ;;" in text
    # `all` of a literature source stays download extract load.
    assert "        echo download extract load\n" in text
    assert WRAPPER.is_file()
    assert 'exec "$PY" -m episteme.data.dailymed.snapshot "$@"' in WRAPPER.read_text(
        encoding="utf-8"
    )
