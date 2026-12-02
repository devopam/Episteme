# Question-Answering Harness (first stage) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A harness that answers a free-form question from the knowledge base through read-only tools with cited, checked statements, plus a verification run that scores whether the lookup information reaches the answer.

**Architecture:** New package `src/episteme/harness/qa/` on PydanticAI. A local OpenAI-compatible model (llama.cpp `llama-server`, Qwen3-4B) first returns a typed plan (checked), then a typed answer (statements with evidence ids, gaps) that a deterministic output validator checks against the run's evidence store. Tools call the public `episteme_api.*` functions as `episteme_api_reader`; every step goes to a per-question JSON trace.

**Tech Stack:** Python 3.13, PydanticAI (`pydantic-ai-slim[openai]`), psycopg 3, PostgreSQL 19, pytest.

**Spec:** `docs/superpowers/specs/2026-12-02-qa-harness-design.md` (owner-approved 2026-12-02, incl. the section 6.3 targets).

## Global Constraints

- New code only under `src/episteme/harness/qa/`; `harness/pbrer.py`, `loop.py`, `check.py` are not changed (their helpers may be imported).
- `config.py` is the only `os.environ` reader. New settings (env key, default): `EPISTEME_HARNESS_MODEL` (`qwen3-4b`), `EPISTEME_QA_MAX_DESCRIPTORS` (3), `EPISTEME_QA_MIN_ARTICLES` (1), `EPISTEME_QA_TOOL_RESULT_CHARS` (6000), `EPISTEME_QA_MAX_REQUESTS` (12), `EPISTEME_QA_QUESTION_TIME_S` (1200), `EPISTEME_QA_MAX_SUBQUESTIONS` (4), `EPISTEME_QA_MAX_HOPS` (5), `EPISTEME_QA_ANSWER_RETRIES` (2), `EPISTEME_QA_SUPPORT_MIN_OVERLAP` (0.5), `EPISTEME_QA_TRACE_DIR` (default `<data_root>/_harness/traces`), `EPISTEME_QA_HMAC_KEY` (no default; `ask` refuses without it). Existing reused: `EPISTEME_HARNESS_BASE_URL`, `EPISTEME_HARNESS_MAX_TOOL_CALLS`, `EPISTEME_HARNESS_MAX_CANDIDATES`, `EPISTEME_HARNESS_REQUEST_TIMEOUT_S`.
- Dependency `pydantic-ai-slim[openai]==2.69.0` is added by the controller before Task 1 (`uv add`); subagents never run `uv add`/`uv sync`. Licence row (MIT) in `docs/02-data-sources.md` model/tooling table.
- Tools are read-only and call only `episteme_api.*` (public) functions as the reader role through one connection with a lock; no SQL text from the model; no write path.
- Gap notes = tool notes starting with a `GAP_PREFIXES` entry (spec 5.4 item 4, exact list) plus the harness's own notes; method notes are not gaps. One constant used by checks and scorer.
- Typed answer: `statements: [{text, cites: [evidence id]}]`, `gaps: [str]`, `status: answered | no_supported_answer`. Statements failing after `qa_answer_retries` are removed with the gap `a statement was removed: not supported by the sources`.
- Period default when a question gives none: all history up to the run date; gap `period not given; used <from> to <to>` (from = 1900-01-01).
- `ask` stores no question or answer text: only an HMAC-SHA256 (key `EPISTEME_QA_HMAC_KEY`) of the question plus tool and check records. `verify` stores full traces.
- Model sampling: temperature 0, fixed seed (setting-free constants in `model.py`: temperature 0.0, seed 7).
- Project rules: ruff format/check; explicit `git add`; never `--no-verify`; non-pg tests run anywhere; `pg` tests on `episteme_test` only (controller); no test needs the model server except one `live` smoke test (marker `live`, skipped unless the server answers).

## Review Focus

1. The model calls a tool with an unknown name or invalid arguments (wrong types, an invented `substance_key` or descriptor UI) → a precise retry message, then status `limit` if it keeps failing; never a crash. Test in Task 4 (`test_bad_tool_args_retry_then_limit`).
2. The model server is down or serves another model → `ask`/`verify` refuse at start with one clear line, exit 2. Test in Task 1 (`test_check_server_refuses`).
3. A tool hits a database error or a statement timeout → the tool returns an error note (a gap `tool error: <tool>: <first line>`), the run goes on, the reader connection recovers. Test in Task 2 (`test_tool_db_error_becomes_gap`).
4. Every tool returns nothing useful → status `no_supported_answer` with the gaps, not an empty or invented answer. Test in Task 4 (`test_nothing_found_gives_no_supported_answer`).
5. A combined citation `[pmcid:PMC1, pmcid:PMC2]` or an id that differs only in case/spacing → parsed id by id; an unknown id is rejected with the id named. Test in Task 3 (`test_combined_citation_parsed`).

