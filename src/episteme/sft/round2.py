"""The round 2 data plan: ``train/sft/r2-round.json``, read once, checked.

Sizes and targets of the round live in that file, not in code (owner rule: parameters in
config):

- ``verification_file``: the verification set the closeness check compares training
  questions with (``episteme.sft.trajectories.load_verification``).
- ``questions``: seed counts per question kind before a pilot. All five kinds
  (``both``, ``model_only``, ``db_only``, ``no_answer_model``, ``no_answer_db``) and the
  drug (``drug_fact``) and ``literature`` kinds of round 1 must be there (spec 8: drug,
  literature and ontology questions are all in). ``onto_systems`` are the weights of the
  ontology systems; ``no_answer_model_sources`` the weights of the sources of
  ``no_answer_model`` topics.
- ``full_seeds`` (optional): the sized seed counts of the full capture, from
  ``size_from_pilot``. It holds the same seven kinds as ``questions``. ``questions`` stays
  the mix that ``size_from_pilot`` reads; ``full_seeds`` only gives the counts of the full
  seed rows.
- ``pilot``: ``per_kind`` questions per kind of the paid pilot (``--pilot``); the pilot
  results size the full capture (``size_from_pilot``).
- ``teacher_budget_usd``, ``teacher_usd_per_m_tokens``, ``budget_tokens``: spec 9 gives
  USD 50-60 for teacher capture. The price is the round 1 upper bound (USD 34.5 for 63.8 M
  tokens, drift log 2026-12-21); ``budget_tokens`` stays below USD / price.
- ``assemble``: the ``targets`` of ``episteme.sft.dataset.assemble``, ``from_round_1`` (the
  kinds reused from round 1; ``tool_use`` is never one: round 1 tool_use records teach plans
  of 5 tools), the bounds on the train records (``min_lookup_share``: lookup records, the
  records of runs that call a tool, at least 30 percent, spec 8; ``max_share``:
  ``abstain`` at most 8 percent) and ``train_estimate`` (``tokens_per_word``).

Command line (``python -m episteme.sft.round2``): ``counts [--pilot]`` prints the seed counts;
``size --pilot-results F`` prints the counts the pilot results allow; ``seeds --out F
[--pilot] [--literature-topics F] [--no-answer-topics F] [--seed N]`` writes the seed rows
(reads the database with the project's read-only connection).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
from pathlib import Path
from typing import Any

from episteme.config import TERM_LICENCE_SUBSETS
from episteme.sft.examples import TOOL_QUESTION_KINDS
from episteme.sft.trajectories import (
    _seed_id,
    _squash,
    onto_seed_rows_for_counts,
    split_counts,
    tool_question_seeds,
    verification_substances,
)

DEFAULT_ROUND2 = Path(__file__).resolve().parents[3] / "train" / "sft" / "r2-round.json"
FIVE_KINDS: tuple[str, ...] = ("both", "model_only", "db_only", "no_answer_model", "no_answer_db")
# The topics of the practice questions and the question kinds each one is drawn as.
TOPIC_KINDS: dict[str, tuple[str, ...]] = {
    "drug": ("drug_fact",),
    "literature": ("literature",),
    "ontology": ("both", "db_only", "no_answer_db", "model_only"),
}
ONTO_KINDS: tuple[str, ...] = TOPIC_KINDS["ontology"]
NO_ANSWER_SOURCES: tuple[str, ...] = ("loinc", "edqm", "after_cutoff")
_KINDS = ("medquad", "grounded_qa", "background", "abstain", "tool_use")
_QUESTION_KINDS = frozenset(FIVE_KINDS) | {"drug_fact", "literature"}
# The question kinds whose runs look up (call a tool); the lookup share counts their records.
# A no_answer_model run may look up (capture keeps it) but is not a lookup record here.
LOOKUP_KINDS = _QUESTION_KINDS - {"model_only", "no_answer_model"}


def _positive(value: Any, what: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int | float) or value <= 0:
        raise ValueError(f"round 2 plan: {what} must be a positive number, not {value!r}")


def load_round2(path: Path | str | None = None) -> dict[str, Any]:
    """The round 2 plan. Raises ``ValueError`` for a missing block, a question kind that is
    missing or unknown, an unknown ontology system or source, a non-positive count, a
    ``tool_use`` entry in ``from_round_1``, a target with no source (not ``tool_use`` and
    not in ``from_round_1``), a share bound on a kind without a target, or a
    ``budget_tokens`` above what the USD budget buys. An optional ``full_seeds`` block must
    hold exactly the question kinds, each a positive number."""
    data = json.loads(Path(path or DEFAULT_ROUND2).read_text("utf-8"))
    try:
        data["verification_file"]
        questions = data["questions"]
        systems = data["onto_systems"]
        sources = data["no_answer_model_sources"]
        pilot = data["pilot"]
        asm = data["assemble"]
        targets = asm["targets"]
        reused = asm["from_round_1"]
        budget = data["budget_tokens"]
        usd, price = data["teacher_budget_usd"], data["teacher_usd_per_m_tokens"]
        data["train_estimate"]["tokens_per_word"]
    except (KeyError, TypeError) as exc:
        raise ValueError(f"round 2 plan: missing {exc}") from None
    if set(questions) != _QUESTION_KINDS or not set(questions) <= set(TOOL_QUESTION_KINDS):
        raise ValueError(
            f"round 2 plan: questions must hold exactly {sorted(_QUESTION_KINDS)}, "
            f"not {sorted(questions)}"
        )
    full_seeds = data.get("full_seeds")
    if full_seeds is not None and (
        not isinstance(full_seeds, dict) or set(full_seeds) != _QUESTION_KINDS
    ):
        raise ValueError(
            f"round 2 plan: full_seeds must hold exactly {sorted(_QUESTION_KINDS)}, "
            f"not {sorted(full_seeds) if isinstance(full_seeds, dict) else full_seeds!r}"
        )
    blocks = [("questions", questions), ("onto_systems", systems)]
    if full_seeds is not None:
        blocks.append(("full_seeds", full_seeds))
    for name, block in blocks:
        for key, value in block.items():
            _positive(value, f"{name}.{key}")
    unknown = sorted(set(systems) - set(TERM_LICENCE_SUBSETS))
    if unknown:
        raise ValueError(f"round 2 plan: unknown ontology systems {unknown}")
    bad_sources = sorted(set(sources) - set(NO_ANSWER_SOURCES))
    if bad_sources or not sources:
        raise ValueError(f"round 2 plan: bad no_answer_model sources {bad_sources or sources}")
    for key, value in sources.items():
        _positive(value, f"no_answer_model_sources.{key}")
    _positive(pilot.get("per_kind"), "pilot.per_kind")
    for what, value in (("budget_tokens", budget), ("teacher_budget_usd", usd)):
        _positive(value, what)
    _positive(price, "teacher_usd_per_m_tokens")
    if budget > usd / price * 1e6:
        raise ValueError("round 2 plan: budget_tokens is above what teacher_budget_usd buys")
    if set(targets) != set(_KINDS) or any(int(v) <= 0 for v in targets.values()):
        raise ValueError(f"round 2 plan: targets must be positive for exactly {_KINDS}")
    if "tool_use" in reused or not set(reused) <= set(_KINDS):
        raise ValueError(f"round 2 plan: from_round_1 must not hold tool_use: {reused}")
    no_source = sorted(k for k in targets if k != "tool_use" and k not in reused)
    if no_source:
        raise ValueError(f"round 2 plan: no source for the targets {no_source}")
    for bound in ("min_share", "max_share"):
        if not set(asm.get(bound) or {}) <= set(targets):
            raise ValueError(f"round 2 plan: {bound} names a kind without a target")
    lookup = asm.get("min_lookup_share")
    if lookup is not None and (
        isinstance(lookup, bool) or not isinstance(lookup, int | float) or not 0 < lookup < 1
    ):
        raise ValueError(f"round 2 plan: min_lookup_share must be in (0, 1), not {lookup!r}")
    return data


def question_counts(plan: dict[str, Any], *, pilot: bool = False) -> dict[str, int]:
    """Seed counts per question kind: ``pilot.per_kind`` of each kind for a pilot, else
    ``full_seeds`` of the plan when present, else ``questions`` (the mix)."""
    if pilot:
        return dict.fromkeys(plan["questions"], int(plan["pilot"]["per_kind"]))
    block = plan.get("full_seeds") or plan["questions"]
    return {k: int(v) for k, v in block.items()}


# -- sizing the full capture from the pilot -------------------------------------------------
def size_from_pilot(plan: dict[str, Any], results: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Seed counts of the full capture from the pilot results.

    ``results[kind]`` holds ``runs`` (paid runs), ``kept`` (kept runs) and ``mean_tokens``
    (tokens per run). The kept rows keep the mix of ``plan["questions"]``. Each kind needs
    ``seeds = rows / kept rate``; a run costs ``mean_tokens``.

    The kept rows ``R`` (``tool_use`` rows, two records each) must make the lookup share
    of the train records at least ``min_lookup_share`` and the ``abstain`` share at most
    ``max_share``, with the other targets as they are: ``R >= floor``. Only the rows of
    ``LOOKUP_KINDS`` are lookup rows: their share ``L`` of the mix gives ``2 L R``
    lookup records (a ``model_only`` or ``no_answer_model`` run calls no tool). A
    ``min_share`` bound on ``tool_use`` (all its records) is applied too when present. ``R`` is the
    ``tool_use`` target, lowered to what ``budget_tokens`` pays for. Raises ``ValueError``
    when a kind was never kept, when the targets cannot meet the shares (also when ``L``
    is not above ``min_lookup_share``), or when the budget pays for fewer than ``floor``
    rows.

    Returns ``seeds`` (per kind), ``kept_rows`` (the ``tool_use`` target to assemble),
    ``expected_tokens``, ``tool_use_share``, ``lookup_share`` and ``abstain_share``."""
    asm = plan["assemble"]
    targets = {k: int(v) for k, v in asm["targets"].items()}
    questions = plan["questions"]
    total_q = sum(questions.values())
    mix = {k: v / total_q for k, v in questions.items()}
    rate: dict[str, float] = {}
    tokens: dict[str, float] = {}
    for kind in questions:
        r = results.get(kind) or {}
        runs, kept, mean = r.get("runs") or 0, r.get("kept") or 0, r.get("mean_tokens") or 0
        if runs <= 0 or mean <= 0:
            raise ValueError(f"pilot results of {kind} have no runs or no token count")
        if kept <= 0:
            raise ValueError(f"the pilot kept no {kind} run: fix its questions or rules first")
        rate[kind], tokens[kind] = kept / runs, float(mean)

    others = sum(v for k, v in targets.items() if k != "tool_use")
    abstain = targets["abstain"]
    min_tool = float(asm.get("min_share", {}).get("tool_use", 0.0))
    max_abstain = float(asm.get("max_share", {}).get("abstain", 1.0))
    floor = 0.0
    if min_tool > 0:
        floor = max(floor, min_tool * others / (2 * (1 - min_tool)))
    if max_abstain < 1:
        floor = max(floor, (abstain / max_abstain - others) / 2)
    lookup_mix = sum(mix[k] for k in questions if k in LOOKUP_KINDS)
    min_lookup = float(asm.get("min_lookup_share") or 0.0)
    if min_lookup > 0:
        if lookup_mix <= min_lookup:
            raise ValueError(
                f"the lookup kinds are {lookup_mix:.3f} of the question mix; the lookup "
                f"share bound {min_lookup} cannot be met"
            )
        floor = max(floor, min_lookup * others / (2 * (lookup_mix - min_lookup)))
    floor_rows = math.ceil(floor)
    wanted = targets["tool_use"]
    if wanted < floor_rows:
        raise ValueError(
            f"the targets cannot meet the share bounds: tool_use {wanted} rows, "
            f"at least {floor_rows} needed with the other targets"
        )

    cost_per_row = sum(mix[k] * tokens[k] / rate[k] for k in questions)
    budget = int(plan["budget_tokens"])
    rows = min(wanted, int(budget // cost_per_row))

    def seeds_for(n: int) -> dict[str, int]:
        return {k: math.ceil(n * mix[k] / rate[k]) for k in questions}

    def tokens_for(seeds: dict[str, int]) -> int:
        return math.ceil(sum(seeds[k] * tokens[k] for k in questions))

    seeds = seeds_for(rows)
    while rows > 0 and tokens_for(seeds) > budget:
        rows -= 1
        seeds = seeds_for(rows)
    if rows < floor_rows:
        raise ValueError(
            f"budget_tokens {budget} pays for {rows} kept tool_use rows at the pilot's "
            f"kept rates and token counts; the share bounds need {floor_rows}"
        )
    total = 2 * rows + others
    return {
        "seeds": seeds,
        "kept_rows": rows,
        "expected_tokens": tokens_for(seeds),
        "budget_tokens": budget,
        "tool_use_share": 2 * rows / total,
        "lookup_share": 2 * lookup_mix * rows / total,
        "abstain_share": abstain / total,
    }


# -- seeds for no_answer_model ---------------------------------------------------------------
def no_answer_model_seeds(
    topics: list[dict], per_source: dict[str, int], verification: list[dict], seed: int
) -> list[dict]:
    """Seed rows ``{id, kind, topic, source}`` for ``no_answer_model`` questions.

    ``topics`` are ``{"source", "topic"}`` rows of sources left out of training on purpose
    that no tool reaches (``loinc`` codes, ``edqm`` standard terms, ``after_cutoff``
    events; spec 7.1); the caller builds them from the reference files. Per source of
    ``per_source`` the first ``per_source[source]`` topics by ``md5(seed:topic)`` whose text
    is not inside a question of ``verification`` (punctuation and case ignored). Raises
    ``ValueError`` for an unknown source or a source with too few topics."""
    bad = sorted(set(per_source) - set(NO_ANSWER_SOURCES))
    if bad:
        raise ValueError(f"unknown no_answer_model sources {bad}")
    questions = [_squash(str(e.get("question") or "")) for e in verification]
    rows: list[dict] = []
    for source in sorted(per_source):
        want = int(per_source[source])
        seen: set[str] = set()
        pool = []
        for t in topics:
            topic = str(t.get("topic") or "").strip()
            if t.get("source") == source and topic and topic not in seen:
                seen.add(topic)
                pool.append(topic)
        pool.sort(
            key=lambda x: (
                hashlib.md5(f"{seed}:{x}".encode(), usedforsecurity=False).hexdigest(),
                x,
            )
        )
        picked = [t for t in pool if not any(_squash(t) and _squash(t) in q for q in questions)][
            :want
        ]
        if len(picked) < want:
            raise ValueError(f"source {source}: only {len(picked)} topics pass, {want} wanted")
        rows += [
            {
                "id": _seed_id("nam", f"{source}|{t}"),
                "kind": "no_answer_model",
                "topic": t,
                "source": source,
            }
            for t in picked
        ]
    return rows


def round2_seed_rows(
    db: Any,
    plan: dict[str, Any],
    verification: list[dict],
    *,
    seed: int,
    pilot: bool = False,
    literature_topics: list[str] | None = None,
    no_answer_topics: list[dict] | None = None,
) -> list[dict]:
    """All seed rows of the round (or of the pilot): ontology kinds and ``model_only`` from
    the term tables, drug names and literature topics as in round 1, and
    ``no_answer_model`` topics from ``no_answer_topics``."""
    counts = question_counts(plan, pilot=pilot)
    rows = onto_seed_rows_for_counts(
        db, {k: counts[k] for k in ONTO_KINDS}, plan["onto_systems"], verification, seed
    )
    topics = list(literature_topics or [])
    if len(topics) < counts["literature"]:
        raise ValueError(f"{len(topics)} literature topics given, {counts['literature']} needed")
    rows += tool_question_seeds(
        db,
        counts["drug_fact"],
        topics[: counts["literature"]],
        verification_substances(verification),
        seed,
    )
    per_source = split_counts(counts["no_answer_model"], plan["no_answer_model_sources"])
    rows += no_answer_model_seeds(no_answer_topics or [], per_source, verification, seed)
    ids = [r["id"] for r in rows]
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate seed ids")
    return rows


# -- command line ------------------------------------------------------------------------------
def _read_lines(path: str | None) -> list[str]:
    return [x for x in Path(path).read_text("utf-8").splitlines() if x.strip()] if path else []


def main(argv: list[str] | None = None, out: Any = None, err: Any = None) -> int:
    out, err = out or sys.stdout, err or sys.stderr
    parser = argparse.ArgumentParser(prog="python -m episteme.sft.round2")
    parser.add_argument("--plan", default=None)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("counts")
    p.add_argument("--pilot", action="store_true")
    p = sub.add_parser("size")
    p.add_argument("--pilot-results", required=True)
    p = sub.add_parser("seeds")
    p.add_argument("--out", required=True)
    p.add_argument("--pilot", action="store_true")
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--literature-topics", default=None, help="one topic per line")
    p.add_argument("--no-answer-topics", default=None, help="JSONL of {source, topic}")
    args = parser.parse_args(argv)
    try:
        plan = load_round2(args.plan)
        if args.cmd == "counts":
            print(json.dumps(question_counts(plan, pilot=args.pilot), indent=1), file=out)
        elif args.cmd == "size":
            results = json.loads(Path(args.pilot_results).read_text("utf-8"))
            print(json.dumps(size_from_pilot(plan, results), indent=1), file=out)
        else:
            from episteme.bench.runner import connect
            from episteme.config import get_settings
            from episteme.sft.trajectories import load_verification

            root = Path(__file__).resolve().parents[3]
            verification = load_verification(2, root / plan["verification_file"])
            na = [json.loads(x) for x in _read_lines(args.no_answer_topics)]
            with connect(get_settings()) as db:
                rows = round2_seed_rows(
                    db,
                    plan,
                    verification,
                    seed=args.seed,
                    pilot=args.pilot,
                    literature_topics=_read_lines(args.literature_topics),
                    no_answer_topics=na,
                )
            Path(args.out).write_text(
                "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), "utf-8"
            )
            print(f"seeds: {len(rows)} rows to {args.out}", file=err)
    except (ValueError, OSError) as exc:
        print(f"round2: {exc}", file=err)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
