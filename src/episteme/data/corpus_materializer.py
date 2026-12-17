"""Materialise the pretraining corpus: ``episteme.articles`` JOIN ``article_body``
-> near-deduplicated, benchmark-decontaminated, Hive-partitioned Parquet shards.

``materialize`` streams the commercial-subset, successfully-extracted rows out of
Postgres (except the sources in the config's ``corpus_excluded_sources``: DailyMed labels
and EMA EPARs are reference data, looked up, not trained on) through a DuckDB
``postgres`` attachment. That attachment is a *separate*, read-only connection to the
live database -- the psycopg ``conn`` argument is used ONLY for the
``audit_trail.record`` call, which lands in the caller's transaction and is NOT
committed here (matching ``postgres_loader`` / ``graph_builder``). The read is streamed
with ``fetchmany`` so the corpus is never held in RAM as one frame.

Two filters run over the row iterator, reusing the ``data.curate`` primitives
verbatim (this module wires them together, it does not reimplement them):

  * near-duplicate removal -- one in-process
    ``datasketch.MinHashLSH(threshold=dedup_threshold, num_perm=128)``; the
    signature is ``build_minhash(get_shingles(text))``. Rows arrive in
    ``content_hash`` order so the first occurrence of a cluster is kept and
    later near-dups are dropped (``dropped_dup``).
  * benchmark decontamination -- 13-gram overlap against
    ``build_test_ngrams(13, sample_only=...)``; a row that shares any 13-gram
    with the eval set is dropped (``dropped_contam``). SP1-beta runs
    ``sample_only=True`` (the HF eval sets are not downloaded here).

Survivors are grouped by ``(source, year)`` and written to
``out_root/pretrain/source=<source>/year=<year>/part-000.parquet`` (zstd, rows
in ``content_hash`` order), then one ``corpus_materialize`` audit row is
recorded. Returns
``{rows_in, rows_out, dropped_dup, dropped_contam, shards}``.

This module never reads ``os.environ`` -- the Postgres DSN comes from the
``pg_dsn`` argument or ``episteme.data.db.connection.dsn_from_settings()``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from episteme import audit_trail
from episteme.data.curate.decontaminate_benchmarks import (
    build_test_ngrams,
    get_ngrams,
    normalize_text,
)
from episteme.data.curate.deduplicate_corpus import build_minhash, get_shingles

# The join is ON b.article_id = a.id -- episteme.articles is keyed on `id`,
# episteme.article_body on `article_id` (= articles.id). ORDER BY content_hash
# makes the stream deterministic and gives each (source, year) shard its rows in
# content_hash order for free.
_SELECT_HEAD = (
    "SELECT a.id, a.source, a.year, a.pmid, a.doi, a.license, a.content_hash, b.text "
    "FROM pg.episteme.articles a "
    "JOIN pg.episteme.article_body b ON b.article_id = a.id "
    "WHERE a.subset = 'commercial' AND a.extract_status = 'ok' AND b.text IS NOT NULL"
)


def select_sql(excluded_sources: tuple[str, ...]) -> tuple[str, list[str]]:
    """The DuckDB read of the corpus rows and its parameters. Rows of
    ``excluded_sources`` (config ``corpus_excluded_sources``: regulatory reference text,
    looked up, not trained on) are left out, whatever their licence subset."""
    params = list(dict.fromkeys(excluded_sources))
    where = ""
    if params:
        where = " AND a.source NOT IN (" + ", ".join("?" for _ in params) + ")"
    return _SELECT_HEAD + where + " ORDER BY a.content_hash", params


# Column order per ADR-0002's Parquet section: hot->cold (frequently scanned
# columns first -- text, source, year -- then the remaining metadata columns).
_COLUMNS = ("text", "source", "year", "id", "pmid", "doi", "license", "content_hash")

_NGRAM_SIZE = 13
_NUM_PERM = 128
_BATCH = 1000


def materialize(
    conn,
    *,
    out_root: Path | str,
    run_id: str,
    pg_dsn: str | None = None,
    dedup_threshold: float = 0.8,
    sample_only: bool = True,
    excluded_sources: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Stream + curate + shard the pretraining corpus. See module docstring.
    ``excluded_sources`` defaults to the config's ``corpus_excluded_sources``."""
    import duckdb
    from datasketch import MinHashLSH

    if excluded_sources is None:
        from episteme.config import get_settings

        excluded_sources = get_settings().corpus_excluded_sources
    select, select_params = select_sql(tuple(excluded_sources))

    if pg_dsn is None:
        from episteme.data.db.connection import dsn_from_settings

        pg_dsn = dsn_from_settings()

    out_root = Path(out_root)
    test_ngrams = build_test_ngrams(_NGRAM_SIZE, sample_only=sample_only)
    lsh = MinHashLSH(threshold=dedup_threshold, num_perm=_NUM_PERM)

    rows_in = 0
    dropped_dup = 0
    dropped_contam = 0
    # (source, year) -> list of survivor rows, kept in arrival (content_hash) order.
    groups: dict[tuple[Any, Any], list[tuple]] = {}

    d = duckdb.connect()
    try:
        d.execute("INSTALL postgres")
        d.execute("LOAD postgres")
        # pg_dsn is operator config, not user input -- safe to interpolate here.
        try:
            d.execute(f"ATTACH '{pg_dsn}' AS pg (TYPE postgres, READ_ONLY)")  # nosec B608
        except Exception:
            # DuckDB's own error message can echo the failing statement (DSN,
            # password included) -- raise a clean error and suppress exception
            # chaining (`from None`) so the original never reaches a traceback.
            raise RuntimeError(
                "DuckDB ATTACH to Postgres failed (connection string redacted from "
                "this exception; check the target server, credentials, and that the "
                "duckdb postgres extension can install)"
            ) from None
        cur = d.execute(select, select_params)
        while batch := cur.fetchmany(_BATCH):
            for row in batch:
                id_, source, year, pmid, doi, license_, content_hash, text = row
                rows_in += 1

                sig = build_minhash(get_shingles(text), num_perm=_NUM_PERM)
                if lsh.query(sig):
                    dropped_dup += 1
                    continue
                lsh.insert(id_, sig)

                doc_ngrams = get_ngrams(normalize_text(text), _NGRAM_SIZE)
                if doc_ngrams & test_ngrams:
                    dropped_contam += 1
                    continue

                groups.setdefault((source, year), []).append(
                    (text, source, year, id_, pmid, doi, license_, content_hash)
                )
    finally:
        d.close()

    shards: list[str] = []
    rows_out = 0
    for (source, year), survivors in sorted(groups.items(), key=lambda kv: tuple(map(str, kv[0]))):
        part_dir = out_root / "pretrain" / f"source={source}" / f"year={year}"
        part_dir.mkdir(parents=True, exist_ok=True)
        path = part_dir / "part-000.parquet"
        _write_shard(path, survivors)
        shards.append(str(path))
        rows_out += len(survivors)

    audit_trail.record(
        "corpus_materialize",
        conn=conn,
        object=f"pretrain {run_id}",
        rows_affected=rows_out,
        run_id=run_id,
    )

    return {
        "rows_in": rows_in,
        "rows_out": rows_out,
        "dropped_dup": dropped_dup,
        "dropped_contam": dropped_contam,
        "shards": shards,
    }


