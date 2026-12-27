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
