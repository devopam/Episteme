"""CLI for the round's pod jobs.

- ``python -m episteme.train cpt|sft --config <path> [--resume]``
- ``python -m episteme.train export --sft-run <config or manifest> --card <card.json>
  [--out-dir <dir>] [--quants q4_k_m q5_k_m] [--card-only]``
- ``python -m episteme.train mcq --model <path or Hub id> --benchmark medqa|medmcqa|pubmedqa
  --data <file> --out <file.json> [--limit N] [--cop-base 1] [--revision <commit>]``
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m episteme.train")
    sub = parser.add_subparsers(dest="command", required=True)
    for stage in ("cpt", "sft"):
        p = sub.add_parser(stage)
        p.add_argument("--config", type=Path, required=True)
        p.add_argument(
            "--resume",
            action="store_true",
            default=None,
            help="resume from the Hub last-checkpoint (overrides the config's resume)",
        )
    p = sub.add_parser("export", help="merge the SFT adapter, GGUF, model card, Hub push")
    p.add_argument(
        "--sft-run", type=Path, required=True, help="SFT config or its run manifest.json"
    )
    p.add_argument("--card", type=Path, required=True, help="card JSON (hashes, classes, scores)")
    p.add_argument("--out-dir", type=Path, default=None)
    p.add_argument("--quants", nargs="+", default=["q4_k_m", "q5_k_m"])
    p.add_argument("--card-only", action="store_true", help="render and upload README.md only")
    p = sub.add_parser("mcq", help="evaluation-only benchmark accuracy")
    p.add_argument("--model", required=True, help="Hub id or local model directory")
    p.add_argument("--benchmark", choices=("medqa", "medmcqa", "pubmedqa"), required=True)
    p.add_argument("--data", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--cop-base", type=int, choices=(0, 1), default=1, help="MedMCQA cop base")
    p.add_argument("--revision", default=None, help="Hub commit of --model (a Hub id)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command in ("cpt", "sft"):
        if args.command == "cpt":
            from episteme.train.cpt import run
        else:
            from episteme.train.sft import run
        manifest = run(args.config, resume=args.resume)
        summary = {k: manifest.get(k) for k in ("stage", "hub_repo_id", "counts", "stopped")}
    elif args.command == "export":
        from episteme.train.export import export_run

        summary = export_run(
            args.sft_run,
            args.card,
            out_dir=args.out_dir,
            quants=tuple(args.quants),
            card_only=args.card_only,
        )
    else:
        from episteme.train.mcq import run_mcq

        summary = run_mcq(
            args.model,
            args.benchmark,
            args.data,
            args.out,
            limit=args.limit,
            cop_base=args.cop_base,
            revision=args.revision,
        )
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
