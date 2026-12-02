# Question-answering harness (item 4, programme project 6, first stage)

- **Status:** draft for owner review, 2026-12-02
- **Programme:** `docs/superpowers/specs/2026-10-28-end-consumer-programme-design.md` (section 5 "Harness at every step", section 7 project 6).
- **Spike:** `D:/episteme/_spike/pydanticai/` (throwaway; run `runs/20261202-095142`).

## 1. Intent and why

Owner (2026-12-02): "I would want it to start answering questions based on the accumulated knowledge base. PBRER etc comes way later in the roadmap and can be prioritised subsequently. We have the reference material, so now, once it is searchable suitably, we would move on to sft piece but after closing this stage tightly (i.e. verifying that the lookup information is coming through properly)."

So this stage builds a harness that answers a free-form question from the knowledge base through the tools, and a verification run that proves, question by question, that the lookup information reaches the answer intact. The stage closes when the verification run meets its targets (section 8). SFT (project 7) starts after that.

## 2. Goals, non-goals, anti-goals

**Goals**
1. Answer a free-form question (literature, drug facts, label changes) from the knowledge base, with every statement cited to a tool result.
2. Enforce the programme's harness steps: a checked plan, allowed tools only, limits on every step, result checks, a post-answer check, a trace of every step.
3. A fixed verification set and a scorer that measure: the right tools ran, their facts are in the answer with sources, nothing is invented, gaps are stated.
4. The model is a setting: the local prototype model now, the fine-tuned model later, with no code change.

**Non-goals (this stage)**
- PBRER or any document drafting (later; the existing `harness/pbrer.py` stays as is).
- Training data generation, SFT (project 7).
- A user interface, multi-user serving, response-time targets (owner: no response-time target; slower results are acceptable).
- Accepting real user questions that may hold personal data (needs the redaction gate of the programme spec section 4; see 6.6).

**Anti-goals (failure even if it "works")**
- An exact value (number, date, id, citation) that no tool returned.
- A statement without a citation, or with a citation that does not support it.
- A gap that a tool reported but the answer hides, or "no connection" where a limit cut the search.
- Open SQL or any write path reachable by the model.

## 3. Constraints

- **Prototype hardware:** this laptop: CPU only (i7-10510U, 4 cores), 16 GB RAM shared with PostgreSQL. A later machine gets more resources (owner). Nothing may hold a whole table in memory; every size is a setting.
- **Model (owner, option 2):** a local open-weight model until SFT maturity. Prototype: Qwen3-4B, GGUF Q4_K_M (Apache 2.0; file `D:/episteme/_installers/models/qwen3-4b-gguf/`, revision `bc640142c66e1fdd…`, sha256 `7485fe6f…`), served by llama.cpp `llama-server` b12402 (CPU build, `D:/episteme/_installers/llama.cpp/b12402`) on `127.0.0.1:8080` with its OpenAI-compatible API and `--jinja` tool calling. Nothing leaves the machine.
- **Orchestrator (owner):** PydanticAI (MIT), chosen for independence from loop upkeep (model adapters, retries, structured output, limits) after the spike showed working tool calls and traceable failures.
- **FOSS preference; `config.py` the only `os.environ` reader; endpoint URLs follow the project convention; one heavy job at a time.**
- **Speed:** the spike took 75-271 s per question on this CPU. Acceptable (owner).

## 4. Approaches considered

1. **Grow the existing loop** (`harness/loop.py`): full control, no new dependency; we own model adapters, retries and tracing.
2. **Adopt a FOSS agent framework — chosen (owner, 2026-12-02): PydanticAI.** It carries the plumbing (OpenAI-compatible model client, tool schemas from typed functions, retries, structured output, usage limits, OpenTelemetry). Our checks stay our code as tool wrappers and output validators. Risk: dependency churn; mitigated by pinning and a thin adapter (section 5).
3. **A generic MCP client host:** tools reused exactly as MCP; rejected for now because the per-step checks are hard to place and MCPg exposes open SQL.

