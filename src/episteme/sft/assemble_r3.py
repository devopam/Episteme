"""Round 3 assembly (spec 2026-12-28, section 5.6). No teacher call, no database.

The round 3 set has these origins:

- ``reused``: the round 2 ``tool_use`` rows that ``reuse`` kept, minus the rows that the
  judge filter dropped (``tool_use/<row>`` ids). With a judge run only the ``model_only``
  rows that have a passing verdict in ``judged.jsonl`` stay; a candidate with no verdict stops
  the command (``allow_unjudged`` leaves it out and counts it);
- ``re_captured``: ``tool_use`` rows captured again for the close-twin list of ``reuse``;
- ``new_f2``: ``no_answer_db`` rows from the no-such-term capture;
- ``stage_b``: the round 2 ``grounded_qa``, ``medquad``, ``background`` and ``abstain``
  training records, minus the ``background`` rows that the judge filter dropped;

``assemble_round3`` writes the merged inputs, calls ``dataset.assemble`` (the round 2 sampling,
row-level split and mix limits; the plan file ``train/sft/r3-round.json`` holds the numbers)
and adds a ``round3`` block to the round manifest: counts per origin, rows dropped per
reason, ``prompt_digest`` and the sha256 of every input.

The split is a hash of the row id (``dataset.split_of``), so a reused row stays in the split
that it had in round 2. With ``round2_dir`` the step also checks that no row of the round 2
test split is in the round 3 train or validation split.

Stage B records get the current answer system message (their stored plan
is kept; the rules text is replaced), as ``reuse`` does for ``tool_use`` records.
"""

from __future__ import annotations

import copy
import json
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

from episteme.harness.qa.run import answer_instructions
from episteme.sft import judge_filter, reuse
from episteme.sft.dataset import SPLITS, assemble, split_key
from episteme.sft.render import prompt_digest

DEFAULT_PLAN = Path(__file__).resolve().parents[3] / "train" / "sft" / "r3-round.json"
STAGE_B_KINDS: tuple[str, ...] = ("grounded_qa", "medquad", "background", "abstain")
TOOL_USE = "tool_use"
NO_ANSWER_DB = "no_answer_db"
ORIGINS: tuple[str, ...] = ("reused", "re_captured", "new_f2", "stage_b")


class AssembleError(ValueError):
    """An input is missing, stale or inconsistent."""


def load_plan(path: Path | str | None = None) -> dict[str, Any]:
    """The round 3 assembly plan. ``targets.tool_use`` is ``"all"`` or a count."""
    data = json.loads(Path(path or DEFAULT_PLAN).read_text("utf-8"))
    try:
        data["seed"]
        targets = data["targets"]
        data["train_estimate"]["tokens_per_word"]
    except (KeyError, TypeError) as exc:
        raise AssembleError(f"round 3 plan: missing {exc}") from None
    for kind, value in targets.items():
        if value == "all" and kind == TOOL_USE:
            continue
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise AssembleError(f"round 3 plan: target {kind} must be a positive integer")
    missing = [k for k in (*STAGE_B_KINDS, TOOL_USE) if k not in targets]
    if missing:
        raise AssembleError(f"round 3 plan: no target for {missing}")
    if not set(data.get("max_share") or {}) <= set(targets):
        raise AssembleError("round 3 plan: max_share names a kind without a target")
    return data


def _tool_rows(records: list[dict], what: str) -> dict[str, dict[str, dict]]:
    """``{row: {plan, answer}}``; ``AssembleError`` for a bad or incomplete row."""
    try:
        rows = reuse.group_rows(records)
    except reuse.ReuseError as exc:
        raise AssembleError(f"{what}: {exc}") from None
    for row, steps in rows.items():
        if set(steps) != {"plan", "answer"}:
            raise AssembleError(f"{what}: row {row} needs a plan and an answer record")
        for rec in steps.values():
            if rec.get("kind") != TOOL_USE:
                raise AssembleError(f"{what}: row {row} is not a {TOOL_USE} record")
    return rows


def _flat(rows: dict[str, dict[str, dict]]) -> list[dict]:
    return [rec for steps in rows.values() for rec in (steps["plan"], steps["answer"])]


def refresh_system(rec: dict, settings: Any) -> dict:
    """A copy of ``rec`` with the current answer system message; the plan in the stored
    message stays. A record with no leading system message (MedQuAD) is returned as it is."""
    msgs = rec.get("messages") or []
    if not msgs or msgs[0].get("role") != "system":
        return rec
    try:
        plan_json = reuse.stored_plan_json(rec)
    except reuse.ReuseError as exc:
        raise AssembleError(f"row {(rec.get('lineage') or {}).get('row')}: {exc}") from None
    new = copy.deepcopy(rec)
    new["messages"][0]["content"] = answer_instructions(plan_json, settings)
    return new


