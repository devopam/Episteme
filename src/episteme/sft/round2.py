"""The round 2 data plan: ``train/sft/r2-round.json``, read once, checked.

Sizes and targets of the round live in that file, not in code (owner rule: parameters in
config):

- ``verification_file``: the verification set the closeness check compares training
  questions with (``episteme.sft.trajectories.load_verification``).
- ``onto_questions``: ``per_system`` seed counts and the question ``kinds`` for
  ``onto_question_seeds``.
- ``assemble``: the ``targets`` of ``episteme.sft.dataset.assemble`` (questions or rows
  per kind), ``from_round_1`` (the kinds reused from round 1; ``tool_use`` is never one:
  round 1 tool_use records teach plans of 5 tools), and the ``min_share`` / ``max_share``
  bounds on the train records (``tool_use`` at least 30 percent, ``abstain`` at most 8).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from episteme.config import TERM_LICENCE_SUBSETS
from episteme.sft.examples import TOOL_QUESTION_KINDS

DEFAULT_ROUND2 = Path(__file__).resolve().parents[3] / "train" / "sft" / "r2-round.json"
_KINDS = ("medquad", "grounded_qa", "background", "abstain", "tool_use")


def load_round2(path: Path | str | None = None) -> dict[str, Any]:
    """The round 2 plan. Raises ``ValueError`` for a missing key, an unknown ontology
    system or question kind, a non-positive target, a ``tool_use`` entry in
    ``from_round_1``, or a share bound on a kind without a target."""
    data = json.loads(Path(path or DEFAULT_ROUND2).read_text("utf-8"))
    try:
        per_system = data["onto_questions"]["per_system"]
        kinds = data["onto_questions"]["kinds"]
        asm = data["assemble"]
        targets = asm["targets"]
        reused = asm["from_round_1"]
        data["verification_file"]
    except (KeyError, TypeError) as exc:
        raise ValueError(f"round 2 plan: missing {exc}") from None
    unknown = sorted(set(per_system) - set(TERM_LICENCE_SUBSETS))
    if unknown:
        raise ValueError(f"round 2 plan: unknown ontology systems {unknown}")
    bad_kinds = sorted(set(kinds) - set(TOOL_QUESTION_KINDS))
    if bad_kinds or not kinds:
        raise ValueError(f"round 2 plan: bad question kinds {bad_kinds or kinds}")
    if set(targets) != set(_KINDS) or any(int(v) <= 0 for v in targets.values()):
        raise ValueError(f"round 2 plan: targets must be positive for exactly {_KINDS}")
    if "tool_use" in reused or not set(reused) <= set(_KINDS):
        raise ValueError(f"round 2 plan: from_round_1 must not hold tool_use: {reused}")
    for bound in ("min_share", "max_share"):
        if not set(asm.get(bound) or {}) <= set(targets):
            raise ValueError(f"round 2 plan: {bound} names a kind without a target")
    return data
