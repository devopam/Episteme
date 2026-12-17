"""Per-source word budgets, sample percent and evaluation n-grams for the bounded corpus
materialize, and the sampled, streamed, restartable writer (``materialize_sample``).

``materialize_sample`` reads, per source, a ``TABLESAMPLE SYSTEM ... REPEATABLE`` sample of
``episteme.articles`` JOIN ``episteme.article_body`` through a psycopg server-side cursor,
drops near-duplicates (one MinHash LSH index for the whole run) and evaluation-contaminated
rows (13-gram overlap; 8-gram overlap with the items under 13 words) row by row, and writes
rolling Parquet parts to ``<out>/pretrain/.tmp-source=<s>/year=<y>/part-NNN.parquet``. The
whole sample is read: a stop at the budget would drop the physical tail of the sample (the
newest years). When the source is done, the folder gets a ``_DONE.json`` marker and is
renamed to ``source=<s>``. A rerun skips a done source with the same config hash, refuses a
different hash, and redoes the sources named in ``force_sources``. One run at a time per
output root: ``<out>/pretrain/_RUN.lock`` (exclusive create) refuses a second run.

This module never reads ``os.environ``; the caller passes ``settings``.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import time
from collections.abc import Collection, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from episteme import audit_trail
from episteme.data.corpus_materializer import _COLUMNS
from episteme.data.curate.decontaminate_benchmarks import get_ngrams, normalize_text
from episteme.data.curate.deduplicate_corpus import build_minhash, get_shingles
from episteme.sft.manifest import config_hash as _config_hash
from episteme.sft.manifest import write_manifest
from episteme.train.mcq import load_items

log = logging.getLogger(__name__)

_BENCHMARKS = ("medqa", "medmcqa", "pubmedqa")
# Evaluation items: n-gram size, and the smaller size for items under _NGRAM_SIZE words.
_NGRAM_SIZE = 13
_SHORT_NGRAM_SIZE = 8


@dataclass(frozen=True)
class SourceBudget:
    source: str
    weight: float
    words: int


# A source name becomes a folder name (source=<s>, .tmp-source=<s>) that is deleted and
# renamed: only lower-case letters, digits and underscores, so no path can escape.
_SOURCE_NAME = re.compile(r"[a-z0-9_]+")


def check_source_names(names) -> None:
    """Raise ``ValueError`` if a name does not match ``^[a-z0-9_]+$``."""
    if bad := sorted(repr(n) for n in names if not _SOURCE_NAME.fullmatch(str(n))):
        raise ValueError(
            f"unsafe source name {', '.join(bad)}: a source name must match ^[a-z0-9_]+$"
        )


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
    check_source_names(weights)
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
    pct = 100 * budget_words / (est_rows * mean_words)
    return min(100.0, max(floor, pct))


@dataclass(frozen=True)
class EvalNgrams:
    """Evaluation n-grams. ``grams``: 13-grams; ``short_grams``: 8-grams of the items
    under 13 words; ``hashes``: sha256 per file; ``unchecked``: per benchmark, the
    items under 8 words (no gram, not checked)."""

    grams: set
    short_grams: set = field(default_factory=set)
    hashes: dict[str, str] = field(default_factory=dict)
    unchecked: dict[str, int] = field(default_factory=dict)


def eval_ngrams(eval_files: dict[str, Path], *, cop_base: int = 1) -> EvalNgrams:
    """The n-grams of every item of the three evaluation sets, and each file's sha256.

    An item is its question and its options joined in one text: options alone are
    always under 13 words. Items still under 13 words give 8-grams (``short_grams``);
    items under 8 words are counted in ``unchecked``. PubMedQA also gives the 13-grams
    of each context and of the long answer. ``cop_base`` is the base of the MedMCQA
    ``cop`` column; the default matches ``episteme.train.mcq.load_medmcqa``.
    """
    if set(eval_files) != set(_BENCHMARKS):
        missing = sorted(set(_BENCHMARKS) - set(eval_files))
        extra = sorted(set(eval_files) - set(_BENCHMARKS))
        raise ValueError(
            f"eval_files must have exactly {sorted(_BENCHMARKS)}; missing {missing}, extra {extra}"
        )
    grams: set = set()
    short: set = set()
    hashes: dict[str, str] = {}
    unchecked: dict[str, int] = {}
    for name in _BENCHMARKS:
        path = Path(eval_files[name])
        hashes[name] = hashlib.sha256(path.read_bytes()).hexdigest()
        unchecked[name] = 0
        kwargs = {"cop_base": cop_base} if name == "medmcqa" else {}
        for item in load_items(name, path, **kwargs):
            words = normalize_text(" ".join([item.question, *map(str, item.options.values())]))
            if len(words) >= _NGRAM_SIZE:
                grams |= get_ngrams(words, _NGRAM_SIZE)
            elif len(words) >= _SHORT_NGRAM_SIZE:
                short |= get_ngrams(words, _SHORT_NGRAM_SIZE)
            else:
                unchecked[name] += 1
        if name == "pubmedqa":
            data = json.loads(path.read_text(encoding="utf-8"))
            for row in data.values():
                for text in [*row.get("CONTEXTS", []), row.get("LONG_ANSWER") or ""]:
                    grams |= get_ngrams(normalize_text(text), _NGRAM_SIZE)
    return EvalNgrams(grams=grams, short_grams=short, hashes=hashes, unchecked=unchecked)


# --- Sampled streaming writer ----------------------------------------------------------

_NUM_PERM = 128
_DONE = "_DONE.json"
# A rename of a finished source folder is retried (Windows: an indexer or a virus scanner
# can hold a handle on a fresh part for a moment).
_RENAME_TRIES = 5
_RENAME_WAIT_S = 2.0


def _schema():
    import pyarrow as pa

    types = {"year": pa.int64()}
    return pa.schema([(name, types.get(name, pa.string())) for name in _COLUMNS])


_TEXT = _COLUMNS.index("text")
_YEAR = _COLUMNS.index("year")


class PartWriter:
    """Rolling zstd Parquet parts under ``out_dir/year=<y>/part-NNN.parquet``.

    One buffer per ``year``; a buffer is written as the next part when it holds
    ``part_rows`` rows. When the text bytes (UTF-8) of all buffers together exceed
    ``part_bytes``, the largest buffer is written, so memory stays bounded however many
    years are open. Each part has row groups of at most ``row_group_rows`` rows. Rows are
    tuples in ``_COLUMNS`` order. The schema is fixed, so a part whose ``pmid`` or ``doi``
    is all null still has string columns.
    """

    def __init__(
        self,
        out_dir: Path,
        part_rows: int,
        *,
        part_bytes: int = 256 * 1024 * 1024,
        row_group_rows: int = 2_048,
    ) -> None:
        for name, value in (
            ("part_rows", part_rows),
            ("part_bytes", part_bytes),
            ("row_group_rows", row_group_rows),
        ):
            if value <= 0:
                raise ValueError(f"{name} must be > 0, got {value}")
        self.out_dir = Path(out_dir)
        self.part_rows = part_rows
        self.part_bytes = part_bytes
        self.row_group_rows = row_group_rows
        self._buffers: dict[Any, list[tuple]] = {}
        self._bytes: dict[Any, int] = {}
        self.buffered_bytes = 0
        self._next_part: dict[Any, int] = {}
        self._paths: list[Path] = []

    def add(self, row: tuple) -> None:
        year = row[_YEAR]
        size = len(row[_TEXT].encode("utf-8"))
        self._buffers.setdefault(year, []).append(row)
        self._bytes[year] = self._bytes.get(year, 0) + size
        self.buffered_bytes += size
        if len(self._buffers[year]) >= self.part_rows:
            self._flush(year)
        while self.buffered_bytes > self.part_bytes:
            self._flush(max(self._bytes, key=self._bytes.__getitem__))

    def _flush(self, year: Any) -> None:
        import pyarrow as pa
        import pyarrow.parquet as pq

        rows = self._buffers.pop(year, [])
        self.buffered_bytes -= self._bytes.pop(year, 0)
        if not rows:
            return
        part = self._next_part.get(year, 0)
        self._next_part[year] = part + 1
        year_dir = self.out_dir / f"year={year}"
        year_dir.mkdir(parents=True, exist_ok=True)
        path = year_dir / f"part-{part:03d}.parquet"
        columns = {name: [r[i] for r in rows] for i, name in enumerate(_COLUMNS)}
        pq.write_table(
            pa.table(columns, schema=_schema()),
            path,
            compression="zstd",
            compression_level=3,
            use_dictionary=["source", "license"],
            row_group_size=self.row_group_rows,
        )
        self._paths.append(path)

    def close(self) -> list[Path]:
        """Write every non-empty buffer and return all part paths, in write order."""
        for year in list(self._buffers):
            self._flush(year)
        return list(self._paths)


def _words(text: str) -> int:
    return len(text.split())


def _safe_name(source: str) -> str:
    return re.sub(r"[^a-z0-9_]", "_", source.lower())


_SAMPLE_SQL = (
    "SELECT a.id, a.source, a.year, a.pmid, a.doi, a.license, a.content_hash, b.text "
    "FROM episteme.articles a TABLESAMPLE SYSTEM (%s::real) REPEATABLE (%s::float8) "
    "JOIN episteme.article_body b ON b.article_id = a.id AND b.source = a.source "
    "WHERE a.source = %s AND a.subset = 'commercial' AND a.extract_status = 'ok' "
    "AND b.text IS NOT NULL"
)


def _iter_sample(conn, source: str, percent: float, seed: int, settings) -> Iterator[tuple]:
    """Stream ``(id, source, year, pmid, doi, license, content_hash, text)`` rows of a
    ``percent`` page sample of ``source`` through a server-side cursor.

    A named cursor needs a transaction, so ``conn`` must not be in autocommit mode. A
    psycopg error is re-raised without its message, so no connection detail leaks.
    """
    import psycopg

    if getattr(conn, "autocommit", False):
        raise RuntimeError(
            "the sampled read needs a transaction for its server-side cursor: "
            "the connection is in autocommit mode"
        )
    try:
        with conn.cursor(name=f"corpus_sample_{_safe_name(source)}") as cur:
            cur.itersize = settings.corpus_cursor_rows
            cur.execute(_SAMPLE_SQL, (percent, seed, source))
            yield from cur
    except psycopg.Error as e:
        raise RuntimeError(
            f"sampled read of source {source!r} failed: {type(e).__name__} (sqlstate {e.sqlstate})"
        ) from None


# A run id becomes part of the manifest file name: a safe file-name character set only.
_RUN_ID = re.compile(r"[A-Za-z0-9._-]+")


def check_run_id(run_id: str) -> None:
    """Raise ``ValueError`` unless ``run_id`` matches ``^[A-Za-z0-9._-]+$`` without ``..``."""
    if not _RUN_ID.fullmatch(str(run_id)) or ".." in str(run_id):
        raise ValueError(
            f"unsafe run_id {run_id!r}: a run_id must match ^[A-Za-z0-9._-]+$ "
            "and must not contain '..'"
        )


def manifest_path(out_root: Path, run_id: str) -> Path:
    """Where ``materialize_sample`` writes the run manifest. Refuses an unsafe ``run_id``
    and any path that resolves outside ``<out_root>/pretrain``."""
    check_run_id(run_id)
    pretrain = Path(out_root) / "pretrain"
    path = pretrain / f"_manifest-{run_id}.json"
    if not path.resolve().is_relative_to(pretrain.resolve()):
        raise ValueError(f"run_id {run_id!r} gives a manifest path outside {pretrain}")
    return path


LOCK_NAME = "_RUN.lock"


class RunLocked(RuntimeError):
    """Another run holds the lock file of the output root."""


@contextlib.contextmanager
def _run_lock(pretrain: Path):
    """Hold ``<pretrain>/_RUN.lock`` (exclusive create; holds pid and start time) for the
    run. The lock is removed at the end, also on an error."""
    pretrain.mkdir(parents=True, exist_ok=True)
    lock = pretrain / LOCK_NAME
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        raise RunLocked(
            f"another corpus materialize run holds the lock file {lock}; wait for it to "
            "finish. If no run is active (a killed run), delete the lock file and run again."
        ) from None
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"pid": os.getpid(), "started": datetime.now(timezone.utc).isoformat()}, f)
        yield lock
    finally:
        lock.unlink(missing_ok=True)


def _pilot(conn, source: str, seed: int, settings) -> dict:
    """Estimate the rows and mean words of ``source`` from a pilot sample.

    The pilot starts at ``corpus_pilot_percent`` and grows x10 until it has at least
    ``corpus_pilot_min_rows`` rows or reaches 100 percent: a source that is a small part of
    a large partition has no row in a small page sample. Returns ``est_rows``,
    ``mean_words``, ``pilot_percent`` and ``pilot_rows``.
    """
    pct = min(100.0, settings.corpus_pilot_percent)
    while True:
        rows = words = 0
        for row in _iter_sample(conn, source, pct, seed, settings):
            rows += 1
            words += _words(row[7])
        if rows >= settings.corpus_pilot_min_rows or pct >= 100.0:
            break
        pct = min(100.0, pct * 10)
    if rows == 0:
        raise ValueError(
            f"the pilot sample of source {source!r} found no rows even at 100 percent; "
            "check that the source has commercial, extracted rows with a body, or remove "
            "its weight from EPISTEME_SFT_MIX_WEIGHTS"
        )
    return {
        "est_rows": round(rows / (pct / 100)),
        "mean_words": words / rows,
        "pilot_percent": pct,
        "pilot_rows": rows,
    }


def _reindex(lsh, final_dir: Path, source: str, counter: list[int]) -> None:
    """Insert the kept texts of a done source into the run's LSH index."""
    import pyarrow.parquet as pq

    for path in sorted(final_dir.glob("year=*/part-*.parquet")):
        for batch in pq.ParquetFile(path).iter_batches(columns=["text"]):
            for text in batch.column("text").to_pylist():
                counter[0] += 1
                lsh.insert(f"{source}:{counter[0]}", _signature(text))


