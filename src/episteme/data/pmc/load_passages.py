#!/usr/bin/env python3
"""The ``pmc passages`` stage: JATS XML -> ``episteme.article_passage``, per PMC id bucket.

Input: ``<raw_dir>/xml/**/PMC<id>.<version>.xml`` (directories whose names start with
``.`` or ``_`` are skipped). Only the highest version of each PMC id is read; for the same
id and version the first file by input key is kept.

Unit of work: one PMC id bucket (``buckets.bucket_of`` / ``bucket_key``, the width of the
extract stage). Per bucket:

1. Look up the stored article of each file (``pmcid:PMC<id>`` in ``episteme.article_body``,
   source ``pmc``). A file without a loaded article is counted (``missing_articles``) and
   not loaded.
2. Parse each file with ``parse_jats_passages``. A file that does not parse is listed in
   the failed inputs and gets a failed marker; a file that parses but holds no title,
   abstract or body text is counted as ``no_passages``.
3. One transaction: ``COPY`` the new rows into a session temp table, ``DELETE`` the
   passages whose ``source_file`` is an input key of this bucket (now, or at the last
   completed run when that file is no longer on disk) or whose ``article_id`` is an
   article of this bucket (a new version has a new input key), ``INSERT`` the new rows,
   one ``load_commit`` audit row, commit. A file that failed keeps its old passages.
4. After the commit: the bucket success marker under ``_ops/pmc_passages/`` (its
   ``inputs`` is the fingerprint ``[input_key, size, mtime_ns]`` of the files read).

Restart: a bucket whose marker ``inputs`` equal the fingerprint of its files now is
skipped, unless ``--force``, or unless an article that was missing at that run is loaded
now. A changed, added or removed file re-does its bucket. ``--max-files N`` reads the first
N files in bucket order; the last bucket is then partial, so a later full run re-does it.

``--sample`` reads N files (``--max-files``, default 200) spread evenly over the buckets,
and the largest file. ``--report`` parses the selected files and prints counts; it writes
nothing and needs no database.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import time
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import defusedxml.ElementTree as ET

from episteme import audit_trail
from episteme.config import get_settings
from episteme.data.checkpoint_markers import (
    failed_marker_path,
    input_key,
    mark_failed,
    mark_success,
    ops_root,
    success_marker_path,
    write_marker,
)
from episteme.data.pmc.buckets import bucket_ids, bucket_key
from episteme.data.pmc.passages import parse_jats_passages
from episteme.ops.skip import add_skip_args, check_skip_args
from episteme.ops.stop import stage_guard

_LOG = logging.getLogger(__name__)

SOURCE = "pmc"
# Markers and the failed-inputs file live under _ops/pmc_passages/, apart from the
# extract markers of _ops/pmc/.
OPS_SOURCE = "pmc_passages"
STAGE = "passages"
FAILED_INPUTS_FILE = "failed_inputs.json"
DEFAULT_SAMPLE_FILES = 200
# The bucket marker and the failed-inputs file list at most this many failed files.
_FAILED_LISTED = 100

_XML_RE = re.compile(r"^PMC(\d+)\.(\d+)\.xml$")
_COLUMNS = "article_id, source, ord, section_path, kind, text, n_words, source_file"

Row = tuple[str, str, int, str, str, str, int, str]
LookupIds = Callable[[list[str]], set[str]]
# write_bucket(bucket_key, rows, plan): ``plan()`` is called after ``rows`` is consumed and
# returns ``{"delete_keys", "delete_ids", "summary"}`` (a failed file is known only then).
WriteBucket = Callable[[str, Iterable[Row], Callable[[], dict[str, Any]]], int]


def bucket_of(pmc_id: int) -> int:
    return pmc_id // bucket_ids()


def article_id_of_key(key: str) -> str | None:
    """``pmcid:PMC<id>`` of an input key (its last ``__`` part is the file name), or
    ``None`` when the name is not ``PMC<id>.<version>.xml``."""
    m = _XML_RE.match(key.rsplit("__", 1)[-1])
    return f"pmcid:PMC{m.group(1)}" if m else None


def file_key(path: Path, raw_dir: Path) -> str:
    """The input key of one XML file: ``source_file`` of its rows and its marker name."""
    return input_key(path, raw_dir)


@dataclass(frozen=True)
class XmlInput:
    path: Path
    key: str
    pmc_id: int
    version: int

    @property
    def article_id(self) -> str:
        return f"pmcid:PMC{self.pmc_id}"


def discover_xml_files(raw_dir: Path) -> list[Path]:
    """``PMC<id>.<version>.xml`` files under ``raw_dir/xml`` (recursive, no stat)."""
    root = Path(raw_dir) / "xml"
    out: list[Path] = []
    if not root.is_dir():
        return out
    stack = [root]
    while stack:
        d = stack.pop()
        with os.scandir(d) as it:
            for e in it:
                if e.is_dir(follow_symlinks=False):
                    if not e.name.startswith((".", "_")):
                        stack.append(Path(e.path))
                elif _XML_RE.match(e.name):
                    out.append(Path(e.path))
    return out


def group_inputs(files: Iterable[Path], raw_dir: Path) -> list[XmlInput]:
    """The highest version of each PMC id, sorted by bucket, then input key."""
    best: dict[int, XmlInput] = {}
    for p in files:
        m = _XML_RE.match(p.name)
        if m is None:
            continue
        cand = XmlInput(p, file_key(p, raw_dir), int(m.group(1)), int(m.group(2)))
        cur = best.get(cand.pmc_id)
        if (
            cur is None
            or cand.version > cur.version
            or (cand.version == cur.version and cand.key < cur.key)
        ):
            best[cand.pmc_id] = cand
    return sorted(best.values(), key=lambda x: (bucket_of(x.pmc_id), x.key))


def _sample(inputs: list[XmlInput], n: int) -> list[XmlInput]:
    """``n`` files spread evenly over ``inputs`` (bucket order), one of them the largest."""
    if n <= 0 or len(inputs) <= n:
        return inputs
    largest = max(inputs, key=lambda x: x.path.stat().st_size)
    picked: dict[str, XmlInput] = {largest.key: largest}
    step = len(inputs) / n
    i = 0
    while len(picked) < n and i < n:
        x = inputs[int(i * step)]
        picked.setdefault(x.key, x)
        i += 1
    for x in inputs:  # the largest fell on a spread pick: fill up
        if len(picked) >= n:
            break
        picked.setdefault(x.key, x)
    return sorted(picked.values(), key=lambda x: (bucket_of(x.pmc_id), x.key))


def _pick(inputs: list[XmlInput], max_files: int, sample: bool) -> list[XmlInput]:
    if sample:
        return _sample(inputs, max_files or DEFAULT_SAMPLE_FILES)
    if max_files and max_files > 0:
        return inputs[:max_files]
    return inputs


def select_inputs(raw_dir: Path, *, max_files: int = 0, sample: bool = False) -> list[XmlInput]:
    return _pick(group_inputs(discover_xml_files(raw_dir), raw_dir), max_files, sample)


def by_bucket(inputs: list[XmlInput]) -> dict[str, list[XmlInput]]:
    out: dict[str, list[XmlInput]] = {}
    for x in inputs:
        out.setdefault(bucket_key(bucket_of(x.pmc_id)), []).append(x)
    return out


def fingerprint(inputs: list[XmlInput]) -> list[list]:
    entries = []
    for x in inputs:
        st = x.path.stat()
        entries.append([x.key, st.st_size, st.st_mtime_ns])
    return entries


def check_width(processed_dir: Path) -> int:
    """Store the bucket width at the first run; refuse a run at another width before
    anything is written. Another width gives other bucket keys, so every marker would
    name other files."""
    width = bucket_ids()
    path = ops_root(processed_dir, OPS_SOURCE) / "bucket_width.json"
    if not path.is_file():
        write_marker(path, {"bucket_ids": width})
        return width
    stored = int(json.loads(path.read_text(encoding="utf-8"))["bucket_ids"])
    if stored != width:
        raise RuntimeError(
            f"PMC bucket width is {width} (EPISTEME_PMC_BUCKET_IDS) but the passage markers "
            f"under {path.parent} were written at {stored}. Set the width back to {stored}, "
            f"or delete {path.parent} and run with --force."
        )
    return width


def _parse_error(path: Path) -> str | None:
    """For a file that gave no passages: the parse error, or ``None`` when it parses
    (it holds no title, abstract or body text)."""
    try:
        ET.parse(path)
    except Exception as e:  # noqa: BLE001 - any parse or read error fails the file
        return f"{type(e).__name__}: {e}"
    return None


def _read_marker(processed_dir: Path, key: str) -> dict[str, Any] | None:
    p = success_marker_path(processed_dir, OPS_SOURCE, key)
    try:
        payload = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    st = payload.get("stats") if isinstance(payload, dict) else None
    if not isinstance(st, dict) or not isinstance(st.get("inputs"), list):
        return None
    return st


def process_bucket(
    key: str,
    inputs: list[XmlInput],
    *,
    processed_dir: Path,
    min_words: int,
    max_words: int,
    lookup_ids: LookupIds,
    write_bucket: WriteBucket,
    force: bool = False,
    on_disk: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Load the passages of one bucket. ``on_disk``: the input keys of every file this run
    discovered (all buckets). A key of the last run of this bucket that is still on disk is
    never deleted here: in this bucket it is read again (or not read on purpose by
    ``--max-files`` / ``--sample``), in another bucket (after a width change) it is not ours.
    Never raises for a bucket error: the result has ``ok`` False and the bucket gets a
    failed marker."""
    t0 = time.time()
    try:
        fp = fingerprint(inputs)
        done = _read_marker(processed_dir, key)
        if not force and done is not None and done["inputs"] == fp:
            missing = [str(m) for m in done.get("missing_ids") or []]
            if not missing or not lookup_ids(missing):
                return {
                    "bucket": key,
                    "skipped": True,
                    "failed_inputs": int(done.get("failed_inputs") or 0),
                    "missing_articles": len(missing),
                }
        ids = [x.article_id for x in inputs]
        known = lookup_ids(ids)
        # Keys of the last run whose file is gone (or superseded) lose their rows too.
        old_keys = [str(e[0]) for e in done["inputs"]] if done is not None else []
        old_keys = [k for k in old_keys if k not in on_disk]

        failed: list[dict[str, str]] = []
        failed_keys: set[str] = set()  # every failed file (``failed`` is capped)
        missing_ids: list[str] = []
        counts: Counter[str] = Counter()
        kinds: Counter[str] = Counter()

        def rows() -> Iterator[Row]:
            for x in inputs:
                if x.article_id not in known:
                    missing_ids.append(x.article_id)
                    continue
                passages = parse_jats_passages(x.path, min_words=min_words, max_words=max_words)
                if not passages:
                    err = _parse_error(x.path)
                    if err is not None:
                        counts["failed"] += 1
                        failed_keys.add(x.key)
                        if len(failed) < _FAILED_LISTED:
                            failed.append({"file": x.key, "error": err})
                        mark_failed(
                            processed_dir, OPS_SOURCE, x.key, error_class="parse_error", message=err
                        )
                        continue
                    counts["no_passages"] += 1
                else:
                    counts["loaded_files"] += 1
                failed_marker_path(processed_dir, OPS_SOURCE, x.key).unlink(missing_ok=True)
                for p in passages:
                    kinds[p.kind] += 1
                    yield (
                        x.article_id,
                        SOURCE,
                        p.ord,
                        p.section_path,
                        p.kind,
                        p.text,
                        p.n_words,
                        x.key,
                    )

        def summary() -> dict[str, Any]:
            return {
                "bucket": key,
                "files": len(inputs),
                "loaded_files": counts["loaded_files"],
                "no_passages": counts["no_passages"],
                "failed_inputs": counts["failed"],
                "missing_articles": len(missing_ids),
                "passages": sum(kinds.values()),
                "kinds": dict(kinds),
                "min_words": min_words,
                "max_words": max_words,
            }

        def plan() -> dict[str, Any]:
            # A file that failed (bad XML or a read error) keeps the rows it had.
            bad = {f["file"] for f in failed} | failed_keys
            bad_ids = {x.article_id for x in inputs if x.key in bad}
            # An older version of a failed article (its key is gone from disk) keeps its rows.
            old = [k for k in old_keys if article_id_of_key(k) not in bad_ids]
            return {
                "delete_keys": list(
                    dict.fromkeys([x.key for x in inputs if x.key not in bad] + old)
                ),
                "delete_ids": [i for i in ids if i not in bad_ids],
                "summary": summary(),
            }

        n_rows = write_bucket(key, rows(), plan)
        stats = {
            **summary(),
            "failed_files": failed[:_FAILED_LISTED],
            "missing_ids": missing_ids,
            "inputs": fp,
            "elapsed_sec": round(time.time() - t0, 3),
        }
        # After the commit: a stop before this line re-does the bucket, which is safe.
        mark_success(processed_dir, OPS_SOURCE, key, stats=stats)
        return {
            "bucket": key,
            "skipped": False,
            "ok": True,
            "rows": n_rows,
            **{k: v for k, v in stats.items() if k not in ("inputs", "missing_ids")},
        }
    except Exception as e:  # noqa: BLE001 - recorded; the run stops at a failed bucket
        mark_failed(
            processed_dir, OPS_SOURCE, key, error_class=type(e).__name__, message=str(e), exc=e
        )
        return {"bucket": key, "skipped": False, "ok": False, "error": f"{type(e).__name__}: {e}"}


