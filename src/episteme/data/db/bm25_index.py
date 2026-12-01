"""BM25 index builds for the passage search (pg_textsearch), one target at a time.

Migration 0019 creates ``episteme.article_passage`` and
``episteme_api_internal.abstract_doc``; the indexes are NOT in the migration (the
PubMed table has ~40M rows). This tool is the operator step:

* ``build --target {passages,pubmed_abstracts} [--yes] [--force] [--no-concurrently]``
  ``CREATE INDEX [CONCURRENTLY] USING bm25 ... WITH (text_config='english')``. Without
  ``--yes`` it checks and prints the plan only.
* ``status``  per target: table, index valid / INVALID / none, sizes.

Targets and index names (``search_passages`` names them in ``to_bm25query``):

* ``passages``          ``episteme.article_passage_bm25_idx`` on ``article_passage (text)``
* ``pubmed_abstracts``  ``episteme.article_body_pubmed_abstract_bm25_idx`` on
  ``article_body_pubmed ((abstract_doc(title, abstract)))``

The abstract expression is ``Target.expression()``, the same call ``search_passages``
uses, so the planner can use the index (a non-pg test checks the migration text).

Checks before a build, as in ``fts_index``: PostgreSQL 19 only, the ``pg_textsearch``
extension present, no INVALID index of that name, free space on the index disk of at
least 2x the table's ``pg_table_size`` (``shutil.disk_usage`` on the server's directory,
so the tool runs on the database host; ``--data-dir`` overrides), and no other non-idle
statement in the database unless ``--force``. The build runs in autocommit with
``lock_timeout`` = ``EPISTEME_FTS_LOCK_TIMEOUT_S`` and ``maintenance_work_mem`` =
``EPISTEME_BM25_MAINTENANCE_WORK_MEM``.

CONCURRENTLY is the default. If the server does not support it for ``USING bm25``, the
build fails with the server's error and no valid index; run with ``--no-concurrently``
on a quiet database (a plain build blocks writes to the table).
"""

from __future__ import annotations

import argparse
import shutil
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass

import psycopg
from psycopg import sql

from episteme.config import ConfigError, get_settings
from episteme.data.db import connection as db_connection
from episteme.data.db.guard import ProductionDatabaseGuardError, pool_kwargs
from episteme.data.db.text_override import TextOverrideError, check_server_version

SCHEMA = "episteme"
EXTENSION = "pg_textsearch"
TEXT_CONFIG = "english"
# Free space needed, as a multiple of the table's pg_table_size.
FREE_SPACE_FACTOR = 2


@dataclass(frozen=True)
class Target:
    name: str
    table: str
    index: str
    column: str  # the plain column, or "" when the index is on an expression
    schema: str = SCHEMA

    def expression(self, alias: str = "") -> str:
        """The indexed value; ``alias`` (for example ``"b."``) prefixes each column."""
        if self.column:
            return alias + self.column
        return f"episteme_api_internal.abstract_doc({alias}title, {alias}abstract)"

    def ddl_expression(self) -> str:
        return self.column or f"({self.expression()})"


TARGETS: dict[str, Target] = {
    "passages": Target("passages", "article_passage", "article_passage_bm25_idx", "text"),
    "pubmed_abstracts": Target(
        "pubmed_abstracts", "article_body_pubmed", "article_body_pubmed_abstract_bm25_idx", ""
    ),
}


class Bm25Refused(Exception):
    """A refusal before the build: unknown target, no extension, INVALID index, busy."""


class Bm25SpaceError(Exception):
    """Not enough free space (or unknown directory) for the index build."""


def _log_stdout(msg: str) -> None:
    print(msg, flush=True)


def check_target(target: str) -> Target:
    try:
        return TARGETS[target]
    except KeyError:
        raise Bm25Refused(f"{target!r} is not a BM25 target: {', '.join(TARGETS)}") from None


def build_sql(target: str, *, concurrently: bool = True) -> sql.Composed:
    t = check_target(target)
    return sql.SQL(
        "CREATE INDEX {conc}IF NOT EXISTS {idx} ON {rel} USING bm25 ({expr}) "
        "WITH (text_config='" + TEXT_CONFIG + "')"
    ).format(
        conc=sql.SQL("CONCURRENTLY " if concurrently else ""),
        idx=sql.Identifier(t.index),
        rel=sql.Identifier(t.schema, t.table),
        expr=sql.SQL(t.ddl_expression()),
    )


def validate_table(conn: psycopg.Connection, target: str) -> None:
    t = check_target(target)
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass(%s) IS NOT NULL", (f"{t.schema}.{t.table}",))
        row = cur.fetchone()
    conn.rollback()
    if not row or not row[0]:
        raise Bm25Refused(f"{target}: table {t.schema}.{t.table} does not exist")


def check_extension(conn: psycopg.Connection) -> None:
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM pg_extension WHERE extname = %s", (EXTENSION,))
        row = cur.fetchone()
    conn.rollback()
    if row is None:
        raise Bm25Refused(
            f"the {EXTENSION} extension is not installed in this database (an operator "
            "creates it as superuser; it must be in shared_preload_libraries)"
        )


