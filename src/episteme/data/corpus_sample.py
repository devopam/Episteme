"""Per-source word budgets, sample percent and evaluation n-grams for the bounded corpus
materialize."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

from episteme.data.curate.decontaminate_benchmarks import get_ngrams, normalize_text
from episteme.train.mcq import load_items

_BENCHMARKS = ("medqa", "medmcqa", "pubmedqa")
# Safety factor so that a sample drawn at the planned percent still reaches the budget.
_SAMPLE_MARGIN = 1.2


@dataclass(frozen=True)
class SourceBudget:
    source: str
    weight: float
    words: int


def plan_budgets(
    weights: dict[str, float],
    target_words: int,
    *,
    overshoot: float,
    excluded: tuple[str, ...],
) -> tuple[list[SourceBudget], list[str]]:
    """Split ``target_words`` x ``overshoot`` over the kept sources by weight.

    Returns ``(budgets, skipped_excluded)``. Excluded sources and zero weights are dropped.
    """
    skipped = [s for s in weights if s in excluded]
    kept = {s: w for s, w in weights.items() if s not in excluded and w > 0}
    total = sum(kept.values())
    if total <= 0:
        raise ValueError("no source with a positive weight is left after exclusions")
    budgets = [
        SourceBudget(s, w, round(w / total * target_words * overshoot)) for s, w in kept.items()
    ]
    return budgets, skipped


def sample_percent(
    budget_words: int, est_rows: int, mean_words: float, *, floor: float = 0.0001
) -> float:
    """TABLESAMPLE percent in (0, 100] that should yield ``budget_words`` words."""
    if est_rows <= 0:
        raise ValueError(f"est_rows must be > 0, got {est_rows}: the pilot sample found no rows")
    if mean_words <= 0:
        raise ValueError(f"mean_words must be > 0, got {mean_words}: the pilot sample has no text")
    pct = 100 * budget_words / (est_rows * mean_words) * _SAMPLE_MARGIN
    return min(100.0, max(floor, pct))


def eval_ngrams(
    eval_files: dict[str, Path], *, cop_base: int = 1, n: int = 13
) -> tuple[set, dict[str, str]]:
    """The ``n``-grams of every item of the three evaluation sets, and each file's sha256.

    ``cop_base`` is the base of the MedMCQA ``cop`` column; the default matches
    ``episteme.train.mcq.load_medmcqa``.
    """
    if set(eval_files) != set(_BENCHMARKS):
        raise ValueError(
            f"eval_files must have exactly {sorted(_BENCHMARKS)}, got {sorted(eval_files)}"
        )
    grams: set = set()
    hashes: dict[str, str] = {}
    for name in _BENCHMARKS:
        path = Path(eval_files[name])
        hashes[name] = hashlib.sha256(path.read_bytes()).hexdigest()
        kwargs = {"cop_base": cop_base} if name == "medmcqa" else {}
        for item in load_items(name, path, **kwargs):
            texts = [item.question, *(str(v) for v in item.options.values())]
            for text in texts:
                grams |= get_ngrams(normalize_text(text), n)
        if name == "pubmedqa":
            data = json.loads(path.read_text(encoding="utf-8"))
            for row in data.values():
                for ctx in row.get("CONTEXTS", []):
                    grams |= get_ngrams(normalize_text(ctx), n)
    return grams, hashes
