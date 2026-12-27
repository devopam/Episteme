"""``python -m episteme.sft``: SFT data steps that have no module of their own.

``reuse`` (round 3 step 2): filter the round 2 teacher records with the round 3 rules, put
in the current system prompts, and with ``--probe`` re-run their ``find_terms`` calls
against the database (reader role) to list the rows that need a new capture. No teacher
call.

``judge-filter`` (round 3 step 2, spec 5.3): check the own-knowledge records with the judge
(a paid call) and drop the ones that fail; ``--count`` only counts and estimates.

``assemble-r3`` (round 3 step 2, spec 5.6): merge the reused, re-captured, F2 and
stage B records, assemble with the round 2 mix limits, write the round and its manifest.

``no-such-term`` (round 3 step 2, spec 5.4): write ``no_answer_db`` questions on made-up
concepts, no model call. Without ``--dry`` each concept is checked through
``QuestionService.find_terms`` (database, reader role); an exact or conclusive result drops it.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from episteme import config
from episteme.sft import assemble_r3, judge_filter, no_such_term, reuse


def _service(settings: Any) -> tuple[Any, Any]:
    from episteme.reference.question_mcp import QuestionService, ReaderDB, reader_conninfo

    db = ReaderDB(reader_conninfo(settings), settings.passage_statement_timeout_s)
    return QuestionService(db, None, settings=lambda: settings), db


def _judge_filter(
    args: Any, out: Any, err: Any, teacher_factory: Any = None, settings: Any = None
) -> int:
    from episteme.sft.teacher import Teacher, TeacherError

    try:
        settings = settings or config.get_settings()
        if (args.budget_usd is not None and args.budget_usd <= 0) or (
            args.usd_per_m_tokens is not None and args.usd_per_m_tokens <= 0
        ):
            raise judge_filter.JudgeFilterError("the budget and the price must be positive")
        budget = settings.judge_filter_budget_usd if args.budget_usd is None else args.budget_usd
        price = (
            settings.teacher_usd_per_m_tokens
            if args.usd_per_m_tokens is None
            else args.usd_per_m_tokens
        )
        cap = judge_filter.token_cap(budget, price)
        if args.count:
            records = judge_filter.load_records(args.in_paths, args.background_paths)
            result = judge_filter.count_candidates(
                records,
                max_tokens=settings.judge_max_tokens,
                usd_per_m_tokens=price,
            )
        else:
            from dataclasses import replace

            # The teacher budget is what is left of the cap after earlier runs.
            remaining = cap - judge_filter.tokens_used_before(args.out)
            if remaining <= 0:
                raise judge_filter.JudgeFilterError(
                    f"the cap of {cap} tokens is used up by earlier runs in {args.out}"
                )
            factory = teacher_factory or Teacher.from_settings
            teacher = factory(replace(settings, teacher_budget_tokens=remaining))
            result = judge_filter.run_judge_filter(
                args.in_paths,
                args.out,
                settings,
                teacher,
                cap_tokens=cap,
                background_paths=args.background_paths,
                progress=lambda m: print(m, file=err, flush=True),
            )
    except (
        reuse.ReuseError,
        judge_filter.JudgeFilterError,
        config.ConfigError,
        TeacherError,
        OSError,
    ) as exc:
        print(f"judge-filter: {exc}", file=err)
        return 2
    print(json.dumps(result, indent=1), file=out)
    return 0


def _no_such_term(args: Any, out: Any, err: Any) -> int:
    service = db = None
    try:
        if not args.dry:
            service, db = _service(config.get_settings())
        manifest = no_such_term.run(
            args.out,
            args.count,
            seed=args.seed,
            service=service,
            progress=lambda m: print(m, file=err, flush=True),
        )
    except (no_such_term.NoSuchTermError, config.ConfigError, OSError, ValueError) as exc:
        print(f"no-such-term: {exc}", file=err)
        return 2
    finally:
        if service is not None:
            service.close()
        if db is not None:
            db.close()
    print(json.dumps(manifest, indent=1), file=out)
    return 0


def _assemble_r3(args: Any, out: Any, err: Any) -> int:
    stage_b: dict[str, list[str]] = {}
    try:
        for item in args.stage_b:
            kind, sep, path = item.partition("=")
            if not sep or not path:
                raise assemble_r3.AssembleError(f"--stage-b needs KIND=PATH, not {item!r}")
            stage_b.setdefault(kind, []).append(path)
        manifest = assemble_r3.assemble_round3(
            args.out,
            config.get_settings(),
            reuse_dir=args.reuse_dir,
            stage_b=stage_b,
            judge_dir=args.judge_dir,
            allow_unjudged=args.allow_unjudged,
            allow_partial_probe=args.allow_partial_probe,
            recapture=args.recapture,
            f2=args.f2,
            allow_missing_stage_b=args.allow_missing_stage_b,
            round2_dir=args.round2_dir,
            plan=assemble_r3.load_plan(args.plan),
            progress=lambda m: print(m, file=err, flush=True),
        )
    except (assemble_r3.AssembleError, reuse.ReuseError, config.ConfigError, OSError) as exc:
        print(f"assemble-r3: {exc}", file=err)
        return 2
    print(
        json.dumps({"counts": manifest["counts"], "round3": manifest["round3"]}, indent=1), file=out
    )
    return 0


def main(argv: list[str] | None = None, out: Any = None, err: Any = None) -> int:
    out, err = out or sys.stdout, err or sys.stderr
    parser = argparse.ArgumentParser(prog="python -m episteme.sft")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("reuse", help="reuse round 2 teacher records under the round 3 rules")
    p.add_argument("--in", dest="in_path", required=True, help="tool_use_joined.jsonl")
    p.add_argument("--out", required=True, help="output directory")
    p.add_argument("--probe", action="store_true", help="re-run find_terms calls (database)")
    p.add_argument("--limit", type=int, default=None, help="probe at most N distinct calls")
    j = sub.add_parser("judge-filter", help="drop own-knowledge records that the judge fails")
    j.add_argument("--in", dest="in_paths", action="append", required=True, help="records JSONL")
    j.add_argument(
        "--background-in",
        dest="background_paths",
        action="append",
        default=[],
        help="round file; only its background records are read",
    )
    j.add_argument("--out", required=True, help="output directory (re-run to resume)")
    j.add_argument("--count", action="store_true", help="count and estimate only; no call")
    j.add_argument("--budget-usd", type=float, default=None, help="default: settings")
    j.add_argument("--usd-per-m-tokens", type=float, default=None, help="default: settings")
    n = sub.add_parser("no-such-term", help="no_answer_db questions on made-up concepts")
    n.add_argument("--out", required=True, help="output JSONL (the manifest goes next to it)")
    n.add_argument("--count", type=int, default=no_such_term.DEFAULT_COUNT)
    n.add_argument("--seed", type=int, default=no_such_term.DEFAULT_SEED)
    n.add_argument("--dry", action="store_true", help="skip the find_terms check (no database)")
    a = sub.add_parser("assemble-r3", help="assemble the round 3 training set")
    a.add_argument("--reuse-dir", required=True, help="output directory of the reuse step")
    a.add_argument(
        "--stage-b",
        action="append",
        default=[],
        metavar="KIND=PATH",
        help="stage B records of one kind (grounded_qa, medquad, background, abstain); repeatable",
    )
    a.add_argument("--judge-dir", default=None, help="output directory of judge-filter")
    a.add_argument("--allow-unjudged", action="store_true", help="leave out unjudged records")
    a.add_argument(
        "--allow-partial-probe",
        action="store_true",
        help="accept a reuse run without the full close-twin probe",
    )
    a.add_argument("--recapture", default=None, help="re-captured tool_use records")
    a.add_argument("--f2", default=None, help="no-such-term tool_use records from the capture")
    a.add_argument(
        "--allow-missing-stage-b",
        action="store_true",
        help="do not stop when a stage B kind with a target has no --stage-b input",
    )
    a.add_argument("--round2-dir", default=None, help="round 2 round directory (test check)")
    a.add_argument("--plan", default=None, help="plan file (default train/sft/r3-round.json)")
    a.add_argument("--out", required=True, help="output directory")
    args = parser.parse_args(argv)
    if args.cmd == "assemble-r3":
        return _assemble_r3(args, out, err)
    if args.cmd == "no-such-term":
        return _no_such_term(args, out, err)
    if args.cmd == "judge-filter":
        return _judge_filter(args, out, err)
    if args.limit is not None and (args.limit < 1 or not args.probe):
        print("reuse: --limit needs --probe and a value of 1 or more", file=err)
        return 2
    db = service = None
    try:
        settings = config.get_settings()
        if args.probe:
            service, db = _service(settings)
        manifest = reuse.run_reuse(
            args.in_path,
            args.out,
            settings,
            service=service,
            limit=args.limit,
            progress=lambda m: print(m, file=err, flush=True),
        )
    except (reuse.ReuseError, config.ConfigError, OSError) as exc:
        print(f"reuse: {exc}", file=err)
        return 2
    finally:
        if service is not None:
            service.close()
        if db is not None:
            db.close()
    print(json.dumps(manifest, indent=1), file=out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
