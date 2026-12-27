"""One question end to end (spec 5.1-5.6): plan, answer with tools, checks, trace.

Two typed model steps in one event loop and under one request budget:

1. plan: ``Agent(output_type=Plan)``; its output validator is ``check_plan`` (a failing
   plan goes back to the model as a retry);
2. answer: ``Agent(output_type=Answer, tools=<QATools methods>)`` with the checked plan in
   its instructions; its output validator is ``check_answer``. After ``qa_answer_retries``
   failed checks the answer is accepted and ``finalize`` removes what still fails.

Limits: ``UsageLimits(request_limit=qa_max_requests, tool_calls_limit=
harness_max_tool_calls)`` for the whole question, and the wall clock ``qa_question_time_s``
(checked before each node and at the start of each tool call; each node also runs under
``asyncio.wait_for`` with the time left, so a slow model request is cut off). A limit, and
a model request that runs past ``harness_request_timeout_s``, give status ``limit`` with no
answer; a model request rejected with ``exceed_context_size`` gives status ``over_context``
(a failed question, not an error); any other exception gives status ``error``. The framework retry
budgets are set above the request limit, so a model that keeps failing ends at the request
limit (``limit``), never at a retry budget.

A tool runs in a worker thread, and a thread cannot be stopped: when the wall clock runs
out during a tool call, the run ends at once, but that call can go on until its database
statement timeout ends it (the passage search 120 s, the other reader calls 30 s).

In ``ask`` mode the trace holds no question or answer text (spec 5.6): the question is an
HMAC-SHA256 (key ``qa_hmac_key``); free-text tool arguments, notes, retry messages, check
messages, the plan texts, error messages and cites that are not evidence ids are replaced by a
fixed label and an HMAC. The digest of each tool result is an HMAC too.
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import hmac
import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Literal

import pydantic_ai
from pydantic_ai import Agent, ModelRetry, Tool
from pydantic_ai.exceptions import ModelRequestTimeout, ModelTimeoutError, UsageLimitExceeded
from pydantic_ai.messages import ModelRequest, RetryPromptPart
from pydantic_ai.usage import RunUsage, UsageLimits

from episteme.harness.qa.answer import REMOVED_GAP, Answer, FinalAnswer, check_answer, finalize
from episteme.harness.qa.capture import strip_failed_attempts, to_openai_messages
from episteme.harness.qa.evidence import GAP_PREFIXES, EvidenceStore
from episteme.harness.qa.model import MODEL_SETTINGS
from episteme.harness.qa.plan import ALLOWED_TOOLS, Plan, check_plan
from episteme.harness.qa.tools import PublicReader, QATools, ToolRefused
from episteme.harness.qa.trace import Trace

Status = Literal["answered", "no_supported_answer", "limit", "over_context", "error"]
Mode = Literal["ask", "verify"]
ToolsFactory = Callable[[EvidenceStore], QATools]

# Settings recorded in the trace, by name. Never the whole ``Settings``: it holds secrets.
SNAPSHOT_FIELDS: tuple[str, ...] = (
    "harness_model",
    "harness_base_url",
    "harness_request_timeout_s",
    "harness_disable_thinking",
    "harness_max_tool_calls",
    "harness_max_candidates",
    "qa_max_requests",
    "qa_question_time_s",
    "qa_max_subquestions",
    "qa_max_hops",
    "qa_answer_retries",
    "qa_support_min_overlap",
    "qa_max_descriptors",
    "qa_min_articles",
    "qa_tool_result_chars",
    "qa_tool_text_floor_chars",
)
# The shortest HMAC key ``ask`` accepts (characters).
HMAC_KEY_MIN_CHARS = 32
# Tool arguments that hold free text (the question or words of it).
FREE_TEXT_ARGS = frozenset({"question", "text", "topic", "section"})
# Method notes whose prefix is a safe label in ``ask`` mode (gap notes use GAP_PREFIXES).
NOTE_LABELS: tuple[str, ...] = ("terms used:", "few results:")
# Labels of the answer-check problems, for ``ask`` mode (matched as substrings).
PROBLEM_LABELS: tuple[tuple[str, str], ...] = (
    ("no citation", "no citation"),
    ("unknown id", "unknown id"),
    ("is written in the text but not cited", "id not cited"),
    ("is not stated by the cited evidence", "value not stated"),
    ("is not stated by the tool results", "value not stated"),
    ("too short to check support", "too short"),
    ("not supported by the cited evidence", "not supported"),
    ("the negation is not in", "negation"),
    ("has no provenance", "no provenance"),
    ("has no confidence basis", "no confidence basis"),
    ("is missing; list it in gaps", "gap missing"),
    ("no_supported_answer must have no statements", "status"),
    ("citation in background", "citation in background"),
    ("quote in background", "quote in background"),
    # An id or code that the evidence store does not hold: an invented value.
    ("code in background", "code in background"),
    ("name the cited term by its label or id", "term not named"),
    ("name find_terms in a sub-question", "term lookup not planned"),
    # A format problem, not an invented value (the background check no longer bans numbers).
    ("tool value in background", "tool value in background"),
    # A format problem: a gap that copies the checker's own message (spec 13.4).
    ("checker text in gap", "checker text in gap"),
)


def problem_labels(text: str) -> list[str]:
    """The ``PROBLEM_LABELS`` labels of ``text``, each at most once."""
    return [label for part, label in PROBLEM_LABELS if part in text]


# Tool names a retry event may keep in ``ask`` mode: ours and the framework's output tool.
_KNOWN_TOOLS = frozenset({*ALLOWED_TOOLS, "final_result"})
_FINDING_NO = re.compile(r"^(statement|gap|background) (\d+) ")

PLAN_INSTRUCTIONS = """\
You plan how to answer a medical question with read-only tools. Do not answer it yet.
Return a plan of 1 to {max_sub} sub-questions. For each sub-question give its text, its
kind and the names of the tools it needs. The kinds are literature, drug_fact,
label_change, trial, safety, ontology and model_only. Name at most {max_hops} tools in the
whole plan.
Name as few tools as the question needs. One or two is usual.
Use memory for medical language and explanation: what a finding, disease or process is,
how a mechanism works, why something happens. Use a lookup for anything that is quoted,
cited, exact or current: a term id, a code, a dose, a date, a count, a label text, a study
result, an approval or a recent change. A question that asks only for explanation gets one
sub-question of kind model_only with no tools. When the question needs an exact value from
a source that no tool below covers, also give one sub-question of kind model_only with no
tools: the answer then says that the value is not available.