def load_passages(
    raw_dir: Path,
    processed_dir: Path,
    *,
    min_words: int,
    max_words: int,
    lookup_ids: LookupIds,
    write_bucket: WriteBucket,
    max_files: int = 0,
    sample: bool = False,
    force: bool = False,
    skip_units: list[str] | None = None,
    skip_reason: str | None = None,
    verbose: bool = False,
) -> dict[str, Any]:
    """Load the passages of the selected files, bucket by bucket. Stops at the first
    failed bucket (fail fast; a re-run resumes from the markers)."""
    raw_dir, processed_dir = Path(raw_dir), Path(processed_dir)
    every = group_inputs(discover_xml_files(raw_dir), raw_dir)
    inputs = _pick(every, max_files, sample)
    buckets = by_bucket(inputs)
    on_disk = frozenset(x.key for x in every)
    check_width(processed_dir)
    keys = list(buckets)
    if skip_units:
        from episteme.ops import skip

        keep = set(
            skip.apply_skips(
                SOURCE, STAGE, keys, skip_units, skip_reason, run_id=get_settings().run_id
            )
        )
        keys = [k for k in keys if k in keep]

    results: list[dict[str, Any]] = []
    for k in keys:
        r = process_bucket(
            k,
            buckets[k],
            processed_dir=processed_dir,
            min_words=min_words,
            max_words=max_words,
            lookup_ids=lookup_ids,
            write_bucket=write_bucket,
            force=force,
            on_disk=on_disk,
        )
        results.append(r)
        if verbose:
            if r.get("skipped"):
                print(f"skip {k}", file=sys.stderr)
            elif r.get("ok"):
                print(
                    f"ok {k} files={r['files']} rows={r['rows']} failed={r['failed_inputs']} "
                    f"missing={r['missing_articles']}",
                    file=sys.stderr,
                )
        if not r.get("ok") and not r.get("skipped"):
            print(f"FAIL {k}: {r.get('error')}", file=sys.stderr)
            break

    failed_files = [f["file"] for r in results for f in r.get("failed_files") or []]
    res = {
        "buckets": len(keys),
        "files": sum(len(buckets[k]) for k in keys),
        "ok": sum(1 for r in results if r.get("ok")),
        "skipped": sum(1 for r in results if r.get("skipped")),
        "failed": sum(1 for r in results if not r.get("ok") and not r.get("skipped")),
        "rows": sum(int(r.get("rows") or 0) for r in results),
        "failed_inputs": sum(int(r.get("failed_inputs") or 0) for r in results),
        "no_passages": sum(int(r.get("no_passages") or 0) for r in results),
        "missing_articles": sum(int(r.get("missing_articles") or 0) for r in results),
        "failed_files": failed_files[:_FAILED_LISTED],
    }
    run_id = get_settings().run_id or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    write_marker(
        ops_root(processed_dir, OPS_SOURCE) / FAILED_INPUTS_FILE,
        {
            "run_id": run_id,
            "failed_inputs": res["failed"] + res["failed_inputs"],
            "files": res["failed_files"],
        },
    )
    return res