def _write_shard(path: Path, survivors: list[tuple]) -> None:
    """Write one ``(source, year)`` group to a zstd Parquet file, no pandas."""
    # TODO(later SP): split into multiple part-NNN.parquet files at ADR-0002's
    # 256-512MB target; single-file at SP1-beta's proving-slice scale.
    import pyarrow as pa
    import pyarrow.parquet as pq

    columns = {name: [row[i] for row in survivors] for i, name in enumerate(_COLUMNS)}
    pq.write_table(
        pa.table(columns),
        path,
        compression="zstd",
        compression_level=3,
        # ADR-0002 targets ~128MB row groups by bytes, not row count -- 131072
        # is a placeholder that overshoots badly once `text` carries full
        # article bodies (tens of KB/row); revisit with a byte-aware group
        # size (or rely on part-file rolling, see the TODO above) before a
        # real Phase-0-scale materialize run.
        row_group_size=131072,
        use_dictionary=["source", "license"],  # low-cardinality cols present in _COLUMNS
    )


_EVAL_NAMES = ("medqa", "medmcqa", "pubmedqa")


def _parse_eval_files(items: list[str]) -> dict[str, Path]:
    files: dict[str, Path] = {}
    for item in items:
        name, sep, path = item.partition("=")
        if not sep or name not in _EVAL_NAMES or not path:
            raise ValueError(
                f"--eval-file {item!r} must be NAME=PATH with NAME one of {_EVAL_NAMES}"
            )
        files[name] = Path(path)
    return files


