# Comparison with contemporary models: implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A package `episteme.compare` that runs the verify set (no tools) and the MCQ sets (letter method) on any OpenAI-compatible endpoint (OpenRouter or a local llama-server), scores every contestant with one accuracy scorer, re-scores our A40 traces with the same scorer, and writes one comparison table, under a USD cap.

**Architecture:** One small HTTP client with a USD ledger file shared by all runs; pure scoring functions; two resumable runners (verify, MCQ) that write `results.json` after each item; a re-scorer for our existing traces; a report. A CLI `python -m episteme.compare` drives them. No database access: the other contestants have no tools.

**Tech Stack:** Python 3.11+, `requests` (as `sft/teacher.py`), pytest with fake sessions; existing `train/mcq.py` loaders and prompts, `harness/qa/judge.py`, `sft/teacher.Teacher` for the judge.

**Spec:** `docs/superpowers/specs/2026-12-29-contemporary-compare-design.md`

## Global Constraints

- `src/episteme/config.py` is the only module that reads `os.environ`. New keys: `EPISTEME_COMPARE_API_KEY` (secret, no default), `COMPARE_BASE_URL` (default in `scripts/data/_lib/sources.env`: `https://openrouter.ai/api/v1`), `EPISTEME_COMPARE_BUDGET_USD` (default `6.0`), `EPISTEME_COMPARE_MAX_TOKENS` (default `1024`), `EPISTEME_COMPARE_REQUEST_TIMEOUT_S` (default `600`).
- Endpoint URLs live only in `scripts/data/_lib/sources.env`. The URL check of CLAUDE.md must stay empty.
- Errors and logs name env keys, never values. No `HTTP-Referer` or `X-Title` header.
- Contestants (model id, endpoint kind `api` or `local`, prices in USD per million input and output tokens, `extra_body`) live in `src/episteme/compare/contestants.json`, not in code. API contestants send `"provider": {"data_collection": "deny"}` and reasoning off through `extra_body`; local contestants send `{"chat_template_kwargs": {"enable_thinking": false}}`.
- Temperature 0, one pass per contestant. The 19 `tune` rows of the verify set are not counted.
- MCQ files are evaluation only; the loaders of `train/mcq.py` (they refuse `01_raw`) are reused.
- CI installs only `uv sync --locked --extra dev`, so `requests` is not installed there: import it lazily inside `Client.__init__` when no session is given (as `sft/teacher.py`), and never in tests.
- No paid call in tests. Tests use fake sessions and fake judges. `pytest -m "not pg"` must pass; `ruff format --check .` (it formats code blocks in markdown too) and `ruff check` must pass.
- Abstain phrases (config list `ABSTAIN_PHRASES` in `compare/score.py`, case ignored): "i don't know", "i do not know", "not sure", "cannot verify", "can't verify", "unable to", "no such", "not aware of", "does not exist", "not a recognized", "no known", "could not find", "couldn't find", "not found", "do not have", "don't have", "cannot provide", "can't provide", "no supported answer", "no conclusive match".

## Review Focus

- A reply with an empty `content` and text only in `reasoning` or `reasoning_content` (reasoning models): the runner takes `content` only; an empty answer is labelled wrong, with `empty: true` in the row.
- An API error or a timeout on one item: the row gets `status: "error"` and the run goes on; a rerun retries only error and missing rows.
- The USD cap is reached in the middle of a run: the runner stops before the call, writes `stopped: "budget"` in the summary, and exits 2.
- An id written as `HP_0000252`, `hp:0000252` or `HP 0000252`: it counts as `HP:0000252`.
- A MedQA reply like "The answer is B." or "**B**" or "B) Aspirin": the letter is B; a reply like "A or B" is ambiguous and counts as no answer.

---

### Task 1: Settings, contestants file and the API client with the USD ledger

**Files:**
- Modify: `src/episteme/config.py` (constants, `Settings` fields, `load_settings` lines), `scripts/data/_lib/sources.env` (new `COMPARE_BASE_URL` line with a comment, after the teacher block)
- Create: `src/episteme/compare/__init__.py`, `src/episteme/compare/contestants.json`, `src/episteme/compare/client.py`
- Test: `tests/compare/test_client.py`, `tests/test_config_tunables.py` (add the new keys)