def _signature(text: str):
    return build_minhash(get_shingles(text), num_perm=_NUM_PERM)


def _rename(src: Path, dst: Path) -> None:
    src.rename(dst)


def _promote(tmp_dir: Path, final_dir: Path) -> None:
    """Rename a finished ``tmp_dir`` (with its ``_DONE.json``) to ``final_dir``.

    The rename is retried. If it still fails, ``tmp_dir`` is kept: a rerun finishes the
    rename and does not read the source again.
    """
    if final_dir.exists():
        # Marker first: a delete that stops halfway never leaves a folder that looks done.
        (final_dir / _DONE).unlink(missing_ok=True)
        shutil.rmtree(final_dir)
    for attempt in range(1, _RENAME_TRIES + 1):
        try:
            _rename(tmp_dir, final_dir)
            return
        except OSError as e:
            if attempt == _RENAME_TRIES:
                raise RuntimeError(
                    f"rename of {tmp_dir} to {final_dir} failed {_RENAME_TRIES} times "
                    f"({type(e).__name__}); the finished folder is kept: run again to "
                    "finish the rename"
                ) from e
            time.sleep(_RENAME_WAIT_S)


def _read_marker(folder: Path) -> dict | None:
    """The ``_DONE.json`` of ``folder``, or None when it is missing or unreadable. An
    unreadable marker (a killed write) is logged and treated as not done: redo."""
    marker = folder / _DONE
    if not marker.is_file():
        return None
    try:
        doc = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        log.warning("unreadable %s (%s): the source is redone", marker, type(e).__name__)
        return None
    if not isinstance(doc, dict):
        log.warning("unreadable %s (not an object): the source is redone", marker)
        return None
    return doc


