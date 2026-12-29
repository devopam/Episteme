# Lookups on an MCQ sample: implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Measure what the database lookups add to our model on MCQ: run 100 sampled items per benchmark through the harness lookups, then ask for the answer letter with the findings in the prompt. Report the result next to the no-lookup scores on the same items.

**Architecture:** This adds one module, `episteme.compare.lookups`. It draws a stored sample, runs step 1 with the existing harness (`run_question` in `verify` mode) and step 2 with the existing compare `Client` (contestant `ours-r3`, local), and writes rows in the MCQ file shape. A new CLI command `mcq-lookups` runs it, and a new report section compares the sample with the stored MCQ rows of every contestant.

**Tech Stack:** Python 3.11, the existing `episteme.harness.qa` and `episteme.compare` packages, pytest.

**Spec:** `docs/superpowers/specs/2026-12-29-contemporary-compare-design.md`, section 11 (and sections 5 and 9).

## Global Constraints

- `src/episteme/config.py` is the only module that reads `os.environ`. The new settings are `EPISTEME_COMPARE_LOOKUP_SAMPLE` (positive int, default 100) and `EPISTEME_COMPARE_LOOKUP_SEED` (int, default 20261229). Add them like the other compare keys (DEFAULT_* constant, Settings field, parse in the loader, a row in `tests/test_config_tunables.py`, a runbook 1.2 key row).
- Contestant name of the rows: `ours-r3-lookups`. Files: `ROOT/lookup-sample/<benchmark>.json` (sample), `ROOT/ours-r3-lookups/mcq/<benchmark>.json` (rows), `ROOT/ours-r3-lookups/traces/<benchmark>/<id>.json` (harness traces). Item ids can contain characters that are not safe in file names: make the trace file name safe and unique.
- Step 2 user message, exactly: `format_prompt(item)` + `"\n\nFindings from the database lookups:\n"` + the final answer text. When step 1 has no final answer, or its status is not `answered` or `no_supported_answer`, the text after the colon line is `The lookups found nothing.`.
- Step 2 uses `client_for(<the ours-r3 contestant>, settings, ledger)`, `max_tokens=settings.compare_mcq_max_tokens`, and `parse_choice`. The rows must work with `retry_cut_mcq`: a retry would send the plain `format_prompt(item)` without the findings, which is wrong for these rows. So `retry_cut_mcq` must reuse the stored step 2 prompt for `ours-r3-lookups` rows. Store the full step 2 user message in the row (`prompt`), and when a row has `prompt`, have `retry_cut_mcq` send that instead of `format_prompt(item)`.
- Sample: `random.Random(seed).sample(sorted ids of the loaded items, min(size, len(items)))`, kept in the order of the loaded file. The sample file holds `benchmark`, `seed`, `size`, `data_sha256` (sha256 of the data file bytes) and `ids`. A rerun with another size, seed or data sha256 refuses with a ValueError that names the sample file.
- Resume like `run_mcq_letter`: keep ok rows, ask again for missing and error rows, refuse a file of another contestant or model, write atomically, checkpoint and write in `finally`. Stops: `BudgetStop` gives `stopped: "budget"`; `stop_reason` gives `errors` or `auth`. Step 1 never raises for model or tool failures (`run_question` returns a status). Any exception from step 1 or step 2 becomes an error row.
- The harness parts are injected for tests (`check`, `model_factory`, `db_factory`, `run`), as `harness.qa.__main__._verify` does. Tests make no network and no database call. `requests` is never imported at module level.
- Docs are written in short, direct sentences (Simplified Technical English), with one action per step.

## Review Focus

1. Paired fairness: the report compares lookups and no lookups on exactly the same ids. An id missing on one side is left out of both, and the count is shown.
2. A rerun after an interruption asks only for the missing rows and uses the same sample ids. A changed data file is refused.
3. A retry of a cut row (`mcq-retry --contestant ours-r3-lookups`) sends the stored step 2 prompt with the findings.
4. A harness run that ends in `limit`, `over_context` or `error` still gives a scored row, with "The lookups found nothing." and its `harness_status`.
5. The database connection is closed when the run stops (`finally`).

---

### Task 1: Lookup runner, settings and CLI command

**Files:**
- Create: `src/episteme/compare/lookups.py`
- Modify: `src/episteme/config.py`, `src/episteme/compare/mcq.py` (`retry_cut_mcq` uses a stored `prompt`), `src/episteme/compare/__main__.py` (command `mcq-lookups`)
- Test: `tests/compare/test_lookups.py`, `tests/compare/test_mcq.py`, `tests/compare/test_cli.py`, `tests/test_config_tunables.py`