Spike result (2026-12-02, Qwen3-4B on CPU, 5 acceptance questions): 5/5 called translate → search with valid arguments and the expected MeSH term; 3 good cited answers; failures traced to their step: the model passed 5 and 10 descriptors (AND search gave 1 and 0 articles); a spike-only citation-parsing bug caused a needless retry that ran past the model request timeout; the value check does not catch an unsupported generic sentence.

## 5. Design

### 5.1 Shape

New package `src/episteme/harness/qa/` (the PBRER harness is untouched):

| Module | Role |
|---|---|
| `model.py` | The only place that builds the PydanticAI model: OpenAI-compatible provider from settings (base URL, model name, request timeout). Thin, so a framework change touches one file. |
| `tools.py` | The allowed tools as typed functions over the existing code (5.2). Each records its call and result in the run's evidence store. |
| `plan.py` | The typed plan and its limit check (5.3). |
| `answer.py` | The typed answer and the post-answer checks (5.4). |
| `trace.py` | The trace of one question (5.5). |
| `run.py` | One question end to end; the command line `python -m episteme.harness.qa ask|verify`. |
| `score.py` | Scoring of the verification set (section 8). |

Dependency: `pydantic-ai-slim[openai]` pinned to an exact version at least two weeks old at the time of the plan (the spike used 2.69.0), added by the controller (`uv add`), with its licence in docs/02.

### 5.2 Tools (allowed set, read-only)

