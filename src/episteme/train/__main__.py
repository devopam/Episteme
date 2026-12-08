"""CLI: ``python -m episteme.train cpt|sft --config <path> [--resume]``."""

from __future__ import annotations

import argparse
import json
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m episteme.train")
    parser.add_argument("stage", choices=("cpt", "sft"))
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument(
        "--resume",
        action="store_true",
        default=None,
        help="resume from the Hub last-checkpoint (overrides the config's resume)",
    )
    args = parser.parse_args(argv)
    if args.stage == "cpt":
        from episteme.train.cpt import run
    else:
        from episteme.train.sft import run
    manifest = run(args.config, resume=args.resume)
    summary = {k: manifest.get(k) for k in ("stage", "hub_repo_id", "counts", "stopped")}
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
