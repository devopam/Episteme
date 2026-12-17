# Bounded Corpus Materialize Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Materialise a fixed-size, per-source Stage A corpus in bounded memory, decontaminated against the real evaluation items, in the layout `build_slice` already reads.

**Architecture:** A new module `episteme.data.corpus_sample` plans a word budget per source from the mix weights, reads a deterministic `TABLESAMPLE SYSTEM … REPEATABLE` sample of each source through a psycopg server-side cursor, dedups and decontaminates row by row, and writes rolling Parquet parts per `(source, year)`. `corpus_materializer.main` gains flags that route to it; the old whole-corpus path stays for the existing tests.

**Tech Stack:** Python 3.13, psycopg 3, pyarrow, datasketch (MinHash LSH), PostgreSQL 19.

**Spec:** `docs/superpowers/specs/2026-12-09-corpus-stream-design.md`

## Global Constraints

- `src/episteme/config.py` is the only module that reads `os.environ`. New knobs: `EPISTEME_CORPUS_OVERSHOOT` (float, default 1.5), `EPISTEME_CORPUS_PART_ROWS` (int, default 50_000), `EPISTEME_CORPUS_PILOT_PERCENT` (float, default 0.05), `EPISTEME_CORPUS_CURSOR_ROWS` (int, default 1_000).
- Rows: `subset = 'commercial'`, `extract_status = 'ok'`, body text not null; sources in `corpus_excluded_sources` never read, even with a weight.
- Output layout and columns unchanged: `<out>/pretrain/source=<s>/year=<y>/part-NNN.parquet`, columns `text, source, year, id, pmid, doi, license, content_hash`, zstd.
- Decontamination: 13-gram overlap (`get_ngrams(normalize_text(text), 13)`) against MedQA (4-option test), MedMCQA (dev), PubMedQA (PQA-L, question + contexts). The real run needs all three `--eval-file` values; `--mock-eval` is for tests only.
- Restartable: per source, write to `<out>/pretrain/.tmp-source=<s>/`, then rename; done marker `<out>/pretrain/source=<s>/_DONE.json` with the config hash. Rerun skips a done source with the same hash; a different hash refuses without `--force`.
- One `corpus_materialize` audit event per run; a manifest via `episteme.sft.manifest.write_manifest`.
- Secrets: the DSN never appears in an exception, log or manifest.
- Memory: no list of all rows; at most one part buffer per open `(source, year)` plus the LSH index.

## Review Focus

- A source whose pilot sample finds no rows (rare source, or a name with no data): expect a clear error naming the source and the pilot percent knob, not a division by zero. Test in Task 1 (`sample_percent`) and Task 2.
- A sample that runs dry before the budget (sample percent too small): expect the source to finish with `shortfall_words` in the manifest, not a hang or a silent short corpus. Test in Task 2.
- An excluded source given a weight (`dailymed=0.1`): expect it skipped and named in the manifest. Test in Task 1.
- Kill mid-source, rerun: expect no partial parts under `source=<s>/` and the source redone. Test in Task 2.
- A PubMedQA context sentence inside a pmc article: expect that article dropped for contamination. Test in Task 2.

---

### Task 1: Budget plan and evaluation n-grams

**Files:**
- Create: `src/episteme/data/corpus_sample.py`
- Modify: `src/episteme/config.py` (four knobs above, with defaults as module constants)
- Test: `tests/data/test_corpus_sample.py`

**Interfaces:**
- Produces:
  - `SourceBudget` (frozen dataclass): `source: str, weight: float, words: int`.
  - `plan_budgets(weights: dict[str, float], target_words: int, *, overshoot: float, excluded: tuple[str, ...]) -> tuple[list[SourceBudget], list[str]]` — words = round(weight / sum(kept weights) × target × overshoot); returns `(budgets, skipped_excluded)`; zero weights dropped; no kept weight raises `ValueError`.
  - `sample_percent(budget_words: int, est_rows: int, mean_words: float, *, floor: float = 0.0001) -> float` — percent in (0, 100]; `est_rows <= 0` or `mean_words <= 0` raises `ValueError` naming the problem; result `min(100, max(floor, 100 × budget / (est_rows × mean_words) × 1.2))`.
  - `eval_ngrams(eval_files: dict[str, Path], *, cop_base: int = 0, n: int = 13) -> tuple[set, dict[str, str]]` — keys exactly `{"medqa", "medmcqa", "pubmedqa"}` (else `ValueError`); items via `episteme.train.mcq.load_items` (question + option texts); PubMedQA also adds every `CONTEXTS` string from the raw JSON; returns the n-gram set and `{benchmark: sha256 of file}`.