| Tool | Wraps | Guards |
|---|---|---|
| `translate_question(question)` | `QuestionService.translate_question` | terms capped (setting) |
| `search_passages(descriptor_uis, include_narrower=false)` | `QuestionService._search_passages_for` path (no person confirmation in this stage; Claude's call: the confirmation is a UI step, the harness logs the chosen terms instead) | at most `qa_max_descriptors` UIs (default 3; the spike over-selected); each UI must come from a `translate_question` result of this run; a result with fewer than `qa_min_articles` articles (default 1) returns a hint naming the descriptors to drop (the least specific first) |
| `literature_by_terms(descriptor_uis)` | `episteme_api.search_terms` (article records by confirmed descriptors) | same descriptor rules |
| `resolve_entity(text)` | `episteme_api.resolve_entity` | candidates capped (`harness_max_candidates`) |
| `approval_status`, `safety_actions`, `current_label`, `label_section_text`, `label_changes`, `trials`, `faers_counts`, `literature_by_substance` | the public `episteme_api.*` functions of the same names (`literature_by_substance` = `episteme_api.literature_by_mesh(substance_key, topic, …)`) | `substance_key` must come from a `resolve_entity` result of this run (`article_id` of `label_section_text` from a `current_label` result); ISO dates checked |

**Database path (Claude's call, builder check 5):** every tool calls the public `episteme_api.*` functions as `episteme_api_reader`, through one reader connection (`ReaderDB` with its lock), the consumer path of the programme. The PBRER harness's `reference.lookups` call `episteme_api_internal.*`, which the reader role cannot reach; the QA harness does not use them. A thin mapping turns each public envelope (rows, notes, provenance) into the tool's compact result. The public functions cap their rows; their `capped:` notes are gaps (6.2), and the frozen required facts are fetched through the same public functions so the cap is the same.

**Date periods (Claude's call, builder check 7):** a tool that needs a period takes it from the question when the question states one. When it does not, the period is all history up to the run date, and the harness adds the gap `period not given; used <from> to <to>`. Every drug-fact question of the verification set states its period, so its frozen facts and the run use the same period.

Every tool:
- returns a compact, size-capped JSON (setting `qa_tool_result_chars`), keeping the ids, values, provenance and every note; the full result goes to the evidence store and the trace, not to the model;
- has a per-call time limit (the existing reader timeouts apply; passage search keeps its 120 s);
- records `(tool, args, result digest, notes, ms)` in the evidence store;
- never exposes SQL; the DB role is the reader role (`ReaderDB` with its lock).

Run limits (PydanticAI `UsageLimits` plus our wall clock): model requests (`qa_max_requests`, default 12), tool calls (`harness_max_tool_calls`, existing, 24), wall clock per question (`qa_question_time_s`, default 1200), model request timeout (`harness_request_timeout_s`, existing). A limit reached ends the run with status `limit` and the partial evidence in the trace; no answer is invented.

### 5.3 Plan (typed, checked before it runs)

The first model step returns a `Plan`: up to `qa_max_subquestions` (default 4) sub-questions, each with a `kind` (`literature`, `drug_fact`, `label_change`, `trial`, `safety`) and the tools it needs. The plan check rejects (and asks the model to redo, PydanticAI output retry) a plan that names a tool outside the allowed set, exceeds the sub-question cap, or exceeds the hop cap (programme: at most 5). The checked plan is passed to the execution step as instructions. Claude's call: one agent with two typed steps (plan, then answer), not sub-agents; a small model handles one loop better than a hierarchy.

### 5.4 Answer and post-answer check

The final output is typed, not free text:

```
Answer:
  statements: [ {text, cites: [evidence id, ...]} ]   # every statement cites at least one
  gaps: [ text ]                                       # what the data could not show
  status: answered | no_supported_answer
```

Evidence ids are the ids the tools returned (`pmid:…`, `pmcid:…`, claim record keys of lookups). The post-answer check (PydanticAI output validator; failure gives the model a precise retry message, up to `qa_answer_retries`, default 2):

1. **Citations:** every statement cites at least one id, and every id is in this run's evidence store (ids parsed one by one; the spike's combined-citation bug is a test case).
2. **Exact values:** no number, date or id in a statement that its cited evidence does not state (the existing `check.py` scanner, applied per statement against its cited evidence, not the whole run).
3. **Support:** the content words of a statement (stop words removed, stemmed) overlap the text of its cited evidence by at least `qa_support_min_overlap` (default 0.5). Lexical, deterministic, no second model (Claude's call; an entailment model is a later option).
4. **Gaps:** every gap note of this run is in `gaps` (in substance; the check matches the note's key words). A gap note is a tool note that starts with one of the fixed prefixes in `GAP_PREFIXES`: `capped:`, `not run:`, `partial:`, `missing index:`, `history starts`, `history ends`, `changes after`, `one release only`, `US: no release`, `EU history starts`, `EU: no release`, `limit:`, `unknown descriptor:`, `no searchable terms:`, `not reranked:`, plus the harness's own notes (`period not given; …`, `a statement was removed: …`, a run limit). Notes that describe a method (for example the FAERS quarter rule, the label change rule, `terms used:`) are not gap notes. The same list is used by the check and the score (Claude's call, builder check 3).
5. **Confidence and provenance:** the harness, not the model, attaches to each statement the provenance (source dataset, release, record key) and the confidence basis of its cited evidence: a lookup claim carries its own `method` and `confidence_basis`; a passage carries `retrieved: BM25 + MedCPT re-rank` with its scores; a literature record carries `indexed: MeSH`. A statement whose cited evidence has neither is blocked (programme step 4) (Claude's call, builder check 4).

After the retries, statements that still fail are removed and listed in the trace; a removed statement adds the gap "a statement was removed: not supported by the sources". If nothing remains, status is `no_supported_answer`. The answer is rendered to text (statements with bracketed ids, then gaps) only after the check.

### 5.5 Trace

**Owner decision (2026-12-02):** JSON trace files now; the hash-chained audit trail (docs/11 agent-step event types, `record()` changes, pg tests) comes with the redaction gate, before any real user question. Recorded as a deferral in the drift log.

One JSON per question: settings snapshot (model name and revision, server build, limits), the plan, every model request (tokens, ms), every tool call (args, result digest, notes, ms), every check result and retry message, removed statements, the final answer and status. Written under `data_root/_harness/traces/<date>/`.

### 5.6 Personal data (programme spec section 4)

This stage handles only the verification set and developer questions. Claude's call until the redaction gate exists: `verify` stores full traces (the questions are ours); `ask` prints the trace to the console and stores only a keyed hash (HMAC, key from settings) of the question plus the tool and check records without question or answer text. Real user questions wait for the redaction gate (a later stage).

### 5.7 Model server

Started by the operator, not by the harness (runbook): `llama-server -m <gguf> --host 127.0.0.1 --port 8080 -c 8192 -t 4 --jinja`. The harness checks `/v1/models` at start and refuses with a clear message when the server is down or serves a different model name than the setting. New settings: `EPISTEME_HARNESS_MODEL` (default `qwen3-4b`). The existing `EPISTEME_HARNESS_BASE_URL` (default `http://127.0.0.1:8080/v1`) stays.

## 6. Verification set and stage close

### 6.1 The set (`tests/reference/data/qa_verification.json`)

- **Literature (41):** the passage acceptance questions with their expected MeSH descriptors.
- **Drug facts (about 15, built in the plan):** questions for a spread of substances that need `resolve_entity` plus one or two lookups (approval status, safety actions, label changes, trials, FAERS counts). Each lists the expected tools and the **required facts**, fetched from `episteme` by a builder script at a stated date and frozen in the file with that date (re-generated on purpose, never silently).
- **Gap questions (about 5):** questions whose honest answer is a gap (history before the first snapshot, a capped or not-run search, an unknown substance).

### 6.2 Scores (per question and overall; `score.py`)

| Score | Meaning |
|---|---|
| tools_ok | every expected tool ran with valid arguments |
| terms_ok | the expected descriptors (or substance) were used |
| facts_carried | drug-fact questions only: share of required facts present in the answer, each with a citation to the evidence that states it. The 41 literature items (short phrases, realistic inputs, kept as written) have no required facts; they are scored on tools_ok, terms_ok, citations, support and gaps (Claude's call, builder check 1) |
| invented | values or ids not in the evidence (must be 0) |
| unsupported_removed | statements removed by the support check |
| gaps_honest | every gap note of the evidence reflected in `gaps`, and every gap question answered as a gap |
| status, seconds | outcome and wall time |

### 6.3 Stage close (proposed targets; owner to confirm)

- invented = 0 on the whole set;
- gaps_honest on 100% of questions;
- tools_ok and terms_ok on at least 90%;
- facts_carried at least 0.8 on average over the drug-fact questions, and at least one required fact on every drug-fact question;
- no question ends in an error (status `limit` or `no_supported_answer` counts, an exception does not);
- the run is repeatable: a second run gives the same tools and terms on at least 90% (the model is sampled with temperature 0, seed fixed).

The runner writes `results.json` (with a `gate` dict like the passage acceptance) and `sheet.md` for the owner's spot check, saved after every question.

## 7. Claude's calls (to check)

1. Thin `model.py` adapter so a framework change touches one file.
2. Descriptor cap 3 per search and the "drop these descriptors" hint (spike finding).
3. Ids in tool arguments must come from earlier results of the same run (no invented keys).
4. Typed answer (statements with cites, gaps) instead of free text, so every check is per statement.
5. Lexical support check (overlap ≥ 0.5), no second model; the builder measures the threshold on short lookup claims and may lower it per evidence type (recorded in the drift log).
6. Failing statements are removed after the retries, with a gap note; never shipped.
7. One agent with a typed plan step, not sub-agents.
8. `ask` keeps no question text until the redaction gate exists.
9. Public `episteme_api.*` functions as the reader (not the internal lookups); tool set corrected to the existing functions (`literature_by_terms`, `literature_by_substance`, `label_section_text` added); a period defaults to all history with a gap note; a fixed gap-prefix list; harness-attached confidence and provenance.
10. The verification set extends the 41 acceptance questions with about 15 drug-fact and 5 gap questions; facts frozen with their date.
11. Stage-close targets in 6.3 (proposed).

## 8. Left to the builder

Prompt wording; the stemmer and stop-word list of the support check; the evidence id format of lookup claims (reuse the claim record keys); the exact JSON size caps; the drug-fact question list and its builder script; the trace file layout; test doubles (PydanticAI `FunctionModel`/`TestModel` for unit tests; pg tests on `episteme_test`; a live smoke test marked and skipped without the model server).
