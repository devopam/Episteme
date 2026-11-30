"""`pmc passages` stage: per-bucket JATS passage load (non-pg with a fake writer; pg)."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest

from episteme.data import checkpoint_markers
from episteme.data.pmc import load_passages as lp

REPO = Path(__file__).resolve().parents[2]
MIGRATION_0019 = REPO / "src/episteme/data/db/migrations/0019_passages.sql"

_PARA = (
    "Metformin lowered fasting glucose in adults with type two diabetes across all "
    "twelve study sites during the trial and the effect held at one year."
)


def _jats(title: str, paras: int = 2) -> str:
    body = "".join(f"<p>{_PARA} Paragraph {i}.</p>" for i in range(paras))
    return (
        "<article><front><article-meta><title-group>"
        f"<article-title>{title}</article-title></title-group>"
        f"<abstract><p>{_PARA}</p></abstract></article-meta></front>"
        f"<body><sec><title>Results</title>{body}</sec></body></article>"
    )


def _write(raw: Path, name: str, text: str, sub: str = "") -> Path:
    d = raw / "xml" / sub if sub else raw / "xml"
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    p.write_text(text, encoding="utf-8")
    return p


class FakeDb:
    """Stands in for the database: known article ids, and the rows of each bucket write."""

    def __init__(self, known: set[str]):
        self.known = set(known)
        self.writes: list[dict] = []

    def lookup(self, ids: list[str]) -> set[str]:
        return {i for i in ids if i in self.known}

    def write(self, bucket_key, rows, plan) -> int:
        rows = list(rows)
        pl = plan()
        self.writes.append(
            {
                "bucket": bucket_key,
                "delete_keys": list(pl["delete_keys"]),
                "delete_ids": list(pl["delete_ids"]),
                "rows": rows,
                "summary": pl["summary"],
            }
        )
        return len(rows)


def _run(raw: Path, processed: Path, db: FakeDb, **kw):
    return lp.load_passages(
        raw,
        processed,
        min_words=5,
        max_words=300,
        lookup_ids=db.lookup,
        write_bucket=db.write,
        **kw,
    )


# ---- non-pg ---------------------------------------------------------------------------


def test_source_file_is_input_key(tmp_path):
    raw, processed = tmp_path / "raw", tmp_path / "processed"
    p = _write(raw, "PMC176545.1.xml", _jats("A trial"))
    db = FakeDb({"pmcid:PMC176545"})
    res = _run(raw, processed, db)
    assert res["failed"] == 0 and res["rows"] > 0
    rows = db.writes[0]["rows"]
    key = checkpoint_markers.input_key(p, raw)
    assert key == "xml__PMC176545.1.xml"
    assert {r[7] for r in rows} == {key}
    assert {r[0] for r in rows} == {"pmcid:PMC176545"}
    assert {r[1] for r in rows} == {"pmc"}
    assert [r[2] for r in rows] == list(range(len(rows)))
    assert db.writes[0]["delete_keys"] == [key]


def test_input_key_collision(tmp_path):
    raw = tmp_path / "raw"
    a = _write(raw, "PMC1.1.xml", _jats("A"), sub="batch_a")
    b = _write(raw, "PMC1.1.xml", _jats("B"), sub="batch_b")
    ka, kb = lp.file_key(a, raw), lp.file_key(b, raw)
    assert ka != kb
    assert ka == checkpoint_markers.input_key(a, raw)
    assert kb == checkpoint_markers.input_key(b, raw)


def test_highest_version_kept_and_old_rows_deleted_by_article(tmp_path):
    raw, processed = tmp_path / "raw", tmp_path / "processed"
    _write(raw, "PMC5.1.xml", _jats("Old"))
    _write(raw, "PMC5.2.xml", _jats("New"))
    db = FakeDb({"pmcid:PMC5"})
    _run(raw, processed, db)
    w = db.writes[0]
    assert {r[7] for r in w["rows"]} == {"xml__PMC5.2.xml"}
    assert w["delete_ids"] == ["pmcid:PMC5"]
    assert any(r[5] == "New" for r in w["rows"])


def test_marker_skip_and_redo_on_change(tmp_path):
    raw, processed = tmp_path / "raw", tmp_path / "processed"
    p = _write(raw, "PMC10.1.xml", _jats("First"))
    db = FakeDb({"pmcid:PMC10"})
    first = _run(raw, processed, db)
    assert first["ok"] == 1 and len(db.writes) == 1
    second = _run(raw, processed, db)
    assert second["skipped"] == 1 and len(db.writes) == 1
    # A changed file re-does its bucket.
    p.write_text(_jats("Second title", paras=3), encoding="utf-8")
    st = p.stat()
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000))
    third = _run(raw, processed, db)
    assert third["ok"] == 1 and len(db.writes) == 2
    assert any(r[5] == "Second title" for r in db.writes[1]["rows"])
    # --force re-does it without a change.
    _run(raw, processed, db, force=True)
    assert len(db.writes) == 3


def test_dropped_file_keys_are_deleted_on_redo(tmp_path):
    raw, processed = tmp_path / "raw", tmp_path / "processed"
    _write(raw, "PMC20.1.xml", _jats("A"))
    gone = _write(raw, "PMC21.1.xml", _jats("B"))
    db = FakeDb({"pmcid:PMC20", "pmcid:PMC21"})
    _run(raw, processed, db)
    gone.unlink()
    _run(raw, processed, db)
    assert "xml__PMC21.1.xml" in db.writes[1]["delete_keys"]


def test_partial_run_keeps_rows_of_unread_files(tmp_path):
    raw, processed = tmp_path / "raw", tmp_path / "processed"
    _write(raw, "PMC22.1.xml", _jats("A"))
    _write(raw, "PMC23.1.xml", _jats("B"))
    db = FakeDb({"pmcid:PMC22", "pmcid:PMC23"})
    _run(raw, processed, db)
    # A --max-files run reads PMC22 only: the bucket is done again, but the rows of PMC23
    # (on disk, not read) are not deleted.
    _run(raw, processed, db, max_files=1)
    assert db.writes[1]["delete_keys"] == ["xml__PMC22.1.xml"]


def test_width_change_never_deletes_keys_of_another_bucket(tmp_path, monkeypatch):
    raw, processed = tmp_path / "raw", tmp_path / "processed"
    monkeypatch.setattr(lp, "bucket_ids", lambda: 10)
    _write(raw, "PMC5.1.xml", _jats("A"))  # bucket 0 at width 10
    _write(raw, "PMC15.1.xml", _jats("B"))  # bucket 1 at width 10
    db = FakeDb({"pmcid:PMC5", "pmcid:PMC15"})
    _run(raw, processed, db)
    # Another width is refused before anything is written.
    monkeypatch.setattr(lp, "bucket_ids", lambda: 20)
    with pytest.raises(RuntimeError, match="bucket width"):
        _run(raw, processed, db)
    assert len(db.writes) == 2
    # With the guard file removed, a re-run at width 20 puts both files in bucket 0; the
    # old bucket-1 marker names PMC15, which is on disk: no bucket deletes another's key.
    (checkpoint_markers.ops_root(processed, lp.OPS_SOURCE) / "bucket_width.json").unlink()
    _write(raw, "PMC25.1.xml", _jats("C"))  # bucket 1 at width 20
    db.known.add("pmcid:PMC25")
    _run(raw, processed, db)
    by_bucket = {w["bucket"]: w for w in db.writes[2:]}
    assert set(by_bucket["pmc_b0000"]["delete_keys"]) == {"xml__PMC5.1.xml", "xml__PMC15.1.xml"}
    assert by_bucket["pmc_b0001"]["delete_keys"] == ["xml__PMC25.1.xml"]


def test_failed_file_keeps_its_old_passages(tmp_path):
    raw, processed = tmp_path / "raw", tmp_path / "processed"
    good = _write(raw, "PMC24.1.xml", _jats("A"))
    _write(raw, "PMC26.1.xml", _jats("B"))
    db = FakeDb({"pmcid:PMC24", "pmcid:PMC26"})
    _run(raw, processed, db)
    # The file goes bad (a broken rewrite or a read error): its rows are not deleted.
    good.write_text("<article><front>cut", encoding="utf-8")
    st = good.stat()
    os.utime(good, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000))
    res = _run(raw, processed, db)
    assert res["failed_inputs"] == 1
    w = db.writes[1]
    assert w["delete_keys"] == ["xml__PMC26.1.xml"]
    assert w["delete_ids"] == ["pmcid:PMC26"]


def test_failed_new_version_keeps_old_version_rows(tmp_path):
    raw, processed = tmp_path / "raw", tmp_path / "processed"
    _write(raw, "PMC28.1.xml", _jats("Old"))
    _write(raw, "PMC29.1.xml", _jats("Other"))
    db = FakeDb({"pmcid:PMC28", "pmcid:PMC29"})
    _run(raw, processed, db)
    # A new version arrives broken: the rows of version 1 stay (neither key nor id deleted).
    _write(raw, "PMC28.2.xml", "<article><front>cut")
    res = _run(raw, processed, db)
    assert res["failed_inputs"] == 1
    w = db.writes[1]
    assert "xml__PMC28.1.xml" not in w["delete_keys"]
    assert "xml__PMC28.2.xml" not in w["delete_keys"]
    assert "pmcid:PMC28" not in w["delete_ids"]
    assert w["delete_keys"] == ["xml__PMC29.1.xml"]


def test_article_id_of_key():
    assert lp.article_id_of_key("xml__batch_a__PMC176545.3.xml") == "pmcid:PMC176545"
    assert lp.article_id_of_key("PMC7.1.xml") == "pmcid:PMC7"
    assert lp.article_id_of_key("xml__notes.txt") is None


def test_read_error_counts_as_failed(tmp_path, monkeypatch):
    raw, processed = tmp_path / "raw", tmp_path / "processed"
    _write(raw, "PMC27.1.xml", _jats("A"))
    db = FakeDb({"pmcid:PMC27"})
    monkeypatch.setattr(lp, "parse_jats_passages", lambda *a, **k: [])

    def unreadable(path):
        raise OSError("device not ready")

    monkeypatch.setattr(lp.ET, "parse", unreadable)
    res = _run(raw, processed, db)
    assert res["failed_inputs"] == 1
    assert db.writes[0]["delete_keys"] == [] and db.writes[0]["delete_ids"] == []


def test_unknown_pmcid_counted_not_loaded(tmp_path):
    raw, processed = tmp_path / "raw", tmp_path / "processed"
    _write(raw, "PMC30.1.xml", _jats("Known"))
    _write(raw, "PMC31.1.xml", _jats("Unknown"))
    db = FakeDb({"pmcid:PMC30"})
    res = _run(raw, processed, db)
    assert res["missing_articles"] == 1
    assert res["failed"] == 0 and res["failed_inputs"] == 0
    assert {r[0] for r in db.writes[0]["rows"]} == {"pmcid:PMC30"}
    assert db.writes[0]["summary"]["missing_articles"] == 1
    # The article is loaded later: the bucket is done again although no file changed.
    db.known.add("pmcid:PMC31")
    again = _run(raw, processed, db)
    assert again["ok"] == 1 and len(db.writes) == 2
    assert {r[0] for r in db.writes[1]["rows"]} == {"pmcid:PMC30", "pmcid:PMC31"}
    assert _run(raw, processed, db)["skipped"] == 1


def test_failed_xml_recorded(tmp_path):
    raw, processed = tmp_path / "raw", tmp_path / "processed"
    _write(raw, "PMC40.1.xml", _jats("Good"))
    _write(raw, "PMC41.1.xml", "<article><front>not closed")
    _write(raw, "PMC42.1.xml", "<article><front/></article>")  # valid, no passages
    db = FakeDb({"pmcid:PMC40", "pmcid:PMC41", "pmcid:PMC42"})
    res = _run(raw, processed, db)
    assert res["failed_inputs"] == 1
    assert res["no_passages"] == 1
    assert {r[0] for r in db.writes[0]["rows"]} == {"pmcid:PMC40"}
    fi = json.loads(
        (checkpoint_markers.ops_root(processed, lp.OPS_SOURCE) / lp.FAILED_INPUTS_FILE).read_text(
            encoding="utf-8"
        )
    )
    assert fi["failed_inputs"] == 1
    assert fi["files"] == ["xml__PMC41.1.xml"]
    assert checkpoint_markers.failed_marker_path(
        processed, lp.OPS_SOURCE, "xml__PMC41.1.xml"
    ).is_file()


def test_markers_do_not_touch_extract_markers(tmp_path):
    raw, processed = tmp_path / "raw", tmp_path / "processed"
    _write(raw, "PMC50.1.xml", _jats("A"))
    _run(raw, processed, FakeDb({"pmcid:PMC50"}))
    assert not checkpoint_markers.ops_root(processed, "pmc").exists()
    key = lp.bucket_key(lp.bucket_of(50))
    assert checkpoint_markers.success_marker_path(processed, lp.OPS_SOURCE, key).is_file()


def test_max_files_counts_files_and_full_run_redoes_bucket(tmp_path):
    raw, processed = tmp_path / "raw", tmp_path / "processed"
    for i in (60, 61, 62):
        _write(raw, f"PMC{i}.1.xml", _jats(f"T{i}"))
    db = FakeDb({"pmcid:PMC60", "pmcid:PMC61", "pmcid:PMC62"})
    res = _run(raw, processed, db, max_files=2)
    assert res["files"] == 2
    assert {r[0] for r in db.writes[0]["rows"]} == {"pmcid:PMC60", "pmcid:PMC61"}
    full = _run(raw, processed, db)
    assert full["ok"] == 1 and full["files"] == 3


def test_write_failure_leaves_no_marker(tmp_path):
    raw, processed = tmp_path / "raw", tmp_path / "processed"
    _write(raw, "PMC70.1.xml", _jats("A"))

    def boom(*a, **k):
        raise RuntimeError("copy failed")

    res = lp.load_passages(
        raw,
        processed,
        min_words=5,
        max_words=300,
        lookup_ids=FakeDb({"pmcid:PMC70"}).lookup,
        write_bucket=boom,
    )
    assert res["failed"] == 1
    key = lp.bucket_key(lp.bucket_of(70))
    assert not checkpoint_markers.success_marker_path(processed, lp.OPS_SOURCE, key).is_file()
    assert checkpoint_markers.failed_marker_path(processed, lp.OPS_SOURCE, key).is_file()


def test_report_writes_nothing(tmp_path, capsys):
    raw, processed = tmp_path / "raw", tmp_path / "processed"
    _write(raw, "PMC80.1.xml", _jats("A"))
    _write(raw, "PMC81.1.xml", "<article>broken")
    out = lp.report(raw, max_files=0, min_words=5, max_words=300)
    assert out["files"] == 2 and out["failed_inputs"] == 1 and out["passages"] > 0
    assert not processed.exists()
    assert "passages" in capsys.readouterr().out


def test_sample_spreads_over_buckets_and_keeps_largest(tmp_path, monkeypatch):
    raw = tmp_path / "raw"
    monkeypatch.setattr(lp, "bucket_ids", lambda: 10)
    for i in range(1, 60):
        _write(raw, f"PMC{i}.1.xml", _jats(f"T{i}", paras=40 if i == 33 else 1))
    files = lp.select_inputs(raw, max_files=4, sample=True)
    names = [f.path.name for f in files]
    assert len(names) == 4
    assert "PMC33.1.xml" in names
    assert len({lp.bucket_of(f.pmc_id) for f in files}) >= 3


def test_wrapper_runs_the_module():
    text = (REPO / "scripts/data/pmc/passages_pmc.sh").read_text(encoding="utf-8")
    assert '-m episteme.data.pmc.load_passages "$@"' in text
    assert "set -uo pipefail" in text


def test_cli_rejects_negative_max_files():
    with pytest.raises(SystemExit) as exc:
        lp.main(["--max-files", "-1"])
    assert exc.value.code == 2


# ---- pg -------------------------------------------------------------------------------


def _passage_ddl() -> str:
    text = MIGRATION_0019.read_text(encoding="utf-8")
    table = re.search(
        r"CREATE TABLE IF NOT EXISTS episteme\.article_passage \(.*?\n\);", text, re.S
    )
    index = re.search(r"CREATE INDEX IF NOT EXISTS article_passage_source_file_idx.*?;", text, re.S)
    assert table and index
    return table.group(0) + "\n" + index.group(0)


def _pg_setup(pg_conn, monkeypatch, ids: list[str]) -> None:
    from ._graph_schema import setup_graph_schema

    monkeypatch.setenv("EPISTEME_ACTOR", "episteme_sys_admin")
    setup_graph_schema(pg_conn)
    with pg_conn.cursor() as cur:
        cur.execute(_passage_ddl())
        for i in ids:
            cur.execute(
                "INSERT INTO episteme.article_body (article_id, source, title) "
                "VALUES (%s, 'pmc', 't')",
                (i,),
            )
    pg_conn.commit()


def _pg_run(raw, processed, pg_conn, **kw):
    return lp.load_passages(
        raw,
        processed,
        min_words=5,
        max_words=300,
        lookup_ids=lp.db_lookup(pg_conn),
        write_bucket=lp.db_writer(pg_conn, run_id="test-passages"),
        **kw,
    )


def _passage_rows(pg_conn) -> list[tuple]:
    with pg_conn.cursor() as cur:
        cur.execute(
            "SELECT article_id, source_file, count(*) FROM episteme.article_passage "
            "GROUP BY 1, 2 ORDER BY 1, 2"
        )
        return cur.fetchall()


@pytest.mark.pg
def test_reload_replaces_only_its_files(pg_conn, monkeypatch, tmp_path):
    raw, processed = tmp_path / "raw", tmp_path / "processed"
    _pg_setup(pg_conn, monkeypatch, ["pmcid:PMC90", "pmcid:PMC91", "pmcid:PMC999999"])
    a = _write(raw, "PMC90.1.xml", _jats("A", paras=2))
    _write(raw, "PMC91.1.xml", _jats("B", paras=2))
    # A row of another file (another bucket) that the reload must keep.
    with pg_conn.cursor() as cur:
        cur.execute(
            "INSERT INTO episteme.article_passage (article_id, source, ord, section_path, kind, "
            "text, n_words, source_file) VALUES ('pmcid:PMC999999', 'pmc', 0, 'Title', 'title', "
            "'Other', 1, 'xml__PMC999999.1.xml')"
        )
    pg_conn.commit()
    res = _pg_run(raw, processed, pg_conn)
    assert res["ok"] == 1 and res["failed"] == 0
    before = _passage_rows(pg_conn)
    assert ("pmcid:PMC999999", "xml__PMC999999.1.xml", 1) in before
    # One file changes: the bucket is done again; every row is replaced, none is duplicated.
    a.write_text(_jats("A2", paras=4), encoding="utf-8")
    st = a.stat()
    os.utime(a, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000))
    res = _pg_run(raw, processed, pg_conn)
    assert res["ok"] == 1
    after = dict(((r[0], r[1]), r[2]) for r in _passage_rows(pg_conn))
    assert after[("pmcid:PMC999999", "xml__PMC999999.1.xml")] == 1
    assert (
        after[("pmcid:PMC90", "xml__PMC90.1.xml")]
        > dict(((r[0], r[1]), r[2]) for r in before)[("pmcid:PMC90", "xml__PMC90.1.xml")]
    )
    assert ("pmcid:PMC91", "xml__PMC91.1.xml") in after
    # A version bump: the old version's rows go, the new ones come in.
    a.unlink()
    _write(raw, "PMC90.2.xml", _jats("A3", paras=1))
    _pg_run(raw, processed, pg_conn)
    keys = {r[1] for r in _passage_rows(pg_conn) if r[0] == "pmcid:PMC90"}
    assert keys == {"xml__PMC90.2.xml"}


@pytest.mark.pg
def test_audit_row_in_same_transaction(pg_conn, monkeypatch, tmp_path):
    from episteme import audit_trail

    raw, processed = tmp_path / "raw", tmp_path / "processed"
    _pg_setup(pg_conn, monkeypatch, ["pmcid:PMC95"])
    _write(raw, "PMC95.1.xml", _jats("A"))

    def _count_audit() -> int:
        with pg_conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM episteme._audit WHERE event_type = 'load_commit' "
                "AND object LIKE 'pmc passages %'"
            )
            return cur.fetchone()[0]

    # The commit fails after the audit row is written: neither the rows nor the audit row stay.
    real_commit = audit_trail.commit

    def failing_commit(conn):
        raise RuntimeError("commit failed")

    monkeypatch.setattr(audit_trail, "commit", failing_commit)
    res = _pg_run(raw, processed, pg_conn)
    assert res["failed"] == 1
    pg_conn.rollback()
    assert _passage_rows(pg_conn) == []
    assert _count_audit() == 0
    key = lp.bucket_key(lp.bucket_of(95))
    assert not checkpoint_markers.success_marker_path(processed, lp.OPS_SOURCE, key).is_file()

    monkeypatch.setattr(audit_trail, "commit", real_commit)
    res = _pg_run(raw, processed, pg_conn)
    assert res["ok"] == 1
    rows = _passage_rows(pg_conn)
    assert rows and rows[0][0] == "pmcid:PMC95"
    assert _count_audit() == 1
    with pg_conn.cursor() as cur:
        cur.execute(
            "SELECT rows_affected, new_value FROM episteme._audit "
            "WHERE event_type = 'load_commit' AND object = %s",
            (f"pmc passages {key}",),
        )
        n, new_value = cur.fetchone()
    assert n == rows[0][2]
    assert new_value["files"] == 1 and new_value["passages"] == n
    assert checkpoint_markers.success_marker_path(processed, lp.OPS_SOURCE, key).is_file()
