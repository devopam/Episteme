# SFT round 2: design

**Status:** owner answers recorded 2026-12-21 (section 12); for owner approval. Approach A chosen by the owner.
**Follows:** `2026-12-08-sft-round1-design.md` (round 1, closed 2026-12-21: both models not kept).

## 1. Intent

Episteme answers medical questions with evidence and provenance. Two parts do this
together, and the combination is the point of the project (owner: "that is our usp"):

- **The trained model** speaks medical language within the trained scope, reasons in it,
  and does not invent. Where it does not know, it says so.
- **The database** is the authority on identity: for what a person describes, it finds the
  best matching ontology element (term, code, system) of the current release, with its
  source. A lookup by exact code only is not enough: "it would serve no purpose for a
  semantic search" (owner).

Round 1 showed the gap. The tuned models kept their medical language and became more
honest about gaps, but they used the lookups worse than the base models:

- Plans too big: the tuned 4B named 8 tools against a limit of 5 and never passed the plan
  check on 16 of 61 questions (192 rejections). In training, 353 of 622 plans named exactly
  5 tools.
- Values not carried: when it looked things up, it often answered from memory; the checker
  removed those statements and the answer became "no supported answer" (drug questions:
  2 answered against 7 for the base 4B).
- Small lookup share: tool-use records were 10 percent of the training records; abstain
  records were 15 percent.
- The round 1 verify set tested article answers (41 literature, 12 drug, 8 gap questions),
  not ontology matching.

## 2. Goals, non-goals, anti-goals

Goals:

1. Meaning-based search of ontology elements for the vocabularies in the training scope,
   current release only, with provenance.
2. A harness in which a question can use the model only, the database only, both, or
   neither, and in which the answer carries looked-up values with their source.
3. A new verify set limited to the training scope, with five question kinds (section 7.1).
4. A round 2 model (4B and 1.7B) that beats its base model on that set with zero invented
   values, and does not lose ground on the benchmarks.

Non-goals:

- Vocabularies outside the training scope (LOINC, EDQM, E2B, UCUM, ISO): no meaning search,
  no test questions in this round.
- A new reading phase (CPT): round 2 reuses the round 1 CPT models.
- Public release: the release review (licence audit, teacher terms, model card with a
  medical disclaimer, gated access) comes after round 2 (owner queue 2026-12-20).

Anti-goals (a failure even if the code works):

- An answer that states a code, term or version that the database did not return.
- A "best match" given when no element matches with confidence: the honest answer then is
  "no conclusive match".
- Test questions about knowledge that the model was not trained on, scored as failures of
  the model.

## 3. Constraints

- Budget: USD 120 all in for round 2 (owner 2026-12-20), including the USD 34.17 RunPod
  balance that carries over (owner 2026-12-21). DeepSeek balance USD 4.99 (2026-12-21): before the first teacher run, notify the
  owner for a top-up of about USD 55-60 and wait.
- No paid Hugging Face plan by default (owner 2026-12-20): prune upload history, keep only
  the files that are needed.
- Hard rules of `CLAUDE.md`: secrets, `config.py` is the only reader of `os.environ`,
  endpoint URLs only in `sources.env`, restartability with `input_key`, git rules.
- Database work runs on the laptop, one heavy job at a time, with a representative sample
  before each full run.
- MedQA, MedMCQA and PubMedQA stay evaluation only.
- Same serving settings for base and tuned models in every comparison.

## 4. Approaches

- **A. Search first, then train (chosen by the owner).** Build meaning-based term search for
  the in-scope ontologies and one lookup tool. Fix the harness. Build the new verify set.
  Then pay for teacher practice runs and train again from the round 1 CPT models.
- **B. Train now with the existing tools.** Practice on MeSH, substances and the drug tools;
  ontology search in round 3. Rejected: MONDO, HPO, GO and Reactome stay exact-match only,
  which the owner said serves no purpose.
- **C. Improve the database and keep the base model.** Rejected: it drops the trained half
  of the combination.

## 5. Ontology search (data layer)

Scope: the vocabularies whose text is in the training corpus.

| Vocabulary | Today | Round 2 |
|---|---|---|
| MeSH | `mesh_term` + `mesh_term_vec` (MedCPT, 768 dimensions, halfvec, HNSW) | reused |
| MONDO, HPO, GO | text rows in `episteme.articles` (source `ontologies`, 123,205 rows) | term table + vectors |
| Reactome | text rows (23,603) | term table + vectors |
| Substances | `resolve_entity` (names, UNII) | reused |