def report(raw_dir: Path, *, max_files: int, min_words: int, max_words: int, sample: bool = False):
    """Parse the selected files and print counts. Writes nothing; no database."""
    inputs = select_inputs(Path(raw_dir), max_files=max_files, sample=sample)
    kinds: Counter[str] = Counter()
    per_file: list[int] = []
    words: list[int] = []
    failed = no_passages = 0
    for x in inputs:
        passages = parse_jats_passages(x.path, min_words=min_words, max_words=max_words)
        if not passages:
            if _parse_error(x.path) is not None:
                failed += 1
            else:
                no_passages += 1
            continue
        per_file.append(len(passages))
        for p in passages:
            kinds[p.kind] += 1
            words.append(p.n_words)
    words.sort()
    out = {
        "files": len(inputs),
        "buckets": len(by_bucket(inputs)),
        "failed_inputs": failed,
        "no_passages": no_passages,
        "passages": sum(kinds.values()),
        "kinds": dict(kinds),
        "passages_per_file_max": max(per_file, default=0),
        "words_median": words[len(words) // 2] if words else 0,
        "words_max": words[-1] if words else 0,
    }
    for k, v in out.items():
        print(f"{k}: {v}")
    return out


# ---- database ---------------------------------------------------------------------------


def db_lookup(conn: Any) -> LookupIds:
    """The ids of ``ids`` that are loaded PMC articles (``article_body`` primary key)."""

    def lookup(ids: list[str]) -> set[str]:
        if not ids:
            return set()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT article_id FROM episteme.article_body "
                "WHERE source = %s AND article_id = ANY(%s)",
                (SOURCE, list(ids)),
            )
            found = {r[0] for r in cur.fetchall()}
        conn.rollback()  # end the read transaction; no lock held while parsing
        return found

    return lookup