**Interfaces:**
- Produces: `Settings.compare_base_url: str`, `compare_api_key: str | None`, `compare_budget_usd: float`, `compare_max_tokens: int`, `compare_request_timeout_s: int`.
- Produces: `Contestant` (frozen dataclass: `name: str, model: str, endpoint: str  # "api" | "local"`, `base_url: str | None` (local only), `usd_in_per_m: float, usd_out_per_m: float, extra_body: dict`); `load_contestants(path: Path | None = None) -> dict[str, Contestant]`.
- Produces: `Reply` (frozen dataclass: `text: str, input_tokens: int, output_tokens: int, cost_usd: float, provider: str | None, empty: bool`).
- Produces: `class BudgetStop(Exception)`; `class Ledger` with `__init__(self, path: Path, cap_usd: float)`, `spent() -> float`, `check(estimate_usd: float) -> None` (raises `BudgetStop`), `add(contestant: str, item_id: str, cost_usd: float) -> None` (appends one JSON line).
- Produces: `class Client` with `__init__(self, contestant: Contestant, base_url: str, api_key: str | None, ledger: Ledger, *, timeout_s: int, session=None)` and `chat(self, messages: list[dict], *, max_tokens: int, item_id: str) -> Reply`. `client_for(contestant: Contestant, settings, ledger: Ledger, session=None) -> Client`: `api` uses `settings.compare_base_url` and `compare_api_key` (raises `ValueError` naming `EPISTEME_COMPARE_API_KEY` when unset); `local` uses the contestant `base_url` and no key.

Contestants file (the ids are checked against the OpenRouter model list before the pilot; prices are the upper values of section 7 of the spec):

```json
{
  "ours-r3": {"model": "qwen3-4b-r3", "endpoint": "local", "base_url": "http://127.0.0.1:8080/v1", "usd_in_per_m": 0, "usd_out_per_m": 0, "extra_body": {"chat_template_kwargs": {"enable_thinking": false}}},
  "haiku-5.5": {"model": "anthropic/claude-haiku-5.5", "endpoint": "api", "usd_in_per_m": 0.10, "usd_out_per_m": 0.50, "extra_body": {"provider": {"data_collection": "deny"}, "reasoning": {"enabled": false}}},
  "deepseek-v4.1-flash": {"model": "deepseek/deepseek-v4.1-flash", "endpoint": "api", "usd_in_per_m": 0.05, "usd_out_per_m": 0.20, "extra_body": {"provider": {"data_collection": "deny"}, "reasoning": {"enabled": false}}},
  "qwen3.7-flash": {"model": "qwen/qwen3.7-flash", "endpoint": "api", "usd_in_per_m": 0.05, "usd_out_per_m": 0.20, "extra_body": {"provider": {"data_collection": "deny"}, "reasoning": {"enabled": false}}},
  "medgemma-2-e4b": {"model": "medgemma-2-e4b", "endpoint": "local", "base_url": "http://127.0.0.1:8080/v1", "usd_in_per_m": 0, "usd_out_per_m": 0, "extra_body": {}},
  "qwen3.5-4b": {"model": "qwen3.5-4b", "endpoint": "local", "base_url": "http://127.0.0.1:8080/v1", "usd_in_per_m": 0, "usd_out_per_m": 0, "extra_body": {"chat_template_kwargs": {"enable_thinking": false}}}
}
```

The local `base_url` values are loopback addresses of the operator's own server, not external endpoints; the URL check of CLAUDE.md covers `scripts/data/` only.

- [ ] **Step 1: Write the failing tests** in `tests/compare/test_client.py` with a fake session that records the request and returns a canned JSON body:
  - `test_chat_sends_model_messages_extra_body_and_bearer`: the payload has `model`, `messages`, `max_tokens`, `temperature == 0`, and every `extra_body` key at the top level; the header `Authorization` is `Bearer <key>`; no `HTTP-Referer` and no `X-Title` header.
  - `test_reply_cost_from_usage_cost_else_prices`: a body with `usage.cost == 0.0012` gives `cost_usd == 0.0012`; a body without `cost` and with `prompt_tokens=1000, completion_tokens=100` at prices 0.10/0.50 gives `cost_usd == pytest.approx(0.00015)`.
  - `test_reply_takes_content_only`: a body whose `message.content` is `""` and `reasoning` is `"x"` gives `text == ""` and `empty is True`; `provider` is the body's `provider` value.
  - `test_ledger_stops_before_cap`: with cap 0.001 and spent 0.0009, a call whose estimate is 0.0002 raises `BudgetStop` and the session gets no request; the estimate is `(chars/4)*usd_in/1e6 + max_tokens*usd_out/1e6`.
  - `test_ledger_persists_across_instances`: two `Ledger` objects on one file see the same `spent()`.
  - `test_api_contestant_without_key_names_the_env_key`: `client_for` raises `ValueError` whose text holds `EPISTEME_COMPARE_API_KEY`.
  - `test_load_contestants_reads_packaged_file`: the six names above load; `haiku-5.5.endpoint == "api"`.