def _single_rows(records: list[dict], kind: str, what: str) -> list[dict]:
    seen: set[str] = set()
    for rec in records:
        row = str((rec.get("lineage") or {}).get("row"))
        if row in seen:
            raise AssembleError(f"{what}: row {row} appears twice in kind {kind}")
        seen.add(row)
    return records


def _read_dropped_ids(judge_dir: Path) -> tuple[set[str], dict]:
    manifest = json.loads((judge_dir / "manifest.json").read_text("utf-8"))
    ids = {str(r["id"]) for r in reuse.read_jsonl(judge_dir / "dropped.jsonl") if "id" in r}
    return ids, manifest


def _check_digest(manifest: dict, what: str) -> None:
    if manifest.get("prompt_digest") != prompt_digest():
        raise AssembleError(
            f"{what}: its prompt_digest differs from the current prompts; run it again"
        )


def _check_capture(path: Path, what: str) -> None:
    """The capture manifest next to ``path`` (``manifest.json``) and the manifests of its
    earlier runs (``manifest.run-<k>.json``) must hold the current ``prompt_digest``
    (``config.prompt_digest``)."""
    mpath = path.parent / "manifest.json"
    if not mpath.exists():
        raise AssembleError(f"{what}: no manifest.json next to {path}")
    for one in [mpath, *sorted(path.parent.glob("manifest.run-*.json"))]:
        manifest = json.loads(one.read_text("utf-8"))
        digest = (manifest.get("config") or {}).get("prompt_digest", manifest.get("prompt_digest"))
        if digest != prompt_digest():
            raise AssembleError(
                f"{what}: its prompt_digest ({one.name}) differs from the current prompts; "
                "capture again"
            )


def _row_split(rec: dict) -> tuple[str, str]:
    row = str((rec.get("lineage") or {}).get("row"))
    return rec["kind"], row


