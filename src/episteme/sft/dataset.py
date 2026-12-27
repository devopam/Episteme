"""Training round assembly: training records -> sampled kinds -> row-level splits.

- ``convert`` turns the ``examples.jsonl`` of teacher batches (``grounded_qa``,
  ``abstain``, ``background``) and of MedQuAD into training records
  (``episteme.sft.render.to_training_record``), one file per kind.
  ``record_from_batch`` converts one record. The harness kinds need the
  ``translate_question`` reply of the question: ``translate(question)`` returns that
  reply as the model sees it (a dict or JSON text). A ``grounded_qa`` question whose
  reply gives no descriptor UI is dropped (``no_terms``); a record whose reply holds an
  ``error`` is dropped (``tool_error``).
- ``assemble`` takes training records per kind (``tool_use`` records of
  ``episteme.sft.trajectories`` are training records already). It samples each kind
  down to its target, splits by ``lineage.row`` without a passage ordinal
  (``split_of(split_key(row))``) and writes
  ``train.jsonl``, ``validation.jsonl``, ``test.jsonl``, ``cpt_chat.jsonl`` and
  ``manifest.json`` (kind ``round``).

Sampling unit: one example is one ``lineage.row`` of a kind. A ``tool_use`` question
has two records (plan and answer) on one row; a target counts questions, and the two
records stay together in sampling and in the split. A row that is in two kinds (for
example a ``grounded_qa`` passage ``<article id>#<ord>`` and a ``background`` row of
that article) is in the same split in both, so no split sees a passage of another.

No record whose ``lineage.source`` (or an entry of ``lineage.sources``) is an
evaluation-only source (``EVAL_ONLY_SOURCES``) may enter a round: ``assemble`` refuses
the whole round before it writes a file.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import random
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from episteme.config import get_settings
from episteme.harness.qa.capture import OUTPUT_TOOL
from episteme.sft.examples import Abstain, Background, GroundedQA
from episteme.sft.manifest import write_manifest
from episteme.sft.medquad import MedQuADExample
from episteme.sft.render import prompt_digest, reply_object, to_training_record

log = logging.getLogger(__name__)

EVAL_ONLY_SOURCES: tuple[str, ...] = ("medqa", "medmcqa", "pubmedqa")
DEFAULT_TARGETS: dict[str, int] = {
    "medquad": 3000,
    "grounded_qa": 5000,
    "background": 2000,
    "abstain": 2000,
    "tool_use": 1000,
}
SPLITS: tuple[str, ...] = ("train", "validation", "test")
# At most this many descriptor UIs of the translate_question reply go to search_passages
# (and never more than ``Settings.qa_max_descriptors``).
MAX_UIS = 3
CONVERT_KINDS: tuple[str, ...] = ("grounded_qa", "abstain", "background", "medquad")
CONVERT_MANIFEST = "convert_manifest.json"
_STEP_ORDER = {"plan": 0, "answer": 1}
_ORD = re.compile(r"#\d+$")


class NoTerms(ValueError):
    """The ``translate_question`` reply gives no descriptor UI for the question."""


class ToolError(ValueError):
    """The ``translate_question`` reply holds an ``error`` (a database or model error
    that ``QATools._run`` turned into a reply)."""


class TranslateError(RuntimeError):
    """``translate`` raised ``ValueError``. Not a ``ValueError``, so ``convert`` never
    counts it as a refused record: it ends the conversion."""


def split_of(row_id: str) -> Literal["train", "validation", "test"]:
    """The split of a row: the first 8 hex digits of ``sha256(row_id)`` as an integer,
    mod 100; below 90 is ``train``, below 95 ``validation``, the rest ``test``."""
    value = int(hashlib.sha256(row_id.encode("utf-8")).hexdigest()[:8], 16) % 100
    if value < 90:
        return "train"
    if value < 95:
        return "validation"
    return "test"


def split_key(row_id: str) -> str:
    """The row id that picks the split: the id without a passage ordinal ``#<n>``, so
    every passage of an article (``<article id>#<ord>``) and the article row itself
    land in one split."""
    return _ORD.sub("", row_id)


# --- conversion ---------------------------------------------------------------------


def _reply_uis(reply: Any) -> list[str]:
    """The descriptor UIs of a ``translate_question`` reply, in reply order, without
    repeats, at most ``MAX_UIS`` (and ``qa_max_descriptors``)."""
    try:
        parsed = json.loads(reply) if isinstance(reply, str) else reply
    except ValueError:
        return []
    items = parsed.get("terms") if isinstance(parsed, dict) else None
    uis: list[str] = []
    for item in items if isinstance(items, list) else []:
        ui = item.get("descriptor_ui") if isinstance(item, dict) else None
        if isinstance(ui, str) and ui and ui not in uis:
            uis.append(ui)
    return uis[: min(MAX_UIS, get_settings().qa_max_descriptors)]


def _example_of(record: dict, kind: str) -> Any:
    if kind == "medquad":
        return MedQuADExample(
            record["question"], record["answer"], record["source_ref"], record["collection"]
        )
    ex = record.get("example")
    if not isinstance(ex, dict):
        raise ValueError(f"a {kind} batch record needs an example object")
    if kind == "grounded_qa":
        return GroundedQA(ex["question"], ex["passage"], ex["passage_ref"], ex["answer"])
    if kind == "abstain":
        return Abstain(ex["question"], ex["reason"])
    return Background(ex["question"], tuple(ex["background"]), ex["passage_ref"])


def _lineage_of(record: dict, kind: str) -> dict:
    if kind == "medquad":
        return {"row": str(record["source_ref"]), "source": "medquad", "kind": kind}
    src = record.get("source_row")
    if not isinstance(src, dict) or src.get("id") is None:
        raise ValueError(f"a {kind} batch record needs a source_row with an id")
    lineage = {
        "row": str(src["id"]),
        "source": src.get("source"),
        "kind": kind,
        "subset": src.get("subset"),
        "content_hash": src.get("content_hash"),
        "teacher": record.get("teacher"),
    }
    if "_lineage" in src:
        lineage["row_lineage"] = src["_lineage"]
    return lineage


def record_from_batch(
    record: dict, kind: str, *, translate: Callable[[str], Any] | None = None
) -> dict:
    """The training record of one batch or MedQuAD record of ``kind``.

    ``translate(question)`` returns the ``translate_question`` reply (dict or JSON text);
    it is needed for every kind except ``medquad``. ``grounded_qa`` searches with the
    first up to 3 descriptor UIs of the reply, in reply order, and raises ``NoTerms``
    when the reply gives none. Raises ``ToolError`` when the reply holds an ``error``,
    and ``TranslateError`` when ``translate`` raises ``ValueError`` (other exceptions of
    ``translate`` propagate as they are). Raises ``ValueError`` for another kind, a record of
    another kind or a malformed record."""
    if kind not in CONVERT_KINDS:
        raise ValueError(f"no conversion for kind {kind!r}; expected one of {CONVERT_KINDS}")
    if record.get("kind") != kind:
        raise ValueError(f"record of kind {record.get('kind')!r} given as kind {kind!r}")
    try:
        example = _example_of(record, kind)
    except (KeyError, TypeError) as exc:
        raise ValueError(f"malformed {kind} record: missing {exc}") from None
    lineage = _lineage_of(record, kind)
    if kind == "medquad":
        return to_training_record(example, kind=kind, lineage=lineage)
    if translate is None:
        raise ValueError(f"kind {kind!r} needs translate for the translate_question reply")
    try:
        reply = translate(example.question)
    except ValueError as exc:
        raise TranslateError(f"translate failed for row {lineage['row']!r}: {exc}") from exc
    if "error" in reply_object(reply):
        raise ToolError(f"translate_question error for row {lineage['row']!r}")
    uis = _reply_uis(reply)
    if kind == "grounded_qa" and not uis:
        raise NoTerms(f"no descriptor UI for question of row {lineage['row']!r}")
    terms = {"reply": reply, "descriptor_uis": uis}
    return to_training_record(example, kind=kind, lineage=lineage, terms=terms)


def _read_jsonl(path: Path) -> list[dict]:
    records: list[dict] = []
    with Path(path).open(encoding="utf-8") as fh:
        for i, line in enumerate(fh, 1):
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                rec = None
            if not isinstance(rec, dict):
                raise ValueError(f"{path}: line {i} is not a JSON object")
            records.append(rec)
    return records


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _write_jsonl(path: Path, records: list[dict]) -> None:
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        for rec in records:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


def convert(
    inputs_raw: dict[str, Path], out_dir: Path, *, translate: Callable[[str], Any]
) -> dict[str, Path]:
    """Convert the raw ``examples.jsonl`` of each kind to ``out_dir/<kind>.jsonl``.

    Returns ``{kind: path}`` for ``assemble``. Writes ``out_dir/convert_manifest.json``
    (kind ``batch``) with the input paths and sha256 and, per kind, the counts
    ``kept``, ``no_terms``, ``tool_error`` (the ``translate_question`` reply holds an
    error) and ``invalid`` (a record ``record_from_batch`` refuses). An exception of
    ``translate`` ends the conversion."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    unknown = sorted(set(inputs_raw) - set(CONVERT_KINDS))
    if unknown:
        raise ValueError(f"no conversion for kinds {unknown}; expected some of {CONVERT_KINDS}")
    counts: dict[str, int] = {}
    inputs: list[dict] = []
    paths: dict[str, Path] = {}
    for kind in sorted(inputs_raw):
        src = Path(inputs_raw[kind])
        inputs.append({"kind": kind, "path": str(src), "sha256": _sha256(src)})
        kept: list[dict] = []
        no_terms = tool_error = invalid = 0
        for rec in _read_jsonl(src):
            try:
                kept.append(record_from_batch(rec, kind, translate=translate))
            except NoTerms as exc:
                no_terms += 1
                log.info("convert %s: dropped (no_terms): %s", kind, exc)
            except ToolError as exc:
                tool_error += 1
                log.warning("convert %s: dropped (tool_error): %s", kind, exc)
            except ValueError as exc:
                invalid += 1
                log.warning("convert %s: dropped (invalid): %s", kind, exc)
        dest = out_dir / f"{kind}.jsonl"
        _write_jsonl(dest, kept)
        paths[kind] = dest
        counts[f"{kind}_kept"] = len(kept)
        counts[f"{kind}_no_terms"] = no_terms
        counts[f"{kind}_tool_error"] = tool_error
        counts[f"{kind}_invalid"] = invalid
    write_manifest(
        out_dir / CONVERT_MANIFEST,
        "batch",
        inputs=inputs,
        counts=counts,
        config={
            "step": "convert",
            "kinds": sorted(inputs_raw),
            "max_uis": MAX_UIS,
            "prompt_digest": prompt_digest(teacher=True),
        },
    )
    return paths


# --- assembly -----------------------------------------------------------------------


def _check_record(rec: dict, kind: str, path: Path) -> str:
    """The row of ``rec``; ``ValueError`` for a record of another kind, without a row,
    or from an evaluation-only source."""
    if rec.get("kind") != kind:
        raise ValueError(f"{path}: record of kind {rec.get('kind')!r} in the {kind!r} input")
    lineage = rec.get("lineage")
    if not isinstance(lineage, dict):
        raise ValueError(f"{path}: a {kind} record has no lineage")
    sources = [lineage.get("source")]
    if isinstance(lineage.get("sources"), list):
        sources += lineage["sources"]
    bad = sorted({str(s) for s in sources if str(s).strip().lower() in EVAL_ONLY_SOURCES})
    if bad:
        raise ValueError(
            f"{path}: a {kind} record comes from evaluation-only sources {bad}; "
            "they may not enter training"
        )
    row = lineage.get("row")
    if row is None or str(row) == "":
        raise ValueError(f"{path}: a {kind} record has no lineage row")
    return str(row)


def _record_key(rec: dict) -> tuple:
    step = rec["lineage"].get("step")
    return (_STEP_ORDER.get(step, 2), str(step), json.dumps(rec, sort_keys=True))


def _tokens(rec: dict) -> int:
    """Whitespace words of the message texts and tool-call arguments of ``rec`` (the
    token convention of ``episteme.sft.slice``)."""
    n = 0
    for msg in rec.get("messages") or []:
        content = msg.get("content")
        if isinstance(content, str):
            n += len(content.split())
        for call in msg.get("tool_calls") or []:
            args = (call.get("function") or {}).get("arguments")
            if isinstance(args, str):
                n += len(args.split())
    return n


def _cpt_count(train: list[dict], share: float, cpt_tokens: int | None) -> int:
    if not train:
        return 0
    if cpt_tokens is None:
        count = round(share * len(train))
    else:
        mean = sum(_tokens(r) for r in train) / len(train)
        count = len(train) if mean == 0 else round(share * cpt_tokens / mean)
    return max(0, min(count, len(train)))


def estimate_train_tokens(
    records: list[dict], *, epochs: int, max_seq_len: int, tokens_per_word: float
) -> dict[str, Any]:
    """The training tokens of ``records`` (a train split): whitespace words of each record
    (``_tokens``) times ``tokens_per_word``, each record capped at ``max_seq_len`` (a longer
    record is cut or dropped by the trainer; ``records_over_max_seq_len`` counts them).
    ``tokens_per_epoch`` times ``epochs`` is ``tokens_total``, for a comparison with the
    ``max_hours`` of the run config and the measured tokens per hour. An estimate: the
    word count is not the tokenizer's, so ``tokens_per_word`` is a setting of the plan."""
    words = per_epoch = over = 0
    for rec in records:
        n = _tokens(rec)
        words += n
        tokens = math.ceil(n * tokens_per_word)
        if tokens > max_seq_len:
            over += 1
            tokens = max_seq_len
        per_epoch += tokens
    return {
        "records": len(records),
        "words": words,
        "tokens_per_word": tokens_per_word,
        "epochs": epochs,
        "max_seq_len": max_seq_len,
        "records_over_max_seq_len": over,
        "tokens_per_epoch": per_epoch,
        "tokens_total": per_epoch * epochs,
    }


def _check_shares(
    counts: dict[str, int], min_share: dict[str, float], max_share: dict[str, float]
) -> None:
    """Raise ``ValueError`` when the share of a kind in the train records is outside its
    bound. ``counts`` holds ``<kind>_train`` record counts."""
    kinds = sorted(k[: -len("_train")] for k in counts if k.endswith("_train") and k != "train")
    total = sum(counts[f"{k}_train"] for k in kinds)
    problems: list[str] = []
    for bound, limits in (("min", min_share), ("max", max_share)):
        for kind, limit in sorted(limits.items()):
            share = counts.get(f"{kind}_train", 0) / total if total else 0.0
            if (bound == "min" and share < limit) or (bound == "max" and share > limit):
                problems.append(f"{kind} share {share:.3f} is outside {bound} {limit}")
    if problems:
        raise ValueError("train split shares: " + "; ".join(problems))


# The record kind whose rows can be lookup rows (spec 8: the lookup share is a share of
# tool-use records; ``episteme.sft.trajectories.KIND``, not imported here).
LOOKUP_RECORD_KIND = "tool_use"


def _is_lookup(kind: str, group: list[dict]) -> bool:
    """A ``tool_use`` row is a lookup row when one of its records has an assistant tool
    call other than ``final_result`` (spec 8: lookup records; a model-only run calls no
    tool). A row of another kind is never one."""
    return kind == LOOKUP_RECORD_KIND and any(
        (call.get("function") or {}).get("name") != OUTPUT_TOOL
        for rec in group
        for msg in rec.get("messages") or []
        if msg.get("role") == "assistant"
        for call in msg.get("tool_calls") or []
    )


def assemble(
    inputs: dict[str, Path],
    out_dir: Path,
    *,
    targets: dict[str, int],
    seed: int,
    cpt_chat_share: float = 0.05,
    cpt_tokens: int | None = None,
    min_share: dict[str, float] | None = None,
    max_share: dict[str, float] | None = None,
    min_lookup_share: float | None = None,
    train_estimate: dict[str, Any] | None = None,
) -> dict:
    """Assemble one training round from training records (``{kind: path}``).

    Each kind is sampled down to ``targets[kind]`` rows, deterministically by ``seed``
    and independent of file order; a shortfall is recorded, never an error. Rows go to
    splits by ``split_of``. ``cpt_chat.jsonl`` holds train records only:
    ``cpt_chat_share * cpt_tokens / mean tokens of a train record`` of them, or
    ``cpt_chat_share * len(train)`` when ``cpt_tokens`` is None, at most all of train.

    Returns ``{"counts": ..., "shortfall": {kind: rows short}, "config_hash": ...}``.
    ``min_share`` and ``max_share`` (``{kind: fraction}``) bound the share of a kind in
    the records of the ``train`` split (a ``tool_use`` row has two records).
    ``min_lookup_share`` bounds the share of lookup records in the ``train`` split: the
    records of ``tool_use`` rows that call a tool other than ``final_result``
    (``_is_lookup``; spec 8).
    ``counts["train_lookup"]`` holds that record count, and the manifest and the result
    hold ``lookup_share`` (0.0 for an empty train split).
    Raises ``ValueError`` before writing anything for a kind without a target, a record
    of another kind or without a row, a record from ``EVAL_ONLY_SOURCES``, or a share
    outside its bound. ``train_estimate`` (``epochs``, ``max_seq_len``, ``tokens_per_word``)
    adds ``estimate_train_tokens`` of the train split to the manifest (``train_tokens``) and
    to the result."""
    no_target = sorted(set(inputs) - set(targets))
    if no_target:
        raise ValueError(f"no target for kinds {no_target}")
    out_dir = Path(out_dir)

    # Read and check every record before any file is written.
    groups: dict[str, dict[str, list[dict]]] = {}
    manifest_inputs: list[dict] = []
    for kind in sorted(inputs):
        path = Path(inputs[kind])
        manifest_inputs.append({"kind": kind, "path": str(path), "sha256": _sha256(path)})
        by_row: dict[str, list[dict]] = {}
        for rec in _read_jsonl(path):
            by_row.setdefault(_check_record(rec, kind, path), []).append(rec)
        groups[kind] = by_row

    counts: dict[str, int] = {}
    shortfall: dict[str, int] = {}
    split_groups: dict[str, list[list[dict]]] = {s: [] for s in SPLITS}
    train_lookup = 0
    for kind in sorted(set(targets) | set(groups)):
        target = int(targets[kind])
        by_row = groups.get(kind, {})
        rows = sorted(by_row)
        rng = random.Random(f"{seed}:{kind}")
        chosen = sorted(rng.sample(rows, min(target, len(rows))))
        if len(chosen) < target:
            shortfall[kind] = target - len(chosen)
        counts[kind] = len(chosen)
        counts[f"{kind}_available"] = len(rows)
        counts[f"{kind}_shortfall"] = shortfall.get(kind, 0)
        for split in SPLITS:
            counts[f"{kind}_{split}"] = 0
        for row in chosen:
            split = split_of(split_key(row))
            group = sorted(by_row[row], key=_record_key)
            split_groups[split].append(group)
            counts[f"{kind}_{split}"] += len(group)
            if split == "train" and _is_lookup(kind, group):
                train_lookup += len(group)

    # Not a ``<kind>_train`` key: ``_check_shares`` sums those as the train total.
    counts["train_lookup"] = train_lookup
    _check_shares(counts, min_share or {}, max_share or {})
    n_train = sum(len(g) for g in split_groups["train"])
    lookup_share = train_lookup / n_train if n_train else 0.0
    if min_lookup_share is not None and lookup_share < min_lookup_share:
        raise ValueError(
            f"train split shares: lookup share {lookup_share:.3f} is outside min "
            f"{min_lookup_share} ({train_lookup} lookup records of {n_train})"
        )
    out_dir.mkdir(parents=True, exist_ok=True)
    split_records: dict[str, list[dict]] = {}
    for split in SPLITS:
        ordered = split_groups[split]
        random.Random(f"{seed}:{split}").shuffle(ordered)
        split_records[split] = [rec for group in ordered for rec in group]
        _write_jsonl(out_dir / f"{split}.jsonl", split_records[split])
        counts[split] = len(split_records[split])

    train = split_records["train"]
    n_cpt = _cpt_count(train, cpt_chat_share, cpt_tokens)
    cpt = random.Random(f"{seed}:cpt_chat").sample(train, n_cpt)
    _write_jsonl(out_dir / "cpt_chat.jsonl", cpt)
    counts["cpt_chat"] = len(cpt)

    config = {
        "targets": dict(sorted(targets.items())),
        "seed": seed,
        "cpt_chat_share": cpt_chat_share,
        "cpt_tokens": cpt_tokens,
        "sampling_unit": "lineage.row",
        "split_rule": (
            "sha256(row without #<ord>)[:8] % 100: <90 train, <95 validation, else test"
        ),
        "token_count": "whitespace words of message texts and tool-call arguments",
        "eval_only_sources": list(EVAL_ONLY_SOURCES),
    }
    extra: dict[str, Any] = {"shortfall": shortfall, "lookup_share": lookup_share}
    result: dict[str, Any] = {
        "counts": counts,
        "shortfall": shortfall,
        "lookup_share": lookup_share,
    }
    if train_estimate is not None:
        extra["train_tokens"] = result["train_tokens"] = estimate_train_tokens(
            train, **train_estimate
        )
    digest = write_manifest(
        out_dir / "manifest.json",
        "round",
        inputs=manifest_inputs,
        counts=counts,
        config=config,
        extra=extra,
    )
    return {**result, "config_hash": digest}
