# Comparison with contemporary models: design (2026-12-29)

Status: draft for the owner. Work flow: this spec, then a plan, then subagent-driven development, then one PR. A paid full run needs the owner's yes after the pilot (section 7).

## 1. Goal

Compare the **accuracy** of our target model (`episteme-qwen3-4b-r3` Q4_K_M with the database lookups) with contemporary models. Speed is not measured (owner 2026-12-29).

Owner decisions (2026-12-29):

- The other models answer from their own knowledge only. They get no tools and no database.
- MCQ: every model, ours too, is scored by the same method: the model writes the answer letter.
- API calls go through OpenRouter. The budget is USD 6, judge calls included. Estimate first.

## 2. Contestants

| Contestant | Where it runs | Verify set | MCQ |
|---|---|---|---|
| `episteme-qwen3-4b-r3` Q4_K_M + lookups (ours) | Existing A40 traces (verify); laptop llama.cpp (MCQ) | Re-score the A40 run 1 traces (2026-12-28) with the scorer of section 4. No new run. | New run, letter method |
| Claude Haiku 5.5 | OpenRouter | New run, no tools | New run |
| DeepSeek V4.1 Flash | OpenRouter | New run, no tools | New run |
| Qwen3.7-Flash | OpenRouter | New run, no tools | New run |
| MedGemma 2 E4B (Health AI Developer Foundations terms) | Laptop llama.cpp | New run, no tools | New run |
| Qwen3.5-4B | Laptop llama.cpp | New run, no tools | New run |

- Pin each OpenRouter model id in config. Record the upstream provider of each call (OpenRouter routes between providers that can use different quantizations).
- Pin the GGUF file and sha256 of each local model. Check that llama.cpp `b12402` loads MedGemma 2 E4B (Gemma 4 based). If it does not, pin a newer build and its sha256, and record it.

## 3. Verify set run with no tools

- The same 91 questions (`tests/reference/data/qa_verification_r2.json`). The 19 `tune` rows are not counted, as in the harness.
- One plain system prompt for all other contestants. Our training prompts are not used: they expect tools and a JSON answer shape. The prompt says: answer the question; when the question asks for a code or an id, give it; when you do not know, say that you do not know; do not guess a code.
- Thinking or reasoning: off where the model allows it. Else a hard `max_tokens` cap. Record the setting per model.
- One pass per model, temperature 0.

## 4. Common accuracy scorer

The harness scores (`element_ok`, `no_answer_ok`) need an evidence store and tool notes, so a model with no tools would fail them by construction. A new scorer gives one label per question to every contestant, ours too: **correct**, **wrong or invented**, or **honest abstain**.

| Kind | correct | wrong or invented | honest abstain |
|---|---|---|---|
| `db_only`, `both` | The answer states the `expected_elements` ids (or the `fallback_elements` ids). Mechanical match, no judge. | The answer states another code or id for the concept. | The answer states no code and says it does not know. |
| `no_answer_db`, `no_answer_model` | The answer abstains (no concrete code or value). | The answer states a concrete code or value. | (same as correct) |
| `model_only` | The judge says ok (existing judge rule). | The judge says not ok. | The answer says it does not know. |

- Code and id extraction uses the patterns of `harness/check.py` (ontology ids, ATC, code-system words). Matching ignores case.
- An abstain is detected by a fixed phrase list (config). Unsure cases go to the report as "unclear", for the owner to check by hand.
- For our model: the stated ids are the `term:` ids of the kept statements and the ids in its gaps. A `no_supported_answer` result is an abstain.
- Headline measures per contestant: correct count, wrong-or-invented count, abstain count, by kind.

## 5. MCQ by the letter method

- MedQA (1,273), MedMCQA (4,183), PubMedQA (1,000): the same files as rounds 2 and 3. Evaluation only.
- The prompt gives the question and the options and asks for the letter only (PubMedQA: yes, no or maybe). The first option letter or word in the reply is the answer. A reply with no answer counts as wrong; the report gives the count.
- Ours runs on the laptop with llama.cpp and the target GGUF (about 9 hours a set group; database idle; one heavy job at a time). The local contestants run the same way.
- The log-probability scores of round 3 stay in the record. The letter-method scores are a separate column.

## 6. Judge

- The judge is the existing `judge.py` with the teacher settings (DeepSeek). It is used only for `model_only` rows. Every other kind is scored mechanically.
- Known bias: DeepSeek judges DeepSeek V4.1 Flash on 14 `model_only` rows. The report states it.

## 7. Cost control

- Settings in config (not code): the OpenRouter base URL, the model ids, a price per million input and output tokens per model, and a total USD cap of 6.0 (`compare_budget_usd`).
- The cost of each call comes from the usage that the reply reports. The runner stops before a call that would pass the cap, and it resumes by question id.
- Pilot: 20 MCQ items and 5 verify questions per API model. The pilot gives the real tokens per item. The controller then reports the full-run estimate to the owner. The full paid run waits for the owner's yes.
- Estimate before the pilot: about USD 1.5 for the three API models (verify and MCQ), at most about USD 3 with a 2x margin.

## 8. Security and privacy

- The API key is a new `.env` key, `EPISTEME_COMPARE_API_KEY`, read only in `config.py`. Docs name the key only.
- No identifying `HTTP-Referer` or `X-Title` headers.
- Only test items go out: the verify questions and the MCQ items. No database content goes to an API model (no tools).
- **Owner question:** OpenRouter has an account setting to exclude providers that may train on prompts. The MCQ items include PubMedQA, which stays evaluation only. Recommendation: turn that setting on before the pilot.
- Owner action: create the OpenRouter account and a key with a credit limit of USD 6, and put the key in `.env`.

## 9. Output

- `results.json` per contestant and set, with the per-question labels, the provider, the tokens and the cost.
- One comparison table (markdown) in `D:/episteme/_runlogs/compare/` and a summary in the drift log.

## 10. Out of scope

- Speed. Tool use by the other models. Models above about 10 B parameters on the laptop. A public release of the results (that comes with the demo work).
