"""Per-source word budgets, sample percent and evaluation n-grams for the bounded corpus
materialize, and the sampled, streamed, restartable writer (``materialize_sample``).

``materialize_sample`` reads, per source, a ``TABLESAMPLE SYSTEM ... REPEATABLE`` sample of
``episteme.articles`` JOIN ``episteme.article_body`` through a psycopg server-side cursor,
drops near-duplicates (one MinHash LSH index for the whole run) and evaluation-contaminated
rows (13-gram overlap) row by row, and writes rolling Parquet parts to
``<out>/pretrain/.tmp-source=<s>/year=<y>/part-NNN.parquet``. When the source is done, the
folder gets a ``_DONE.json`` marker and is renamed to ``source=<s>``. A rerun skips a done
source with the same config hash and refuses a different hash without ``force``.

This module never reads ``os.environ``; the caller passes ``settings``.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
import shutil
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from episteme import audit_trail
from episteme.data.corpus_materializer import _COLUMNS
from episteme.data.curate.decontaminate_benchmarks import get_ngrams, normalize_text
from episteme.data.curate.deduplicate_corpus import build_minhash, get_shingles
from episteme.sft.manifest import config_hash as _config_hash
from episteme.sft.manifest import write_manifest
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
        missing = sorted(set(_BENCHMARKS) - set(eval_files))
        extra = sorted(set(eval_files) - set(_BENCHMARKS))
        raise ValueError(
            f"eval_files must have exactly {sorted(_BENCHMARKS)}; missing {missing}, extra {extra}"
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


# --- Sampled streaming writer ----------------------------------------------------------

_NGRAM_SIZE = 13
_NUM_PERM = 128
_DONE = "_DONE.json"


def _schema():
    import pyarrow as pa

    types = {"year": pa.int64()}
    return pa.schema([(name, types.get(name, pa.string())) for name in _COLUMNS])


class PartWriter:
    """Rolling zstd Parquet parts under ``out_dir/year=<y>/part-NNN.parquet``.

    One buffer per ``year``; a buffer is written as the next part when it holds
    ``part_rows`` rows. Rows are tuples in ``_COLUMNS`` order. The schema is fixed, so a
    part whose ``pmid`` or ``doi`` is all null still has string columns.
    """

    def __init__(self, out_dir: Path, part_rows: int) -> None:
        if part_rows <= 0:
            raise ValueError(f"part_rows must be > 0, got {part_rows}")
        self.out_dir = Path(out_dir)
        self.part_rows = part_rows
        self._buffers: dict[Any, list[tuple]] = {}
        self._next_part: dict[Any, int] = {}
        self._paths: list[Path] = []

    def add(self, row: tuple) -> None:
        year = row[_COLUMNS.index("year")]
        buf = self._buffers.setdefault(year, [])
        buf.append(row)
        if len(buf) >= self.part_rows:
            self._flush(year)

    def _flush(self, year: Any) -> None:
        import pyarrow as pa
        import pyarrow.parquet as pq

        rows = self._buffers.pop(year, [])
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


def manifest_path(out_root: Path, run_id: str) -> Path:
    """Where ``materialize_sample`` writes the run manifest."""
    return Path(out_root) / "pretrain" / f"_manifest-{run_id}.json"


def _pilot(conn, source: str, seed: int, settings) -> tuple[int, float]:
    """``(est_rows, mean_words)`` of ``source`` from a ``corpus_pilot_percent`` sample."""
    pct = settings.corpus_pilot_percent
    rows = words = 0
    for row in _iter_sample(conn, source, pct, seed, settings):
        rows += 1
        words += _words(row[7])
    if rows == 0:
        raise ValueError(
            f"the pilot sample of source {source!r} at {pct} percent found no rows; "
            "raise EPISTEME_CORPUS_PILOT_PERCENT or check that the source has "
            "commercial, extracted rows"
        )
    return round(rows / (pct / 100)), words / rows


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
    force: bool = False,
    dedup_threshold: float = 0.8,
    skipped_excluded: list[str] | None = None,
) -> dict:
    """Write a sampled, deduplicated, decontaminated corpus per source. See module docstring.

    Returns ``{source: stats}``; writes the run manifest at ``manifest_path`` and one
    ``corpus_materialize`` audit event in ``conn``'s transaction (not committed here).
    The read transaction of each source ends (rollback, reads only) when the source is
    done, so no snapshot stays open for hours. ``skipped_excluded`` (excluded sources that
    had a weight) is named in the manifest.
    """
    import psycopg
    from datasketch import MinHashLSH

    excluded = set(settings.corpus_excluded_sources)
    if bad := sorted(b.source for b in budgets if b.source in excluded):
        raise ValueError(f"budgets name excluded sources {bad}; they are never read")

    config = {
        "budgets": [[b.source, b.weight, b.words] for b in budgets],
        "seed": seed,
        "eval_hashes": dict(sorted(eval_hashes.items())),
        "dedup_threshold": dedup_threshold,
        "part_rows": settings.corpus_part_rows,
        "overshoot": settings.corpus_overshoot,
    }
    # The done-marker hash is per source: a change to one source's budget does not
    # block the other done sources.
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
    # Refuse a changed config before any work, so no source is half redone.
    done: dict[str, dict] = {}
    for b in budgets:
        marker = pretrain / f"source={b.source}" / _DONE
        if not marker.is_file():
            continue
        doc = json.loads(marker.read_text(encoding="utf-8"))
        if doc.get("config_hash") == digests[b.source]:
            done[b.source] = doc
        elif not force:
            raise ValueError(
                f"source {b.source!r} is done with a different config hash; use force to redo it"
            )

    lsh = MinHashLSH(threshold=dedup_threshold, num_perm=_NUM_PERM)
    counter = [0]
    results: dict[str, dict] = {}
    for b in budgets:
        final_dir = pretrain / f"source={b.source}"
        if b.source in done:
            _reindex(lsh, final_dir, b.source, counter)
            results[b.source] = {**done[b.source], "status": "skipped_done"}
            continue

        tmp_dir = pretrain / f".tmp-source={b.source}"
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir)
        est_rows, mean_words = _pilot(conn, b.source, seed, settings)
        pct = sample_percent(b.words, est_rows, mean_words)

        writer = PartWriter(tmp_dir, settings.corpus_part_rows)
        stats = {
            "rows_read": 0,
            "rows_kept": 0,
            "dropped_dup": 0,
            "dropped_contam": 0,
            "words_kept": 0,
        }
        try:
            # closing(): a break at the budget closes the server-side cursor at once.
            rows = contextlib.closing(_iter_sample(conn, b.source, pct, seed, settings))
            with rows as it:
                for id_, source, year, pmid, doi, license_, content_hash, text in it:
                    stats["rows_read"] += 1
                    sig = _signature(text)
                    if lsh.query(sig):
                        stats["dropped_dup"] += 1
                        continue
                    counter[0] += 1
                    lsh.insert(f"{b.source}:{counter[0]}", sig)
                    if get_ngrams(normalize_text(text), _NGRAM_SIZE) & eval_grams:
                        stats["dropped_contam"] += 1
                        continue
                    writer.add((text, source, year, id_, pmid, doi, license_, content_hash))
                    stats["rows_kept"] += 1
                    stats["words_kept"] += _words(text)
                    if stats["words_kept"] >= b.words:
                        break
            writer.close()
            stats.update(
                config_hash=digests[b.source],
                shortfall_words=max(0, b.words - stats["words_kept"]),
                sample_percent=pct,
                budget_words=b.words,
                est_rows=est_rows,
                mean_words=mean_words,
            )
            tmp_dir.mkdir(parents=True, exist_ok=True)
            (tmp_dir / _DONE).write_text(json.dumps(stats, indent=2, sort_keys=True), "utf-8")
            if final_dir.exists():
                shutil.rmtree(final_dir)
            tmp_dir.rename(final_dir)
        except BaseException:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise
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


def _end_read(conn) -> None:
    """End the read transaction of a source (reads only: rollback)."""
    if conn is not None:
        conn.rollback()