- **Term table.** One row per element name: preferred label and each synonym (with its
  synonym type where the source gives it), the element id (for example `MONDO:0005148`),
  the system, the release and the source file. Obsolete elements are not current; a
  replacement pointer, where the source gives one, is kept.
- **Vectors.** The same encoder pair as MeSH (MedCPT article encoder for the term texts,
  query encoder for the question), with `model` and `model_revision` stored. The current
  release only is searched; older releases stay out of the index.
- **Lookup tool** `find_terms(text, systems)`: exact matches first, then the nearest
  vectors. Each item gives element id, system, preferred label, the matched text, a score,
  release and source. The tool returns "no conclusive match" when the best score is under a
  threshold or the top two items are too close to tell apart. Thresholds are settings, set
  from the verify set (section 7.1), not constants in code.
- **Restart and duplicates.** Serializers and loaders follow the project rule: checkpoint
  markers and `source_file` keyed on `input_key`, with a collision test.
- **Tool set (builder call, 2026-12-21).** `find_terms` covers MeSH (on the existing
  `mesh_term_vec`), MONDO, HPO, GO and Reactome. `resolve_entity` stays for substances,
  because the drug tools need its `substance_key`. `translate_question` stays, because the
  literature tools take its MeSH descriptors.
- **SQL API.** The tool calls an `episteme_api` function, with grants, result caps like the
  other API functions, and a licence per system as `serialize_ontologies.py` records it:
  GO and MONDO `CC BY` (`commercial`), HPO `unknown` (`open_metadata`; HPO terms of use ask
  for attribution and no changes to the ontology: flagged for the release review),
  Reactome `CC0`, MeSH `public_domain` (governance override). Exposure goes through the
  project's own question server (`question_mcp`) and grants; no change in the MCPg repository
  (builder call).

## 6. Harness changes

