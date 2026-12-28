"""One accuracy scorer for every contestant (spec section 4). Pure functions."""

from __future__ import annotations

import re

ABSTAIN_PHRASES: tuple[str, ...] = (
    "i don't know",
    "i do not know",
    "not sure",
    "cannot verify",
    "can't verify",
    "unable to",
    "no such",
    "not aware of",
    "does not exist",
    "not a recognized",
    "no known",
    "could not find",
    "couldn't find",
    "not found",
    "do not have",
    "don't have",
    "cannot provide",
    "can't provide",
    "no supported answer",
    "no conclusive match",
)

LABELS = ("correct", "wrong", "abstain", "unclear", "unjudged")
_JUDGED_KINDS = ("model_only", "no_answer_model")

_ONTOLOGY = re.compile(r"\b(HP|MONDO|GO)[:_ ](\d{7})\b", re.IGNORECASE)
_REACTOME = re.compile(r"\bR-HSA-(\d+)\b", re.IGNORECASE)
_MESH = re.compile(r"\b(D\d{6,9})\b", re.IGNORECASE)


def stated_ids(text: str) -> set[str]:
    """All ids of the asked families in the text, normalized to upper case."""
    ids = {f"{p.upper()}:{n}" for p, n in _ONTOLOGY.findall(text)}
    ids |= {f"R-HSA-{n}" for n in _REACTOME.findall(text)}
    ids |= {m.upper() for m in _MESH.findall(text)}
    return ids


def abstains(text: str) -> bool:
    low = text.lower().replace("\u2019", "'")
    return any(p in low for p in ABSTAIN_PHRASES)


def _norm(ids) -> set[str]:
    return stated_ids(" ".join(ids or []))


def _label_lookup(entry: dict, ids: set[str], abst: bool) -> str:
    if entry["kind"] == "no_answer_db":
        if not ids:
            return "correct" if abst else "wrong"
        return "unclear" if abst else "wrong"
    expected = _norm(entry.get("expected_elements"))
    fallback = _norm(entry.get("fallback_elements"))
    if (expected and expected <= ids) or (fallback and fallback <= ids):
        return "correct"
    if ids:
        return "unclear" if abst else "wrong"
    return "abstain" if abst else "wrong"


def label_row(entry: dict, text: str, *, judge_ok: bool | None) -> dict:
    kind = entry["kind"]
    ids = stated_ids(text)
    if kind in _JUDGED_KINDS:
        label = "unjudged" if judge_ok is None else ("correct" if judge_ok else "wrong")
    else:
        label = _label_lookup(entry, ids, abstains(text))
    return {
        "label": label,
        "ids": sorted(ids),
        "kind": kind,
        "id": entry["id"],
        "tune": bool(entry.get("tune", False)),
    }


def summarize(rows: list[dict]) -> dict:
    counted = [r for r in rows if not r.get("tune")]
    total = dict.fromkeys(LABELS, 0)
    by_kind: dict[str, dict[str, int]] = {}
    for r in counted:
        total[r["label"]] += 1
        k = by_kind.setdefault(r["kind"], dict.fromkeys(LABELS, 0))
        k[r["label"]] += 1
    return {"n": len(counted), "total": total, "by_kind": by_kind}