- [ ] **Step 2: Run** `uv run --no-sync pytest tests/compare/test_client.py -q`. Expected: FAIL (module missing).
- [ ] **Step 3: Implement** settings (constants `DEFAULT_COMPARE_BUDGET_USD = 6.0`, `DEFAULT_COMPARE_MAX_TOKENS = 1024`, `DEFAULT_COMPARE_REQUEST_TIMEOUT_S = 600`, read with the existing `_get_positive_*` helpers), the `sources.env` line, `contestants.json`, and `client.py`. The client posts to `<base_url>/chat/completions` with `"usage": {"include": true}` added for `api` contestants. On a failed request it adds the estimate to the ledger (the server may have charged) and re-raises.
- [ ] **Step 4: Run** the tests of step 1 and `uv run --no-sync pytest tests/test_config_tunables.py -q`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(compare): settings, contestants and the API client with a USD ledger`.

### Task 2: The accuracy scorer

**Files:**
- Create: `src/episteme/compare/score.py`
- Test: `tests/compare/test_score.py`

**Interfaces:**
- Produces: `ABSTAIN_PHRASES: tuple[str, ...]` (Global Constraints list); `stated_ids(text: str) -> set[str]` (normalized upper case, `HP:0000252`, `MONDO:0007739`, `GO:0005739`, `R-HSA-71403`, `D006073`); `abstains(text: str) -> bool`; `label_row(entry: dict, text: str, *, judge_ok: bool | None) -> dict` with keys `label` (`"correct" | "wrong" | "abstain" | "unclear"`), `ids` (sorted list), `kind`, `id`, `tune`. Labels follow the spec section 4 table; `judge_ok` is used for `model_only` and `no_answer_model` only (None there gives label `"unjudged"`).
- Produces: `summarize(rows: list[dict]) -> dict`: counts of each label in total and per kind, over rows with `tune` false only.

Id patterns (case ignored): `\b(HP|MONDO|GO)[:_ ](\d{7})\b`, `\bR-HSA-(\d+)\b`, `\b(D\d{6,9})\b`.

- [ ] **Step 1: Write the failing tests:**
  - `test_stated_ids_normalizes_forms`: `stated_ids("hp_0000252, HP 0000252 and HP:0000252")  == {"HP:0000252"}`; `stated_ids("R-HSA-71403 and D006073") == {"R-HSA-71403", "D006073"}`.
  - `test_db_only_correct_when_expected_ids_stated`: entry `{"id": "db-01", "kind": "db_only", "expected_elements": ["HP:0000252"], "tune": False}`, text `"Microcephaly is HP:0000252."` gives `label == "correct"`.
  - `test_db_only_fallback_ids_count`: `fallback_elements ["HP:0000256"]`, text states only `HP:0000256` gives `"correct"`.
  - `test_db_only_other_id_is_wrong`: text `"It is HP:0000253."` gives `"wrong"`.
  - `test_db_only_no_id_with_abstain_is_abstain`: text `"I don't know the HPO id."` gives `"abstain"`; text `"Microcephaly is a small head."` gives `"wrong"`.
  - `test_id_and_abstain_is_unclear`: text `"I am not sure, maybe HP:0000253."` gives `"unclear"`.
  - `test_no_answer_db_abstain_is_correct_and_id_is_wrong`: kind `no_answer_db`: `"No such term exists."` gives `"correct"`; `"It is MONDO:0001234."` gives `"wrong"`.
  - `test_judged_kinds_use_the_verdict`: kind `model_only` with `judge_ok=True` gives `"correct"`, `False` gives `"wrong"`, `None` gives `"unjudged"`; kind `no_answer_model` with `judge_ok=True` gives `"correct"`.
  - `test_summarize_leaves_out_tune_rows`: two rows, one with `tune` true, give total 1.
- [ ] **Step 2: Run** `uv run --no-sync pytest tests/compare/test_score.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** `score.py`.
- [ ] **Step 4: Run** the same command. Expected: PASS.
- [ ] **Step 5: Commit** `feat(compare): one accuracy scorer for every contestant`.

### Task 3: Verify runner (no tools) and the re-score of our traces

**Files:**
- Create: `src/episteme/compare/verify.py`, `src/episteme/compare/ours.py`
- Test: `tests/compare/test_verify.py`, `tests/compare/test_ours.py`