def index_state(conn: psycopg.Connection, target: str) -> str | None:
    """``'valid'``, ``'invalid'`` or None (no index of that name on the table)."""
    t = check_target(target)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT i.indisvalid FROM pg_index i "
            "JOIN pg_class ic ON ic.oid = i.indexrelid "
            "JOIN pg_namespace n ON n.oid = ic.relnamespace "
            "WHERE n.nspname = %s AND ic.relname = %s "
            "AND i.indrelid = to_regclass(%s)",
            (t.schema, t.index, f"{t.schema}.{t.table}"),
        )
        row = cur.fetchone()
    conn.rollback()
    if row is None:
        return None
    return "valid" if row[0] else "invalid"


def relation_size(conn: psycopg.Connection, target: str) -> int:
    t = check_target(target)
    with conn.cursor() as cur:
        cur.execute("SELECT pg_table_size(%s::regclass)", (f"{t.schema}.{t.table}",))
        (size,) = cur.fetchone()
    conn.rollback()
    return int(size)


def index_directory(conn: psycopg.Connection) -> str | None:
    """The directory of the tablespace a new index goes to (default_tablespace, else the
    database's), or None when the server does not show it to this role."""
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT CASE WHEN t.spcname IN ('pg_default', 'pg_global') "
                "            THEN current_setting('data_directory', true) "
                "            ELSE nullif(pg_tablespace_location(t.oid), '') END "
                "FROM pg_tablespace t "
                "WHERE t.oid = coalesce("
                "  (SELECT oid FROM pg_tablespace "
                "    WHERE spcname = nullif(current_setting('default_tablespace'), '')),"
                "  (SELECT dattablespace FROM pg_database WHERE datname = current_database()))"
            )
            row = cur.fetchone()
    except psycopg.errors.InsufficientPrivilege:
        # A role without pg_read_all_settings may not read data_directory
        # (missing_ok does not help): the caller then asks for --data-dir.
        conn.rollback()
        return None
    conn.rollback()
    return row[0] if row and row[0] else None


def free_bytes(directory: str) -> int:
    return shutil.disk_usage(directory).free


def check_free_space(target: str, *, rel_bytes: int, free_bytes: int, directory: str) -> None:
    need = FREE_SPACE_FACTOR * rel_bytes
    if free_bytes < need:
        raise Bm25SpaceError(
            f"{target}: {free_bytes} bytes free on {directory}, need at least {need} "
            f"({FREE_SPACE_FACTOR}x pg_table_size {rel_bytes}); not built"
        )


