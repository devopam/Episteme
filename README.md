# Episteme Medical LLM

Phase 0 of the Episteme Medical LLM: data gathering pipelines and model fine-tuning/evaluation loops for a generic, open medical LLM trained on stable foundational knowledge.

## Background

The Episteme Medical LLM adopts a bimodal data strategy.
Stable, foundational scientific literature and chemical/genomic databases are baked directly into the model's parametric weights (Phase 0).
Proprietary, customer-specific, or highly dynamic clinical guidelines and product labels are strictly reserved for Retrieval-Augmented Generation (RAG) at run-time (Phase 1).

This repository contains the complete pipeline for Stage 0, split into two parallel components:
1. **Data Sourcing & Curation**: Parallel downloading, natural language serialization of chemical/genomic structures, MinHash LSH deduplication, and test split decontamination.
2. **Model Fine-Tuning & Evaluation**: Continual Pre-training (CPT), Supervised Fine-Tuning (SFT) using LoRA, Direct Preference Optimization (DPO), and benchmark scoring (MedMCQA, PubMedQA).

## Install

First, set up a virtual environment and install the package in editable mode:

```bash
# Create virtual environment
python -m venv .venv

# Activate virtual environment (Windows PowerShell)
.venv\Scripts\Activate.ps1

# Upgrade pip
python -m pip install --upgrade pip

# Install in editable mode (core only: python-dotenv + tqdm; feature deps are in optional groups below)
pip install -e .
```

To install optional feature groups:
- Data pipeline: `pip install -e ".[data]"` — required by the data-acquisition scripts (e.g. `scripts/data/pmc/download_pmc.sh`), which import `requests`/etc.
- Model training: `pip install -e ".[model]"`
- Development & tests: `pip install -e ".[dev]"`

## Usage

### 1. Data Pipeline

The data pipeline is driven by per-source scripts under `scripts/data/`
and documented end-to-end (first-time and incremental) in
[`docs/10-data-sources-runbook.md`](docs/10-data-sources-runbook.md).
Corpus-level curation lives in `episteme.data.curate`
(`serialize_structured_sources`, `deduplicate_corpus`, `decontaminate_benchmarks`).
PostgreSQL setup (roles, schema, extensions) is `scripts/data/db/` —
run `install_extensions.sh` then `init_database.sh` against `.env`'s `PG*` vars.

Further data documentation:
- [`docs/10-data-sources-runbook.md`](docs/10-data-sources-runbook.md): operator runbook for every wired source.
- [`docs/11-gxp-data-integrity.md`](docs/11-gxp-data-integrity.md): the data-integrity (GxP) posture of the pipeline, as implemented.
- [`docs/12-source-inventory.md`](docs/12-source-inventory.md): live per-source inventory (class, stages, licence basis, cadence).
- [`docs/02-data-sources.md`](docs/02-data-sources.md): master catalog of candidate and wired sources.

### 2. Model Pipeline

The training scripts are in `episteme.train` (Unsloth, LoRA). They run on a GPU host (Colab for the rehearsal, RunPod for the real run) and never touch the database. Each run reads a JSON config from `train/configs/`, saves a checkpoint to a private Hugging Face Hub repository at least every 30 minutes, and writes a run manifest.

```bash
# On the GPU host, from the repository root
pip install -r src/episteme/train/requirements-r1.txt

# Stage A: continued pre-training on the corpus slice
PYTHONPATH=src python -m episteme.train cpt --config train/configs/r1-qwen3-4b-cpt.json

# Stage B: supervised fine-tuning (starts from the merged Stage A model)
PYTHONPATH=src python -m episteme.train sft --config train/configs/r1-qwen3-4b-sft.json

# Resume a stopped run from the Hub's last checkpoint
PYTHONPATH=src python -m episteme.train sft --config train/configs/r1-qwen3-4b-sft.json --resume
```

### 3. Running Automated Tests

Verify that all modules and integration dry-runs compile and pass correctly:

```bash
python -m pytest
```

## Documentation

Design and planning background lives in `docs/`:
[`01-strategy-summary`](docs/01-strategy-summary.md),
[`02-data-sources`](docs/02-data-sources.md),
[`03-acquisition-checklist`](docs/03-acquisition-checklist.md),
[`04-training-recipe`](docs/04-training-recipe.md),
[`05-pmc-commercial-oa`](docs/05-pmc-commercial-oa.md),
[`06-multilingual-corpora`](docs/06-multilingual-corpora.md),
[`07-knowledge-graph-lessons`](docs/07-knowledge-graph-lessons.md),
[`08-data-storage-principles`](docs/08-data-storage-principles.md),
[`09-extraction-contract`](docs/09-extraction-contract.md).

## Contributing

For coding conventions and style rules, please consult our `docs` and standard repository guidelines. Make sure to run the unit test suite before proposing a pull request.

## License

This project is licensed under the MIT License. See [LICENSE](LICENSE).