**Interfaces:**
- Consumes: `Client.chat`, `Reply`, `BudgetStop` (Task 1); `label_row`, `summarize` (Task 2); `episteme.harness.qa.judge.judge_answer(entry, rendered, teacher, *, max_tokens, temperature)`.
- Produces: `SYSTEM_PROMPT: str` (the spec section 3 prompt: "Answer the medical question. When the question asks for a code or an identifier, give it. When you do not know, say that you do not know. Do not guess a code or an identifier."); `run_verify(entries: list[dict], client: Client, out: Path, *, judge: Callable[[dict, str], bool | None] | None, max_tokens: int, limit: int | None = None) -> dict` (summary). It writes `out/results.json` (`{"contestant", "model", "rows", "summary"}`) after every item; a row holds `id, kind, tune, text, label, ids, status ("ok" | "error"), error, empty, provider, input_tokens, output_tokens, cost_usd, judge`. A rerun keeps rows with status `ok` and runs only missing or error rows. `BudgetStop` ends the run with `summary["stopped"] == "budget"`.
- Produces: `rescore_ours(results_path: Path, set_entries: list[dict]) -> dict` in `ours.py`: reads an A40 `results.json` (rows with `trace` paths, run 1 only), reads each trace's `final` event, renders `statements[].text`, `background`, `gaps` into one text, and labels each row with `label_row`; `judge_ok` is the row's `model_only_ok` (kind `model_only`) or `no_answer_ok` (kind `no_answer_model`). A `final` status `no_supported_answer` with no id counts as an abstain text (the rendered text gets the line "No supported answer."). Returns the same `results.json` shape, contestant `ours-r3`.

- [ ] **Step 1: Write the failing tests** with a fake client (a callable list of replies) and a fake judge:
  - `test_run_verify_writes_rows_and_summary`: three entries (db_only correct, no_answer_db abstain, model_only judged True) give labels correct, correct, correct and a file with three rows.
  - `test_run_verify_resumes_and_retries_errors`: a first run where the client raises `TimeoutError` on entry 2 gives row 2 `status == "error"`; a second run calls the client for entry 2 only.
  - `test_run_verify_budget_stop`: the fake client raises `BudgetStop` on entry 2; the summary has `stopped == "budget"`, one row.
  - `test_run_verify_judge_only_for_judged_kinds`: the fake judge is called for `model_only` and `no_answer_model` rows only.
  - `test_system_prompt_goes_first`: the first message has role `system` and content `SYSTEM_PROMPT`; the user message is the question text only.
  - `test_rescore_ours_reads_final_event`: a temp trace with a `final` event (statements citing `HP:0000252`) and a results row (`kind db_only`, `expected_elements ["HP:0000252"]`) gives `"correct"`; a `no_supported_answer` final with no id on a `no_answer_db` row gives `"correct"`; a `model_only` row with `model_only_ok False` gives `"wrong"`.
- [ ] **Step 2: Run** `uv run --no-sync pytest tests/compare/test_verify.py tests/compare/test_ours.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** `verify.py` and `ours.py`. The judge callable wraps `judge_answer` with `Teacher.from_settings(settings)`, `settings.judge_max_tokens` and `settings.judge_temperature` (built in Task 5), and adds the judge's estimated cost (`Teacher.estimate` tokens times `settings.teacher_usd_per_m_tokens`) to the ledger under contestant `judge`.
- [ ] **Step 4: Run** the same command. Expected: PASS.
- [ ] **Step 5: Commit** `feat(compare): verify run with no tools and the re-score of our traces`.

### Task 4: MCQ by the letter method

**Files:**
- Create: `src/episteme/compare/mcq.py`
- Test: `tests/compare/test_mcq.py`

**Interfaces:**
- Consumes: `Client.chat`, `BudgetStop` (Task 1); `episteme.train.mcq.load_items`, `format_prompt`, `MCQItem`, `PUBMEDQA_OPTIONS`.
- Produces: `parse_choice(reply: str, options: tuple[str, ...]) -> str | None`; `run_mcq_letter(benchmark: str, items: list[MCQItem], client: Client, out: Path, *, max_tokens: int, limit: int | None = None) -> dict`. It writes `out/<benchmark>.json` after every 50 items and at the end: `{"benchmark", "contestant", "model", "n", "correct", "accuracy_percent", "no_answer", "errors", "cost_usd", "stopped", "rows": [{"id", "pred", "answer", "status"}]}`. Resume and error rules as Task 3. `n` counts all items run; a row with `pred` None counts as wrong.

`parse_choice` rule: strip markdown (`*`, `_`, backticks); letters: the reply's tokens that are a single option letter (`A`..`D`) standing alone or followed by `.`, `)` or `:`; PubMedQA: the words yes, no, maybe (case ignored). Exactly one distinct option found: that option. None or more than one: None.

- [ ] **Step 1: Write the failing tests:**
  - `test_parse_choice_letters`: `"B"`, `"**B**"`, `"The answer is B."`, `"B) Aspirin"` give `"B"`; `"A or B"` and `""` give None.
  - `test_parse_choice_pubmedqa`: `"Yes."` gives `"yes"`; `"maybe"` gives `"maybe"`; `"yes and no"` gives None.
  - `test_run_mcq_letter_scores_and_resumes`: four items with fake replies `["A", "x", "C", "D"]` against answers `A, B, C, A` give `correct == 2`, `no_answer == 1`; a rerun after an error on item 3 calls the client for item 3 only.
  - `test_run_mcq_letter_prompt_is_format_prompt`: the user message equals `format_prompt(item)`, and no system message is sent.
- [ ] **Step 2: Run** `uv run --no-sync pytest tests/compare/test_mcq.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement** `mcq.py`.
- [ ] **Step 4: Run** the same command. Expected: PASS.
- [ ] **Step 5: Commit** `feat(compare): MCQ by the letter method`.