def assemble_round3(
    out_dir: Path | str,
    settings: Any,
    *,
    reuse_dir: Path | str,
    stage_b: dict[str, list[Path | str]],
    judge_dir: Path | str | None = None,
    allow_unjudged: bool = False,
    allow_partial_probe: bool = False,
    recapture: Path | str | None = None,
    f2: Path | str | None = None,
    allow_missing_stage_b: bool = False,
    round2_dir: Path | str | None = None,
    plan: dict[str, Any] | None = None,
    progress: Callable[[str], None] | None = None,
) -> dict:
    """Merge the inputs, assemble, check, and write the round to ``out_dir``. Returns the
    round manifest. ``AssembleError`` before any round file is written for a stale, repeated
    or inconsistent input."""
    say = progress or (lambda _m: None)
    plan = plan or load_plan()
    out = Path(out_dir)
    reuse_dir = Path(reuse_dir)
    unknown = sorted(set(stage_b) - set(STAGE_B_KINDS))
    if unknown:
        raise AssembleError(f"unknown stage B kinds {unknown}; expected {STAGE_B_KINDS}")
    missing = sorted(
        k for k in STAGE_B_KINDS if k not in stage_b and int(plan["targets"].get(k, 0)) > 0
    )
    if missing and not allow_missing_stage_b:
        raise AssembleError(
            f"no stage B input for {missing} (each has a target); pass --stage-b or "
            "allow_missing_stage_b"
        )
    sha: dict[str, str] = {}

    def track(path: Path | str) -> Path:
        p = Path(path)
        sha[str(p)] = reuse.file_sha256(p)
        return p

    # -- judge result -----------------------------------------------------------------
    judge_ids: set[str] = set()
    judge_ok: set[str] = set()
    judge_info: dict[str, Any] = {"run": False}
    jman: dict = {}
    jd: Path | None = Path(judge_dir) if judge_dir is not None else None
    if jd is not None:
        track(jd / "dropped.jsonl")
        track(jd / "manifest.json")
        judge_ids, jman = _read_dropped_ids(jd)
        _check_digest(jman, "the judge-filter manifest")
        judged = judge_filter.read_judged(track(jd / "judged.jsonl"))
        judge_ok = {i for i, v in judged.items() if v["ok"]}
    unjudged: Counter = Counter()

    def verdict(cid: str, what: str) -> str:
        """``keep``, ``drop`` or ``unjudged`` for a candidate id; ``keep`` with no judge run."""
        if jd is None:
            return "keep"
        if cid in judge_ids:
            return "drop"
        if cid in judge_ok:
            return "keep"
        unjudged[what] += 1
        return "unjudged"

    # -- tool_use origins ---------------------------------------------------------------
    track(reuse_dir / "manifest.json")
    reuse_manifest = json.loads((reuse_dir / "manifest.json").read_text("utf-8"))
    _check_digest(reuse_manifest, "the reuse manifest")
    probe = reuse_manifest.get("probe") or {}
    if (not probe.get("run") or probe.get("limit") is not None) and not allow_partial_probe:
        raise AssembleError(
            "the close-twin probe did not run on every call (probe.run false or a limit set); "
            "run reuse --probe without --limit or pass allow_partial_probe"
        )
    reused_all = _tool_rows(reuse.read_jsonl(track(reuse_dir / "records.jsonl")), "reused records")
    if jd is not None and sha[str(reuse_dir / "records.jsonl")] not in {
        i.get("sha256") for i in jman.get("inputs") or []
    }:
        raise AssembleError(
            "the judge filter ran on other reuse records (no input sha256 equals the sha256 "
            "of the reuse records.jsonl); run judge-filter again"
        )
    reused = {}
    judge_dropped_tool = 0
    for row, steps in reused_all.items():
        if (steps["answer"].get("lineage") or {}).get("question_kind") == judge_filter.JUDGE_KIND:
            v = verdict(f"{TOOL_USE}/{row}", TOOL_USE)
            if v == "drop":
                judge_dropped_tool += 1
            if v != "keep":
                continue
        reused[row] = steps

    recapture_list = (
        {r["row"] for r in reuse.read_jsonl(track(reuse_dir / "recapture.jsonl"))}
        if (reuse_dir / "recapture.jsonl").exists()
        else set()
    )
    captured: dict[str, dict[str, dict]] = {}
    if recapture is not None:
        _check_capture(Path(recapture), "the re-capture manifest")
        captured = _tool_rows(reuse.read_jsonl(track(recapture)), "re-captured records")
        stray = sorted(set(captured) - recapture_list)
        if stray:
            raise AssembleError(f"re-captured rows not on the re-capture list: {stray[:5]}")
    f2_rows: dict[str, dict[str, dict]] = {}
    if f2 is not None:
        _check_capture(Path(f2), "the F2 capture manifest")
        f2_rows = _tool_rows(reuse.read_jsonl(track(f2)), "F2 records")
        bad = sorted(
            r
            for r, s in f2_rows.items()
            if (s["answer"].get("lineage") or {}).get("question_kind") != NO_ANSWER_DB
        )
        if bad:
            raise AssembleError(f"F2 rows are not {NO_ANSWER_DB} questions: {bad[:5]}")
    for (a, left), (b, right) in (
        (("reused", reused), ("re_captured", captured)),
        (("reused", reused), ("new_f2", f2_rows)),
        (("re_captured", captured), ("new_f2", f2_rows)),
    ):
        clash = sorted(set(left) & set(right))
        if clash:
            raise AssembleError(f"rows in both {a} and {b}: {clash[:5]}")
    tool_origin = {
        **dict.fromkeys(reused, "reused"),
        **dict.fromkeys(captured, "re_captured"),
        **dict.fromkeys(f2_rows, "new_f2"),
    }
    tool_records = _flat(reused) + _flat(captured) + _flat(f2_rows)

    # -- stage B -----------------------------------------------------------
    kind_records: dict[str, list[dict]] = {TOOL_USE: tool_records}
    stage_b_dropped = Counter()
    for kind in STAGE_B_KINDS:
        paths = stage_b.get(kind) or []
        recs: list[dict] = []
        for p in paths:
            recs.extend(r for r in reuse.read_jsonl(track(p)) if r.get("kind") == kind)
        _single_rows(recs, kind, f"stage B {kind}")
        if kind == "background":
            keep = [
                r
                for r in recs
                if verdict(f"background/{r['lineage']['row']}", "background") == "keep"
            ]
            stage_b_dropped["judge"] = len(recs) - len(keep) - unjudged["background"]
            recs = keep
        if kind in stage_b:
            kind_records[kind] = [refresh_system(r, settings) for r in recs]

    if unjudged and not allow_unjudged:
        raise AssembleError(
            f"judge candidates with no verdict: {dict(unjudged)}; finish judge-filter "
            "(the round 2 background file it reads must be the one passed here) or pass "
            "allow_unjudged to leave them out"
        )

    if jd is not None:
        judge_info = {
            "run": True,
            "dropped": len(judge_ids),
            "ok_verdicts": len(judge_ok),
            "unjudged": dict(unjudged),
            "judge_digest": jman.get("judge_digest"),
        }

    # -- merged input files, targets ----------------------------------------------------
    inputs_dir = out / "inputs"
    inputs_dir.mkdir(parents=True, exist_ok=True)
    paths: dict[str, Path] = {}
    for kind, recs in kind_records.items():
        paths[kind] = inputs_dir / f"{kind}.jsonl"
        reuse.write_jsonl(paths[kind], recs)
    targets = {k: v for k, v in plan["targets"].items() if k in paths}
    if targets.get(TOOL_USE) == "all":
        targets[TOOL_USE] = len(tool_origin)
    say(f"assembling: {', '.join(f'{k}={len(v)}' for k, v in sorted(kind_records.items()))}")
    result = assemble(
        paths,
        out,
        targets={k: int(v) for k, v in targets.items()},
        seed=int(plan["seed"]),
        max_share=plan.get("max_share"),
        min_share=plan.get("min_share"),
        min_lookup_share=plan.get("min_lookup_share"),
        train_estimate=dict(plan["train_estimate"]),
    )

    # -- checks on the written round ----------------------------------------------------
    split_rows: dict[str, set[str]] = {}
    chosen: dict[str, Counter] = {o: Counter() for o in ORIGINS}
    rows_chosen: dict[str, set] = {o: set() for o in ORIGINS}
    for split in SPLITS:
        keys: set[str] = set()
        for rec in reuse.read_jsonl(out / f"{split}.jsonl"):
            kind, row = _row_split(rec)
            keys.add(split_key(row))
            origin = tool_origin.get(row, "?") if kind == TOOL_USE else "stage_b"
            chosen[origin][f"{split}_records"] += 1
            rows_chosen[origin].add((kind, row, split))
        split_rows[split] = keys
    for a, b in (("train", "validation"), ("train", "test"), ("validation", "test")):
        clash = split_rows[a] & split_rows[b]
        if clash:
            raise AssembleError(f"rows in both the {a} and the {b} split: {sorted(clash)[:5]}")
    round2_leaks = 0
    if round2_dir is not None:
        r2_test = {
            split_key(str((r.get("lineage") or {}).get("row")))
            for r in reuse.read_jsonl(track(Path(round2_dir) / "test.jsonl"))
        }
        leak = sorted(r2_test & (split_rows["train"] | split_rows["validation"]))
        round2_leaks = len(leak)
        if leak:
            raise AssembleError(f"round 2 test rows in the round 3 train or validation: {leak[:5]}")

    # -- manifest -----------------------------------------------------------------------
    origins: dict[str, Any] = {}
    available = {
        "reused": len(reused),
        "re_captured": len(captured),
        "new_f2": len(f2_rows),
        "stage_b": sum(len(v) for k, v in kind_records.items() if k in STAGE_B_KINDS),
    }
    for origin in ORIGINS:
        by_split = {s: chosen[origin].get(f"{s}_records", 0) for s in SPLITS}
        origins[origin] = {
            "records_available": available[origin]
            * (2 if origin in ("reused", "re_captured", "new_f2") else 1),
            "rows_chosen": len(rows_chosen[origin]),
            "records_chosen": sum(by_split.values()),
            "records_by_split": by_split,
        }
    round3 = {
        "prompt_digest": prompt_digest(),
        "origins": origins,
        "reuse": {
            "rows_in": reuse_manifest.get("rows_in"),
            "rows_kept": reuse_manifest.get("rows_kept"),
            "dropped_by_reason": reuse_manifest.get("dropped"),
            "recapture_listed": len(recapture_list),
            "recapture_done": len(captured),
            "recapture_missing": len(recapture_list - set(captured)),
            "probe_run": bool((reuse_manifest.get("probe") or {}).get("run")),
        },
        "judge": {
            **judge_info,
            "tool_use_rows_dropped": judge_dropped_tool,
            "background_rows_dropped": stage_b_dropped["judge"],
        },
        "round2_test_leaks": round2_leaks,
        "input_sha256": dict(sorted(sha.items())),
    }
    manifest_path = out / "manifest.json"
    manifest = json.loads(manifest_path.read_text("utf-8"))
    manifest["round3"] = round3
    manifest["prompt_digest"] = round3["prompt_digest"]
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")
    return {**manifest, "result": result}