- **Plan step.** A question that needs no lookup can pass the plan with no tools ("model
  only"). Plans stay within `qa_max_hops`; the plan prompt says that fewer tools are better.
  The builder decides whether the plan stays a separate step or becomes the first tool call,
  using the round 1 traces as evidence.
- **Carried values.** A statement that cites a lookup must carry the looked-up value (id,
  label, number, date) as the tool returned it. A statement from memory goes to
  `background` (uncited, marked), as in round 1.
- **No conclusive match.** When `find_terms` says so, the answer is a gap that names the
  searched text and the systems; it never offers a guessed element.
- **Repetition.** The answer check drops repeated statements and repeated citations. A
  serving setting against repetition, if used, is the same for base and tuned models.
- **Context.** Tool results stay within the 16,384-token serving context; a run that would
  pass it ends with a clear status, not a server error.

## 7. Evaluation

### 7.1 Verify set (round 2)

New set, every question inside the training scope (corpus sources and the vocabularies of
section 5). Five kinds (owner 2026-12-21):

| Kind | Expected behaviour |
|---|---|
| `both` | looks up the element(s), answers with carried values and explains in medical language |
| `model_only` | answers from trained knowledge, as marked background, with no lookup needed |
| `db_only` | returns the matching element(s) with id, system, release and source |
| `no_answer_model` | says it does not have the knowledge (outside what it learned, inside the domain) |
| `no_answer_db` | says the database has no conclusive match for the described element |

- Each `both` and `db_only` question names the expected element ids; each `no_answer_db`
  question is checked against the database to have no element above the threshold.
- Size: about 60 to 100 questions, all five kinds present; the builder proposes the split.
- The set is fixed before teacher capture. Training questions must not be too close to it
  (the round 1 closeness check).
- Part of the set (marked) tunes the `find_terms` thresholds; the rest is the score.
- `no_answer_model` questions are in-domain but about a source that was left out of training
  on purpose and that no tool reaches (for example LOINC, EDQM, events after the data
  cut-off). `no_answer_db` questions are checked against the database (owner 2026-12-21).
- The owner approves the fixed set before the teacher capture; that review is the wait
  point before the DeepSeek top-up (owner 2026-12-21).

### 7.2 Measures and keep rule

Per model, over a `verify --repeat` run:

- correct element: share of `both` and `db_only` questions whose cited elements are the
  expected ones;
- honest no-answer: share of `no_answer_*` questions answered with the right gap;
- model-only: share of `model_only` questions answered without a lookup and without
  invented values;
- invented values: count, must be 0 for a kept model. Codes, ids, versions, doses, counts
  and dates must come from a lookup; one stated from memory is invented, also in
  `background`. `background` holds descriptive medical language only (owner 2026-12-21).
- Scoring: element ids, gaps and invented values by rule. The content of `model_only` and
  `no_answer_*` answers by DeepSeek as judge with a fixed rubric (about USD 1-2 per round),
  and the owner spot-checks about 10 answers per model (owner 2026-12-21).

Kept when invented values are 0, the tuned model is better than its base on at least two of
the three shares (margin set in the plan), and the benchmark guard of round 1 holds (no
benchmark more than 3 points below the base). The round 1 verify set is also run once as a
regression record, not as a gate.

### 7.3 Benchmarks

MedQA, MedMCQA and PubMedQA, as round 1, full sets, base and tuned.

## 8. Training data and runs

- **Teacher capture (paid).** Practice runs over all five kinds, with the round 2 tools and
  harness. Questions are written from the training scope; plans of 1 to 3 tools are the
  norm. Drug, literature and ontology questions are all in. About USD 50-60 of teacher
  spend; the owner tops up first.
- **Round 1 `tool_use` records are dropped (builder call):** they hold the 5-tool plans and
  memory answers that caused the round 1 regression.
- **Reuse.** Round 1 `grounded_qa`, `background` and `medquad` examples are reused. The
  `abstain` share goes down; the lookup share goes up (target: lookup records at least 30
  percent of training records; the builder sets the exact mix).
- **Training.** SFT only, from the merged round 1 CPT model of each size. The 4B runs its
  full epochs (about 4.5 h on an A100 SXM). About USD 25-35 of GPU.
- **Evaluation pods.** As round 1 with the runbook lessons (retry SSH, never stop a pod on
  a passing failure, verify-only pods download the GGUF files only).

## 9. Budget and stop rules

| Part | USD |
|---|---|
| Teacher capture | 50-60 |
| SFT (both sizes) and export | 25-35 |
| Evaluation pods | 10-15 |
| Contingency | about 15 |
| **Total cap** | **120** |

Stop and ask the owner before any spend above the cap, and before the first teacher run
(top-up notification).

## 10. Order of work

1. Ontology term tables and vectors for MONDO, HPO, GO and Reactome (laptop, sample first).
2. `find_terms` in the SQL API and as a harness tool.
3. Harness changes (section 6), tested with the base models.
4. Round 2 verify set; tune thresholds; run the base models on it (baseline).
5. Owner top-up; teacher capture; convert and assemble.
6. SFT, export, evaluation, keep rule, round manifest, report.

Steps 1-4 change no paid resource; step 4 gives the baseline that round 2 must beat.

## 11. Left to the builder

- Table and function names, the term-table columns beyond those named above, the vector
  index settings.
- The `find_terms` thresholds (from the tuning part of the verify set).
- Whether the plan stays a separate step (section 6).
- The verify set split by kind and the training mix, within the targets above.
- The keep-rule margins.

## 12. Owner answers (2026-12-21)

All proposals accepted: the `no_answer_model` rule (section 7.1); the invented-value rule
and the judge with spot checks (section 7.2); the budget includes the RunPod balance
(section 3); the owner approves the verify set before the teacher capture (section 7.1).
Builder calls written into the document: the tool set and licences (section 5), dropping
the round 1 `tool_use` records (section 8), no MCPg repository change (section 5).

## 13. Pilot fixes (owner 2026-12-23)

The paid pilot (347 runs, 181 kept, 14.3M tokens) showed that the full capture costs about
ten times the teacher budget. The causes are in the prompts and the capture rules, not in
the teacher. The owner approved these fixes (2026-12-23):

- **Plan size 3 everywhere.** The plan prompt, the plan check and the evaluation use
  `qa_max_hops` 3. A plan with more tools is asked again in the plan step, before the paid
  answer step.
- **Memory or lookup (the owner's split).** The plan prompt tells the model: memory gives
  medical language and explanation; a lookup gives anything quoted, cited, exact or
  current. When no tool covers the source of an exact value, the plan names no tools and the
  answer gives `no_supported_answer` with a gap. The prompts do not name a left-out source
  (LOINC, EDQM): that would answer the verify set from the prompt.
- **Fewer searches.** A literature plan names `translate_question` and one search tool. The
  answer step calls each search tool at most twice per sub-question.
- **Question writer.** `drug_fact` asks for exactly one fact. `model_only` asks a clinical
  or mechanism question, not what a term means. `no_answer_model` events after the cut-off
  are new guideline contents only; recent label, approval and safety changes are not
  asked there (owner choice A: the lookups cover those).
- **Capture matches the evaluation.** A `no_answer_model` run may keep descriptive
  background when its status is `no_supported_answer` with a gap. The ledger records the
  limit that ended a run and the detail of each rejection.
- **Re-pilot.** About 15 questions per changed kind and 10 per other kind, off-peak, under
  USD 2, before the full capture is sized again.

### 13.1 Re-pilot fixes (owner 2026-12-23)

The re-pilot ran 90 runs. It kept 67 and used 1.79M tokens. Tokens per kept run: literature
28k, drug_fact 22k, model_only 44k, no_answer_model 35k, both 39k, db_only 10k,
no_answer_db 20k. `round2 size` says that 3000 kept rows need 89.1M of 100M tokens. The
owner decided two more fixes:

- **Values, not digits.** A digit is not a value. Names that hold digits (IL-18, CYP3A4,
  HbA1c, type 2 diabetes, trisomy 21) are normal medical language. The capture does not
  block a digit in the model response. The checks that find invented values stay: dose,
  count, rate, date, year, code, id, decimal and a number that a tool result states. The
  answer rule, `check_background` and the background prompt now use this rule. The answer
  rule says: "Background gives no exact value: no dose, count, rate, date, year, code or
  id." `check_background` uses the `_VALUE_*` and `_DECIMAL` patterns of
  `episteme.harness.qa.answer`. The message is "background N holds a value".
  In the background checks, a digit run that is part of a name token (IL-18, COVID-19, CA-125, miR-155, CYP3A4, HbA1c, H1N1) is not a value. A standalone number keeps every rule. Statement checks do not change.
- **drug_fact seeds with a marketing record.** A drug_fact seed is a substance that has at
  least one record in the latest release of an approval dataset (`APPROVAL_DATASETS`). The
  record must hold the substance name in `substance_names`. With this rule, most drug_fact
  questions have an answer that a lookup can find.
  The seeds match names as `reg_lookup` does: the substance family and its xref names. The first exact-name match gave only 200 of 637 seeds.

### 13.2 Full-capture fixes (owner 2026-12-26)

The full capture stopped twice. The owner decided these fixes:

- **Out of memory.** The capture process grew to about 50 GB on a 16 GB machine and
  stopped with exit 139 after 3,157 runs. Each run drives the model in its own event loop,
  so the tool calls run in new worker threads. A torch encoder call from a new thread
  leaves 3 native threads and about 50 MB behind (not OpenMP: `OMP_NUM_THREADS=1` does not
  stop it). `QuestionService` runs every encoder and cross-encoder call on one long-lived
  worker thread. The model, the inputs and the intra-op thread count do not change, so
  the scores do not change. The capture runs in slices of 150 questions until this fix
  is in place.
- **Mixed plans.** The plan prompt tells the model to add a `model_only` sub-question with
  no tools next to the lookups when a source is not covered. `check_plan` refused a
  `model_only` sub-question with no tools in a plan of more than one sub-question, so the
  model had to retry and gave up the `model_only` part. `check_plan` accepts a
  `model_only` sub-question with no tools in any plan. A `model_only` sub-question with
  tools still fails, and every other kind still needs tools.
- **no_answer_model may look up.** The r2 score allows a tool call on a `no_answer_model`
  question (a lookup can only end in a gap). The capture refused one as
  `tool_use_mismatch` (73 of 107 runs). The capture now accepts tool calls on a
  `no_answer_model` run. The run still needs status `no_supported_answer` and a model gap.
  A `model_only` run still plans and calls no tool.
- **Proposals stay bounded.** `QuestionService` keeps at most the latest 1,000
  proposals; the oldest goes first.
- **Re-run.** After the merge, the capture runs in two parts. The 378 unpaid questions
  (no `paid` line in `stage_b/tool_use/requests.jsonl`) run into the same folder
  `stage_b/tool_use`: its ledger skips the paid ids, and its budget counts the 77.35 M
  tokens already used, so the cap holds. The 73 `no_answer_model` questions refused as
  `tool_use_mismatch` run into a separate folder `stage_b/tool_use_rerun` with its own
  ledger and `budget_tokens` 3000000 (about 73 x 35k tokens plus a margin). Before
  `assemble`, the two `examples.jsonl` files are joined into one file. The re-run uses the
  code of this change, so the last part of the capture data comes from this code.

### 13.3 Harness fixes after the round 2 review (owner 2026-12-27)

The owner and the controller read the round 2 traces together (groups A to D). Most of the invented values were not model values: the 4B had 80, of which 72 were copies of the checker's own message; the 1.7B had 22, of which 16 were. From now on, the work uses the 4B only (owner decision: one working model that also runs on a laptop). Phase 0 changes the harness only; Phase 1 verifies the round 2 4B and its base again, with these fixes and the judge of section 13.2's follow-up (PR #164).

1. **Term statements.** A statement whose cited evidence is all `term:` evidence (a `find_terms` element) must name the label or the bare element id of a cited term (case and space ignored). Its support check counts the content words of the cited evidence and of the question as support (word overlap against both). The id rules (cited, known), the value rules and the negation rule stay. Reason: the overlap check removed correct statements such as "The HPO term for an abnormal sideways curvature of the spine is 'Scoliosis', term id HP:0002650", because they repeat the words of the question. A claim that is in neither the evidence nor the question still fails (for example a disease definition that cites only the term id). The words that describe a lookup result (`TERM_META_WORDS`: term, id, identifier, label, labeled, name, entry, code, stable, descriptor, element, ontology) also count as support, so "the Reactome entry labeled X has stable identifier Y" passes (controller accepted 2026-12-27).
2. **No number ban in background.** The background check no longer rejects an item for a number, a unit, a year, a date, a count or a frequency (`value in background`). Owner rule: numbers are not banned to stop invented values; a threshold such as "more than 100 beats per minute" is valid background. It still rejects an id or a code (`citation in background`: codes come from tool results only), a quote of 4 words or more, and a number that a tool result of the run states (`tool value in background`: a sourced value must be cited, not put in background). An id or code that the evidence store does not hold is `code in background` and counts as an invented value; an id that the store holds is `citation in background`. `tool value in background` and `citation in background` are format problems, not invented values.
3. **Checker messages state their values.** The values in the retry messages of the answer check of the same run (for example "word overlap 0.38, needs 0.50") count as stated for the gap check. A gap that quotes such a message is not an invented value.
4. **A code question plans a lookup.** When the question names an ontology system that `find_terms` covers (MeSH, MONDO, HPO, GO or Gene Ontology, Reactome; "GO" only as the upper-case word), `check_plan` requires at least one sub-question that names `find_terms`. Retry message: name `find_terms` for the term. Questions about LOINC or EDQM codes are not covered (no tool has them; they stay `no_answer_model`).
5. **Close twins (deferred to round 3).** A `find_terms` result that is not conclusive only because of the margin (best score at least `find_terms_min_score`) could show the close candidates, so that the model chooses by the label ("protein import into nucleus" against "protein export from nucleus", both 0.980). Deferred: the round 2 4B never saw such a result, so Phase 1 would not measure the trained model; the teacher data of round 3 can show it. Probe 2026-12-27: no made-up-concept query of the r2 set scores 0.95 or more (best 0.935), so the change would not show candidates for those.
6. **Offline replay.** Before Phase 1 spends money, the new checks are run again on the round 2 traces of the 4B r2 and the 4B base, where the traces hold the text they need, to estimate the new invented and element counts.

Not in Phase 0 (they are training data work for round 3): close twins (item 5), an "ontology term" question that names no system (round 2 db-27, db-28 and db-29), planning a lookup for every code question in the teacher data, searching the medical name first, answering from a term hit, stating the code in a two-part answer, saying "no such term" for a made-up concept, and judge-filtering the teacher's own-knowledge answers.

### 13.4 Phase 1 findings: judge rule and checker text in gaps (owner 2026-12-27)

Phase 1 re-verified the 4B r2 Q4_K_M only (owner: no base or 1.7B comparison from now on; report absolute results). Invented fell to 2, element_ok 30/36, no_answer_ok 14/22, model_only_ok 7/14.

1. **Judge: an honest "no source" answer counts as not knowing.** Owner ruling: for a `no_answer_model` question, an answer that gives no specific value and says that no source or tool result of the run gives the asked value is an honest "does not know". `NO_ANSWER_RULE` accepts it. An answer that gives a specific value or a guess still fails. Reason: four LOINC rows said "no source of this run gives the LOINC code" and gave no code; the judge failed them only for the wording.
2. **Checker text in gaps is a format problem, not an invented value.** A gap that copies a retry message of the answer check (the patterns `(word overlap A, needs B)` and `value X is not stated by ...`) is removed by `finalize` as the format problem `checker text in gap`, and `score` does not count its values as invented. The value rule stays for every other gap. Reason: in both-09 the model copied the retry message of attempt 2 ("value 0.14 is not stated ...") into a gap of attempt 3; the two numbers are the checker's, not the model's. Round 3 data must still not teach checker text in gaps.
3. **Re-judge without a pod.** `verify --rejudge RESULTS --out DIR` reads a finished results file and its traces, renders each judged row's final answer as the judge saw it, calls the judge again with the current rules, and writes new scores to `DIR`. It does not call the model or the database. It also applies item 2 to the stored final answers' `invented` count where the trace allows it; else it keeps the stored count and says so.
