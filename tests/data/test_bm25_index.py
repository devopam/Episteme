"""bm25_index tool: SQL text, refusals and plan (non-pg); a real build on a small
table (pg: episteme_test only, needs pg_textsearch in shared_preload_libraries)."""

from __future__ import annotations

import os
from pathlib import Path

import psycopg
import pytest

import episteme.config as cfg
from episteme.data.db import bm25_index as tool

REPO_ROOT = Path(__file__).resolve().parents[2]
DB_DIR = REPO_ROOT / "src/episteme/data/db"
MIGRATION = DB_DIR / "migrations/0019_passages.sql"

# ----------------------------------------------------------------------------- non-pg


def test_index_sql_matches_query_expression():
    """The abstract index expression is the call search_passages matches and ranks with
    (with the b. alias), so the planner and pg_textsearch can use the index."""
    text = MIGRATION.read_text(encoding="utf-8")
    body = text[text.index("FUNCTION episteme_api.search_passages(") :]
    body = body[: body.index("\n$$;")]
    expr = tool.TARGETS["pubmed_abstracts"].expression("b.")
    assert expr == "episteme_api_internal.abstract_doc(b.title, b.abstract)"
    assert body.count(expr) >= 3  # the match, the rank, the order
    # The names the function passes to to_bm25query are the index names built here.
    for t in tool.TARGETS.values():
        assert f"'{t.schema}.{t.index}'" in body
    # The migration header documents the same DDL.
    head = text[: text.index("\nCREATE ")]
    flat = " ".join(line.removeprefix("--").strip() for line in head.splitlines())
    for t in tool.TARGETS.values():
        assert t.index in flat
    assert "USING bm25 ((episteme_api_internal.abstract_doc(title, abstract)))" in flat


def test_build_sql_text():
    a = tool.build_sql("passages", concurrently=True)
    assert a.as_string(None) == (
        'CREATE INDEX CONCURRENTLY IF NOT EXISTS "article_passage_bm25_idx" '
        'ON "episteme"."article_passage" USING bm25 (text) WITH (text_config=\'english\')'
    )
    b = tool.build_sql("pubmed_abstracts", concurrently=False)
    assert b.as_string(None) == (
        'CREATE INDEX IF NOT EXISTS "article_body_pubmed_abstract_bm25_idx" '
        'ON "episteme"."article_body_pubmed" USING bm25 '
        "((episteme_api_internal.abstract_doc(title, abstract))) WITH (text_config='english')"
    )
    with pytest.raises(tool.Bm25Refused):
        tool.build_sql("nope", concurrently=True)


class _Cur:
    def __init__(self, conn):
        self.conn = conn
        self._q = ""

    def execute(self, query, params=None):
        q = query.as_string(None) if hasattr(query, "as_string") else str(query)
        self.conn.executed.append(q)
        self._q = q

    def fetchone(self):
        if "server_version" in self._q:
            return (self.conn.version,)
        if "pg_extension" in self._q:
            return (1,) if self.conn.has_ext else None
        return None

    def fetchall(self):
        return self.conn.activity

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _Conn:
    def __init__(self, *, version="19.0", has_ext=True, activity=()):
        self.version = version
        self.has_ext = has_ext
        self.activity = list(activity)
        self.executed: list[str] = []
        self.autocommit = False

    def cursor(self):
        return _Cur(self)

    def rollback(self):
        pass


def _stub(monkeypatch, *states, size=100):
    """Every database check passes; index_state gives ``states`` in turn (None = no index)."""
    it = iter(states or (None,))
    monkeypatch.setattr(tool, "index_state", lambda conn, t: next(it))
    monkeypatch.setattr(tool, "relation_size", lambda conn, t: size)
    monkeypatch.setattr(tool, "validate_table", lambda conn, t: None)


def test_refuses_non_19():
    with pytest.raises(tool.TextOverrideError):
        tool.check_server_version(_Conn(version="18.3"))
    tool.check_server_version(_Conn(version="19.1"))