---

### Task 0 (controller): dependency

- [ ] `uv add "pydantic-ai-slim[openai]==2.69.0"` in the worktree; `uv run python -c "import pydantic_ai"`; commit `pyproject.toml` and `uv.lock` (`build(deps): pydantic-ai-slim 2.69.0 for the QA harness`).

### Task 1: settings, model adapter, server check

**Files:**
- Modify: `src/episteme/config.py` (the settings of Global Constraints, in the harness block; validated like the existing positive-int and float settings)
- Create: `src/episteme/harness/qa/__init__.py`, `src/episteme/harness/qa/model.py`
- Modify: `.env.example` (commented lines for each new key), `docs/02-data-sources.md` (PydanticAI MIT row)
- Test: `tests/harness/qa/test_model.py`, settings tests next to the existing harness settings tests (`tests/test_config.py` or where `harness_max_tool_calls` is tested)

**Interfaces:**
- Produces: `build_model(settings) -> pydantic_ai.models.openai.OpenAIChatModel` (base URL, model name, request timeout from settings; temperature 0.0 and seed 7 as `model_settings`); `MODEL_SETTINGS: dict`; `class ServerNotReady(Exception)`; `check_server(settings, get: Callable[[str, float], dict] = _http_get) -> None` (GET `<base>/models`; raises `ServerNotReady` with one line when unreachable or when no listed model id equals `settings.harness_model`).

- [ ] Tests: defaults and env overrides of every new setting (bad values fall back to the default with a warning, as the existing helpers do; `EPISTEME_QA_SUPPORT_MIN_OVERLAP` must be in (0, 1]); `test_build_model_uses_settings`; `test_check_server_refuses` (unreachable, wrong model) and `test_check_server_accepts`; `.env.example` names every new key.
- [ ] Run → FAIL; implement; run → PASS; ruff; commit `feat(harness): QA settings and the model adapter`.

### Task 2: evidence store and the tools

**Files:**
- Modify: `src/episteme/reference/_api.py`: add `PUBLIC_FUNCTIONS` (resolve_entity, approval_status, safety_actions, current_label, label_section_text, trials, faers_counts, literature_by_mesh, search_terms, label_changes) and `call_public(conn, function, *args) -> list[tuple]` (same pattern as `call`, schema `episteme_api`).
- Create: `src/episteme/harness/qa/evidence.py`, `src/episteme/harness/qa/tools.py`
- Test: `tests/harness/qa/test_evidence.py`, `tests/harness/qa/test_tools.py` (fakes), `tests/harness/qa/test_tools_pg.py` (`pg`)

**Interfaces:**
- Produces (evidence.py):
  - `GAP_PREFIXES: tuple[str, ...]` (spec 5.4 item 4 list, plus `tool error:`, `period not given;`, `a statement was removed:`, `limit:`).
  - `@dataclass(frozen=True) Evidence(id: str, kind: Literal["passage", "article", "claim", "term", "entity"], text: str, provenance: dict, confidence_basis: str | None, source_tool: str)`.
  - `class EvidenceStore`: `add(e: Evidence)`, `get(id) -> Evidence | None`, `ids() -> set[str]`, `add_note(tool: str, note: str)`, `notes() -> list[tuple[str, str]]`, `gap_notes() -> list[str]`, `descriptor_uis() -> set[str]` (from `translate_question`), `substance_keys() -> set[int]` (from `resolve_entity`), `label_article_ids() -> set[str]` (from `current_label`).
  - Evidence ids: articles/passages use the article id (`pmid:…`, `pmcid:…`); a passage of an article uses `<article_id>#<ord>` and the article id also resolves to all its passages; a lookup claim uses `<tool>:<record_key>` (record key from provenance; `#<n>` suffix when keys repeat).
