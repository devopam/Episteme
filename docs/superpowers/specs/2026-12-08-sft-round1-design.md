# SFT round 1 (proof round): design

**Date:** 2026-12-08. **Status:** owner choices recorded; draft for owner review of the whole document.
**Builds on:** `2026-11-09-sft-and-reference-lookup-design.md` (sections 8 to 10: licence gate, two-stage training, teacher, evaluation) and the question-answering harness (`2026-12-02-qa-harness-design.md`, prototype baseline of 2026-12-08).

## 1. Intent

The data layer, passage search, label history and the question-answering harness are on `main`. The next step is the first fine-tuned model. This round is a **proof round**: train small, measure against the base model with the same tools, then decide on more money.

What the owner wants the model to do (owner, 2026-12-08):

1. **Speak medical language.**
2. **Quote and reference sources when asked.** It uses both its memory and the lookups.
3. **Answer in context for the consumer**, because it was trained on a solid set of questions.

How goal 2 works (Claude's proposal, accepted by the owner): a 1 to 4B model cannot quote its training text word for word, or name the article, from memory. Sources that look right would break the rule that nothing is invented. So the split is:

- **Memory:** language, general medical knowledge, explanations, and reasoning across the lookup results. A statement from memory is marked as background. It has no quote and no citation, and its confidence is lower.
- **Lookup:** everything quoted, cited or exact (values, codes, counts, label text, approval status). The harness checks verify these, as they do today.

Training teaches both skills, and when to use which.

**Where background appears (owner, 2026-12-08, option 1):** the harness answer gets a separate `background` part. Cited statements come first, then a part labelled "Background (not sourced; model knowledge)", then gaps.

```
Answer
  • Metformin carries a boxed warning for lactic acidosis. [dailymed:…]
Background (not sourced; model knowledge)
  • Lactic acidosis risk rises with renal impairment; dosing follows eGFR.
Gaps
  • No lot/batch data for these reports.
```

Harness change (in this round's PR):

- `Answer` gains `background: list[str]`, default empty.
- Cited statements keep every current check.
- Each background item is checked for:
  - no citation ids;
  - no quoted source text;
  - no exact value of the lookup classes (codes, counts, approval status, label text).

  An item that fails is removed and counted (`background_removed`).
- `invented` and `facts_carried` read only the cited statements. A fact appearing only in background does not count as carried.
- The trace and `sheet.md` show the background part.
- Because the schema changes, the base models are measured again on the new schema (section 7.1). The laptop baseline of 2026-12-08 is kept for reference only.

## 2. Goals, non-goals, anti-goals

**Goals**
- A Qwen3-4B and a Qwen3-1.7B model, each continued-pre-trained and instruction-tuned, exported as GGUF (Q4_K_M and Q5_K_M).
- A measured comparison of base and tuned models on the same harness and tools, plus the evaluation-only benchmarks.
- Scripts that are rehearsed on a free Colab T4 before any paid GPU hour.
- Every slice, batch, training run and evaluation recorded in a manifest, so the round can be repeated.

**Non-goals**
- PBRER drafting and rule-check examples. PBRER comes later (owner, 2026-12-02).
- Preference training (DPO) and multi-GPU training.
- Publishing a model. The repositories stay private until a model passes the release gate (section 9), and publishing then is a separate owner decision.
- Rerunning the stage-close gate of the harness on the laptop.

**Anti-goals** (a failure even if it works technically)
- A model that cites or quotes from memory, or invents an exact value.
- Training data with an unclear licence inside the shipped weights.
- Spending more than USD 100 in this round.
- A secret (Hugging Face token, RunPod key, teacher key) in the repository, a notebook, a log or a manifest.

## 3. Constraints

- **Budget:** USD 100 all in (owner): GPU rental plus teacher API. Section 8 gives the split and the stop rules.
- **Licences:**
  - Training data is only class "use freely" (`subset = commercial`, sources outside `corpus_excluded_sources`), plus MedQuAD under CC BY 4.0 with attribution.
  - DailyMed, EPAR and PubMed abstracts stay out of training (decided 2026-11-09).
  - MedQA, MedMCQA and PubMedQA are **evaluation only** (owner, 2026-12-08). Their questions or abstracts belong to rights holders who granted nothing.
- **The database stays on the laptop.** Only public data leaves it: slices, examples and tool results.
- **Local machine:** 4 cores, 16 GB RAM, a USB HDD for the data; one heavy job at a time. Training never runs here.
- **Secrets:** read only through `config.py` locally. On Colab, use the notebook secret store. On RunPod, use the pod environment. Never in files.
- **Repository rules:** SDD, explicit `git add`, and CI on every PR (`pytest -m "not pg"`).

## 4. Approaches

| | What | Cost (estimate) | Trade-off |
|---|---|---|---|
| A | Instruction tuning only, Qwen3-4B, LoRA, about 15,000 examples | USD 40–60 | Cheapest, but goal 1 rests on what Qwen3 already knows, so it says little about our corpus |
| **B** | **Small continued pre-training (about 150–200 M tokens), then instruction tuning, Qwen3-4B** | **USD 70–90** | Tests all three goals in one round; same size as the harness baseline |
| C | B on two sizes | about USD 100+ | What the 2026-11-09 design wanted (size chosen from measurement); no slack |

**Chosen (owner, 2026-12-08):** B on Qwen3-4B, plus Qwen3-1.7B. To stay under the cap, the 1.7B model gets the same data, and the stop rules of section 8 apply. Qwen3.5 is not used: Qwen3 is sufficient, and its Apache 2.0 licence is confirmed (owner).

**Starting checkpoint (Claude's call):** the post-trained `Qwen3-4B` and `Qwen3-1.7B`, the same kind of model as the harness baseline, not the `-Base` checkpoints. A `-Base` model cannot run the harness, and 15,000 examples would have to rebuild chat, tool calling and no-thinking mode. "Base model" in this document means these post-trained checkpoints without our training. Risk: continued pre-training on raw text can damage chat and tool-call format. Guard: Stage A mixes in 5 percent chat-format examples from the Stage B train split, and the evaluation (section 7) shows any damage.

## 5. Tooling decisions

| Area | Decision | Who |
|---|---|---|
| Training library | **Unsloth**, pinned to exact versions (with `transformers`, `trl`, `peft`, `torch`). The rehearsal and the real run pin the same versions. | Owner, Claude agreed |
| Rehearsal | **Google Colab free tier (T4)**. It runs every script end to end on tiny slices with Qwen3-0.6B: data loading, chat template, checkpoint and resume, GGUF export, scoring. | Owner |
| Precision | T4 has no bf16: the rehearsal uses fp16, the real run bf16. One config switch, tested both ways. | Claude |
| GPU rental | **RunPod** for round 1 (more consistent hosts). vast.ai stays an option for later rounds. | Owner chose the pair; Claude's pick for round 1 |
| Storage | **Hugging Face Hub, private repositories.** One dataset repository (slice, examples, manifests) and one model repository per size (checkpoints, adapters, GGUF). | Owner |
| Old scripts | `src/episteme/model/*.py` (plain Transformers/TRL, MedMCQA-bound, written before the design) are replaced, not adapted. They are removed in the same PR that adds the new scripts. | Claude |

The training scripts are Python modules in the repository under `src/episteme/train/`, with a thin notebook wrapper for Colab. They run the same on Colab and RunPod. They do not need the database.

## 6. Data

### 6.1 Stage A: continued pre-training slice

- **Source:** the materialised corpus (`corpus materialize`, runbook 6.1) on `episteme`, read by `build_slice` (`src/episteme/sft/slice.py`). It is a heavy local job: run it on its own.
- **Size:** about 150–200 M Qwen tokens per model (the 1.7B model may use the same slice). `build_slice` counts whitespace tokens, so the builder sets its target from a measured ratio of tokens to words.
- **Mix (Claude's call; set in `EPISTEME_SFT_MIX_WEIGHTS`):**
  - at least 70 percent PMC OA commercial full text (about 930,000 articles available; all PMC rows on `episteme` are `commercial`);
  - the rest from other `commercial` sources, ICH guidelines included where loaded.

  Proportional weights are not used: PubChem and OpenAlex rows would dominate by count and add little medical prose.
- **Mixing back general text:** none in round 1. LoRA on a small token count keeps general ability. The evaluation-only benchmarks (section 7.2) detect a loss. 5 percent chat-format examples are mixed in to protect the chat and tool-call format (section 4).
- **Method:** LoRA with the embedding and output layers trainable (Unsloth's continued pre-training mode), 1 epoch. The builder sets the rank and learning rate from Unsloth's continued pre-training defaults; the manifest records them.

### 6.2 Stage B: instruction examples

Target: about 15,000 kept examples, split 90/5/5 into train, validation and a held-out test split. The split is by source row, so one source passage never appears in two splits.

| Kind | Share (about) | Built from | Teacher? |
|---|---|---|---|
| `medquad` | 3,000 | MedQuAD, the 9 collections that include answers (CC BY 4.0) | No: the question and answer are used as is, in the chat template |
| `grounded_qa` (exists) | 5,000 | passages from the Stage A slice | Yes |
| `background` (new) | 2,000 | general medical questions written by the teacher from slice passages. The answer has the harness `Answer` shape with an empty `statements` list and a filled `background` list. | Yes |
| `abstain` (exists) | 2,000 | reasons `MAH data required` and `unverified` | Yes |
| `tool_use` (new) | 800–1,000 | harness runs on the laptop with DeepSeek as the model: full trajectories (plan, tool calls, results, answer) that pass every harness check | Yes (as the agent) |

- **Questions for `tool_use`:** teacher-written in the style of the verification set, about other substances and topics. Any question too close to a verification-set question is removed (rule: shares the same substance and the same tool, or the same MeSH descriptor and the same question type). The verification set stays clean as the test.
- **Checks:** every kind passes the deterministic checks of `src/episteme/sft/checks.py`. `tool_use` passes the harness checks: no invented value, citations resolve, gaps honest. A `background` example must contain no citation, no quote marks around source text, and no exact value from the lookup classes (codes, counts, approval status). Rejections are counted by reason in the batch manifest.
- **Licence per row:** as in `13-graphrag-design.md` section 9. `tool_use` takes its licence from the provenance of its tool results (`LOOKUP_SOURCE_SUBSETS`). A trajectory whose tool results include a source not `commercial` is dropped.
- **Register (Claude's call):** the owner's personas are the medical researcher and the pharmacovigilance professional (2026-10-28). Teacher prompts write in that professional register. MedQuAD is patient-level, so its share is kept at about 3,000.
- **`tool_use` capture (Claude's call):** a capture mode of the harness records the raw message history of both agents (plan and answer). Both steps become training examples. A run that passed only after a retry is kept, with the failed turns removed: the example shows the final, correct output after the same tool results. Runs that end `limit` or `error` are dropped.
- **Format:** Qwen3 chat template, with thinking off (as in the harness). `grounded_qa`, `abstain`, `background` and `tool_use` are written in the harness output format. `abstain` maps to `status = no_supported_answer` with gaps; `grounded_qa` maps to cited statements. `medquad` stays plain chat: question in, prose answer out. This lets the model also work as a plain chat model. Tool calls use Qwen3's tool-call format, so the tuned model works with the PydanticAI harness unchanged.
- **MedQuAD download:** once, from the GitHub repository (a pinned commit), into `01_raw/medquad/`. It needs a row in `docs/02-data-sources.md` and the URL in `sources.env`.

## 7. Evaluation

### 7.1 Harness evaluation (the gate measures)

- The harness verification set (61 questions) runs against four models: base and tuned, at both sizes.
- **Topology (Claude's call):** the model is served on the RunPod pod with llama-server, using the GGUF, so it is the same server as the baseline. The harness runs on the laptop against `episteme`, and an SSH tunnel connects `EPISTEME_HARNESS_BASE_URL` to the pod. The database never leaves the laptop. Only prompts and tool results, which are public data, cross the tunnel.
- The settings are the baseline's, except two:
  - a larger context (`-c 16384`);
  - a request timeout fitted to GPU speed.

  The trace snapshot records both.
- Each model runs `verify --repeat`. The run is bound by the database (passage search up to 120 s), so the pod is stopped as soon as a run ends.

### 7.2 Evaluation-only benchmarks

- MedQA (USMLE 4-option test split), MedMCQA (dev split) and PubMedQA (PQA-L, 1,000 items) run on the pod against all four models. Accuracy only; no training on them, ever.
- The Stage B held-out split is scored on: format, citation present where required, exact-value match, abstain correctness.

### 7.3 Release decision (round 1)

Counting (Claude's call): each measure is the mean of the two runs of `verify --repeat`; `invented` is the sum of both runs. "Better" and "worse" need a margin: 3 questions (about 5 percent) for counts, 0.05 for `facts_carried_mean`. A smaller difference is "equal".

A tuned model is **kept** when, against its base model with the same tools:

1. it has zero invented values on the verification set;
2. it is better on at least two of `tools_terms`, `facts_carried_mean` and the number of `answered` questions, and worse on none;
3. it is no more than 3 accuracy points below its base on any evaluation-only benchmark (a guard against forgetting; Claude's call).

A kept model is a candidate for a later round, not a release. The round report lists all four models side by side, kept or not.

## 8. Budget and stop rules

| Item | Estimate | Cap |
|---|---|---|
| Teacher (DeepSeek), Stage B including `tool_use` | USD 20–30 | USD 35 (`EPISTEME_TEACHER_BUDGET_TOKENS` set to match) |
| Stage A, 4B | about 8–10 A100-hours, USD 15–20 | |
| Stage A, 1.7B | about 3–4 A100-hours, USD 6–8 | |
| Stage B, both sizes | about 2 A100-hours, USD 4 | |
| Evaluation on the pod | USD 8–12 | |
| Reserve | USD 20+ | |
| **Total** | **USD 60–75** | **USD 100** |

These are estimates from compute arithmetic at about USD 1.5–2 an hour for an A100. Real throughput is measured in the first hour of the first paid job.

Stop rules:

- Every paid job has a hard time limit.
- Checkpoints go to the Hub at least every 30 minutes, so a lost pod costs less than half an hour.
- After the first paid hour, the measured throughput gives a new estimate for the whole round. If it exceeds USD 100, the 1.7B run is cut first. If it still exceeds USD 100, the Stage A token count is cut.
- Spend is logged in the round manifest after each job.

The owner opens the RunPod account and adds credit (at most USD 65 for GPU), and creates the Hugging Face token (write access to private repositories). Claude does not create accounts or handle payment.

## 9. Outputs and traceability

- **Hub repositories (private):**
  - `episteme-sft-r1-data`: slice manifest, examples with lineage, manifests;
  - `episteme-qwen3-4b-r1` and `episteme-qwen3-1.7b-r1`: adapters, merged weights, GGUF.
- **Model card per model:**
  - base model and its Apache 2.0 licence;
  - slice and its licence classes;
  - MedQuAD attribution (CC BY 4.0);
  - the teacher (DeepSeek);
  - evaluation scores against the base model.
- **Manifests:** slice, each batch, each training run (versions pinned, hyperparameters, data hashes, GPU hours, cost) and each evaluation. Each manifest is written by `src/episteme/sft/manifest.py`, or a sibling that writes the same shape.
- **Round report:** `docs/` gets a short as-built section and a drift-log entry. Run artefacts stay in `D:/episteme/_runlogs/` and on the Hub.

## 10. Order of work

1. Code (SDD, PR): new example kinds and checks, MedQuAD source, `tool_use` trajectory capture, training and evaluation scripts, Colab wrapper. Tests without the database or a GPU.
2. Local: materialise the corpus, build the slice, generate Stage B (teacher spend starts here), capture trajectories.
3. Colab: rehearse every script on Qwen3-0.6B and tiny slices.
4. RunPod: Stage A, then Stage B, for 4B then 1.7B. Then evaluation through the tunnel.
5. Round report to the owner.

## 11. Open questions

| Question | Who |
|---|---|
| Final rank, learning rate and steps | Builder, from Unsloth defaults and the rehearsal |
| Tokens-to-words ratio for the slice target | Builder, measured |
| Whether PubMedQA's contexts are abstract text (affects nothing in round 1: evaluation only) | Builder, from the paper |

## 12. Left to the builder

- Module and function names inside `src/episteme/train/`.
- The notebook layout.
- The exact closeness rule for verification-set questions, within section 6.2.
- Batch sizes and gradient accumulation, within the memory of a T4 (rehearsal) and an A100 80 GB (real run).
