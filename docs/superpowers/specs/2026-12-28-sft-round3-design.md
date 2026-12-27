# SFT round 3: design (owner 2026-12-27)

Status: approved by the owner (proposal `D:/episteme/sft_r3/ROUND3_PROPOSAL.md`, "Go ahead please", 2026-12-27). This spec covers step 1 (rules, no spend) and the keep rule. Steps 2 to 6 (data, pilot, training, evaluation, laptop efficiency) get their own sections before any spend.

## 1. Scope

- One model: Qwen3-4B, tuned from the round 2 init path, exported as Q4_K_M GGUF (owner: 4B only; it runs on laptops).
- No base or 1.7B comparison in the keep rule (owner 2026-12-27). Base MCQ scores stay as the forgetting guard.
- No E2E Networks for now (owner). RunPod top-up is decided after the round 3 data is sized.

## 2. Round 2 result that round 3 starts from

`episteme-qwen3-4b-r2` Q4_K_M, harness at c3835675 (PRs #165, #166), verify r2 set, judge on, both passes agree: invented 0, element_ok 30/36, no_answer_ok 18/22, model_only_ok 8/14, gaps_honest 91/91, mean 5.7 s per question on an A40. PubMedQA 25.9 (base 34.0). Remaining failures: wrong facts in Background (F1), a real term offered for a made-up concept (F2), missed elements (F3), PubMedQA forgetting (F4).

## 3. Keep rule for round 3 (absolute)

A round 3 model is kept only when all hold:

1. invented 0 on both passes;
2. element_ok at least 0.85;
3. no_answer_ok at least 0.85;
4. model_only_ok at least 0.70;
5. PubMedQA, MedQA and MedMCQA each no more than 3.0 points below the Qwen3-4B base scores of round 1.

## 4. Step 1: rules (no spend)

1. **No number ban in the teacher path (F5).** Owner rule: numbers are not banned to stop invented values. Three places change together, because round 3 trains on the new text:
   - `sft/checks.py check_background`: drop the value clause; keep the quote rule and the id rule; an id or code (including the code-context rule and the store split of `answer._background_problems`, as far as it applies without a store) is still rejected.
   - the `background` teacher prompt in `sft/examples.py`: allow general thresholds and well-known values; forbid codes, ids and quotes.
   - `run.ANSWER_INSTRUCTIONS` (the runtime prompt and the training system prompt via `sft/render.py`): Background may hold general medical values (for example a threshold); it gives no code or id, and no number that a tool result of the run states (such a number is cited, not put in Background). The no-tools rule keeps "no code, id or exact value that the question asks for".
2. **Teacher records with checker text (F6).** `sft/trajectories._reject_reason` rejects a run whose last answer holds checker text in a gap (`answer.has_checker_text`), reason `checker_text_in_gap`.
3. **Made-up concepts (F2).** A `no_answer_db` teacher run that does not end `no_supported_answer` is rejected, reason `no_answer_status` (as for `no_answer_model`).
4. **Close twins (F3, was spec round 2 13.3 item 5).** `QuestionService.find_terms`: when a vector result is not conclusive only because of the margin (best score at least `find_terms_min_score`), return the candidates of that system whose score is at least `find_terms_min_score` (at most `find_terms_keep`), `conclusive` false, and the note `close matches: "<text>" in <system of the candidates>; choose by the label or say that none fits`. Every other non-conclusive result keeps `no conclusive match`. The harness treats a `close matches:` note as a gap prefix, so every answer lists it, whatever its status. A `no_answer_db` row accepts a `close matches:` note in place of `no conclusive match` when the answer is no-supported and cites no `term:` evidence. The term-statement check (label or id named) applies as before.

## 5. Step 2: data, reusing round 2 records (owner 2026-12-27)

Owner: "re-use round 2 records as much feasible". A full re-capture would cost up to about USD 50 of the USD 52 DeepSeek balance. Round 3 therefore reuses the round 2 records (`D:/episteme/sft_r2/stage_b/` and `D:/episteme/sft_r2/round/`), filters them with the new rules, re-captures only what the new rules change, and adds new data for F1, F2 and F4. This replaces the "no round 2 record is reused" line of step 1 (drift log); the manifest records every reused record.

1. **Reuse with the new rules (no spend).** A `reuse` step reads the round 2 teacher records and:
   - drops a tool_use record whose last answer has checker text in a gap (`answer.has_checker_text`), and a `no_answer_db` record that does not end `no_supported_answer`;
   - drops a record whose messages hold a retry of a check that PR #165 removed or changed (the word-overlap message on a statement that cites only `term:` evidence, `value in background`, `tool value in background`): in those runs the teacher was pushed to drop correct term statements or strip numbers;
   - drops a record with a `partial: label/id` gap (143 records in round 2);
   - re-runs the round 3 term-statement rule (a statement that cites only `term:` evidence names the label or the id) on the kept statements when the tool messages hold the label, and drops a record that fails it;
   - counts per reason;
   - makes every round 3 record show the round 3 plan and answer system prompts (formatted with the record's own values): the stored system messages are replaced, unless the render step already formats the current text into the training file, in which case the step only checks that; the assistant turns are not changed;
   - writes the records, a list of dropped ids with reasons, and a reuse manifest with counts and `prompt_digest`.
2. **Close twins (local database, no spend).** A probe re-runs every `find_terms` call of the reused tool_use records against the current `find_terms` rule. A record where a call now returns `close matches` (the old run saw `no conclusive match`) goes on a re-capture list and is dropped from reuse. Only those questions are captured again. The probe deduplicates calls by (text, systems), runs a sample of a few hundred calls first, and runs as the only heavy database job. Before any paid capture, the controller reports the re-capture count and its cost to the owner.
3. **Judge filter (F1, paid, cap USD 5).** The judge (`judge.py`, own-knowledge rule) checks every `model_only` tool_use record and every `background` example. A record that fails is dropped. The step has a token budget and stops at the cap.
4. **No such term (F2, paid, cap USD 6).** New `no_answer_db` questions on made-up concepts (not in the verify sets), captured with the round 3 rules. The right answer is `no_supported_answer` with the lookup note.
5. **PubMedQA replay (F4, no teacher).** The evaluation file `D:/episteme/eval/pubmedqa_pqal.json` holds all 1,000 expert-labelled PQA-L items (552 yes, 338 no, 110 maybe), so no expert-labelled item is left for training. The replay uses the artificially labelled set (PQA-A): question, abstract context, yes or no, and the long answer. It has no "maybe" class and its labels come from a heuristic; the round 2 4B drifted toward "maybe", so yes/no replay works against that drift. PMIDs of the evaluation file are excluded and checked. The source is added to `docs/02-data-sources.md` with its licence before any download; one download only.
6. **Assembly.** The round 3 set is the reused records, the re-captured close-twin records, the F2 records and the replay examples, with the round 2 mix limits unless the plan states new ones. The round manifest records the counts per origin (reused, dropped by reason, re-captured, new) and `prompt_digest`.
