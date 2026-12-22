"""Tests for the ontology term loader (round 2, Part A). A fake connection; no database."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from episteme import audit_trail
from episteme.data import checkpoint_markers
from episteme.data.ontologies import load_terms as mod
from episteme.reference.term_norm import term_norm

FIX = Path(__file__).parent / "fixtures" / "ontology_terms"
FIX_R = Path(__file__).parent / "fixtures" / "reactome_terms"


class FakeCopy:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def write_row(self, row):
        self.conn.copied.append(row)
        self.conn.table += 1


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.rowcount = 7
        self.last = ""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def fetchone(self):
        if "count(*)" in self.last:
            return (self.conn.table,)
        return ("episteme", "127.0.0.1", 5432)

    def execute(self, sql, params=None):
        self.last = sql
        self.conn.events.append(("sql", sql.split()[0], params))
        if sql.startswith("DELETE"):
            self.conn.table = 0

    def copy(self, sql):
        self.conn.events.append(("copy", sql, None))
        return FakeCopy(self.conn)


class FakeConn:
    def __init__(self):
        self.events: list = []
        self.copied: list = []
        self.commits = 0
        self.table = 0  # rows in the fake onto_term table

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.commits += 1
        self.events.append(("commit", None, None))


@pytest.fixture
def audits(monkeypatch):
    calls: list[dict] = []

    def fake_record(event_type, **kw):
        calls.append({"event_type": event_type, **kw})
        return "hash"

    monkeypatch.setattr(audit_trail, "record", fake_record)
    return calls


@pytest.fixture
def raw(tmp_path) -> Path:
    root = tmp_path / "raw"
    for sub, name, src in (
        ("mondo", "mondo.obo", "mini_mondo.obo"),
        ("hpo", "hp.obo", "mini_mondo.obo"),
        ("go", "go.obo", "mini_mondo.obo"),
    ):
        d = root / "ontologies" / sub
        d.mkdir(parents=True)
        shutil.copy(FIX / src, d / name)
    rd = root / "reactome"
    rd.mkdir()
    for f in FIX_R.iterdir():
        shutil.copy(f, rd / f.name)
    return root


def test_marker_key_uses_input_key(raw, tmp_path):
    path = raw / "ontologies" / "mondo" / "mondo.obo"
    key = mod.marker_key("mondo", path, raw, "releases/2026-11-04")
    assert checkpoint_markers.input_key(path, raw) in key
    assert key.startswith("mondo__")
    assert "/" not in key and "\\" not in key


def test_two_files_same_input_key_collide(raw):
    # The same file and release give the same marker; the same basename in another
    # folder gives another marker (the key holds the relative path, not the basename).
    a = raw / "ontologies" / "mondo" / "mondo.obo"
    b = raw / "ontologies" / "other" / "mondo.obo"
    b.parent.mkdir()
    shutil.copy(a, b)
    rel = "releases/2026-11-04"
    assert mod.marker_key("mondo", a, raw, rel) == mod.marker_key("mondo", a, raw, rel)
    assert mod.marker_key("mondo", a, raw, rel) != mod.marker_key("mondo", b, raw, rel)
    # A release or a system change gives a new key. Delimiters in a release do not merge keys.
    assert mod.marker_key("mondo", a, raw, "a__b") != mod.marker_key("mondo", a, raw, "a/b")
    assert mod.marker_key("mondo", a, raw, rel) != mod.marker_key("hpo", a, raw, rel)


def test_load_writes_rows_audit_and_one_commit(raw, audits, tmp_path):
    conn = FakeConn()
    res = mod.load_system(conn, raw, "mondo", processed_root=tmp_path / "proc")
    assert res["system"] == "mondo" and res["skipped"] is False
    assert res["release"] == "releases/2026-11-04"
    assert res["rows"] == len(conn.copied) > 0
    kinds = [e[0] if e[0] != "sql" else e[1] for e in conn.events]
    assert kinds.index("DELETE") < kinds.index("copy") < kinds.index("commit")
    assert conn.commits == 1
    assert len(audits) == 1
    assert audits[0]["object"] == "ontology terms mondo"
    assert audits[0]["rows_affected"] == res["rows"]
    row = conn.copied[0]
    assert row[1] == "mondo"
    assert row[4] == term_norm(row[3])
    assert row[-1] == "ontologies__mondo__mondo.obo"


def test_unchanged_release_is_skipped(raw, audits, tmp_path):
    proc = tmp_path / "proc"
    conn0 = FakeConn()
    first = mod.load_system(conn0, raw, "mondo", processed_root=proc)
    again = FakeConn()
    again.table = first["rows"]  # the table still holds the marker's rows
    res = mod.load_system(again, raw, "mondo", processed_root=proc)
    assert first["skipped"] is False
    assert res["skipped"] is True and res["rows"] == 0
    assert not again.copied and again.commits == 0
    forced = mod.load_system(FakeConn(), raw, "mondo", processed_root=proc, force=True)
    assert forced["skipped"] is False


def test_full_sample_full_does_not_skip(raw, audits, tmp_path):
    proc = tmp_path / "proc"
    conn = FakeConn()  # one table: the sample replaces the full rows
    full = mod.load_system(conn, raw, "mondo", processed_root=proc)
    mod.load_system(conn, raw, "mondo", sample=2, processed_root=proc)
    assert conn.table == 2
    again = mod.load_system(conn, raw, "mondo", processed_root=proc)
    assert again["skipped"] is False and again["rows"] == full["rows"] == conn.table


def test_wiped_table_with_marker_is_reloaded(raw, audits, tmp_path):
    proc = tmp_path / "proc"
    mod.load_system(FakeConn(), raw, "mondo", processed_root=proc)
    res = mod.load_system(FakeConn(), raw, "mondo", processed_root=proc)  # table is empty
    assert res["skipped"] is False and res["rows"] > 0


def test_changed_file_is_reloaded(raw, audits, tmp_path):
    proc = tmp_path / "proc"
    mod.load_system(FakeConn(), raw, "mondo", processed_root=proc)
    obo = raw / "ontologies" / "mondo" / "mondo.obo"
    obo.write_text(
        obo.read_text(encoding="utf-8").replace("2026-11-04", "2026-12-01"), encoding="utf-8"
    )
    res = mod.load_system(FakeConn(), raw, "mondo", processed_root=proc)
    assert res["skipped"] is False and res["release"] == "releases/2026-12-01"


def test_sample_limits_rows_and_writes_no_marker(raw, audits, tmp_path):
    proc = tmp_path / "proc"
    conn = FakeConn()
    res = mod.load_system(conn, raw, "mondo", sample=2, processed_root=proc)
    assert res["rows"] == 2 == len(conn.copied)
    assert not proc.exists() or not list(proc.rglob("*.ok"))
    full = mod.load_system(FakeConn(), raw, "mondo", processed_root=proc)
    assert full["skipped"] is False and full["rows"] > 2


def test_reactome_loads_human_pathways(raw, audits, tmp_path):
    conn = FakeConn()
    res = mod.load_system(conn, raw, "reactome", processed_root=tmp_path / "proc")
    assert res["rows"] == 3
    assert {r[1] for r in conn.copied} == {"reactome"}
    assert conn.copied[0][-1] == "reactome__ReactomePathways.txt"


def test_unknown_system_and_missing_file(raw, tmp_path):
    with pytest.raises(ValueError):
        mod.load_system(FakeConn(), raw, "nope", processed_root=tmp_path)
    (raw / "ontologies" / "go" / "go.obo").unlink()
    with pytest.raises(FileNotFoundError):
        mod.load_system(FakeConn(), raw, "go", processed_root=tmp_path)
