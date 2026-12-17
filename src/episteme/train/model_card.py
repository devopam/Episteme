"""Model card (Hub ``README.md``) for a round's tuned model.

The YAML front matter holds only the licence, the published base model id and
tags: the Hub checks those values on commit. Attribution, the data repository,
the hashes, the teacher and the scores are in the body.
"""

from __future__ import annotations

MEDQUAD_ATTRIBUTION = "MedQuAD, Ben Abacha and Demner-Fushman (2019), CC BY 4.0"
DATA_REPO = "episteme-sft-r1-data"
REQUIRED = (
    "base_model",
    "base_licence",
    "slice_manifest_hash",
    "licence_classes",
    "datasets",
    "teacher",
    "scores",
    "round",
)


def default_card(base_model: str, teacher_model: str) -> dict:
    """The fixed fields of a round 1 card; the caller adds the slice hash,
    licence classes and scores. ``teacher_model`` comes from ``Settings.teacher_model``."""
    return {
        "base_model": base_model,
        "base_licence": "apache-2.0",
        "datasets": [MEDQUAD_ATTRIBUTION],
        "teacher": teacher_model,
        "round": "r1",
        "data_repo": DATA_REPO,
    }


def _fmt(value) -> str:
    return "" if value is None else str(value)


def _scores_table(scores: dict) -> str:
    if not scores:
        return "Not measured yet."
    lines = ["| Benchmark | Base model | This model |", "|---|---|---|"]
    for name in sorted(scores):
        value = scores[name]
        if isinstance(value, dict):
            base, tuned = value.get("base"), value.get("tuned")
        else:
            base, tuned = None, value
        lines.append(f"| {name} | {_fmt(base)} | {_fmt(tuned)} |")
    return "\n".join(lines)


def render(card: dict) -> str:
    """Render the card. A missing required key raises ``KeyError``; ``datasets``
    without the MedQuAD attribution line raises ``ValueError``.

    ``scores`` maps a benchmark to a number (this model) or to
    ``{"base": x, "tuned": y}``. Optional keys: ``data_repo``,
    ``round_manifest_hash``, ``init_model``.
    """
    for key in REQUIRED:
        if key not in card:
            raise KeyError(key)
    datasets = list(card["datasets"])
    if MEDQUAD_ATTRIBUTION not in datasets:
        raise ValueError(f"datasets must hold the MedQuAD attribution: {MEDQUAD_ATTRIBUTION!r}")
    base, licence, rnd = card["base_model"], card["base_licence"], card["round"]
    classes = ", ".join(str(c) for c in card["licence_classes"]) or "none"
    data_lines = "\n".join(f"- {d}" for d in datasets)
    provenance = [
        f"- Training slice manifest (sha256): `{card['slice_manifest_hash']}`",
        f"- Licence classes in the slice: {classes}",
    ]
    if card.get("data_repo"):
        provenance.append(f"- Training data: private Hub dataset `{card['data_repo']}`")
    if card.get("round_manifest_hash"):
        provenance.append(f"- Round manifest (sha256): `{card['round_manifest_hash']}`")
    if card.get("init_model"):
        provenance.append(f"- Fine-tuning started from: `{card['init_model']}`")
    return f"""---
license: {licence}
base_model: {base}
library_name: transformers
tags:
- medical
- episteme
- {rnd}
---

# Episteme {rnd}: {base} fine-tuned

## Base model

`{base}`, licence {licence}. This model is the base model after continued
pre-training and supervised fine-tuning (LoRA, merged), round {rnd}.

## Training data

{chr(10).join(provenance)}

Third-party datasets and attribution:

{data_lines}

## Teacher

Stage B examples were written by the teacher model `{card["teacher"]}`.

## Evaluation

MedQA, MedMCQA and PubMedQA are evaluation only; no item of them was used in
training. Accuracy is a fraction (0 to 1).

{_scores_table(card["scores"])}
"""