- [ ] **Step 1: Write the failing tests**

```python
def test_plan_budgets_normalises_and_skips_excluded():
    b, skipped = plan_budgets(
        {"pmc": 0.7, "openalex": 0.3, "dailymed": 0.1},
        1_000_000,
        overshoot=1.5,
        excluded=("dailymed",),
    )
    assert {x.source: x.words for x in b} == {"pmc": 1_050_000, "openalex": 450_000}
    assert skipped == ["dailymed"]


def test_sample_percent_bad_stats_name_the_problem():
    with pytest.raises(ValueError, match="est_rows"):
        sample_percent(1000, 0, 100.0)


def test_sample_percent_caps_at_100():
    assert sample_percent(10**12, 10, 10.0) == 100.0


def test_eval_ngrams_needs_all_three(tmp_path):
    with pytest.raises(ValueError):
        eval_ngrams({"medqa": tmp_path / "x.jsonl"})


def test_eval_ngrams_includes_pubmedqa_contexts(eval_fixture_files):
    grams, hashes = eval_ngrams(eval_fixture_files)
    ctx = "<a 13+ word sentence that appears only in the PubMedQA fixture CONTEXTS>"
    assert get_ngrams(normalize_text(ctx), 13) <= grams
    assert set(hashes) == {"medqa", "medmcqa", "pubmedqa"}
```

Fixtures: reuse `tests/train/data/` MCQ fixtures (2 items per format); add a 13+ word context sentence to the PubMedQA fixture if it has none.

- [ ] **Step 2: Run, expect FAIL** — `pytest tests/data/test_corpus_sample.py -v` → ImportError.
- [ ] **Step 3: Implement** the three functions and the config knobs.
- [ ] **Step 4: Run, expect PASS**; also `pytest tests/test_config*.py -q`.
- [ ] **Step 5: Commit** — `feat(corpus): per-source word budgets and evaluation n-grams`.

### Task 2: Sampled streaming writer

**Files:**
- Modify: `src/episteme/data/corpus_sample.py`
- Test: `tests/data/test_corpus_sample.py`, `tests/data/test_corpus_sample_pg.py` (`pg` marker)

**Interfaces:**
- Consumes: Task 1.
- Produces:
  - `PartWriter(out_dir: Path, part_rows: int)` with `add(row: tuple) -> None` and `close() -> list[Path]` — one buffer per `year`, flushes `part-NNN.parquet` (NNN from 000) at `part_rows`.
  - `materialize_sample(conn, *, out_root: Path, run_id: str, budgets: list[SourceBudget], eval_grams: set, eval_hashes: dict[str, str], settings, seed: int = 1, force: bool = False, dedup_threshold: float = 0.8) -> dict` — per source: done-marker check → pilot read with the same query at `pilot_percent` (the `episteme.articles` parent is partitioned; `WHERE a.source = …` prunes partitions, and the default partition holds several sources, so no per-partition statistics are used): `est_rows = pilot_rows / (pilot_percent / 100)`, `mean_words` from the pilot; zero pilot rows → `ValueError` naming the source and `EPISTEME_CORPUS_PILOT_PERCENT` → `sample_percent` → server-side cursor (`conn.cursor(name=…)`, `itersize = cursor_rows`) over `episteme.articles a TABLESAMPLE SYSTEM (%s) REPEATABLE (%s) JOIN episteme.article_body b ON b.article_id = a.id AND b.source = a.source WHERE a.source = %s AND …` → per row: MinHash LSH dedup, then contamination drop, then `PartWriter.add`; stop at the budget → close, rename tmp to final, write `_DONE.json` `{config_hash, rows_read, rows_kept, dropped_dup, dropped_contam, words_kept, shortfall_words, sample_percent}`. Returns the per-source dict; writes the run manifest and one audit event.
  - `config_hash` covers: budgets, seed, eval hashes, dedup threshold, part_rows, overshoot.