def test_main_refuses_non_19(monkeypatch, capsys):
    class _S:
        fts_lock_timeout_s = 0
        bm25_maintenance_work_mem = "1GB"

    class _CM:
        def __enter__(self):
            return _Conn(version="18.3")

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(tool, "get_settings", lambda: _S())
    monkeypatch.setattr(tool.db_connection, "admin_dsn_from_settings", lambda: "dsn")
    monkeypatch.setattr(tool, "pool_kwargs", lambda s: {})
    monkeypatch.setattr(tool.psycopg, "connect", lambda *a, **k: _CM())
    assert tool.main(["build", "--target", "passages", "--yes"]) == 1
    assert "PostgreSQL 19" in capsys.readouterr().err


def test_refuses_without_extension(monkeypatch):
    _stub(monkeypatch)
    conn = _Conn(has_ext=False)
    with pytest.raises(tool.Bm25Refused) as exc:
        tool.build(conn, "passages", yes=True, directory="d", free_bytes_of=lambda d: 10**9)
    assert "pg_textsearch" in str(exc.value)
    assert not any("CREATE INDEX" in q for q in conn.executed)


def test_free_space_check():
    gb = 1024**3
    with pytest.raises(tool.Bm25SpaceError) as exc:
        tool.check_free_space(
            "pubmed_abstracts", rel_bytes=10 * gb, free_bytes=19 * gb, directory="E:/pgdata"
        )
    assert "pubmed_abstracts" in str(exc.value)
    tool.check_free_space(
        "pubmed_abstracts", rel_bytes=10 * gb, free_bytes=20 * gb, directory="E:/pgdata"
    )


def test_free_space_refusal_in_build(monkeypatch):
    _stub(monkeypatch, size=100)
    conn = _Conn()
    with pytest.raises(tool.Bm25SpaceError):
        tool.build(conn, "passages", yes=True, directory="d", free_bytes_of=lambda d: 199)
    assert not any("CREATE INDEX" in q for q in conn.executed)


def test_unknown_directory_refused(monkeypatch):
    _stub(monkeypatch)
    monkeypatch.setattr(tool, "index_directory", lambda conn: None)
    with pytest.raises(tool.Bm25SpaceError) as exc:
        tool.build(_Conn(), "passages", yes=True, free_bytes_of=lambda d: 10**15)
    assert "--data-dir" in str(exc.value)


def test_index_directory_none_when_role_cannot_read_setting():
    # current_setting('data_directory') raises InsufficientPrivilege for a role without
    # pg_read_all_settings; the tool rolls back and returns None so the --data-dir hint shows.
    class _Raising(_Cur):
        def execute(self, query, params=None):
            raise psycopg.errors.InsufficientPrivilege("permission denied")

    class _RConn(_Conn):
        rolled_back = 0

        def cursor(self):
            return _Raising(self)

        def rollback(self):
            self.rolled_back += 1

    conn = _RConn()
    assert tool.index_directory(conn) is None
    assert conn.rolled_back >= 1


def test_plan_only_without_yes(monkeypatch):
    _stub(monkeypatch)
    conn = _Conn(activity=[(1, "0:01", "SELECT 1")])  # busy, but no check without --yes
    logs: list[str] = []
    out = tool.build(
        conn, "passages", yes=False, directory="d", free_bytes_of=lambda d: 10**9, log=logs.append
    )
    assert out == {"target": "passages", "built": False, "state": None}
    assert any("plan only" in m and "USING bm25" in m for m in logs)
    assert not any("CREATE INDEX" in q for q in conn.executed)
    assert not any("maintenance_work_mem" in q for q in conn.executed)


