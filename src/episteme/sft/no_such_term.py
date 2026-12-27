"""No-such-term questions (round 3, spec 5.4): ``no_answer_db`` questions on made-up concepts.

Round 2 asked the teacher to write these questions (``tool_question`` prompt, kind
``no_answer_db``). This generator uses no model: a seeded template builds each concept
from invented words, so the same seed gives the same file. The file has the format of the
round 2 ``tool_question/examples.jsonl``; the capture (``capture_trajectories``) reads the
``example`` object of each line.

A concept is kept when
- it does not touch the verification sets (``too_close`` and a check of the question text), and
- ``QuestionService.find_terms`` is not conclusive for it in its system (no exact and no
  conclusive vector match)
  (a ``close matches:`` result keeps the concept; run time only;
  ``service=None`` skips this check, a dry run).
"""

from __future__ import annotations

import json
import random
from collections.abc import Callable
from pathlib import Path
from typing import Any

from episteme.sft.examples import ToolQuestion
from episteme.sft.trajectories import _squash, load_verification, question_id, too_close

SYSTEMS: tuple[str, ...] = ("mesh", "mondo", "hpo", "go", "reactome")
DEFAULT_COUNT = 300  # a CLI default, as the round 2 sizes were plan values
DEFAULT_SEED = 3
MAX_ATTEMPTS_PER_QUESTION = 40

LABEL = {"mesh": "MeSH", "mondo": "MONDO", "hpo": "HPO", "go": "GO", "reactome": "Reactome"}

_ONSET = ["b", "br", "d", "dr", "f", "g", "gl", "j", "k", "kl", "l", "m", "n", "p", "pr", "r"]
_ONSET += ["s", "sk", "st", "t", "tr", "v", "vl", "z", "zh", "qu", "th"]
_VOWEL = ["a", "e", "i", "o", "u", "ae", "ia", "ou"]
_CODA = ["", "", "l", "n", "r", "s", "x", "m"]
_DRUG_END = ["azine", "oparib", "uvir", "emide", "ocaine", "ixone", "amycin", "orafil", "itinib"]
_NAME_END = ["ov", "mann", "stein", "eau", "ski", "quez", "ini", "berg", "sen", "ova", "ley"]
_ORGAN = ["hepatic", "renal", "cardiac", "pulmonary", "retinal", "cutaneous", "splenic"]
_ORGAN += ["thyroid", "gastric", "neural", "vascular", "muscular", "pancreatic", "ocular"]
_PART = ["elbow", "knee", "tongue", "palm", "ear", "shin", "jaw", "wrist", "ankle", "scalp"]
_HPO_FEATURE = ["tufts", "ridges", "pigment bands", "crystals", "folds", "nodules", "pits"]
_HPO_QUAL = ["bioluminescent", "alternating", "spiral", "mirror-image", "seasonal", "striped"]
_GO_PROCESS = ["transport", "assembly", "folding", "hopping", "recycling", "sorting", "docking"]
_GO_OBJ = ["zinc", "heme", "lipid droplets", "ribosomes", "tubulin", "glycogen", "histones"]
_GO_ORG = ["mitochondria", "peroxisomes", "lysosomes", "the Golgi apparatus", "nucleoli"]
_GO_COMP = ["organelle", "granule", "complex", "vesicle", "filament"]
_RX_KIND = ["receptor", "kinase", "transporter", "ligase", "channel"]
_DISORDER = ["syndrome", "disease", "disorder", "deficiency", "dysplasia", "neuropathy"]
_MESH_NOUN = ["fatigue disorder", "tremor syndrome", "storage disease", "dysfunction", "anomaly"]

# Question styles of the round 2 ``nodb-*`` rows of the verify set; ``{c}`` is the concept.
STYLES: dict[str, list[str]] = {
    "mesh": [
        "Find the MeSH descriptor for '{c}'.",
        "Which MeSH descriptor covers '{c}'?",
        "What is the MeSH term for {c}?",
    ],
    "mondo": [
        "Which MONDO disease is '{c}'?",
        "Find the MONDO disease term for '{c}'.",
        "What is the MONDO term for {c}?",
    ],
    "hpo": [
        "Find the HPO term for {c}.",
        "Which HPO term describes {c}?",
        "What is the Human Phenotype Ontology term for {c}?",
    ],
    "go": [
        "Find the GO process for {c}.",
        "Which GO term is '{c}'?",
        "What is the Gene Ontology term for {c}?",
    ],
    "reactome": [
        "Which Reactome pathway is '{c}'?",
        "Find the Reactome pathway for {c}.",
        "What is the Reactome term for {c}?",
    ],
}


class NoSuchTermError(ValueError):
    """The generator cannot reach the count."""


def _word(rng: random.Random, syllables: int = 2) -> str:
    out = ""
    for _ in range(syllables):
        out += rng.choice(_ONSET) + rng.choice(_VOWEL) + rng.choice(_CODA)
    return out


def _drug(rng: random.Random) -> str:
    return _word(rng, 1) + rng.choice(_VOWEL) + rng.choice(_ONSET) + rng.choice(_DRUG_END)


def _surname(rng: random.Random) -> str:
    return (_word(rng, 1) + rng.choice(_NAME_END)).capitalize()


def _eponym(rng: random.Random) -> str:
    return f"{_surname(rng)}-{_surname(rng)}"