def active_statements(conn: psycopg.Connection) -> list[tuple[int, str, str]]:
    """Other non-idle client statements in this database: (pid, duration, query prefix).
    'idle in transaction' counts. A session the role may not see (state NULL) counts too."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT pid, coalesce((now() - query_start)::text, '?'),"
            " left(coalesce(query, ''), 80) FROM pg_stat_activity"
            " WHERE datname = current_database() AND pid <> pg_backend_pid()"
            " AND backend_type = 'client backend' AND state IS DISTINCT FROM 'idle'"
            " ORDER BY query_start NULLS LAST, pid"
        )
        rows = [(int(r[0]), str(r[1]), str(r[2])) for r in cur.fetchall()]
    conn.rollback()
    return rows


def check_quiet(conn: psycopg.Connection, target: str, *, force: bool, log) -> None:
    rows = active_statements(conn)
    if not rows:
        return
    listing = "; ".join(f"pid={p} duration={d} query={q!r}" for p, d, q in rows)
    if force:
        log(f"{target}: --force: building although {len(rows)} statement(s) run: {listing}")
        return
    raise Bm25Refused(
        f"{target}: {len(rows)} other statement(s) running in this database; the build "
        f"would wait for them or block them (use --force to build anyway): {listing}"
    )


def build(
    conn: psycopg.Connection,
    target: str,
    *,
    yes: bool,
    force: bool = False,
    concurrently: bool = True,
    free_bytes_of: Callable[[str], int] = free_bytes,
    directory: str | None = None,
    lock_timeout_s: int | None = None,
    work_mem: str | None = None,
    log: Callable[[str], None] = _log_stdout,
) -> dict:
    """Check, then (with ``yes``) build the target's BM25 index.

    Returns ``{"target", "built", "state"}``. A valid index already there: nothing to
    do. An INVALID one (a failed build): refused; the message names the DROP INDEX step."""
    t = check_target(target)
    validate_table(conn, target)
    check_extension(conn)
    state = index_state(conn, target)
    if state == "valid":
        log(f"{target}: {t.index} exists and is valid; nothing to do")
        return {"target": target, "built": False, "state": state}
    if state == "invalid":
        raise Bm25Refused(
            f"{target}: {t.index} is INVALID (a failed build). Drop it first: "
            f"DROP INDEX {'CONCURRENTLY ' if concurrently else ''}{t.schema}.{t.index}; "
            "then run the build again"
        )
    rel_bytes = relation_size(conn, target)
    where = directory or index_directory(conn)
    if not where:
        raise Bm25SpaceError(
            f"{target}: the server does not show its data directory to this role "
            "(needs pg_read_all_settings); pass --data-dir with the index disk's path"
        )
    free = free_bytes_of(where)
    check_free_space(target, rel_bytes=rel_bytes, free_bytes=free, directory=where)
    stmt = build_sql(target, concurrently=concurrently)
    log(f"{target}: rel_bytes={rel_bytes} free_bytes={free} on {where}")
    if not yes:
        log(f"{target}: plan only (add --yes to build): {stmt.as_string(None)}")
        return {"target": target, "built": False, "state": None}
    check_quiet(conn, target, force=force, log=log)
    if lock_timeout_s is None:
        lock_timeout_s = get_settings().fts_lock_timeout_s
    if work_mem is None:
        work_mem = get_settings().bm25_maintenance_work_mem
    started = time.monotonic()
    log(
        f"{target}: building {t.index} (lock_timeout={lock_timeout_s}s "
        f"maintenance_work_mem={work_mem} concurrently={concurrently})"
    )
    # CREATE INDEX CONCURRENTLY cannot run inside a transaction block.
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute(sql.SQL("SET lock_timeout = {}").format(sql.Literal(f"{lock_timeout_s}s")))
            cur.execute(sql.SQL("SET maintenance_work_mem = {}").format(sql.Literal(work_mem)))
            try:
                cur.execute(stmt)
            except BaseException:
                # The original error wins: a failing RESET must not mask it.
                try:
                    cur.execute("RESET lock_timeout")
                    cur.execute("RESET maintenance_work_mem")
                except psycopg.Error:
                    pass
                raise
            cur.execute("RESET lock_timeout")
            cur.execute("RESET maintenance_work_mem")
    finally:
        conn.autocommit = False
    state = index_state(conn, target)
    log(f"{target}: {t.index} state={state} seconds={time.monotonic() - started:.0f}")
    if state != "valid":
        raise Bm25Refused(f"{target}: {t.index} is {state} after the build")
    return {"target": target, "built": True, "state": state}


def status(conn: psycopg.Connection) -> list[dict]:
    """Per target: table exists, rel_bytes, index (valid / invalid / None), index_bytes.
    Read-only."""
    out: list[dict] = []
    for name, t in TARGETS.items():
        with conn.cursor() as cur:
            cur.execute(
                "SELECT to_regclass(%s) IS NOT NULL,"
                " pg_table_size(to_regclass(%s)), pg_relation_size(to_regclass(%s))",
                (f"{t.schema}.{t.table}", f"{t.schema}.{t.table}", f"{t.schema}.{t.index}"),
            )
            exists, rel_bytes, idx_bytes = cur.fetchone()
        conn.rollback()
        state = index_state(conn, name) if exists else None
        out.append(
            {
                "target": name,
                "index_name": f"{t.schema}.{t.index}",
                "exists": bool(exists),
                "rel_bytes": rel_bytes,
                "index": state,
                "index_bytes": idx_bytes if state else None,
            }
        )
    return out


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m episteme.data.db.bm25_index",
        description="BM25 index builds (pg_textsearch) for the passage search.",
    )
    sub = p.add_subparsers(dest="action", required=True)
    b = sub.add_parser("build", help="CREATE INDEX ... USING bm25 on one target")
    b.add_argument("--target", required=True, choices=sorted(TARGETS))
    b.add_argument("--yes", action="store_true", help="build; without it, check and plan only")
    b.add_argument(
        "--data-dir", help="the index disk's path for the free-space check (on the DB host)"
    )
    b.add_argument(
        "--force", action="store_true", help="build although other statements are running"
    )
    b.add_argument(
        "--no-concurrently",
        dest="concurrently",
        action="store_false",
        help="plain CREATE INDEX (blocks writes; use on a quiet database)",
    )
    sub.add_parser("status", help="read-only index state per target")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        settings = get_settings()
        dsn = db_connection.admin_dsn_from_settings()
    except (ProductionDatabaseGuardError, ConfigError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    try:
        with psycopg.connect(dsn, autocommit=False, **pool_kwargs(settings)) as conn:
            check_server_version(conn)
            if args.action == "status":
                for r in status(conn):
                    print(
                        f"{r['target']}\t{r['index_name']}\texists={r['exists']}\t"
                        f"rel_bytes={r['rel_bytes']}\tindex={r['index'] or 'none'}\t"
                        f"index_bytes={r['index_bytes']}"
                    )
                return 0
            r = build(
                conn,
                args.target,
                yes=args.yes,
                force=args.force,
                concurrently=args.concurrently,
                directory=args.data_dir,
                lock_timeout_s=settings.fts_lock_timeout_s,
                work_mem=settings.bm25_maintenance_work_mem,
            )
            print(f"build {args.target}: built={r['built']} state={r['state']}")
            return 0
    except (Bm25Refused, Bm25SpaceError, TextOverrideError, ConfigError, psycopg.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