def test_invalid_index_refused(monkeypatch):
    _stub(monkeypatch, "invalid")
    with pytest.raises(tool.Bm25Refused) as exc:
        tool.build(_Conn(), "passages", yes=True, directory="d", free_bytes_of=lambda d: 10**9)
    assert "DROP INDEX" in str(exc.value) and "article_passage_bm25_idx" in str(exc.value)


def test_valid_index_is_nothing_to_do(monkeypatch):
    _stub(monkeypatch, "valid")
    out = tool.build(_Conn(), "passages", yes=True, log=lambda m: None)
    assert out["built"] is False and out["state"] == "valid"


def test_active_statements_refuse_then_force(monkeypatch):
    busy = [(4242, "00:12:00", "SELECT count(*) FROM episteme.article_passage")]
    conn = _Conn(activity=busy)
    kw = {"yes": True, "directory": "d", "free_bytes_of": lambda d: 10**9, "log": lambda m: None}
    _stub(monkeypatch, None)
    with pytest.raises(tool.Bm25Refused) as exc:
        tool.build(conn, "passages", **kw)
    assert "pid=4242" in str(exc.value) and "--force" in str(exc.value)
    assert not any("CREATE INDEX" in q for q in conn.executed)
    _stub(monkeypatch, None, "valid")
    out = tool.build(conn, "passages", force=True, lock_timeout_s=0, work_mem="2GB", **kw)
    assert out["built"] is True
    assert any("maintenance_work_mem = '2GB'" in q for q in conn.executed)
    assert any("CREATE INDEX CONCURRENTLY" in q for q in conn.executed)
    assert conn.autocommit is False


def test_no_concurrently_builds_plain(monkeypatch):
    _stub(monkeypatch, None, "valid")
    conn = _Conn()
    tool.build(
        conn,
        "passages",
        yes=True,
        concurrently=False,
        directory="d",
        free_bytes_of=lambda d: 10**9,
        lock_timeout_s=0,
        work_mem="1GB",
        log=lambda m: None,
    )
    create = [q for q in conn.executed if "CREATE INDEX" in q]
    assert len(create) == 1 and "CONCURRENTLY" not in create[0]


def test_failed_reset_does_not_mask_the_build_error(monkeypatch):
    _stub(monkeypatch, None)

    class _Boom(_Cur):
        def execute(self, query, params=None):
            super().execute(query, params)
            if "RESET" in self._q:
                raise psycopg.OperationalError("connection lost")
            if "CREATE INDEX" in self._q:
                raise psycopg.errors.QueryCanceled("canceled")

    conn = _Conn()
    conn.cursor = lambda: _Boom(conn)
    with pytest.raises(psycopg.errors.QueryCanceled):
        tool.build(
            conn,
            "passages",
            yes=True,
            directory="d",
            free_bytes_of=lambda d: 10**9,
            lock_timeout_s=0,
            work_mem="1GB",
            log=lambda m: None,
        )
    assert conn.autocommit is False


def test_main_passes_options(monkeypatch):
    seen = {}

    class _S:
        fts_lock_timeout_s = 0
        bm25_maintenance_work_mem = "3GB"

    class _C:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(tool, "get_settings", lambda: _S())
    monkeypatch.setattr(tool.db_connection, "admin_dsn_from_settings", lambda: "dsn")
    monkeypatch.setattr(tool, "pool_kwargs", lambda s: {})
    monkeypatch.setattr(tool.psycopg, "connect", lambda *a, **k: _C())
    monkeypatch.setattr(tool, "check_server_version", lambda c: None)

    def fake_build(conn, target, **kw):
        seen.update(kw, target=target)
        return {"built": True, "state": "valid"}

    monkeypatch.setattr(tool, "build", fake_build)
    argv = ["build", "--target", "pubmed_abstracts", "--yes", "--force", "--no-concurrently"]
    assert tool.main(argv) == 0
    assert seen["force"] is True and seen["concurrently"] is False
    assert seen["work_mem"] == "3GB" and seen["target"] == "pubmed_abstracts"
    with pytest.raises(SystemExit) as exc:
        tool.main(["build", "--target", "other"])
    assert exc.value.code == 2


