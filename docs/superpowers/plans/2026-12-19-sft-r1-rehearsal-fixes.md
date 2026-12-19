# SFT round 1 rehearsal fixes Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Unblock step 9 (RunPod): SFT checkpoint pushes work from a local `init_model`; the data code drops reasoning text and text-only leftover turns; export names and tidies its GGUF output.

**Architecture:** Four small changes in `episteme.train.common`, `episteme.train.data`, `episteme.harness.qa.capture` and `episteme.train.export`, each with unit tests that need no GPU, no network and no database; then runbook and drift-log text.

**Tech Stack:** Python 3.11+, pytest, ruff. Unsloth/PEFT/huggingface_hub are not installed in the dev env: tests use test doubles.

**Spec:** `docs/superpowers/specs/2026-12-19-sft-r1-rehearsal-fixes-design.md`

## Global Constraints

- Run `uv run ruff format` and `uv run ruff check` on changed Python; `uv run pytest -m "not pg" <files>` must pass.
- Never `uv add` or `uv sync`. Never read `.env`. `git add` explicit paths only; never `--no-verify`.
- `src/episteme/config.py` is the only module that reads `os.environ`.
- Writing style of docs and docstrings: ASD STE100 (short, direct sentences).
- Commit trailer:
  ```
  Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
  Claude-Session: https://claude.ai/code/session_01XrLEbkf9BAxrqFTBfcU48z
  ```

## Review Focus

1. A model with no `peft_config` attribute (CPT and SFT always have one after `get_peft_model`) — `name_hub_base` raises `AttributeError`, not silently passes; tested in Task 1.
2. `prepare_messages` must not change the caller's messages (it deep-copies today) — tested in Task 2.
3. A failed `final_result` turn that also had a successful ordinary call keeps that call and its text — tested in Task 2.
4. Export when Unsloth wrote the GGUF files to the `<gguf>_gguf` sibling — the files still end up in `gguf/` with the new names, and the sibling is gone; tested in Task 3.
5. Export with a target name that already equals the source path — no error; tested in Task 3.

---

### Task 1: SFT checkpoint pushes name a Hub base

**Files:**
- Modify: `src/episteme/train/common.py` (`load_model`, new `name_hub_base`)
- Test: `tests/train/test_common.py` (create it if it does not exist; else add to it)

**Interfaces:**
- Produces: `name_hub_base(model, base_model: str) -> None`

- [ ] **Step 1: Write the failing tests**

```python
from types import SimpleNamespace

import pytest

from episteme.train.common import name_hub_base


def test_name_hub_base_sets_every_adapter_config():
    model = SimpleNamespace(
        peft_config={
            "default": SimpleNamespace(base_model_name_or_path="data/runs/x-cpt-merged"),
            "other": SimpleNamespace(base_model_name_or_path="/abs/path"),
        }
    )
    name_hub_base(model, "Qwen/Qwen3-4B")
    assert {c.base_model_name_or_path for c in model.peft_config.values()} == {"Qwen/Qwen3-4B"}


def test_name_hub_base_needs_a_peft_model():
    with pytest.raises(AttributeError):
        name_hub_base(SimpleNamespace(), "Qwen/Qwen3-4B")
```

- [ ] **Step 2: Run** `uv run pytest tests/train/test_common.py -k name_hub_base -v` — expected FAIL (ImportError).

- [ ] **Step 3: Implement** `name_hub_base` in `common.py` with a docstring that says why: PEFT copies `base_model_name_or_path` into each checkpoint README, and the Hub refuses a local path as `base_model` ("Invalid metadata in README.md"); export re-targets the adapter onto `init_model` (`retarget_adapter`), so the merge base does not change. In `load_model`, after `get_peft_model`, call `name_hub_base(model, cfg.base_model)` when `cfg.init_model` is set. Add one sentence about it to the `load_model` docstring.

- [ ] **Step 4: Run** `uv run pytest tests/train -m "not pg" -q` — expected PASS.

- [ ] **Step 5: Commit** `fix(train): name the Hub base model in the SFT adapter config`.

### Task 2: Data code drops reasoning text and text-only leftover turns

**Files:**
- Modify: `src/episteme/train/data.py` (`prepare_messages`)
- Modify: `src/episteme/harness/qa/capture.py` (`strip_failed_attempts`)
- Test: `tests/train/test_data.py`, `tests/harness/qa/test_capture.py`

- [ ] **Step 1: Write the failing tests**

In `tests/train/test_data.py`:

```python
def test_prepare_messages_drops_reasoning_content():
    messages = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "a", "reasoning_content": "thinking"},
    ]
    out = prepare_messages(messages)
    assert all("reasoning_content" not in m for m in out)
    assert messages[1]["reasoning_content"] == "thinking"  # input not changed
```

In `tests/harness/qa/test_capture.py` (use the module's existing helpers/fixtures for a failed `final_result` call and its `{"error": ...}` reply if there are any; the shape below is the plain one):

```python
def test_strip_drops_a_text_turn_whose_calls_all_failed():
    messages = [
        {"role": "system", "content": "s"},
        {"role": "user", "content": "q"},
        {
            "role": "assistant",
            "content": "Let me revise per the validator feedback.",
            "tool_calls": [
                {
                    "id": "f1",
                    "type": "function",
                    "function": {"name": "final_result", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "f1", "content": '{"error": "bad"}'},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "f2",
                    "type": "function",
                    "function": {"name": "final_result", "arguments": "{}"},
                }
            ],
        },
    ]
    out = strip_failed_attempts(messages)
    assert [m["role"] for m in out] == ["system", "user", "assistant"]
    assert out[-1]["tool_calls"][0]["id"] == "f2"


def test_strip_keeps_text_and_good_calls_of_a_failed_final_turn():
    # Review Focus 3: a turn with a good ordinary call and a failed final_result
    # keeps its text, the good call and its reply.
    ...  # assistant(content="x", calls=[search s1 (ok reply), final_result f1 (error reply)]),
    # then assistant(final_result f2). Expect the first turn kept with content "x"
    # and only call s1; the s1 reply kept; the f1 reply gone.
```

The second test's body is for the implementer to write from the comment; use the real `OUTPUT_TOOL` name from `capture.py`.

- [ ] **Step 2: Run** both test files — expected: the two new drop tests FAIL; the keep test may already pass.

- [ ] **Step 3: Implement.** `prepare_messages`: `msg.pop("reasoning_content", None)` on the copy; update the docstring (the Qwen3 template renders it as a `<think>` block; training has thinking off). `strip_failed_attempts`: when no call is left, the turn goes with its answering messages (`skipping = True`), whatever its text; update the docstring bullet ("A turn with no call left goes, text or not: the text is a note on the failed attempt").

- [ ] **Step 4: Run** `uv run pytest tests/train tests/harness/qa -m "not pg" -q` — expected PASS. If an existing test pinned the old keep-the-text rule, change it to the new rule and say so in the report.

- [ ] **Step 5: Commit** `fix(sft): drop reasoning text and text-only leftover turns from training data`.

### Task 3: Export names and tidies the GGUF output

**Files:**
- Modify: `src/episteme/train/export.py` (`export`; new helper `place_gguf`)
- Test: `tests/train/test_export.py`

**Interfaces:**
- Produces: `place_gguf(found: dict[str, Path], gguf_dir: Path, stem: str) -> dict[str, Path]` — moves each selected file to `gguf_dir / f"{stem}.{quant.upper()}.gguf"`, then removes every other file and folder in `gguf_dir` and the `Path(f"{gguf_dir}_gguf")` sibling; returns quant -> new path.

- [ ] **Step 1: Write the failing tests**

```python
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
```

- [ ] **Step 2: Run** `uv run pytest tests/train/test_export.py -k place_gguf -v` — expected FAIL.

- [ ] **Step 3: Implement** `place_gguf` and use it in `export`: replace the move loop with `selected = place_gguf(select_gguf(_gguf_files(gguf_dir), quants), gguf_dir, repo_id.split("/")[-1])`. Keep `gguf_dir.mkdir(exist_ok=True)` before it. Docstring: Unsloth names the files after the merge base (`init_model`) and leaves a staging copy of the weights in `gguf/`; only the selected GGUF files stay.

- [ ] **Step 4: Run** `uv run pytest tests/train -m "not pg" -q` — expected PASS.

- [ ] **Step 5: Commit** `fix(export): name GGUF files after the Hub repository; remove staging files`.

### Task 4: Runbook and drift log

**Files:**
- Modify: `docs/10-data-sources-runbook.md` (section 6.5.3, step 8, near line 2078)
- Modify: `docs/project-incubation-baseline.md` (drift log, after the last 2026-12-18 entry)

- [ ] **Step 1: Runbook step 8.** After the paragraph that starts "**8. Rehearse on Colab.**", add a paragraph "Or run it from the laptop with the Colab CLI (`colab`, 0.8.1)": `colab new -s r1reh --gpu T4`; run each notebook cell with `colab exec -s r1reh --timeout 0` (code on stdin); give the token with `--env HF_TOKEN=...` from the sourced `.env` (never print it), in place of the secret-store cell; `colab upload` for the MedQA file; `colab stop -s r1reh` at the end. Windows notes: set `PYTHONIOENCODING=utf-8` (Unsloth prints emoji; the CLI fails on cp1252) and, in Git Bash, `MSYS_NO_PATHCONV=1` (else `/content/...` becomes a Windows path). Add one line: the 2026-12-19 rehearsal used about 2.3 compute units.

- [ ] **Step 2: Drift log.** Add an entry `- 2026-12-19: SFT round 1 rehearsal (step 8) and its fixes.` with sub-bullets: the check results (1-6, 8, 9 pass; Hub step 36 vs local 45 at the kill; CPT resume to step 219 of 300, time limit; MedQA 8/20 shows only that scoring runs; Hub template differs in text from the GGUF fixture but renders all 240 rehearsal records the same); check 7 failure and fix (Task 1, approach A of the spec, B and C rejected); the data fixes (Task 2; round 1 data was cleaned by a one-off script, sha256 `22f69545fb70a09ceb525d5f233b0cfcf420b33a361e06674e69805693fdecba`); the export tidy (Task 3).

- [ ] **Step 3: Commit** `docs(sft): record the Colab rehearsal and the CLI route`.

### Task 5: Prune old checkpoint uploads on the Hub (owner 2026-12-19)

Spec: the addendum at the end of the design doc.

**Files:**
- Modify: `src/episteme/train/common.py` (new `prune_hub_history`; `track_pushes` gains `on_idle`)
- Modify: `src/episteme/train/config.py` (`TrainConfig.prune_hub_history: bool = True`, with its type check like the other bool fields)
- Modify: `src/episteme/train/cpt.py`, `src/episteme/train/sft.py` (pass `on_idle`; prune after `push_manifest`)
- Test: `tests/train/test_common.py`, and the config test file that covers the field list

**Interfaces:**
- Produces: `prune_hub_history(repo_id: str, api=None) -> int`; `track_pushes(trainer, on_idle: Callable[[], object] | None = None) -> list`

- [ ] **Step 1: Write the failing tests** (fake `api` object with `list_repo_tree`, `list_lfs_files`, `permanently_delete_lfs_files` that records its call):
  - `test_prune_deletes_only_lfs_files_the_head_tree_does_not_use`: head tree has LFS sha `a`; LFS list has `a`, `b`, `c` → deletes `b`, `c` with `rewrite_history=True`; returns 2.
  - `test_prune_deletes_nothing_when_the_head_tree_has_no_lfs_file`: head tree empty (or only non-LFS files) → no delete call; returns 0.
  - `test_prune_deletes_nothing_when_nothing_is_stale` → no delete call; returns 0.
  - `test_track_pushes_calls_on_idle_only_when_every_push_is_done`: fake trainer whose `_push_from_checkpoint` appends a fake job (with `done()`) to `trainer.push_in_progress.jobs`. First push: no call (no job yet). Second push while job 1 is not done: no call. Third push after all done: one call.
  - `test_track_pushes_logs_and_continues_when_on_idle_raises` (use `caplog`): the push still runs.
  - Config: `prune_hub_history` defaults to True and rejects a non-bool.
- [ ] **Step 2: Run** them — expected FAIL.
- [ ] **Step 3: Implement** per the addendum. In `cpt.py` and `sft.py`: `on_idle=(lambda: prune_hub_history(repo_id)) if cfg.prune_hub_history else None`; after `push_manifest(...)`, when the flag is on, call `prune_hub_history(repo_id)` in a `try`/`except Exception` that logs a warning with the count or the error. Keep `raise_on_failed_pushes` last.
- [ ] **Step 4: Run** `uv run pytest tests/train -m "not pg" -q` — expected PASS.
- [ ] **Step 5: Docs.** Runbook 6.5: one short paragraph near the Hub repositories table (6.5.2): runs keep only the newest checkpoint on the Hub; old uploads are deleted after each push (`prune_hub_history`, on by default); set `"prune_hub_history": false` in a config to keep them. Drift log: add a sub-bullet to the 2026-12-19 entry (storage limit, 95.7 GB, owner choice, rehearsal repos deleted by the owner's yes).
- [ ] **Step 6: Commit** `feat(train): prune old checkpoint uploads on the Hub`.