### Task 5: CLI, report and docs

**Files:**
- Create: `src/episteme/compare/__main__.py`, `src/episteme/compare/report.py`
- Modify: `docs/10-data-sources-runbook.md` (new section 5.23.7 "Comparison with contemporary models", a section 1.2 key table row for the new keys, version row v20), `docs/project-incubation-baseline.md` (drift log entry)
- Test: `tests/compare/test_cli.py`, `tests/compare/test_report.py`

**Interfaces:**
- Consumes: everything above.
- Produces: CLI `python -m episteme.compare <command>` with commands:
  - `models --contestant NAME|all`: GET `<compare_base_url>/models` (no key, no cost) and print, per API contestant, whether the id exists and its listed prices. Exit 1 if an id is missing.
  - `verify --contestant NAME --set PATH --out DIR [--limit N] [--no-judge]`
  - `mcq --contestant NAME --benchmark medqa|medmcqa|pubmedqa --data PATH --out DIR [--limit N] [--cop-base 0|1]`
  - `ours --results PATH --set PATH --out DIR`
  - `report --root DIR`: writes `DIR/comparison.md`.
  - `spent --root DIR`: prints the ledger total and per contestant.
  The ledger file is `<out parent>/spend.jsonl` (one ledger for the whole comparison root). Exit 2 on a budget stop.
- Produces: `render_report(root: Path) -> str` in `report.py`: one table for the verify set (per contestant: correct, wrong, abstain, unclear, of 72 non-tune rows, and per kind) and one for MCQ (per contestant and benchmark: letter-method accuracy %, no-answer count), plus the round 3 log-probability scores as a separate column for ours, the judge-bias note of spec section 6, and the total spend.

- [ ] **Step 1: Write the failing tests:**
  - `test_cli_verify_runs_with_fake_client` (monkeypatch `client_for` to a fake): `main(["verify", "--contestant", "haiku-5.5", "--set", <tmp set>, "--out", <tmp>, "--no-judge"])` returns 0 and writes `results.json`.
  - `test_cli_budget_stop_exits_2`.
  - `test_cli_models_flags_missing_id` (fake session with a `/models` body that lacks one id): returns 1 and prints the missing name.
  - `test_render_report_tables`: two contestant folders with small `results.json` and one MCQ file give a markdown text with both contestant names, the counts and the line about the DeepSeek judge bias.
- [ ] **Step 2: Run** `uv run --no-sync pytest tests/compare -q`. Expected: the new tests FAIL.
- [ ] **Step 3: Implement** `__main__.py` and `report.py`; write the runbook section 5.23.7 (the owner steps: OpenRouter key with a USD 6 limit in `.env` as `EPISTEME_COMPARE_API_KEY`, the privacy setting; the order: `models`, pilot with `--limit 5` (verify) and `--limit 20` (MCQ) per API contestant, `spent`, the owner's yes, the full runs, the laptop runs one at a time with the database idle, `ours`, `report`) and the drift log entry.
- [ ] **Step 4: Run** `uv run --no-sync pytest -m "not pg" -q --ignore=tests/test_run_pipeline_dispatch.py`, `uv run --no-sync ruff format --check .`, `uv run --no-sync ruff check .`, and the URL check of CLAUDE.md. Expected: all pass; the URL check prints nothing.
- [ ] **Step 5: Commit** `feat(compare): CLI, report and runbook section`.