def _write_marker(folder: Path, doc: dict) -> None:
    """Write ``_DONE.json`` atomically: a temporary file, then ``os.replace``."""
    tmp = folder / f"{_DONE}.tmp"
    tmp.write_text(json.dumps(doc, indent=2, sort_keys=True), "utf-8")
    os.replace(tmp, folder / _DONE)


def materialize_sample(
    conn,
    *,
    out_root: Path,
    run_id: str,
    budgets: list[SourceBudget],
    eval_grams: set,
    eval_hashes: dict[str, str],
    settings,
    seed: int = 1,
    force_sources: Collection[str] = (),
    dedup_threshold: float = 0.8,
    skipped_excluded: list[str] | None = None,
    eval_short_grams: set | None = None,
    eval_unchecked: dict[str, int] | None = None,
) -> dict:
    """Write a sampled, deduplicated, decontaminated corpus per source. See module docstring.

    A row is contaminated when one of its 13-grams is in ``eval_grams`` or one of its
    8-grams is in ``eval_short_grams``. ``force_sources`` names the sources to redo even
    when they are done with the same config hash. Returns ``{source: stats}``; writes the
    run manifest at ``manifest_path`` and one ``corpus_materialize`` audit event in
    ``conn``'s transaction (not committed here). The read transaction of each source ends
    (rollback, reads only) when the source is done, so no snapshot stays open for hours.
    ``skipped_excluded`` (excluded sources that had a weight) and ``eval_unchecked``
    (evaluation items under 8 words, per benchmark) are named in the manifest, and so are
    ``stale_sources``: ``source=<s>`` folders of sources without a budget (warned, kept).

    Fails before any source read when ``run_id`` is unsafe, the audit actor is not set,
    or another run holds ``<out_root>/pretrain/_RUN.lock`` (``RunLocked``).
    """
    check_run_id(run_id)
    manifest_path(out_root, run_id)
    check_source_names(b.source for b in budgets)
    excluded = set(settings.corpus_excluded_sources)
    if bad := sorted(b.source for b in budgets if b.source in excluded):
        raise ValueError(f"budgets name excluded sources {bad}; they are never read")
    forced = set(force_sources)
    if unknown := sorted(forced - {b.source for b in budgets}):
        raise ValueError(f"force_sources names sources without a budget: {unknown}")
    # The same actor check as audit_trail.record, before hours of reads.
    audit_trail.require_actor()
    with _run_lock(Path(out_root) / "pretrain"):
        return _materialize_locked(
            conn,
            out_root=out_root,
            run_id=run_id,
            budgets=budgets,
            eval_grams=eval_grams,
            eval_hashes=eval_hashes,
            settings=settings,
            seed=seed,
            forced=forced,
            dedup_threshold=dedup_threshold,
            skipped_excluded=skipped_excluded,
            short_grams=eval_short_grams or set(),
            eval_unchecked=eval_unchecked,
        )