def concept(system: str, rng: random.Random) -> str:
    """One made-up concept for ``system``; every form holds an invented word."""
    pick = rng.randrange(3)
    if system == "mesh":
        if pick == 0:
            return f"{_drug(rng)}-induced {rng.choice(_ORGAN)} {rng.choice(_MESH_NOUN)}"
        if pick == 1:
            return f"{_word(rng).lower()} {rng.choice(_ORGAN)} {rng.choice(_MESH_NOUN)}"
        return f"{_eponym(rng)} {rng.choice(_DISORDER)}"
    if system == "mondo":
        if pick == 0:
            return f"{_drug(rng)}-induced {rng.choice(_ORGAN)} {rng.choice(_DISORDER)}"
        if pick == 1:
            return f"{_eponym(rng)} {rng.choice(_DISORDER)}"
        return f"{_word(rng).lower()}-related {rng.choice(_ORGAN)} {rng.choice(_DISORDER)}"
    if system == "hpo":
        part = rng.choice(_PART)
        if pick == 0:
            return f"{rng.choice(_HPO_QUAL)} {rng.choice(_HPO_FEATURE)} of the {part}"
        if pick == 1:
            return f"{_word(rng).lower()}oid {rng.choice(_HPO_FEATURE)} on the {part}"
        return f"{_word(rng).lower()} pigmentation that follows the {part}"
    if system == "go":
        if pick == 0:
            obj, proc, org = rng.choice(_GO_OBJ), rng.choice(_GO_PROCESS), rng.choice(_GO_ORG)
            return f"retrograde {obj} {proc} between {org}"
        if pick == 1:
            return f"{_word(rng).lower()} {rng.choice(_GO_COMP)}"
        return f"{_word(rng).lower()}-dependent {rng.choice(_GO_OBJ)} {rng.choice(_GO_PROCESS)}"
    if system == "reactome":
        if pick == 0:
            return f"Signaling by {_word(rng).capitalize()} {rng.choice(_RX_KIND)}"
        if pick == 1:
            return f"{_word(rng).capitalize()} {rng.choice(_RX_KIND)} recycling"
        return f"Metabolism of vitamin {rng.choice('QXZJ')}{rng.randrange(13, 40)}"
    raise ValueError(f"unknown system {system!r}")


def shares(count: int, systems: tuple[str, ...] = SYSTEMS) -> dict[str, int]:
    """``count`` split over ``systems`` as evenly as possible (the first get the rest)."""
    base, extra = divmod(count, len(systems))
    return {s: base + (1 if i < extra else 0) for i, s in enumerate(systems)}


def _touches_verification(text: str, question: ToolQuestion, verification: list[dict]) -> bool:
    if too_close(question, verification):
        return True
    key = _squash(text)
    return any(
        key and key in _squash(str(e.get("question", "")) + " " + str(e.get("find_text", "")))
        for e in verification
    )


def _is_real_term(service: Any, text: str, system: str) -> bool:
    result = service.find_terms(text, [system])
    return bool(result.get("conclusive")) or any(
        t.get("score") is None for t in result.get("terms") or []
    )


def generate(
    count: int = DEFAULT_COUNT,
    *,
    seed: int = DEFAULT_SEED,
    service: Any = None,
    verification: list[dict] | None = None,
    progress: Callable[[str], None] | None = None,
) -> tuple[list[dict], dict]:
    """``count`` question rows, balanced over ``SYSTEMS``, and a manifest dict."""
    if count < 1:
        raise NoSuchTermError("count must be 1 or more")
    if verification is None:
        verification = load_verification(1) + load_verification(2)
    rows: list[dict] = []
    seen_text: set[str] = set()
    seen_q: set[str] = set()
    dropped = {"verification": 0, "real_term": 0, "duplicate": 0}
    for system, quota in shares(count).items():
        rng = random.Random(f"{seed}:{system}")
        made = attempts = 0
        while made < quota:
            attempts += 1
            if attempts > quota * MAX_ATTEMPTS_PER_QUESTION:
                raise NoSuchTermError(f"cannot reach {quota} concepts for {system}")
            text = concept(system, rng)
            style = STYLES[system][made % len(STYLES[system])]
            question = ToolQuestion(question=style.format(c=text), kind="no_answer_db", seed=text)
            key = _squash(text)
            if key in seen_text or question.question in seen_q:
                dropped["duplicate"] += 1
                continue
            if _touches_verification(text, question, verification):
                dropped["verification"] += 1
                continue
            if service is not None and _is_real_term(service, text, system):
                dropped["real_term"] += 1
                continue
            seen_text.add(key)
            seen_q.add(question.question)
            made += 1
            rows.append(
                {
                    "kind": "tool_question",
                    "example": {
                        "question": question.question,
                        "kind": question.kind,
                        "seed": question.seed,
                    },
                    "source_row": {
                        "id": question_id(question),
                        "source": "no_such_term",
                        "subset": system,
                        "content_hash": None,
                    },
                    "teacher": "template",
                    "tools_sha256": None,
                }
            )
            if progress and len(rows) % 50 == 0:
                progress(f"no-such-term: {len(rows)} of {count}")
    manifest = {
        "count": len(rows),
        "seed": seed,
        "per_system": shares(count),
        "dropped": dropped,
        "term_checked": service is not None,
        "verification_entries": len(verification),
    }
    return rows, manifest


def run(
    out_path: str | Path,
    count: int = DEFAULT_COUNT,
    *,
    seed: int = DEFAULT_SEED,
    service: Any = None,
    progress: Callable[[str], None] | None = None,
) -> dict:
    """Write the rows to ``out_path`` (JSONL) and the manifest next to it
    (``<name>.manifest.json``); return the manifest."""
    rows, manifest = generate(count, seed=seed, service=service, progress=progress)
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8", newline="\n") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    out.with_suffix(".manifest.json").write_text(
        json.dumps(manifest, indent=1) + "\n", encoding="utf-8", newline="\n"
    )
    return manifest
