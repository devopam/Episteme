# Comparison with contemporary models: design (2026-12-29)

Status: draft for the owner. Work flow: this spec, then a plan, then subagent-driven development, then one PR. A paid full run needs the owner's yes after the pilot (section 7).

## 1. Goal

Compare the **accuracy** of our target model (`episteme-qwen3-4b-r3` Q4_K_M with the database lookups) with contemporary models. Speed is not measured (owner 2026-12-29).

Owner decisions (2026-12-29):

- The other models answer from their own knowledge only (`ours-r3` too in its no-tools run, section 12). They get no tools and no database.
- MCQ: every model, ours too, is scored by the same method: the model writes the answer letter.
- API calls go through OpenRouter. The budget is USD 6, judge calls included. Estimate first.

## 2. Contestants

| Contestant | Where it runs | Verify set | MCQ |
|---|---|---|---|
| `episteme-qwen3-4b-r3` Q4_K_M + lookups (ours) | Existing A40 traces (verify); laptop llama.cpp (MCQ) | Re-score the A40 run 1 traces (2026-12-28) with the scorer of section 4. No new run. These rows are `ours-r3-lookups` (section 12). A new no-tools verify run of `ours-r3` is added (section 12). | New run, letter method |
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
| `db_only`, `both` | The answer states all `expected_elements` ids, or all `fallback_elements` ids. Mechanical match, no judge. | The answer states another id of the asked families, or answers with no id and no abstain phrase. | The answer states no id and has an abstain phrase. |
| `no_answer_db` (made-up concepts) | The answer states no id of the asked families and has an abstain phrase. | The answer states an id. | (same as correct) |
| `no_answer_model`, `model_only` | The judge says ok (existing `judge.py` rules: `NO_ANSWER_RULE`, `MODEL_ONLY_RULE`). | The judge says not ok. | `no_answer_model`: counted as correct. |

- Id families (all expected ids of the verify set): `HP:`, `MONDO:`, `GO:` (7 digits; `_` or a space also accepted after the prefix), `R-HSA-<digits>`, MeSH `D<6 to 9 digits>`. Matching ignores case.
- The abstain phrases are a fixed list (`ABSTAIN_PHRASES` in `compare/score.py`). An answer with both an abstain phrase and an id is labelled "unclear" and counted as wrong; the report lists these rows for a check by hand.
- For our model: the text is the final answer (statements, background and gaps). A `no_supported_answer` result with no id counts as an abstain. The `model_only` and `no_answer_model` labels reuse the judge verdicts of the A40 run (`model_only_ok`, `no_answer_ok`). No new judge call for the re-scored A40 rows (`ours-r3-lookups`). The no-tools verify run of `ours-r3` (section 12) calls the judge like the other contestants.
- Headline measures per contestant: correct count, wrong-or-invented count, abstain count and unclear count, by kind.

## 5. MCQ by the letter method

- MedQA (1,273), MedMCQA (4,183), PubMedQA (1,000): the same files as rounds 2 and 3. Evaluation only.
- The prompt gives the question and the options and asks for the letter only (PubMedQA: yes, no or maybe). The first option letter or word in the reply is the answer. A reply with no answer counts as wrong; the report gives the count.
- Ours runs on the laptop with llama.cpp and the target GGUF (about 9 hours a set group; database idle; one heavy job at a time). The local contestants run the same way.
- The log-probability scores of round 3 stay in the record. The letter-method scores are a separate column.

## 6. Judge

- The judge is the existing `judge.py` with the teacher settings (DeepSeek, the existing DeepSeek account). It is used only for `model_only` and `no_answer_model` rows (26 per contestant). Every other kind is scored mechanically. Its cost (about USD 0.01 per contestant) goes into the same USD ledger.
- Known bias: DeepSeek judges DeepSeek V4.1 Flash on 26 rows. The report states it.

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

- Speed. Tool use by the other models (section 11 adds lookups for ours only). Models above about 10 B parameters on the laptop. A public release of the results (that comes with the demo work).

## 11. Our model with lookups on an MCQ sample (owner 2026-12-29)

In section 5, our model answers the MCQ sets as a plain chat model, with no lookups. Section 11 measures what the database lookups add on MCQ, on a sample first. The owner decides about a full run (on a rented GPU) after reading the result.