def db_writer(conn: Any, *, run_id: str | None) -> WriteBucket:
    """One transaction per bucket: COPY into a session temp table, DELETE the old passages
    (failed files excluded; known only after the parse), INSERT from the temp table, the
    ``load_commit`` audit row, commit."""

    def write(key: str, rows: Iterable[Row], plan: Callable[[], dict[str, Any]]) -> int:
        n = 0
        with audit_trail.deferred_mirror(conn):
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        "CREATE TEMP TABLE IF NOT EXISTS passage_load "
                        "(LIKE episteme.article_passage INCLUDING DEFAULTS) ON COMMIT DELETE ROWS"
                    )
                    cur.execute("TRUNCATE passage_load")
                    with cur.copy(f"COPY passage_load ({_COLUMNS}) FROM STDIN") as cp:
                        for row in rows:
                            cp.write_row(row)
                            n += 1
                    pl = plan()
                    cur.execute(
                        "DELETE FROM episteme.article_passage WHERE source = %s "
                        "AND (source_file = ANY(%s) OR article_id = ANY(%s))",
                        (SOURCE, pl["delete_keys"], pl["delete_ids"]),
                    )
                    deleted = cur.rowcount
                    cur.execute(
                        f"INSERT INTO episteme.article_passage ({_COLUMNS}) "
                        f"SELECT {_COLUMNS} FROM passage_load"
                    )
                audit_trail.record(
                    "load_commit",
                    conn=conn,
                    object=f"{SOURCE} passages {key}",
                    rows_affected=n,
                    new_value={**pl["summary"], "deleted": deleted},
                    run_id=run_id,
                )
                audit_trail.commit(conn)
            except BaseException:
                audit_trail.rollback(conn)
                raise
        return n

    return write