def test_work_mem_default_and_override(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("EPISTEME_BM25_MAINTENANCE_WORK_MEM", raising=False)
    cfg.get_settings.cache_clear()
    try:
        assert cfg.get_settings().bm25_maintenance_work_mem == "1GB"
        monkeypatch.setenv("EPISTEME_BM25_MAINTENANCE_WORK_MEM", "4GB")
        cfg.get_settings.cache_clear()
        assert cfg.get_settings().bm25_maintenance_work_mem == "4GB"
    finally:
        cfg.get_settings.cache_clear()


def test_env_example_names_the_tunable():
    text = (REPO_ROOT / ".env.example").read_text("utf-8")
    assert "# EPISTEME_BM25_MAINTENANCE_WORK_MEM=1GB" in text


# ----------------------------------------------------------------------------- pg


@pytest.fixture(scope="module")
def bm25_dsn():
    from psycopg.conninfo import conninfo_to_dict

    dsn = os.environ.get("TEST_PG_DSN")
    if not dsn:
        pytest.skip("TEST_PG_DSN not set")
    if conninfo_to_dict(dsn).get("dbname") != "episteme_test":
        pytest.fail("TEST_PG_DSN does not target episteme_test; refusing to DROP SCHEMA")
    conn = psycopg.connect(dsn, autocommit=False)
    try:
        with conn.cursor() as cur:
            cur.execute("DROP SCHEMA IF EXISTS episteme CASCADE")
            cur.execute((DB_DIR / "extensions.sql").read_text("utf-8"))
            cur.execute((DB_DIR / "schema.sql").read_text("utf-8"))
        conn.commit()
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_extension WHERE extname = 'pg_textsearch'")
            if cur.fetchone() is None:
                pytest.skip("pg_textsearch is not installed in episteme_test")
        conn.rollback()
    finally:
        conn.close()
    return dsn


@pytest.mark.pg
@pytest.mark.parametrize("concurrently", [True, False])
def test_build_and_status_on_small_table(bm25_dsn, concurrently):
    """Builds the passages index on a small table. With concurrently=True this shows
    whether CREATE INDEX CONCURRENTLY works with USING bm25 on this server: a failure
    here means the tool must be run with --no-concurrently on a quiet database."""
    conn = psycopg.connect(bm25_dsn, autocommit=False)
    try:
        with conn.cursor() as cur:
            cur.execute("DROP INDEX IF EXISTS episteme.article_passage_bm25_idx")
            cur.execute("DELETE FROM episteme.article_passage")
            cur.execute(
                "INSERT INTO episteme.article_passage "
                "(article_id, source, ord, section_path, kind, text, n_words, source_file) "
                "SELECT 'pmc:T' || g, 'pmc', 1, 'Body', 'paragraph', "
                "'aspirin trial text ' || g, 4, 'f' || g FROM generate_series(1, 20) g"
            )
        conn.commit()
        assert tool.index_state(conn, "passages") is None
        out = tool.build(
            conn,
            "passages",
            yes=True,
            force=True,
            concurrently=concurrently,
            free_bytes_of=lambda d: 10**15,
            directory="stub",
            lock_timeout_s=5,
            work_mem="64MB",
            log=lambda m: None,
        )
        assert out == {"target": "passages", "built": True, "state": "valid"}
        rows = {r["target"]: r for r in tool.status(conn)}
        assert rows["passages"]["index"] == "valid" and rows["passages"]["index_bytes"] > 0
        assert rows["pubmed_abstracts"]["index"] is None
        again = tool.build(conn, "passages", yes=True, log=lambda m: None)
        assert again["built"] is False
    finally:
        conn.rollback()
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("DELETE FROM episteme.article_passage")
            cur.execute("DROP INDEX IF EXISTS episteme.article_passage_bm25_idx")
        conn.close()