_MOCK_EVAL_DATABASE = "episteme_test"


def _current_database(conn) -> str:
    return conn.execute("select current_database()").fetchone()[0]


def _main_sampled(args, settings, run_id: str) -> int:
    """The ``--sampled`` path. Returns 2 with a message on a bad argument."""
    import sys

    from episteme.data import corpus_sample  # lazy: corpus_sample imports _COLUMNS from here
    from episteme.data.db.connection import connection

    def refuse(msg: str) -> int:
        print(f"error: {msg}", file=sys.stderr)
        return 2

    # Flags of the old whole-corpus path: refused, so the run never reads a database
    # other than the one the operator named, or skips the real evaluation files silently.
    if args.pg_dsn is not None:
        return refuse(
            "--sampled reads the database of the configured connection: "
            "--pg-dsn is not used, set PGDATABASE instead"
        )
    if not args.sample_only:
        return refuse("--sampled takes the evaluation sets from --eval-file: drop --no-sample-only")
    if not args.target_words or args.target_words <= 0:
        return refuse("--sampled needs --target-words N (N > 0)")
    try:
        corpus_sample.manifest_path(args.out_root, run_id)
    except ValueError as e:
        return refuse(f"{e} (set EPISTEME_RUN_ID to a safe value)")
    if not settings.sft_mix_weights:
        return refuse("--sampled needs source weights: set EPISTEME_SFT_MIX_WEIGHTS")
    try:
        eval_files = _parse_eval_files(args.eval_file)
    except ValueError as e:
        return refuse(str(e))
    if args.mock_eval and eval_files:
        return refuse("use either --mock-eval or --eval-file, not both")
    if not args.mock_eval and set(eval_files) != set(_EVAL_NAMES):
        return refuse(
            "--sampled needs --eval-file for each of medqa, medmcqa and pubmedqa "
            "(or --mock-eval for tests)"
        )
    try:
        budgets, skipped = corpus_sample.plan_budgets(
            settings.sft_mix_weights,
            args.target_words,
            overshoot=settings.corpus_overshoot,
            excluded=settings.corpus_excluded_sources,
        )
    except ValueError as e:
        return refuse(str(e))
    names = [b.source for b in budgets]
    if unknown := sorted(set(args.force_source) - set(names)):
        return refuse(f"--force-source names sources without a budget: {', '.join(unknown)}")
    force_sources = tuple(names) if args.force else tuple(args.force_source)

    if args.mock_eval:
        ev = corpus_sample.EvalNgrams(
            grams=build_test_ngrams(13, sample_only=True), hashes={"mock": "mock"}
        )
    else:
        ev = corpus_sample.eval_ngrams(eval_files, cop_base=args.cop_base)

    with connection() as conn:
        # Mock n-grams leave real evaluation items in the corpus: test database only.
        if args.mock_eval and (db := _current_database(conn)) != _MOCK_EVAL_DATABASE:
            return refuse(
                f"--mock-eval runs only on the database {_MOCK_EVAL_DATABASE!r}; "
                f"the connection is on {db!r}: use --eval-file for a real corpus"
            )
        try:
            res = corpus_sample.materialize_sample(
                conn,
                out_root=args.out_root,
                run_id=run_id,
                budgets=budgets,
                eval_grams=ev.grams,
                eval_short_grams=ev.short_grams,
                eval_unchecked=ev.unchecked,
                eval_hashes=ev.hashes,
                settings=settings,
                seed=args.seed,
                force_sources=force_sources,
                skipped_excluded=skipped,
            )
        except corpus_sample.RunLocked as e:
            return refuse(str(e))
        conn.commit()

    cols = ("status", "rows_read", "rows_kept", "dropped_dup", "dropped_contam", "words_kept")
    print("source	" + "	".join((*cols, "budget_words", "shortfall_words")))
    for source, r in res.items():
        print(
            f"{source}	"
            + "	".join(str(r.get(c, "")) for c in (*cols, "budget_words", "shortfall_words"))
        )
    if skipped:
        print(f"skipped (excluded sources): {', '.join(skipped)}")
    print(f"manifest {corpus_sample.manifest_path(args.out_root, run_id)}")
    return 0