**Interfaces:**
- Consumes: `episteme.train.mcq.load_items`, `format_prompt`, `MCQItem`; `episteme.compare.mcq.parse_choice`, `_summary`, `_write`, `_load_own`, `_error_row` (reuse them, and do not copy them); `episteme.compare.client.Client`, `BudgetStop`, `stop_reason`; `episteme.harness.qa.run.run_question`, `reader_tools_factory`; `episteme.harness.qa.model.build_model`, `check_server`; `episteme.harness.qa.__main__._default_db` (or the same body).
- Produces:
  - `LOOKUPS = "ours-r3-lookups"`
  - `draw_sample(benchmark: str, items: list[MCQItem], data_path: Path, root: Path, *, size: int, seed: int) -> list[MCQItem]`
  - `run_mcq_lookups(benchmark: str, items: list[MCQItem], client: Client, root: Path, *, settings, check, model_factory, db_factory, run, today, max_tokens: int, max_consecutive_errors: int = 5) -> dict` (the MCQ file payload; rows have the extra fields `prompt`, `findings`, `harness_status`, `tool_calls`, `harness_seconds`, `trace`; `contestant` is `LOOKUPS`; `model` is `client.contestant.model`)
  - CLI: `python -m episteme.compare mcq-lookups --benchmark B --data PATH --root ROOT [--cop-base 0|1]` gives exit codes 0, 2, 3 and 4 as for `mcq`. It refuses with exit 3 when `check_server` raises `ServerNotReady` or the database cannot open.

- [ ] **Step 1:** Write failing tests in `tests/compare/test_lookups.py`:
  - `draw_sample` is the same for the same seed. The ids keep file order. The stored file is reused. Another size, seed or data file gives a ValueError.
  - `run_mcq_lookups` with a fake `run` that returns a result with `final.text = "HP:0001 found"` and status `answered`: the client gets exactly `format_prompt(item) + "\n\nFindings from the database lookups:\nHP:0001 found"`. The row has `pred`, `findings`, `harness_status`, `tool_calls`, `prompt` and `trace`, and the trace file exists.
  - A fake result with status `limit` and `final=None` gives the findings `The lookups found nothing.`.
  - Resume asks only for the missing rows. A file of another contestant is refused.
  - A `BudgetStop` gives `stopped: "budget"`. Five errors in a row give `errors`.
  - The database `close()` is called when `run` raises.
  - In `tests/compare/test_mcq.py`: `retry_cut_mcq` sends the stored `prompt` of a row when it has one.
  - In `tests/compare/test_cli.py`: `mcq-lookups` wires `compare_mcq_max_tokens`, the sample settings and the `ours-r3` contestant. A `ServerNotReady` gives exit 3.
  - In `tests/test_config_tunables.py`: the two settings.
- [ ] **Step 2:** Run `uv run --no-sync pytest tests/compare tests/test_config_tunables.py -q`. They fail.
- [ ] **Step 3:** Implement. Take the step 1 settings from the harness settings (`harness_base_url`, `harness_model`) and the step 2 client from the `ours-r3` contestant entry. Both point at the same llama-server.
- [ ] **Step 4:** Run the tests. They pass. `ruff format --check .` and `ruff check .` are clean.
- [ ] **Step 5:** Commit.

### Task 2: Report section, runbook and drift log

**Files:**
- Modify: `src/episteme/compare/report.py`, `docs/10-data-sources-runbook.md` (section 5.23.7: a step for the lookup sample after the `ours-r3` MCQ run; the 1.2 key row), `docs/project-incubation-baseline.md` (drift log entry: Result, Decision, Deferred)
- Test: `tests/compare/test_report.py`

**Interfaces:**
- Consumes: the files of Task 1, and `ROOT/<contestant>/mcq/<benchmark>.json` of every contestant.
- Produces: the report section "Lookups on MCQ (sample)". It is present only when `ROOT/ours-r3-lookups/mcq/` exists.

- [ ] **Step 1:** Write failing tests:
  - The section shows, per benchmark: n paired, accuracy with lookups, `ours-r3` accuracy on the same ids, the difference in points, the count wrong to right and the count right to wrong. An id missing on the `ours-r3` side is left out and counted ("unpaired").
  - A second table gives every other contestant's accuracy on the sample ids.
  - The counts of `harness_status`.
  - With no `ours-r3-lookups` folder, there is no section.
- [ ] **Step 2:** Run the tests. They fail.
- [ ] **Step 3:** Implement. Only ok rows count. A row with no answer counts as wrong, as in section 5.
- [ ] **Step 4:** Run the tests, ruff and the URL check. All are clean.
- [ ] **Step 5:** Update the runbook and the drift log, then commit.
