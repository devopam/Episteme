import dataclasses
import importlib

import pytest

pytestmark = pytest.mark.pg


def _setup_schema(conn):
    with (
        conn.cursor() as cur,
        open("src/episteme/data/db/extensions.sql") as ext,
        open("src/episteme/data/db/schema.sql") as sch,
    ):
        cur.execute("DROP SCHEMA IF EXISTS episteme CASCADE")
        cur.execute(ext.read())
        cur.execute(sch.read())
    conn.commit()


def _text(i: int) -> str:
    # Unique words per row, so MinHash never pairs two fixture rows.
    return " ".join(f"pgrow{i}word{j}" for j in range(30))


def test_materialize_sample_reads_commercial_only(pg_conn, tmp_path, monkeypatch):
    monkeypatch.setenv("EPISTEME_ACTOR", "t")
    monkeypatch.setenv("EPISTEME_PROCESSED_ROOT", str(tmp_path))
    import episteme.config as cfg

    importlib.reload(cfg)
    cfg.get_settings.cache_clear()

    _setup_schema(pg_conn)

    from episteme.data import corpus_sample
    from episteme.sft.slice import build_slice

    rows = [
        ("c1", "commercial", 2023),
        ("c2", "commercial", 2024),
        ("c3", "commercial", 2024),
        ("n1", "pending", 2024),  # same source, not commercial: never read
    ]
    with pg_conn.cursor() as cur:
        for i, (art_id, subset, year) in enumerate(rows):
            cur.execute(
                "INSERT INTO episteme.articles "
                "(id, source, year, pmid, doi, license, subset, extract_status, content_hash) "
                "VALUES (%s, 'pmc', %s, %s, NULL, 'CC BY', %s, 'ok', %s)",
                (art_id, year, f"pmid_{art_id}", subset, f"hash_{art_id}"),
            )
            cur.execute(
                "INSERT INTO episteme.article_body (article_id, source, year, text_override) "
                "VALUES (%s, 'pmc', %s, %s)",
                (art_id, year, _text(i)),
            )
    pg_conn.commit()

    # A few fixture rows share one page; a 100 percent pilot always finds them.
    settings = dataclasses.replace(cfg.get_settings(), corpus_pilot_percent=100.0)
    res = corpus_sample.materialize_sample(
        pg_conn,
        out_root=tmp_path,
        run_id="s1",
        budgets=[corpus_sample.SourceBudget("pmc", 1.0, 1_000_000)],
        eval_grams=set(),
        eval_hashes={"medqa": "a", "medmcqa": "b", "pubmedqa": "c"},
        settings=settings,
    )
    pg_conn.commit()

    assert res["pmc"]["status"] == "written"
    assert res["pmc"]["sample_percent"] == 100.0
    assert res["pmc"]["rows_read"] == 3
    assert res["pmc"]["rows_kept"] == 3

    import pyarrow.parquet as pq

    pretrain = tmp_path / "pretrain"
    assert (pretrain / "source=pmc" / "_DONE.json").is_file()
    assert not (pretrain / ".tmp-source=pmc").exists()
    ids = []
    for p in sorted(pretrain.glob("source=pmc/year=*/part-*.parquet")):
        ids += pq.read_table(p).column("id").to_pylist()
    assert sorted(ids) == ["c1", "c2", "c3"]

    counts = build_slice(tmp_path, tmp_path / "slice", 10**6, weights={}, excluded=(), seed=1)
    assert counts["rows_kept"] == 3
    slice_ids = []
    for p in sorted((tmp_path / "slice" / "stage_a").glob("part-*.parquet")):
        slice_ids += pq.read_table(p).column("id").to_pylist()
    assert sorted(slice_ids) == ["c1", "c2", "c3"]

    with pg_conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM episteme._audit WHERE event_type='corpus_materialize'")
        assert cur.fetchone()[0] >= 1
