# Bounded corpus materialize for SFT round 1 — design

Date: 2026-12-09. Status: draft for owner approval. Owner choice (2026-12-09): "Fix materializer".

## Why

Runbook 6.5 step 1 (`corpus materialize`) cannot run on the laptop. The materializer reads every `commercial` row (about 260 M rows: pubchem 125 M, openalex 93 M, chembl and clinvar about 29 M, apollo 8.8 M, pmc 0.9 M), keeps every kept row in memory, and runs MinHash over all of them. Round 1 needs only 150 to 200 M Qwen3 tokens, at least 70 percent `pmc`.

## Goal

Write a Stage A corpus of a fixed size, per source, in bounded memory, that `build_slice` reads without change.

Non-goals: a full-scale corpus; a new dedup method; changes to `build_slice`.

## Approaches

1. **Per-source sampled read, streamed write (chosen).** For each source with a weight, read a deterministic sample of its partition (`TABLESAMPLE SYSTEM (p) REPEATABLE (seed)`), sized from the word budget, through a server-side cursor; dedup and decontaminate row by row; write rolling part files. Reads only the pages it samples. Memory: the MinHash index of the kept rows (a few million rows at most) plus one part buffer.
2. Full ordered read with early stop (`ORDER BY content_hash` and stop at the budget). Deterministic and unbiased, but there is no index on `content_hash`: each large partition needs a full sort. Too slow on the USB disk.
3. Order by `id` and take the first N rows. Cheap, but biased to old or new rows.

## Design

- **Inputs:** the mix weights (`EPISTEME_SFT_MIX_WEIGHTS`), a target word count (`--target-words`), an overshoot factor in config (`EPISTEME_CORPUS_OVERSHOOT`, default 1.5) for the rows that dedup, decontamination and the slice drop.
- **Per source:** word budget = weight × target × overshoot. The sample percent comes from the partition's `reltuples` and its mean words per row, measured on a small pilot sample (`TABLESAMPLE SYSTEM (0.01)`). Rows: `subset = 'commercial'`, `extract_status = 'ok'`, body not null; `corpus_excluded_sources` still left out. The read stops when the budget is met.
- **Output:** the current layout, `pretrain/source=<s>/year=<y>/part-NNN.parquet`, with rolling parts at a row cap in config (`EPISTEME_CORPUS_PART_ROWS`). Same columns. `build_slice` is unchanged.
- **Dedup:** MinHash LSH across all sources of the run (as today), over the sampled rows only.
- **Decontamination:** 13-gram overlap with the real evaluation items: MedQA (4-option test), MedMCQA (dev), PubMedQA (PQA-L), read by the `episteme.train.mcq` loaders from operator-supplied local files (`--eval-file benchmark=path`). Without the three files the run stops. The mock list stays for tests only (`--mock-eval`).
- **Restartability:** each source is written into a temporary folder, then renamed, with a done marker that holds the config hash. A rerun skips a done source with the same hash and refuses a changed hash without `--force`.
- **Audit and manifest:** one `corpus_materialize` audit event per run; a manifest with the per-source budget, sample percent, rows read, kept, dropped for duplicate and for contamination, words kept, and the eval file hashes.
- **Defaults proposed for round 1** (owner can change): `pmc=0.70, europepmc_manuscript=0.08, openalex=0.08, bookshelf=0.04, europepmc_preprint=0.03, guidelines=0.02, uniprot=0.02, mesh=0.01, reactome=0.01, ontologies=0.01`. No pubchem, chembl or clinvar (templated records; little language value).

## Test and run

- Unit tests: budget arithmetic, rolling parts, restart and hash refusal, decontamination with fixture eval files. A pg test on `episteme_test` for the sampled read.
- Sample run first (`--target-words 2000000`), checked against the largest real unit (a long pmc article), then the real run. One heavy job at a time.

## Left to the builder

The exact pilot size, the part row cap default, the cursor batch size (all in config).