def _materialize_locked(
    conn,
    *,
    out_root: Path,
    run_id: str,
    budgets: list[SourceBudget],
    eval_grams: set,
    eval_hashes: dict[str, str],
    settings,
    seed: int,
    forced: set[str],
    dedup_threshold: float,
    skipped_excluded: list[str] | None,
    short_grams: set,
    eval_unchecked: dict[str, int] | None,
) -> dict:
    import psycopg
    from datasketch import MinHashLSH

    config = {
        "budgets": [[b.source, b.weight, b.words] for b in budgets],
        "seed": seed,
        "eval_hashes": dict(sorted(eval_hashes.items())),
        "ngram_sizes": [_NGRAM_SIZE, _SHORT_NGRAM_SIZE],
        "dedup_threshold": dedup_threshold,
        "part_rows": settings.corpus_part_rows,
        "overshoot": settings.corpus_overshoot,
    }
    # The done-marker hash is per source: a change to one source's budget does not
    # block the other done sources. (A weight change changes every normalised budget.)
    digests = {
        b.source: _config_hash(
            {
                **{k: v for k, v in config.items() if k != "budgets"},
                "budget": [b.source, b.weight, b.words],
            }
        )
        for b in budgets
    }

    pretrain = Path(out_root) / "pretrain"
    names = {b.source for b in budgets}
    stale = sorted(
        d.name.removeprefix("source=")
        for d in pretrain.glob("source=*")
        if d.is_dir() and d.name.removeprefix("source=") not in names
    )
    if stale:
        log.warning(
            "stale source folders in %s (no budget in this run, not touched): %s; "
            "build_slice reads every source=<s> folder: delete them or use a new out root",
            pretrain,
            ", ".join(stale),
        )
    # Refuse a changed config before any work, so no source is half redone.
    done: dict[str, dict] = {}
    for b in budgets:
        final_dir = pretrain / f"source={b.source}"
        tmp_dir = pretrain / f".tmp-source={b.source}"
        if b.source in forced:
            continue
        if not (final_dir / _DONE).is_file():
            tmp_doc = _read_marker(tmp_dir)
            if tmp_doc and tmp_doc.get("config_hash") == digests[b.source]:
                # A finished source whose rename failed: finish the rename.
                _promote(tmp_dir, final_dir)
        doc = _read_marker(final_dir)
        if doc is None:
            continue
        if doc.get("config_hash") == digests[b.source]:
            done[b.source] = doc
        else:
            raise ValueError(
                f"source {b.source!r} is done with a different config hash; "
                f"use --force-source {b.source} to redo it"
            )

    lsh = MinHashLSH(threshold=dedup_threshold, num_perm=_NUM_PERM)
    counter = [0]
    # Every done source enters the index before any source is written, so a redone source
    # is checked against the done sources after it in the budget order too.
    for b in budgets:
        if b.source in done:
            _reindex(lsh, pretrain / f"source={b.source}", b.source, counter)
    results: dict[str, dict] = {}
    for b in budgets:
        final_dir = pretrain / f"source={b.source}"
        if b.source in done:
            results[b.source] = {**done[b.source], "status": "skipped_done"}
            continue

        tmp_dir = pretrain / f".tmp-source={b.source}"
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir)
        pilot = _pilot(conn, b.source, seed, settings)
        pct = sample_percent(b.words, pilot["est_rows"], pilot["mean_words"])

        writer = PartWriter(
            tmp_dir,
            settings.corpus_part_rows,
            part_bytes=settings.corpus_part_bytes,
            row_group_rows=settings.corpus_row_group_rows,
        )
        stats = {
            "rows_read": 0,
            "rows_kept": 0,
            "dropped_dup": 0,
            "dropped_contam": 0,
            "words_kept": 0,
        }
        try:
            # The whole sample is read; closing() closes the server-side cursor on an error.
            rows = contextlib.closing(_iter_sample(conn, b.source, pct, seed, settings))
            with rows as it:
                for id_, source, year, pmid, doi, license_, content_hash, text in it:
                    stats["rows_read"] += 1
                    sig = _signature(text)
                    if lsh.query(sig):
                        stats["dropped_dup"] += 1
                        continue
                    # Contamination first: a dropped row never enters the index, so it
                    # cannot make a clean near-duplicate look like a duplicate.
                    if _contaminated(normalize_text(text), eval_grams, short_grams):
                        stats["dropped_contam"] += 1
                        continue
                    counter[0] += 1
                    lsh.insert(f"{b.source}:{counter[0]}", sig)
                    writer.add((text, source, year, id_, pmid, doi, license_, content_hash))
                    stats["rows_kept"] += 1
                    stats["words_kept"] += _words(text)
            writer.close()
            stats.update(
                config_hash=digests[b.source],
                shortfall_words=max(0, b.words - stats["words_kept"]),
                sample_percent=pct,
                budget_words=b.words,
                **pilot,
            )
            tmp_dir.mkdir(parents=True, exist_ok=True)
            _write_marker(tmp_dir, stats)
        except BaseException:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise
        # A rename failure keeps the finished tmp folder; a rerun finishes the rename.
        _promote(tmp_dir, final_dir)
        results[b.source] = {**stats, "status": "written"}
        _end_read(conn)

    totals = {
        k: sum(r[k] for r in results.values())
        for k in ("rows_read", "rows_kept", "dropped_dup", "dropped_contam", "words_kept")
    }
    path = manifest_path(out_root, run_id)
    try:
        write_manifest(
            path,
            "corpus",
            inputs=[{"source": s, **r} for s, r in results.items()],
            counts=totals,
            config=config,
            extra={
                "run_id": run_id,
                "sources": results,
                "skipped_excluded": list(skipped_excluded or []),
                "stale_sources": stale,
                "eval_unchecked": dict(eval_unchecked or {}),
            },
        )
        audit_trail.record(
            "corpus_materialize",
            conn=conn,
            object=f"pretrain {run_id} sampled",
            rows_affected=totals["rows_kept"],
            run_id=run_id,
        )
    except psycopg.Error as e:
        raise RuntimeError(
            f"audit event of run {run_id!r} failed: {type(e).__name__} (sqlstate {e.sqlstate})"
        ) from None
    return results


def _contaminated(words: list[str], grams: set, short_grams: set) -> bool:
    if not grams.isdisjoint(get_ngrams(words, _NGRAM_SIZE)):
        return True
    return bool(short_grams) and not short_grams.isdisjoint(get_ngrams(words, _SHORT_NGRAM_SIZE))


def _end_read(conn) -> None:
    """End the read transaction of a source (reads only: rollback). A psycopg error is
    re-raised without its message, so no connection detail leaks."""
    import psycopg

    if conn is None:
        return
    try:
        conn.rollback()
    except psycopg.Error as e:
        raise RuntimeError(
            f"rollback of the read failed: {type(e).__name__} (sqlstate {e.sqlstate})"
        ) from None