# ---- command line -----------------------------------------------------------------------


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    settings = get_settings()
    p = argparse.ArgumentParser(
        prog="load_passages", description="PMC JATS passages to episteme.article_passage"
    )
    p.add_argument("--raw-dir", type=Path, default=settings.raw_root / "pmc" / "oa_comm")
    p.add_argument("--processed-dir", type=Path, default=settings.processed_root)
    p.add_argument(
        "--max-files",
        type=int,
        default=0,
        help="0 = all files; N = the first N XML files in bucket order "
        f"(with --sample: N files spread over the buckets, default {DEFAULT_SAMPLE_FILES})",
    )
    p.add_argument("--sample", action="store_true", help="files spread over the buckets")
    p.add_argument("--report", action="store_true", help="parse only; print counts; no writes")
    p.add_argument("--force", action="store_true", help="re-do buckets that have a marker")
    p.add_argument("--verbose", action="store_true", help="print ok/skip per bucket to stderr")
    add_skip_args(p)
    args = p.parse_args(argv)
    check_skip_args(p, args)
    if args.max_files < 0:
        p.error("--max-files must be 0 or more")
    if args.report and args.skip_unit:
        p.error("--skip-unit cannot be used with --report")
    return args


def _main(args: argparse.Namespace, holder: list) -> int:
    settings = get_settings()
    raw_dir: Path = args.raw_dir
    if not (raw_dir / "xml").is_dir():
        print(f"ERROR: no xml dir under {raw_dir}", file=sys.stderr)
        return 1
    min_words, max_words = settings.passage_min_words, settings.passage_max_words
    if args.report:
        report(
            raw_dir,
            max_files=args.max_files,
            min_words=min_words,
            max_words=max_words,
            sample=args.sample,
        )
        return 0

    from episteme.data.db.connection import connection

    run_id = settings.run_id or (
        f"pmc-passages-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
    )
    print(f"source={SOURCE} stage={STAGE} raw_dir={raw_dir.resolve()}")
    with connection() as conn:
        holder[0] = conn
        try:
            res = load_passages(
                raw_dir,
                args.processed_dir,
                min_words=min_words,
                max_words=max_words,
                lookup_ids=db_lookup(conn),
                write_bucket=db_writer(conn, run_id=run_id),
                max_files=args.max_files,
                sample=args.sample,
                force=args.force,
                skip_units=args.skip_unit,
                skip_reason=args.reason,
                verbose=args.verbose,
            )
        except RuntimeError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
    if res["files"] == 0 and not args.skip_unit:
        print(f"ERROR: no PMC*.xml under {raw_dir / 'xml'}", file=sys.stderr)
        return 1
    print(
        f"done buckets={res['buckets']} ok={res['ok']} skipped={res['skipped']} "
        f"failed={res['failed']} rows={res['rows']} failed_inputs={res['failed_inputs']} "
        f"no_passages={res['no_passages']} missing_articles={res['missing_articles']}"
    )
    return 1 if res["failed"] else 0


def main(argv: list[str] | None = None) -> int:
    # Bad arguments exit 2 before any lock or status is taken.
    args = _parse_args(argv)
    holder: list = [None]
    if args.report:  # no database, no writes: no lock
        return _main(args, holder)
    # The stop handlers cancel the live statement of the bucket transaction.
    with stage_guard(
        lambda: holder[0], lock_stage=STAGE, db_lock=True, argv=argv, source=SOURCE
    ) as g:
        rc = _main(args, holder)
        g.exit_code(rc)
        return rc


if __name__ == "__main__":
    raise SystemExit(main())
