"""Docs for the question-answering harness vs the code. Read-only; no DB, no network."""

from __future__ import annotations

import re

from episteme.harness.qa.model import MODEL_SETTINGS
from episteme.harness.qa.plan import ALLOWED_TOOLS
from episteme.harness.qa.score import GATE_KEYS

from ._repo import REPO, doc

RUNBOOK = "10-data-sources-runbook.md"
DESIGN = "13-graphrag-design.md"
BASELINE = "project-incubation-baseline.md"


def _section(text: str, heading: str) -> str:
    start = text.index(heading)
    level = len(heading) - len(heading.lstrip("#"))
    rest = text[start + len(heading) :]
    end = re.search(rf"^#{{1,{level}}} ", rest, re.M)
    return text[start : start + len(heading) + (end.start() if end else len(rest))]


def _qa_keys() -> set[str]:
    config = (REPO / "src" / "episteme" / "config.py").read_text(encoding="utf-8")
    keys = set(re.findall(r'"(EPISTEME_QA_[A-Z0-9_]+)"', config))
    keys.add("EPISTEME_HARNESS_MODEL")
    return keys


def test_runbook_5_23_names_every_new_key():
    keys = _qa_keys()
    assert len(keys) >= 12, keys
    sec = _section(doc(RUNBOOK), "### 5.23 Question-answering harness")
    for key in sorted(keys):
        assert f"`{key}`" in sec, key


def test_runbook_keys_table_names_every_new_key():
    table = _section(doc(RUNBOOK), "### 1.2 Keys (names only)")
    for key in sorted(_qa_keys()):
        assert f"`{key}`" in table, key


def test_design_config_table_names_every_new_key():
    sec = _section(doc(DESIGN), "## 11. Configuration")
    for key in sorted(_qa_keys()):
        assert f"`{key}`" in sec, key


def test_runbook_5_23_matches_the_code():
    sec = _section(doc(RUNBOOK), "### 5.23 Question-answering harness")
    for fixed in (
        "b12402",
        "037668d2691ae44e2b29cab19edd6db908eea8c420a8a5117a0b95cceef7b7f5",
        "7485fe6f11af29433bc51cab58009521f205840f5b4ae3a32fa7f92e8534fdf5",
        "bc640142c66e1fdd12af0bd68f40445458f3869b",
        "--alias <EPISTEME_HARNESS_MODEL>",
        "build-facts",
        "verify --repeat",
        "results.json",
        "sheet.md",
    ):
        assert fixed in sec, fixed
    for key in GATE_KEYS:
        assert f"`{key}`" in sec, key
    assert f"temperature {MODEL_SETTINGS['temperature']}" in sec
    assert f"seed {MODEL_SETTINGS['seed']}" in sec


def test_design_5_1_names_every_tool_and_the_drift_log_records_the_stage():
    sec = _section(doc(DESIGN), "### 5.1 Question-answering harness (as built)")
    for tool in ALLOWED_TOOLS:
        assert f"`{tool}`" in sec, tool
    log = doc(BASELINE)
    assert "Question-answering harness, first stage" in log
    for n in range(1, 17):
        assert f"R{n}:" in log, f"ruling R{n}"