Tools:
{tools}

A literature question: translate_question, then one search tool: search_passages, or
literature_by_terms with descriptor UIs that translate_question returns. A drug question:
resolve_entity first; the other drug tools take a substance_key that resolve_entity
returns. An ontology question: find_terms with the medical name of the concept when you
know it, the most specific name first (for example the neonatal form of a finding). When
find_terms gives no conclusive match, call it again with the broader medical name, then
with the described words. When find_terms gives close matches, do not call it again:
choose the term whose label fits the question."""

ANSWER_INSTRUCTIONS = """\
Answer the medical question with the tools. Follow this plan:
{plan}

Rules:
- Use only ids, substance keys and descriptor UIs that earlier tool results of this run
  gave. Give at most {max_descriptors} descriptor UIs to one search.
- Every statement cites at least one id, exactly as a tool result gives it (for example
  pmcid:PMC123#4). Cite ids from tool results only.
- Never write a number, date or id that the cited result does not state. Keep each
  statement to what its cited result says.
- List every gap note of the tool results in gaps. A gap note starts with one of: {gaps}.
- Put general medical knowledge that no tool result states in background, without ids,
  quotes from tool results. Background is never cited and never replaces a cited
  statement.
- Background may hold general medical values (for example a threshold). It gives no code
  or id, and no number that a tool result of this run states: such a number is cited, not
  put in background. Names may hold digits (for example IL-18, CYP3A4, type 2 diabetes).
- For an ontology element, cite its term id exactly as find_terms gives it. When
  find_terms gives close matches, choose the term whose label fits the question and
  cite it, or give no_supported_answer when none fits. When find_terms gives no
  conclusive match, say so in gaps. List a close matches note in gaps either way.
- Write each statement once. Do not repeat a statement or a citation.
- Call only the tools that the plan names. Call each search tool at most twice for one
  sub-question; then answer with what the results give.
- When the plan names no tools and the question needs an exact value (a code, id, dose,
  date or count), give status no_supported_answer, no statements, a gap that says no
  source of this run gives the value, and, if useful, background that explains the concept
  without the value.
- When the tool results do not answer the question, give status no_supported_answer, no
  statements, and the gaps."""


class RunOverTime(Exception):
    """The wall clock of the question ran out."""


@dataclass
class RunResult:
    status: Status
    final: FinalAnswer | None
    trace: Trace
    seconds: float
    # Capture mode (``verify`` only): the OpenAI chat messages of each step that ran,
    # keys ``plan`` and ``answer``, failed output attempts stripped.
    messages: dict[str, list[dict]] | None = None


def _scrub(text: str, settings: Any) -> str:
    """``text`` without the teacher API key: a server may echo it in an error."""
    key = getattr(settings, "teacher_api_key", None)
    return text.replace(key, "[key]") if key else text


def _first_line(exc: BaseException) -> str:
    return (str(exc).strip().splitlines() or [type(exc).__name__])[0].strip()


def _leaves(exc: BaseException) -> list[BaseException]:
    """``exc``, or the exceptions inside it when it is an exception group (concurrent tool
    calls). Read by its ``exceptions`` tuple, so the code also loads on Python 3.10."""
    inner = getattr(exc, "exceptions", None)
    if isinstance(inner, tuple) and all(isinstance(e, BaseException) for e in inner):
        return [leaf for sub in inner for leaf in _leaves(sub)]
    return [exc]


# Exceptions that end a run with status ``limit``: the usage limits, the wall clock, and
# the timeout of one model request (``harness_request_timeout_s``: the transport timeout
# ``ModelTimeoutError``, or a ``request_timeout`` model setting ``ModelRequestTimeout``).
OVER_CONTEXT_MARK = "exceed_context_size"
LIMIT_EXCEPTIONS: tuple[type[BaseException], ...] = (
    UsageLimitExceeded,
    RunOverTime,
    ModelTimeoutError,
    ModelRequestTimeout,
)


def _limit_of(exc: BaseException) -> BaseException | None:
    """The limit exception (``LIMIT_EXCEPTIONS``) in ``exc``, if any."""
    return next((e for e in _leaves(exc) if isinstance(e, LIMIT_EXCEPTIONS)), None)


def _is_over_context(exc: BaseException) -> bool:
    """True when a model request was rejected because the context was too long: the
    server error type ``exceed_context_size`` is in the text or the body of ``exc``."""
    for e in _leaves(exc):
        if OVER_CONTEXT_MARK in f"{e} {getattr(e, 'body', '')!s}":
            return True
    return False


def _first_doc_line(func: Callable[..., Any]) -> str:
    return ((func.__doc__ or "").strip().splitlines() or [""])[0].strip()


class _Redactor:
    """What the trace keeps of a text: all of it (``verify``), or a label and an HMAC
    (``ask``)."""

    def __init__(self, mode: Mode, key: str | None) -> None:
        self.full = mode == "verify"
        self._key = (key or "").encode("utf-8")

    def hmac(self, text: str) -> str:
        return hmac.new(self._key, text.encode("utf-8"), hashlib.sha256).hexdigest()

    def digest(self, digest: str) -> str:
        """The digest of a tool result as the trace keeps it: the SHA-256 digest
        (``verify``), or an HMAC of it with the run key (``ask``), so a guessed result
        cannot be confirmed without the key."""
        return digest if self.full else self.hmac(digest)

    def text(self, value: str, label: str = "text") -> Any:
        return value if self.full else {"label": label, "hmac": self.hmac(value)}

    def note(self, note: str) -> Any:
        if self.full:
            return note
        stripped = note.strip()
        label = next((p for p in (*GAP_PREFIXES, *NOTE_LABELS) if stripped.startswith(p)), "note")
        return {"label": label, "hmac": self.hmac(note)}

    def args(self, args: dict[str, Any]) -> dict[str, Any]:
        if self.full:
            return dict(args)
        return {
            k: self.text(str(v), k) if k in FREE_TEXT_ARGS and v is not None else v
            for k, v in args.items()
        }

    def check_messages(self, messages: list[str]) -> list[Any]:
        if self.full:
            return list(messages)
        out = []
        for msg in messages:
            m = _FINDING_NO.match(msg)
            labels = problem_labels(msg) or ["other"]
            where = m.group(1) if m else "statement"
            out.append({where: int(m.group(2)) if m else None, "problems": labels})
        return out


class _Run:
    """The state of one question run: limits, clock, store, trace and redaction."""

    def __init__(
        self,
        question: str,
        settings: Any,
        mode: Mode,
        clock: Callable[[], float],
        trace: Trace,
        capture: bool = False,
    ) -> None:
        self.question = question
        self.capture = capture
        # Capture mode: the instructions and the PydanticAI messages of each step.
        self.instructions: dict[str, str] = {}
        self.step_messages: dict[str, list[Any]] = {}
        self.settings = settings
        self.clock = clock
        self.start = clock()
        self.deadline = self.start + settings.qa_question_time_s
        self.trace = trace
        self.redact = _Redactor(mode, settings.qa_hmac_key)
        self.store = EvidenceStore()
        self.usage = RunUsage()
        self.limits = UsageLimits(
            request_limit=settings.qa_max_requests,
            tool_calls_limit=settings.harness_max_tool_calls,
        )
        # Above any count the request and tool-call limits allow, so the usage limit, not
        # a framework retry budget, ends a run that keeps failing.
        budget = settings.qa_max_requests * max(settings.harness_max_tool_calls, 1) + 1
        self.retries = {"tools": budget, "output": budget}
        self._calls_seen = 0
        self.answer_rejections = 0

    # -- clock -----------------------------------------------------------------------
    def check_clock(self) -> None:
        if self.clock() > self.deadline:
            raise RunOverTime(f"limit: wall clock {self.settings.qa_question_time_s} s")

    # -- trace -----------------------------------------------------------------------
    def flush_calls(self) -> None:
        """Trace the tool calls the store recorded since the last flush."""
        calls = self.store.calls()
        for c in calls[self._calls_seen :]:
            self.trace.event(
                "tool_call",
                tool=c["tool"],
                args=self.redact.args(c["args"]),
                digest=self.redact.digest(c["digest"]),
                notes=[self.redact.note(n) for n in c["notes"]],
                tool_ms=c["ms"],
            )
        self._calls_seen = len(calls)

    def model_request(self, step: str, response: Any, ms: float) -> None:
        usage = getattr(response, "usage", None)
        self.trace.event(
            "model_request",
            step=step,
            request_ms=ms,
            input_tokens=getattr(usage, "input_tokens", None),
            output_tokens=getattr(usage, "output_tokens", None),
            model=getattr(response, "model_name", None),
        )

    def retries_in(self, step: str, messages: list[Any]) -> None:
        """Trace the retry prompts the framework sent to the model (bad tool arguments,
        unknown tool names, refused calls, failed output checks)."""
        for message in messages:
            if not isinstance(message, ModelRequest):
                continue
            for part in message.parts:
                retried = isinstance(part, RetryPromptPart) or (
                    getattr(part, "outcome", None) == "retried"
                )
                if not retried:
                    continue
                content = part.content
                text = content if isinstance(content, str) else json.dumps(content, default=str)
                tool = getattr(part, "tool_name", None)
                if not self.redact.full and tool is not None and tool not in _KNOWN_TOOLS:
                    tool = "unknown"  # a name the model made up is model text
                self.trace.event(
                    "retry",
                    step=step,
                    tool=tool,
                    message=self.redact.text(text, "retry"),
                )

    # -- tools -----------------------------------------------------------------------
    def tool(self, tools: QATools, name: str) -> Tool:
        """``QATools.<name>`` as a PydanticAI tool: the wall clock is checked first, and a
        ``ToolRefused`` goes back to the model as a retry with its message."""
        method = getattr(tools, name)

        @functools.wraps(method)
        def call(*args: Any, **kwargs: Any) -> Any:
            self.check_clock()
            try:
                return method(*args, **kwargs)
            except ToolRefused as exc:
                self.trace.event(
                    "tool_refused", tool=name, message=self.redact.text(str(exc), "refused")
                )
                raise ModelRetry(str(exc)) from exc

        return Tool(call, takes_ctx=False, name=name, description=method.__doc__)

    # -- steps -----------------------------------------------------------------------
    async def drive(self, agent: Agent, prompt: str, step: str) -> Any:
        """Run ``agent`` node by node: the clock before each node, the timing of each
        model request, the tool calls after each node."""
        async with agent.iter(
            prompt, usage_limits=self.limits, usage=self.usage, retries=self.retries
        ) as run:
            try:
                node = run.next_node
                while not Agent.is_end_node(node):
                    self.check_clock()
                    t0 = time.perf_counter()
                    remaining = max(self.deadline - self.clock(), 0.0)
                    try:
                        nxt = await asyncio.wait_for(run.next(node), timeout=remaining)
                    except TimeoutError as exc:
                        raise RunOverTime(
                            f"limit: wall clock {self.settings.qa_question_time_s} s"
                        ) from exc
                    ms = round((time.perf_counter() - t0) * 1000, 1)
                    if Agent.is_model_request_node(node) and Agent.is_call_tools_node(nxt):
                        self.model_request(step, nxt.model_response, ms)
                    self.flush_calls()
                    node = nxt
                result = run.result
                assert result is not None  # an end node has a result
                return result.output
            finally:
                messages = run.all_messages()
                if self.capture:
                    self.step_messages[step] = list(messages)
                self.retries_in(step, messages)
                self.flush_calls()


def plan_instructions(settings: Any) -> str:
    """The system message of the plan step, as ``_plan_agent`` sends it."""
    tool_lines = "\n".join(
        f"- {name}: {_first_doc_line(getattr(QATools, name))}" for name in ALLOWED_TOOLS
    )
    return PLAN_INSTRUCTIONS.format(
        max_sub=settings.qa_max_subquestions, max_hops=settings.qa_max_hops, tools=tool_lines
    )


def answer_instructions(plan_json: str, settings: Any) -> str:
    """The system message of the answer step for ``plan_json`` (the plan as
    ``Plan.model_dump_json(indent=1)``), as ``_answer_agent`` sends it."""
    return ANSWER_INSTRUCTIONS.format(
        plan=plan_json,
        max_descriptors=settings.qa_max_descriptors,
        gaps=", ".join(GAP_PREFIXES),
    )


def _plan_agent(r: _Run, model: Any) -> Agent:
    s = r.settings
    instructions = plan_instructions(s)
    r.instructions["plan"] = instructions
    agent: Agent = Agent(model, output_type=Plan, instructions=instructions)

    @agent.output_validator
    def _check(plan: Plan) -> Plan:
        problems = check_plan(
            plan, set(ALLOWED_TOOLS), s.qa_max_subquestions, s.qa_max_hops, question=r.question
        )
        r.trace.event("plan_check", passed=not problems, messages=r.redact.check_messages(problems))
        if problems:
            raise ModelRetry("\n".join(problems))
        return plan

    return agent


def _answer_agent(r: _Run, model: Any, tools: QATools, plan: Plan) -> Agent:
    s = r.settings
    instructions = answer_instructions(plan.model_dump_json(indent=1), s)
    r.instructions["answer"] = instructions
    agent: Agent = Agent(
        model,
        output_type=Answer,
        tools=[r.tool(tools, name) for name in ALLOWED_TOOLS],
        instructions=instructions,
    )

    @agent.output_validator
    def _check(answer: Answer) -> Answer:
        messages = check_answer(
            answer,
            r.store,
            r.question,
            s.qa_support_min_overlap,
        )
        last = r.answer_rejections >= s.qa_answer_retries
        r.trace.event(
            "answer_check",
            attempt=r.answer_rejections + 1,
            passed=not messages,
            accepted=not messages or last,
            messages=r.redact.check_messages(messages),
        )
        if messages and not last:
            r.answer_rejections += 1
            raise ModelRetry("\n".join(messages))
        return answer

    return agent


def _trace_plan(r: _Run, plan: Plan) -> None:
    if r.redact.full:
        r.trace.event("plan", plan=plan.model_dump())
    else:
        subs = [{"kind": s.kind, "tools": list(s.tools)} for s in plan.subquestions]
        r.trace.event("plan", plan={"subquestions": subs})


def _trace_final(r: _Run, final: FinalAnswer) -> None:
    red = r.redact
    if red.full:
        r.trace.event(
            "final",
            status=final.status,
            statements=final.statements,
            removed=final.removed,
            gaps=final.gaps,
            gaps_added=final.gaps_added,
            gaps_removed=final.gaps_removed,
            background=final.background,
            background_removed=final.background_removed,
            text=final.text,
        )
        return
    removed = [
        {
            "index": x["index"],
            # A cite that is not an evidence id of the run is model text.
            "cites": [c if r.store.get(c) is not None else red.text(c, "cite") for c in x["cites"]],
            "problems": [p["problems"] for p in red.check_messages(x["problems"])],
        }
        for x in final.removed
    ]
    r.trace.event(
        "final",
        status=final.status,
        statements=[{"cites": s["cites"]} for s in final.statements],
        removed=removed,
        gaps=[red.note(g) if g != REMOVED_GAP else g for g in final.gaps],
        gaps_added=[red.note(g) if g != REMOVED_GAP else g for g in final.gaps_added],
        gaps_removed=[
            {
                "index": x["index"],
                "problems": [p["problems"] for p in red.check_messages(x["problems"])],
            }
            for x in final.gaps_removed
        ],
        # Background is model text: only counts are stored in ask mode.
        background_count=len(final.background),
        background_removed=len(final.background_removed),
    )


def _snapshot(
    settings: Any, model: Any, mode: Mode, today: date, server: dict[str, Any] | None
) -> dict[str, Any]:
    return {
        "mode": mode,
        "run_date": today.isoformat(),
        "framework": f"pydantic-ai {pydantic_ai.__version__}",
        "model_class": type(model).__name__,
        "model_name": getattr(model, "model_name", None),
        "sampling": dict(MODEL_SETTINGS),
        "settings": {name: getattr(settings, name) for name in SNAPSHOT_FIELDS},
        "server": server,
    }


def run_question(
    question: str,
    *,
    settings: Any,
    model: Any,
    tools_factory: ToolsFactory,
    today: date,
    mode: Mode,
    clock: Callable[[], float] = time.monotonic,
    server: dict[str, Any] | None = None,
    capture: bool = False,
) -> RunResult:
    """Run one question: plan, answer with the tools, checks, ``finalize``. Never raises
    for a model or tool failure: the status says what happened and the trace has the
    detail. ``server`` (what ``check_server`` returned) goes into the settings snapshot.
    ``capture`` (``verify`` only) sets ``RunResult.messages``: the OpenAI chat messages of
    each step that ran (see ``capture``); a run that ended early has the steps it reached."""
    if mode not in ("ask", "verify"):
        raise ValueError(f"mode must be ask or verify, not {mode!r}")
    if capture and mode != "verify":
        raise ValueError("capture needs verify mode: ask mode keeps no question text")
    if mode == "ask" and len(settings.qa_hmac_key or "") < HMAC_KEY_MIN_CHARS:
        raise ValueError(
            f"ask mode needs EPISTEME_QA_HMAC_KEY of at least {HMAC_KEY_MIN_CHARS} characters"
        )
    trace = Trace()
    r = _Run(question, settings, mode, clock, trace, capture=capture)
    trace.event("settings", **_snapshot(settings, model, mode, today, server))
    if r.redact.full:
        trace.event("question", text=question)
    else:
        trace.event("question", hmac=r.redact.hmac(question))

    status: Status = "error"
    final: FinalAnswer | None = None
    try:
        tools = tools_factory(r.store)
        tools.question = question

        async def both_steps() -> Answer:
            # One event loop for both steps: the HTTP client of the model is bound to it.
            plan = await r.drive(_plan_agent(r, model), question, "plan")
            _trace_plan(r, plan)
            answer_agent = _answer_agent(r, model, tools, plan)
            return await r.drive(answer_agent, question, "answer")

        answer = asyncio.run(both_steps())
        final = finalize(
            answer,
            r.store,
            question,
            settings.qa_support_min_overlap,
        )
        _trace_final(r, final)
        status = final.status  # type: ignore[assignment]
    except BaseException as exc:  # noqa: BLE001 - every failure becomes a status
        if isinstance(exc, KeyboardInterrupt | SystemExit):
            raise
        limit = _limit_of(exc)
        if limit is not None:
            status = "limit"
            trace.event("limit", type=type(limit).__name__, reason=_first_line(limit))
        elif _is_over_context(exc):
            status = "over_context"
            trace.event("over_context", type=type(exc).__name__, reason=_first_line(exc)[:200])
        else:
            status = "error"
            message = _scrub(_first_line(exc), settings)
            trace.event("error", type=type(exc).__name__, message=r.redact.text(message, "error"))
    finally:
        r.flush_calls()
    seconds = round(clock() - r.start, 3)
    trace.event(
        "status",
        status=status,
        seconds=seconds,
        requests=r.usage.requests,
        tool_calls=r.usage.tool_calls,
        input_tokens=r.usage.input_tokens,
        output_tokens=r.usage.output_tokens,
    )
    messages = None
    if capture:
        # Outside the status ``try``: a conversion fault is a bug, not a run status.
        messages = {
            step: strip_failed_attempts(
                to_openai_messages(r.instructions[step], msgs, model_name=settings.harness_model)
            )
            for step, msgs in r.step_messages.items()
        }
    return RunResult(status=status, final=final, trace=trace, seconds=seconds, messages=messages)


def reader_tools_factory(db: Any, settings: Any, today: date, log_dir: Path | None) -> ToolsFactory:
    """A ``tools_factory`` over one ``ReaderDB``: the same instance backs the public calls
    (``PublicReader``) and the passage search (``QuestionService``), so a run has one
    connection and one lock. The ``QuestionService`` is made once and serves every
    question the factory is used for (``verify`` runs the whole set with one factory, so
    the re-rank model loads once; controller ruling R14). ``log_dir`` takes the question
    log of ``translate_question``; ``None`` (``ask`` mode) keeps no log."""
    from episteme.reference.question_mcp import QuestionService

    service = QuestionService(db, log_dir, settings=lambda: settings)
    reader = PublicReader(db)

    def factory(store: EvidenceStore) -> QATools:
        return QATools(reader, service, store, settings, today)

    return factory
