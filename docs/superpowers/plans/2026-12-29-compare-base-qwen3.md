# Like for like: base Qwen3-4B contestant Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add base Qwen3-4B as a laptop contestant and give the report a first section that compares our model with it 1:1.

**Architecture:** One new entry in `contestants.json`; one new report section built from the files the existing commands write (`ROOT/<contestant>/{verify,mcq}`, `ROOT/lookup-sample/<bench>.json`); the existing tables go under a "Contemporary models" heading. No new command.

**Tech Stack:** Python 3.11, pytest, ruff.

**Spec:** `docs/superpowers/specs/2026-12-29-contemporary-compare-design.md` section 12 (sections 3, 5 and 11 for the runs it reuses).

## Global Constraints

- Contestant id `qwen3-4b-base`; model `qwen3-4b`; endpoint `local`; base_url `http://127.0.0.1:8080/v1`; prices 0; `extra_body` `{"chat_template_kwargs": {"enable_thinking": false}}` (the same as `ours-r3`).
- GGUF pin (docs only): `Qwen/Qwen3-4B-GGUF@bc640142`, `Qwen3-4B-Q4_K_M.gguf`, sha256 `7485fe6f11af29433bc51cab58009521f205840f5b4ae3a32fa7f92e8534fdf5`.
- Report: first section heading `## Like for like: our model against base Qwen3-4B`; then a `## Contemporary models` line before the existing verify table. Order in the headline tables: `ours-r3`, `qwen3-4b-base`, then the others sorted.
- Paired rule as section 11: only ok rows count (`_ok_rows`, `_right`); an id with no ok row on one side is left out of both and counted as unpaired. A row with no answer counts as wrong.
- The like-for-like section shows only what is present; with no `qwen3-4b-base` folder the section is absent.
- `src/episteme/config.py` is the only module that reads `os.environ`. No URLs outside `scripts/data/_lib/sources.env` rule (docs may name the local server address as already done).
- Writing style of docs: ASD STE100 spirit, short sentences, one action per step.

## Review Focus

- Lookups present but `qwen3-4b-base` has no MCQ file for a benchmark: the paired row is left out, no crash.
- `qwen3-4b-base` present with verify only (MCQ not yet run): the section shows the verify part only.
- Sample ids where the base row is an error row: counted as unpaired, not as wrong.
- The headline MCQ and verify tables still leave out `ours-r3-lookups`.
- The existing lookups section ("Lookups on MCQ (sample)") keeps listing `qwen3-4b-base` among the other contestants on the sample ids.

---

### Task 1: Contestant, like-for-like report section, docs

**Files:**
- Modify: `src/episteme/compare/contestants.json`
- Modify: `src/episteme/compare/report.py` (new `BASE = "qwen3-4b-base"`, new `_like_for_like_section`, `render_report` order and headings)
- Modify: `tests/compare/test_client.py` (`test_load_contestants_reads_packaged_file` set gains `qwen3-4b-base`)
- Test: `tests/compare/test_report.py`
- Modify: `docs/10-data-sources-runbook.md` (5.23.7 step 7 lists `qwen3-4b-base`, its GGUF pin, its run order), `docs/project-incubation-baseline.md` (drift log entry), `.env.example` only if a key is added (none expected)

**Interfaces:**
- Consumes: `_load`, `_ok_rows(root, name, bench) -> dict[str, dict]`, `_right(row) -> bool`, `_pct(right, n) -> str`, `_diff(a, b, ids) -> str`, `summarize_rows`, `BENCHMARKS`, `OURS`, `LOOKUPS` in `report.py`.
- Produces: `report.BASE == "qwen3-4b-base"`; `_like_for_like_section(root: Path) -> list[str]`.

- [ ] **Step 1: Write the failing tests** in `tests/compare/test_report.py`:
  - `test_like_for_like_section_comes_first`: with `ours-r3`, `qwen3-4b-base` and `haiku-5.5` verify files, `"## Like for like: our model against base Qwen3-4B"` is in the text and its index is lower than the index of `"## Contemporary models"`, which is lower than `"## Verify set (own knowledge only)"`.
  - `test_like_for_like_verify_rows`: the section holds a verify row for `qwen3-4b-base` and for `ours-r3` with the same column layout as the verify table (`| qwen3-4b-base | 1 | 1 | 0 | 0 | 0 | 0 | 2 |` style for the counts the fixture gives).
  - `test_like_for_like_mcq_whole_sets`: with `mcq/medqa.json` for both, a row per contestant with the benchmark and the accuracy (`57.0` and `56.8` in the fixture).
  - `test_like_for_like_paired_with_lookups`: sample ids `a,b,c,d`; `ours-r3-lookups` rows right on a,b,c, wrong on d; `qwen3-4b-base` rows right on a, wrong on b, error row on c, right on d. Expect n paired 3, unpaired 1, lookups 66.7, base 66.7, difference `+0.0`-style as `_diff` gives, wrong to right 1 (b), right to wrong 1 (d).
  - `test_like_for_like_absent_without_base`: no `qwen3-4b-base` folder → the heading is absent.
  - `test_like_for_like_base_without_mcq`: base verify only → the section has the verify part and no MCQ rows; no exception.
  - `test_headline_order_ours_then_base`: in the contemporary verify table `ours-r3` comes before `qwen3-4b-base`, which comes before `haiku-5.5`.
- [ ] **Step 2: Run them; they fail.** `uv run --no-sync pytest tests/compare/test_report.py -q` → the new tests FAIL.
- [ ] **Step 3: Implement.** Add the contestant entry. In `report.py` add `BASE`, `_like_for_like_section(root)` (verify table rows for `BASE` and `OURS` reusing the verify row format; whole-set MCQ rows for `BASE` and `OURS`; paired lookups rows per benchmark on the ids of `ROOT/lookup-sample/<bench>.json`, falling back to the lookup rows' ids as `_lookups_section` does, with columns `| Benchmark | n paired | Unpaired | Accuracy % with lookups | Accuracy % qwen3-4b-base | Difference (points) | Wrong to right | Right to wrong |`; a one-line caption naming the base model revision and that only our training and the lookups differ). In `render_report` put `BASE` second after `OURS`, emit the like-for-like section first, then `## Contemporary models` and the existing sections.
- [ ] **Step 4: Run the tests.** `uv run --no-sync pytest tests/compare tests/test_config_tunables.py tests/docs -q` → all pass. `uv run --no-sync ruff format --check . && uv run --no-sync ruff check .` → clean.
- [ ] **Step 5: Docs.** Runbook 5.23.7 step 7 names `qwen3-4b-base`, its GGUF pin and alias `qwen3-4b`, and the order (after step 8's lookup sample, before MedGemma 2 E4B and Qwen3.5-4B). Drift log: one entry for spec section 12 (owner 2026-12-29: 1:1 claim against base Qwen3-4B; Qwen3.5-4B a separate claim).
- [ ] **Step 6: Commit.** `git add` the explicit paths; message `feat(compare): base Qwen3-4B contestant and like-for-like report section`.