- Produces (tools.py): `class QATools` built with `(reader: ReaderProtocol, service: QuestionService, store: EvidenceStore, settings, today: date)`; methods (all return a compact JSON-able dict capped at `qa_tool_result_chars`, notes always kept): `translate_question(question: str)`, `search_passages(descriptor_uis: list[str], include_narrower: bool = False)`, `literature_by_terms(descriptor_uis: list[str])`, `resolve_entity(text: str)`, `approval_status(substance_key: int)`, `safety_actions(substance_key: int, start: str | None = None, end: str | None = None)`, `current_label(substance_key: int)`, `label_section_text(article_id: str, section: str)`, `label_changes(substance_key: int, from_date: str | None = None, to_date: str | None = None)`, `trials(substance_key: int)`, `faers_counts(substance_key: int, start: str | None = None, end: str | None = None)`, `literature_by_substance(substance_key: int, topic: str | None = None)`. `class ToolRefused(Exception)` (message tells the model what to fix). `ReaderProtocol.call(function: str, *args) -> list[tuple]` (a `ReaderDB`-backed implementation with the existing lock: `PublicReader(db: ReaderDB)`).
- Map rows with the existing `_api.rows_to_result`, `article_rows_to_result`, `envelope_to_result`; passages via `service._search_passages_for(uis, question, include_narrower, None)` (question = the run's question, set on `QATools.question`).

Guards (each a test): more than `qa_max_descriptors` UIs → `ToolRefused`; a UI not in `store.descriptor_uis()` → `ToolRefused`; a `substance_key` not from `resolve_entity` → `ToolRefused`; `label_section_text` article id not from `current_label` → `ToolRefused`; bad ISO date → `ToolRefused`; a missing period → period default + gap note; passage result with fewer than `qa_min_articles` articles → note `few results: drop <least specific UI>` (least specific = the UI with the most `article_mesh` rows, from the translate terms' order if no count is available: the last).

- [ ] Tests (fakes): every guard above; `test_tool_result_capped_keeps_ids_and_notes`; `test_evidence_ids_from_claims_and_passages`; `test_gap_notes_filtered_by_prefix` (a method note like `FAERS counts are by quarter` is not a gap); `test_tool_db_error_becomes_gap` (the fake raises `psycopg.OperationalError` → result `{error: …}`, note `tool error: <tool>: <first line>`, next call works).
- [ ] pg tests (`test_tools_pg.py`, on the existing reference fixtures): `call_public` for each function returns rows as the reader role; `resolve_entity` → `approval_status` round trip through `QATools` stores claim evidence with provenance and confidence basis.
- [ ] Run → FAIL; implement; run → PASS; ruff; commit `feat(harness): QA evidence store and read-only tools over the public API`.

### Task 3: answer model and the post-answer checks

**Files:**
- Create: `src/episteme/harness/qa/answer.py`
- Test: `tests/harness/qa/test_answer.py`

**Interfaces:**
- Consumes: `EvidenceStore`, `Evidence`, `GAP_PREFIXES` (Task 2); `episteme.harness.check._scan`/`_stated` for exact values.
- Produces: pydantic models `Statement(text: str, cites: list[str])`, `Answer(statements: list[Statement], gaps: list[str], status: Literal["answered", "no_supported_answer"])`; `parse_cites(raw: list[str]) -> list[str]` (splits `"pmcid:A, pmcid:B"`, strips brackets/space, lower-cases the prefix only); `@dataclass StatementFinding(index: int, problems: list[str])`; `check_answer(answer: Answer, store: EvidenceStore, question: str, min_overlap: float) -> list[str]` (empty = pass; else retry messages naming statement number and problem); `finalize(answer: Answer, store, question, min_overlap) -> FinalAnswer` with `FinalAnswer(statements: list[dict], removed: list[dict], gaps: list[str], status: str, text: str)`: each kept statement dict = `{text, cites, provenance: [..], confidence_basis: [..]}`; `render(final) -> str`.

Checks per statement (spec 5.4): no cite; unknown id; a number/date/id not stated by the statement's cited evidence (or the question); support: content-word overlap (lower-case, stop words removed, simple suffix stemming `ies→y, es, s, ing, ed`) of the statement with its cited evidence text ≥ `min_overlap`; cited evidence without provenance or confidence basis. Answer level: every gap note of the store present in `gaps` (match: all key words of the note after the prefix, or the note itself); `status=no_supported_answer` with statements → problem.

- [ ] Tests: `test_combined_citation_parsed`; `test_unknown_id_rejected_with_id_named`; `test_invented_number_rejected_only_against_cited_evidence` (a number stated by another evidence item but not the cited one fails); `test_support_overlap_threshold` (0.5 passes at exactly half); `test_gap_note_must_appear`; `test_method_note_not_required`; `test_finalize_removes_failing_and_adds_gap`; `test_finalize_all_removed_gives_no_supported_answer`; `test_provenance_and_basis_attached`; `test_render_lists_statements_with_ids_then_gaps`.
- [ ] Run → FAIL; implement; run → PASS; ruff; commit `feat(harness): QA typed answer and post-answer checks`.

### Task 4: plan, agent run, limits, trace, `ask`

**Files:**
- Create: `src/episteme/harness/qa/plan.py`, `src/episteme/harness/qa/trace.py`, `src/episteme/harness/qa/run.py`, `src/episteme/harness/qa/__main__.py`
- Test: `tests/harness/qa/test_plan.py`, `tests/harness/qa/test_run.py` (PydanticAI `FunctionModel`), `tests/harness/qa/test_live.py` (`live`)

**Interfaces:**
- Consumes: Tasks 1-3.
- Produces: `SubQuestion(text: str, kind: Literal["literature", "drug_fact", "label_change", "trial", "safety"], tools: list[str])`, `Plan(subquestions: list[SubQuestion])`, `check_plan(plan, allowed: set[str], max_sub: int, max_hops: int) -> list[str]` (hops = total tools named); `ALLOWED_TOOLS` = the `QATools` method names; `class Trace` (`event(kind: str, **data)`, `to_json() -> dict`, `write(path)`), `RunResult(status: Literal["answered", "no_supported_answer", "limit", "error"], final: FinalAnswer | None, trace: Trace, seconds: float)`; `run_question(question: str, *, settings, model, tools_factory, today: date, mode: Literal["ask", "verify"]) -> RunResult`; CLI `python -m episteme.harness.qa ask "<question>"` (prints rendered answer and a short trace summary; stores the HMAC record under the trace dir) and `verify` (Task 5).

Run (one question): (1) plan step: `Agent(model, output_type=Plan)` with a plan instruction; output validator = `check_plan` (retry on problems); (2) answer step: `Agent(model, output_type=Answer, tools=<QATools methods>)` with instructions that include the checked plan and the rules (cite ids from tool results only; list every gap note; never write a value not in the cited result); output validator = `check_answer` → `ModelRetry` with its messages; `retries=qa_answer_retries`; `UsageLimits(request_limit=qa_max_requests, tool_calls_limit=harness_max_tool_calls)`; wall clock `qa_question_time_s` (checked between steps and in each tool); `ToolRefused` → `ModelRetry` with its message. A usage-limit or wall-clock stop → status `limit` (trace kept, `final=None`); any other exception → status `error` with the exception in the trace. After the answer step: `finalize`. Trace events: settings snapshot (model name, base URL, limits, framework version), plan, each model request (usage), each tool call (args, digest, notes, ms), each check result, removed statements, final status.

- [ ] Tests (FunctionModel scripted turns): `test_plan_rejected_then_accepted`; `test_happy_path_translate_search_answer` (final statements cite passage ids, trace has every event); `test_bad_tool_args_retry_then_limit`; `test_tool_refused_message_reaches_model`; `test_answer_retry_then_finalize_removes`; `test_nothing_found_gives_no_supported_answer`; `test_wall_clock_limit` (fake clock); `test_ask_stores_hmac_not_text` (trace file holds no question/answer text; `ask` without `EPISTEME_QA_HMAC_KEY` exits 2 with one line); `test_check_server_called_before_run`.
- [ ] `test_live.py::test_live_one_question` (`live` marker; skipped when `check_server` fails): one literature question returns status answered or no_supported_answer with a valid trace.
- [ ] Run → FAIL; implement; run → PASS; ruff; commit `feat(harness): QA plan, agent run, limits, trace and ask`.

### Task 5: verification set, frozen facts, scorer, `verify`

**Files:**
- Create: `tests/reference/data/qa_verification.json`, `src/episteme/harness/qa/build_facts.py`, `src/episteme/harness/qa/score.py`
- Modify: `src/episteme/harness/qa/__main__.py` (`verify`, `build-facts`)
- Test: `tests/harness/qa/test_score.py`, `tests/harness/qa/test_build_facts.py`, `tests/harness/qa/test_verification_set.py`

**Interfaces:**
- Consumes: `run_question`, `GAP_PREFIXES`, `FinalAnswer`.
- Produces: set file entries `{id, kind: "literature"|"drug_fact"|"gap", question, expected_terms?: [UI], expected_tools: [str], substance?: str, period?: {from, to}, required_facts?: [{tool, value, text}], facts_as_of?: date, expect_gap?: [prefix]}`; `score_question(entry, result: RunResult) -> dict` with keys `tools_ok, terms_ok, facts_carried (float|None), invented (int), unsupported_removed (int), gaps_honest (bool), status, seconds`; `gate(scores: list[dict], repeat: list[dict] | None) -> dict` with keys `invented_zero, gaps_honest_all, tools_terms_90, facts_carried_80, no_errors, repeatable_90, pass` (spec 6.3 exactly; `repeatable_90` = same tool names and terms in ≥ 90% of questions across the two runs; null and not in `pass` when no repeat run); `build_facts(entries, reader, today) -> entries` (fills `required_facts` and `facts_as_of` for `drug_fact` entries through the same public functions and periods); CLI `verify [--set PATH] [--out DIR] [--repeat] [--limit N]` writes `results.json` (rows, summary, `gate`) and `sheet.md` after every question (atomic writes, as `bench/passage_acceptance.py`); exit 0 only when `gate.pass`.
- Set content: the 41 items of `tests/reference/data/question_terms_acceptance.json` as `literature` (question text as written, `expected_terms` = their `expected`, `expected_tools = ["translate_question", "search_passages"]`); 15 `drug_fact` questions, each naming one substance from this list and a period: metformin, atorvastatin, ibuprofen, amiodarone, vancomycin, allopurinol, tramadol, ondansetron, warfarin, isotretinoin, valproic acid, acetaminophen, carbamazepine, lisinopril, levofloxacin — spread over approval_status, safety_actions, label_changes, trials, faers_counts (each tool at least twice), `required_facts` empty until `build-facts` runs; 5 `gap` questions: an unknown substance, label changes before the first snapshot (period ending 2026-11-01), a literature phrase with no MeSH match, a FAERS question with a period before the data, a passage question known to be capped (`expect_gap` with the prefix each must show).

- [ ] Tests: `test_verification_set_shape` (counts 41/15/5, every expected tool in `ALLOWED_TOOLS`, each drug-fact tool covered twice); `test_score_*` for each score key incl. a fact present without its citation (not carried) and a fact cited to the wrong evidence (not carried); `test_gate_targets` (each 6.3 target at and just over its boundary); `test_build_facts_fills_from_reader` (fake reader); `test_verify_writes_after_each_question_and_exit_code` (fake run_question).
- [ ] Run → FAIL; implement; run → PASS; ruff; commit `feat(harness): QA verification set, scorer and verify`.

### Task 6: docs

**Files:**
- Modify: `docs/10-data-sources-runbook.md` (new section 5.23 "Question-answering harness": install paths of llama.cpp b12402 and the Qwen3-4B GGUF with sha256; `llama-server` command from spec 5.7 with `--alias` equal to `EPISTEME_HARNESS_MODEL`; the settings table; `build-facts` then `verify` then `verify --repeat`; reading `results.json`/`sheet.md`; `ask` and its HMAC rule; memory note: stop the server when not in use), `docs/13-graphrag-design.md` (harness section as built), `docs/project-incubation-baseline.md` (drift log: owner decisions of 2026-12-02 — goal, local model, PydanticAI, verification approach, 6.3 targets, JSON traces with the audit trail deferred to the redaction gate; spike findings; Claude's calls; deferred items).
- Test: `tests/docs` (existing doc consistency tests; add a check that the runbook names every new env key).

- [ ] Write; run `pytest -m "not pg" tests/docs`; commit `docs: QA harness (runbook 5.23, docs/13, drift log)`.

### Controller steps (after Task 6)

1. pg tests on `episteme_test` (`tests/harness/qa`, `tests/reference` touched modules).
2. Start `llama-server` (runbook 5.23); `build-facts` on `episteme` (read-only); commit the frozen facts.
3. `verify` then `verify --repeat` on `episteme` (one heavy job at a time); report the gate to the owner. The stage closes when the gate passes.
4. Final whole-branch review, PR.