- [ ] **Step 1: Write the failing tests (no DB)**

```python
def test_part_writer_rolls_parts(tmp_path):
    w = PartWriter(tmp_path / "source=pmc", part_rows=2)
    for i in range(5):
        w.add(("t w x", "pmc", 2020, f"id{i}", None, None, "CC BY", f"h{i}"))
    paths = w.close()
    assert [p.name for p in paths] == ["part-000.parquet", "part-001.parquet", "part-002.parquet"]
    assert all(p.parent.name == "year=2020" for p in paths)
```

Plus, with an injected fake row iterator (make the DB read a small function `_iter_sample(conn, source, percent, seed, settings)` that tests monkeypatch):
- `test_contaminated_row_dropped` — a row containing a PubMedQA context sentence is counted in `dropped_contam` and not written.
- `test_duplicate_row_dropped` — two identical texts → one kept.
- `test_budget_stops_read` — iterator of 100 rows × 10 words, budget 50 words → `rows_kept == 5`.
- `test_shortfall_recorded` — iterator runs dry at 30 words of a 50 budget → `shortfall_words == 20`.
- `test_rerun_skips_done_and_refuses_changed_hash` — second call same args: source skipped; changed seed without `force` → `ValueError`.
- `test_crash_leaves_no_partial_parts` — iterator raises midway → no `source=pmc/` folder, only `.tmp-source=pmc/` removed or left for overwrite; rerun succeeds.

- [ ] **Step 2: Run, expect FAIL.**
- [ ] **Step 3: Implement.** No DSN in any message; catch psycopg errors only to re-raise without the DSN.
- [ ] **Step 4: Run, expect PASS.**
- [ ] **Step 5: pg test** `test_materialize_sample_reads_commercial_only` on `episteme_test` with the existing article fixtures: a non-commercial row of the same source never appears; output readable by `episteme.sft.slice.build_slice`. (Implementer writes it; the controller runs it.)
- [ ] **Step 6: Commit** — `feat(corpus): sampled, streamed, restartable corpus writer`.

### Task 3: CLI, runbook and drift log

**Files:**
- Modify: `src/episteme/data/corpus_materializer.py` (`main`)
- Modify: `docs/10-data-sources-runbook.md` (6.1 and 6.5 step 1–2), `docs/project-incubation-baseline.md` (drift entry), `.env.example` (new knobs, names only)
- Test: `tests/data/test_corpus_materializer.py`

**Interfaces:**
- Consumes: Tasks 1–2.
- Produces: `python -m episteme.data.corpus_materializer --sampled --target-words N --eval-file medqa=P --eval-file medmcqa=P --eval-file pubmedqa=P [--cop-base 0] [--seed 1] [--force] [--mock-eval] [--out-root …]`. `--sampled` without three eval files and without `--mock-eval` → exit 2 with a message. Weights from `settings.sft_mix_weights`; none set → exit 2. Prints the per-source table and the manifest path.

- [ ] **Step 1: Failing tests** — `test_sampled_requires_eval_files` (exit 2), `test_sampled_requires_weights` (exit 2), `test_sampled_routes_to_materialize_sample` (monkeypatched, asserts budgets from weights and target).
- [ ] **Step 2–4:** FAIL, implement, PASS.
- [ ] **Step 5: Docs.** Runbook 6.5 step 1 becomes: set `EPISTEME_SFT_MIX_WEIGHTS` (the approved mix: `pmc=0.70,europepmc_manuscript=0.08,openalex=0.08,bookshelf=0.04,europepmc_preprint=0.03,guidelines=0.02,uniprot=0.02,mesh=0.01,reactome=0.01,ontologies=0.01`), run a 2,000,000-word sample, check it, then the real run with `--target-words` from the token ratio; eval files at `D:/episteme/eval/` (`medmcqa` uses `--cop-base 0`). Step 2 builds the slice from that corpus. Drift log: why, what landed, the old whole-corpus path kept for tests only.
- [ ] **Step 6: Commit** — `feat(corpus): --sampled CLI; runbook and drift log`.