def main(argv: list[str] | None = None) -> int:
    import argparse
    from datetime import datetime, timezone

    from episteme.config import get_settings
    from episteme.data.db.connection import connection

    settings = get_settings()
    p = argparse.ArgumentParser(description="Materialize the pretraining corpus from Postgres")
    p.add_argument("--out-root", type=Path, default=settings.corpus_root)
    p.add_argument("--pg-dsn", default=None, help="defaults to config.dsn_from_settings()")
    p.add_argument(
        "--no-sample-only",
        dest="sample_only",
        action="store_false",
        default=True,
        help="use the real HF eval sets for decontamination instead of the mock question list "
        "(requires the datasets to be downloaded)",
    )
    p.add_argument(
        "--sampled",
        action="store_true",
        help="bounded, per-source sampled materialize (weights from EPISTEME_SFT_MIX_WEIGHTS)",
    )
    p.add_argument("--target-words", type=int, default=None, help="--sampled: words in the corpus")
    p.add_argument(
        "--eval-file",
        action="append",
        default=[],
        metavar="NAME=PATH",
        help="--sampled: evaluation file; NAME is medqa, medmcqa or pubmedqa; give all three",
    )
    p.add_argument("--cop-base", type=int, choices=(0, 1), default=1, help="MedMCQA cop base")
    p.add_argument("--seed", type=int, default=1, help="--sampled: sample seed")
    p.add_argument(
        "--force",
        action="store_true",
        help="--sampled: redo every source, done or not (hours)",
    )
    p.add_argument(
        "--force-source",
        action="append",
        default=[],
        metavar="SOURCE",
        help="--sampled: redo this source, done or not; repeat for more sources",
    )
    p.add_argument(
        "--mock-eval", action="store_true", help="--sampled: mock evaluation n-grams (tests only)"
    )
    args = p.parse_args(argv)

    run_id = (
        settings.run_id or f"materialize-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
    )
    if args.sampled:
        return _main_sampled(args, settings, run_id)
    with connection() as conn:
        res = materialize(
            conn,
            out_root=args.out_root,
            run_id=run_id,
            pg_dsn=args.pg_dsn,
            sample_only=args.sample_only,
        )
        conn.commit()
    print(
        f"done rows_in={res['rows_in']} rows_out={res['rows_out']} "
        f"dropped_dup={res['dropped_dup']} dropped_contam={res['dropped_contam']} "
        f"shards={len(res['shards'])}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