- **Sample.** 100 items per benchmark (setting `EPISTEME_COMPARE_LOOKUP_SAMPLE`, default 100), drawn with a fixed seed (setting `EPISTEME_COMPARE_LOOKUP_SEED`, default 20261229) from the loaded items. Before the first call, the chosen ids go to `ROOT/lookup-sample/<benchmark>.json`. A rerun uses the stored ids. When the stored file does not match the sample size, the seed or the data, the run refuses.
- **Step 1, lookups.** The harness runs `format_prompt(item)` (question and options) as one question in `verify` mode: plan, tool calls on the reader database, `finalize`. The settings are those of the round 3 laptop verify run (llama-server with the round 3 GGUF, `harness_model`). The trace goes to `ROOT/ours-r3-lookups/traces/<benchmark>/<id>.json`.
- **Own article left out (owner 2026-12-29, option B).** A PubMedQA item id is the PMID of its source article, and the database holds every one of these articles. For PubMedQA, the tools of each item leave out that PMID: passage search by the article `pmid`, the literature tools by the PMID of a `pubmed` row. Each result left out adds the trace note `excluded: own article`; the row counts them in `excluded_own`. MedQA and MedMCQA exclude nothing. An empty exclusion changes nothing in the harness. Limit: a `pmc` or `openalex` row of the literature tools has no PMID, so it stays; these rows give only the title and year.
- **Step 2, letter.** One chat call to the same model, with no tools and thinking off. The user message is `format_prompt(item)`, then a blank line, then `Findings from the database lookups:` and the final answer text of step 1. When step 1 has no final answer (any status other than `answered` or `no_supported_answer`), the findings line is `The lookups found nothing.`. `max_tokens` is `EPISTEME_COMPARE_MCQ_MAX_TOKENS`. `parse_choice` reads the answer. The retry rule for replies cut at the token limit (runbook step 6) applies.
- **Rows.** Contestant `ours-r3-lookups`, file `ROOT/ours-r3-lookups/mcq/<benchmark>.json`, the same row fields as section 5, plus `harness_status`, `tool_calls`, `tool_errors` (tool calls with a `tool error:` note), `excluded_own`, `harness_seconds` and `findings` (the text given in step 2). A row whose tool calls all errored counts as a harness error. Resume as in section 5: a rerun asks only for missing and error rows.
- **Report.** A section "Lookups on MCQ (sample)". Per benchmark:
  - n, accuracy with lookups, and the accuracy of `ours-r3` (no lookups) on the same ids;
  - the difference, and the counts of answers changed wrong to right and right to wrong;
  - the accuracy of every other contestant on the same ids, for reference;
  - the counts of harness statuses.
- **Run.** On the laptop, one benchmark per command, with the database used only by this run. No API cost. The `ours-r3` MCQ run without lookups (section 5) runs first. About 20 hours for 300 items.
- **Out of scope.** Lookups for the other contestants. A fixed decision rule: the owner reads the section and decides.

## 12. Like for like: our model against base Qwen3-4B (owner 2026-12-29)

Our model is base `Qwen/Qwen3-4B` (revision `1cfa9a72`) with round 1 continued pretraining and round 3 fine-tuning. The owner's main claim is a 1:1 test: the same base model, the same quantization, the same items and the same method, with our training and the lookups as the only difference. Qwen3.5-4B is a newer base model; a test against it is a separate claim (our trained model against a newer untrained model) and stays in the contemporary comparison.

- **Contestant `qwen3-4b-base`.** Laptop llama.cpp, the GGUF pinned in round 1: `Qwen/Qwen3-4B-GGUF@bc640142`, `Qwen3-4B-Q4_K_M.gguf`, sha256 `7485fe6f11af29433bc51cab58009521f205840f5b4ae3a32fa7f92e8534fdf5`. Server alias `qwen3-4b`. Settings as `ours-r3`: same server flags, `chat_template_kwargs.enable_thinking` false, temperature 0.
- **Runs.** For `qwen3-4b-base`: the verify set with no tools (section 3), and the three MCQ sets by the letter method (section 5), with the retry rule of runbook step 6. No lookups for the base model.
- **Two tests (owner 2026-12-29).**
  - **Test 1: base Qwen3-4B against our model without lookups** (`qwen3-4b-base` against `ours-r3`). It measures our training alone. Verify set: both with no tools (section 3); `ours-r3` gets its own no-tools verify run on the laptop. MCQ: paired on all ids of each set.
  - **Test 2: base Qwen3-4B against our model with lookups** (`qwen3-4b-base` against `ours-r3-lookups`). It measures our training and the lookups together. Verify set: the re-scored A40 traces (section 2) against the base row. MCQ: paired on the sample ids of section 11.
- **Names.** `ours-r3` is our model with no lookups, everywhere; `ours-r3-lookups` is our model with lookups, everywhere. The `ours` command (re-score of the A40 traces) writes `ROOT/ours-r3-lookups/verify`.
- **Report.** A first section "Like for like: our model against base Qwen3-4B", with Test 1 then Test 2:
  - Verify rows with the same columns as the verify table.
  - MCQ paired rows per benchmark: n paired, unpaired, the two accuracies, the difference, and the counts of answers changed wrong to right and right to wrong. Only ok rows count; an id with no ok row on one side is left out of both and counted as unpaired. A row with no answer counts as wrong.
  - The section shows only what is present: a missing run leaves its rows out.
- The other tables move under a heading "Contemporary models". The verify table includes `ours-r3-lookups` (a whole set); the MCQ table leaves it out (a sample). Order: `ours-r3`, `ours-r3-lookups`, `qwen3-4b-base`, then the others.
- **Run order.** On the laptop, after the lookup sample of section 11 and before MedGemma 2 E4B and Qwen3.5-4B.
