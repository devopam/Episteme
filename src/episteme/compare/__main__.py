"""Command line of the comparison with contemporary models.

``python -m episteme.compare <command> --root DIR`` where DIR is the comparison root:
``DIR/<contestant>/verify/results.json``, ``DIR/<contestant>/mcq/<benchmark>.json``,
``DIR/spend.jsonl`` (one ledger, cap ``compare_budget_usd``) and ``DIR/comparison.md``.

Commands: ``models`` (list the API model ids and prices, no key, no cost), ``verify``,
``mcq``, ``mcq-reparse`` (read the stored MCQ replies again, no call), ``mcq-retry`` (ask
again the MCQ rows cut at the token limit with no answer), ``mcq-lookups`` (our model with
database lookups on an MCQ sample, spec section 11; rows of contestant ``ours-r3-lookups``),
``ours`` (re-score the traces of our own run), ``report`` and ``spent``.
``mcq-reparse`` and ``mcq-retry`` accept ``--contestant ours-r3-lookups``: the retry asks
through the ``ours-r3`` endpoint and sends the stored prompt with the findings.
Exit codes: 0 done; 1 ``models`` found a missing id; 2 budget stop; 3 input error (one
line on stderr that names no secret; for ``mcq-lookups`` also a model server that is not
ready or a reader database that cannot open); 4 the run stopped on repeated errors
(``EPISTEME_COMPARE_MAX_CONSECUTIVE_ERRORS`` in a row) or on HTTP 401, 402 or 403.
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any, TextIO

from episteme import config
from episteme.compare.client import BudgetStop, Ledger, client_for, load_contestants
from episteme.compare.lookups import (
    LOOKUPS,
    all_tool_calls_failed,
    draw_sample,
    run_mcq_lookups,
)
from episteme.compare.mcq import reparse_mcq, retry_cut_mcq, run_mcq_letter
from episteme.compare.ours import CONTESTANT as OURS
from episteme.compare.ours import rescore_ours
from episteme.compare.report import render_report, spend_by_contestant
from episteme.compare.verify import run_verify, write_results
from episteme.harness.qa.build_facts import load_set
from episteme.harness.qa.judge import judge_answer
from episteme.train.mcq import load_items

_JUDGE_PROMPT_TOKENS = 1500
_STOP_EXIT = {"budget": 2, "errors": 4, "auth": 4}


def _session() -> Any:
    """HTTP session for ``models``; ``requests`` is imported here (CI has none)."""
    import requests

    return requests.Session()


def _teacher(settings: Any) -> Any:
    from episteme.sft.teacher import Teacher

    return Teacher.from_settings(settings)


def check_judge_settings(settings: Any) -> None:
    """Refuse a missing endpoint or key, or a key that cannot be a header value.

    The messages name env keys, never values."""
    if not settings.teacher_base_url:
        raise ValueError("TEACHER_BASE_URL is not set (scripts/data/_lib/sources.env)")
    key = settings.teacher_api_key
    if not key or not key.strip():
        raise ValueError("EPISTEME_TEACHER_API_KEY is not set")
    if not key.isascii() or not key.isprintable() or any(ch.isspace() for ch in key):
        raise ValueError("EPISTEME_TEACHER_API_KEY has whitespace, control or non-ASCII characters")


def make_judge(
    settings: Any,
    ledger: Ledger,
    *,
    teacher_factory: Callable[[Any], Any] = _teacher,
    judge_fn: Callable[..., dict] = judge_answer,
) -> Callable[[dict, str], bool | None]:
    """The real judge: the teacher is built at the first judged row; each call is checked
    against and booked in the ledger as contestant ``judge``."""
    price = settings.teacher_usd_per_m_tokens
    estimate = (settings.judge_max_tokens + _JUDGE_PROMPT_TOKENS) * price / 1e6
    state: dict[str, Any] = {}

    def judge(entry: dict, text: str) -> bool | None:
        ledger.check(estimate)
        if "teacher" not in state:
            check_judge_settings(settings)
            state["teacher"] = teacher_factory(settings)
        teacher = state["teacher"]
        before = teacher.used_tokens
        try:
            result = judge_fn(
                entry,
                text,
                teacher,
                max_tokens=settings.judge_max_tokens,
                temperature=settings.judge_temperature,
            )
        except ValueError:
            raise RuntimeError("judge call rejected (check EPISTEME_TEACHER_API_KEY)") from None
        except Exception as exc:
            if type(exc).__name__.startswith("InvalidHeader"):
                raise RuntimeError(
                    "judge call rejected: invalid header (check EPISTEME_TEACHER_API_KEY)"
                ) from None
            raise
        finally:
            spent = (teacher.used_tokens - before) * price / 1e6
            if spent > 0:
                ledger.add("judge", entry["id"], spent)
        return result["ok"]

    return judge


def _contestant(name: str) -> Any:
    table = load_contestants()
    if name not in table:
        raise ValueError(f"unknown contestant {name!r}; one of {sorted(table)}")
    return table[name]


def _mcq_target(name: str) -> tuple[str, Any]:
    """(file contestant, client contestant): the lookup rows are asked through ``ours-r3``."""
    if name == LOOKUPS:
        return LOOKUPS, _contestant(OURS)
    contestant = _contestant(name)
    return contestant.name, contestant


def _open_reader_db(settings: Any, make: Callable[[Any], Any] | None = None) -> Any:
    """The reader database of the harness, opened now: ``ReaderDB`` connects only at its
    first call, and a database that cannot open would turn every harness run into an error
    row. A failed open raises ``RuntimeError`` (exit 3) with the first line of the error."""
    if make is None:
        from episteme.harness.qa.__main__ import _default_db as make
    db = make(settings)
    try:
        db._rows("SELECT 1", ())
    except Exception as exc:
        db.close()
        line = (str(exc).strip().splitlines() or [type(exc).__name__])[0]
        raise RuntimeError(f"reader database cannot open: {line}") from None
    return db


def _norm_url(url: str | None) -> str:
    """A base URL for comparison: no trailing "/", lower case, ``localhost`` as 127.0.0.1."""
    from urllib.parse import urlsplit, urlunsplit

    parts = urlsplit((url or "").strip().rstrip("/").lower())
    host = parts.hostname or ""
    if host == "localhost":
        host = "127.0.0.1"
    netloc = f"{host}:{parts.port}" if parts.port else host
    return urlunsplit((parts.scheme, netloc, parts.path.rstrip("/"), parts.query, ""))


def check_same_model(settings: Any, contestant: Any) -> None:
    """Refuse (ValueError, exit 3) when step 1 (harness settings) and step 2 (the contestant)
    of ``mcq-lookups`` would not ask the same model on the same server."""
    if settings.harness_model != contestant.model:
        raise ValueError(
            f"EPISTEME_HARNESS_MODEL is {settings.harness_model!r} but contestant "
            f"{contestant.name} uses model {contestant.model!r}; set them the same"
        )
    if _norm_url(settings.harness_base_url) != _norm_url(contestant.base_url):
        raise ValueError(
            f"EPISTEME_HARNESS_BASE_URL is {settings.harness_base_url!r} but contestant "
            f"{contestant.name} uses base_url {contestant.base_url!r}; set them the same"
        )


def _harness() -> dict[str, Callable[..., Any]]:
    """The harness parts of ``mcq-lookups`` (imported here: the harness pulls in its model
    and database stack)."""
    from episteme.harness.qa.model import build_model, check_server
    from episteme.harness.qa.run import run_question

    return {
        "check": check_server,
        "model_factory": build_model,
        "db_factory": _open_reader_db,
        "run": run_question,
    }


def _ledger(root: Path, settings: Any) -> Ledger:
    return Ledger(root / "spend.jsonl", settings.compare_budget_usd)


def _cmd_verify(args: argparse.Namespace, settings: Any, out: TextIO) -> int:
    root = Path(args.root)
    contestant = _contestant(args.contestant)
    entries = load_set(args.set)
    if not args.no_judge:
        check_judge_settings(settings)
    ledger = _ledger(root, settings)
    client = client_for(contestant, settings, ledger)
    judge = None if args.no_judge else make_judge(settings, ledger)
    summary = run_verify(
        entries,
        client,
        root / contestant.name / "verify",
        judge=judge,
        max_tokens=settings.compare_max_tokens,
        limit=args.limit,
        max_consecutive_errors=settings.compare_max_consecutive_errors,
    )
    print(f"verify {contestant.name}: {summary}", file=out)
    return _STOP_EXIT.get(summary.get("stopped"), 0)


def _mcq_items(args: argparse.Namespace) -> list:
    kwargs = {"cop_base": args.cop_base} if args.benchmark == "medmcqa" else {}
    return load_items(args.benchmark, Path(args.data), **kwargs)


_HARNESS_STATUSES = ("answered", "no_supported_answer", "limit", "over_context", "error")


def _print_mcq(
    name: str, payload: dict, benchmark: str, out: TextIO, *, harness: bool = False
) -> None:
    line = (
        f"mcq {name} {benchmark}: n={payload['n']}"
        f" accuracy={payload['accuracy_percent']}% no_answer={payload['no_answer']}"
        f" retried={payload.get('retried', 0)}"
    )
    if harness:
        counts = Counter(r.get("harness_status") for r in payload["rows"] if "harness_status" in r)
        names = list(_HARNESS_STATUSES) + sorted(
            str(k) for k in counts if k not in _HARNESS_STATUSES
        )
        line += " harness=" + ",".join(f"{k}:{counts.get(k, 0)}" for k in names)
        steps = [r for r in payload["rows"] if "harness_status" in r]
        calls = sum(int(r.get("tool_calls") or 0) for r in steps)
        errored = sum(int(r.get("tool_errors") or 0) for r in steps)
        failed = sum(all_tool_calls_failed(r) for r in steps)
        line += f" tool_errors={errored}/{calls} all_tool_calls_failed={failed}"
        line += f" stopped={payload.get('stopped')}"
    print(line, file=out)


def _cmd_mcq(args: argparse.Namespace, settings: Any, out: TextIO) -> int:
    root = Path(args.root)
    contestant = _contestant(args.contestant)
    items = _mcq_items(args)
    client = client_for(contestant, settings, _ledger(root, settings))
    payload = run_mcq_letter(
        args.benchmark,
        items,
        client,
        root / contestant.name / "mcq",
        max_tokens=settings.compare_mcq_max_tokens,
        limit=args.limit,
        max_consecutive_errors=settings.compare_max_consecutive_errors,
    )
    _print_mcq(contestant.name, payload, args.benchmark, out)
    return _STOP_EXIT.get(payload.get("stopped"), 0)


def _cmd_mcq_reparse(args: argparse.Namespace, settings: Any, out: TextIO) -> int:
    root = Path(args.root)
    name, _ = _mcq_target(args.contestant)
    payload = reparse_mcq(args.benchmark, _mcq_items(args), root / name / "mcq", contestant=name)
    _print_mcq(name, payload, args.benchmark, out)
    return 0


def _cmd_mcq_retry(args: argparse.Namespace, settings: Any, out: TextIO) -> int:
    root = Path(args.root)
    name, contestant = _mcq_target(args.contestant)
    items = _mcq_items(args)
    client = client_for(contestant, settings, _ledger(root, settings))
    payload = retry_cut_mcq(
        args.benchmark,
        items,
        client,
        root / name / "mcq",
        cut_tokens=settings.compare_mcq_max_tokens,
        max_tokens=settings.compare_mcq_retry_max_tokens,
        max_consecutive_errors=settings.compare_max_consecutive_errors,
        name=name,
    )
    _print_mcq(name, payload, args.benchmark, out)
    return _STOP_EXIT.get(payload.get("stopped"), 0)


def _cmd_mcq_lookups(args: argparse.Namespace, settings: Any, out: TextIO) -> int:
    from episteme.harness.qa.model import ServerNotReady

    root = Path(args.root)
    contestant = _contestant(OURS)
    check_same_model(settings, contestant)
    items = draw_sample(
        args.benchmark,
        _mcq_items(args),
        Path(args.data),
        root,
        size=settings.compare_lookup_sample,
        seed=settings.compare_lookup_seed,
    )
    client = client_for(contestant, settings, _ledger(root, settings))
    try:
        payload = run_mcq_lookups(
            args.benchmark,
            items,
            client,
            root,
            settings=settings,
            **_harness(),
            today=date.today(),
            max_tokens=settings.compare_mcq_max_tokens,
            max_consecutive_errors=settings.compare_max_consecutive_errors,
        )
    except ServerNotReady as exc:
        raise RuntimeError(f"model server not ready: {exc}") from None
    _print_mcq(LOOKUPS, payload, args.benchmark, out, harness=True)
    return _STOP_EXIT.get(payload.get("stopped"), 0)


def _cmd_ours(args: argparse.Namespace, settings: Any, out: TextIO) -> int:
    payload = rescore_ours(Path(args.results), load_set(args.set))
    dest = Path(args.root) / LOOKUPS / "verify"  # the A40 runs used lookups
    write_results(dest, payload)
    print(f"ours: wrote {dest / 'results.json'}: {payload['summary']}", file=out)
    return 0


def _cmd_report(args: argparse.Namespace, settings: Any, out: TextIO) -> int:
    root = Path(args.root)
    text = render_report(
        root,
        set_entries=load_set(args.set),
        logprob_dir=Path(args.logprob_dir) if args.logprob_dir else None,
    )
    root.mkdir(parents=True, exist_ok=True)
    (root / "comparison.md").write_text(text, encoding="utf-8")
    print(f"report: wrote {root / 'comparison.md'}", file=out)
    return 0


def _cmd_spent(args: argparse.Namespace, settings: Any, out: TextIO) -> int:
    by = spend_by_contestant(Path(args.root) / "spend.jsonl")
    print(f"total: {sum(by.values()):.6f} USD (cap {settings.compare_budget_usd} USD)", file=out)
    for name in sorted(by):
        print(f"  {name}: {by[name]:.6f} USD", file=out)
    return 0


def _per_million(value: Any) -> str:
    try:
        return f"{float(value) * 1e6:g}"
    except (TypeError, ValueError):
        return "?"


def _cmd_models(args: argparse.Namespace, settings: Any, out: TextIO) -> int:
    table = load_contestants()
    names = (
        [n for n, c in table.items() if c.endpoint == "api"]
        if args.contestant == "all"
        else [args.contestant]
    )
    api = [_contestant(n) for n in names]
    api = [c for c in api if c.endpoint == "api"]
    if not settings.compare_base_url:
        raise ValueError("COMPARE_BASE_URL is not set (scripts/data/_lib/sources.env)")
    resp = _session().get(settings.compare_base_url.rstrip("/") + "/models", timeout=60)
    resp.raise_for_status()
    listed = {m.get("id"): m for m in resp.json().get("data", []) if isinstance(m, dict)}
    missing = 0
    for c in api:
        m = listed.get(c.model)
        if m is None:
            missing += 1
            print(f"{c.name}: missing ({c.model})", file=out)
            continue
        p = m.get("pricing") or {}
        print(
            f"{c.name}: found ({c.model}) listed USD per million tokens:"
            f" in {_per_million(p.get('prompt'))}, out {_per_million(p.get('completion'))};"
            f" file: in {c.usd_in_per_m:g}, out {c.usd_out_per_m:g}",
            file=out,
        )
    return 1 if missing else 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m episteme.compare")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("models", help="check the API model ids and prices (no key, no cost)")
    p.add_argument("--contestant", default="all")
    p = sub.add_parser("verify", help="run the verify set for one contestant")
    p.add_argument("--contestant", required=True)
    p.add_argument("--set", required=True)
    p.add_argument("--root", required=True)
    p.add_argument("--limit", type=int)
    p.add_argument("--no-judge", action="store_true")
    p = sub.add_parser("mcq", help="run one MCQ benchmark by the letter method")
    p.add_argument("--contestant", required=True)
    p.add_argument("--benchmark", required=True, choices=["medqa", "medmcqa", "pubmedqa"])
    p.add_argument("--data", required=True)
    p.add_argument("--root", required=True)
    p.add_argument("--limit", type=int)
    p.add_argument("--cop-base", type=int, default=1, choices=[0, 1])
    p = sub.add_parser("mcq-reparse", help="read the stored MCQ replies again (no call)")
    p.add_argument("--contestant", required=True)
    p.add_argument("--benchmark", required=True, choices=["medqa", "medmcqa", "pubmedqa"])
    p.add_argument("--data", required=True)
    p.add_argument("--root", required=True)
    p.add_argument("--cop-base", type=int, default=1, choices=[0, 1])
    p = sub.add_parser(
        "mcq-retry", help="ask again the MCQ rows cut at the token limit with no answer"
    )
    p.add_argument("--contestant", required=True)
    p.add_argument("--benchmark", required=True, choices=["medqa", "medmcqa", "pubmedqa"])
    p.add_argument("--data", required=True)
    p.add_argument("--root", required=True)
    p.add_argument("--cop-base", type=int, default=1, choices=[0, 1])
    p = sub.add_parser(
        "mcq-lookups", help="our model with database lookups on an MCQ sample (local only)"
    )
    p.add_argument("--benchmark", required=True, choices=["medqa", "medmcqa", "pubmedqa"])
    p.add_argument("--data", required=True)
    p.add_argument("--root", required=True)
    p.add_argument("--cop-base", type=int, default=1, choices=[0, 1])
    p = sub.add_parser("ours", help="re-score our own harness results")
    p.add_argument("--results", required=True)
    p.add_argument("--set", required=True)
    p.add_argument("--root", required=True)
    p = sub.add_parser("report", help="write comparison.md")
    p.add_argument("--root", required=True)
    p.add_argument("--set", required=True)
    p.add_argument("--logprob-dir")
    p = sub.add_parser("spent", help="print the ledger total")
    p.add_argument("--root", required=True)
    return parser


_COMMANDS = {
    "models": _cmd_models,
    "verify": _cmd_verify,
    "mcq": _cmd_mcq,
    "mcq-reparse": _cmd_mcq_reparse,
    "mcq-retry": _cmd_mcq_retry,
    "mcq-lookups": _cmd_mcq_lookups,
    "ours": _cmd_ours,
    "report": _cmd_report,
    "spent": _cmd_spent,
}


def main(
    argv: list[str] | None = None, out: TextIO | None = None, err: TextIO | None = None
) -> int:
    out, err = out or sys.stdout, err or sys.stderr
    args = _parser().parse_args(argv)
    try:
        return _COMMANDS[args.cmd](args, config.get_settings(), out)
    except BudgetStop:
        print("compare: budget stop (USD cap reached)", file=err)
        return 2
    except (ValueError, OSError, KeyError, RuntimeError) as exc:
        print(f"compare: {type(exc).__name__}: {exc}"[:300], file=err)
        return 3


if __name__ == "__main__":
    sys.exit(main())
