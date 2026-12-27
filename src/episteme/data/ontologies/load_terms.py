"""Load ontology term rows into ``episteme.onto_term`` (round 2, Part A).

Systems and source files under the raw root:

* ``mondo``: ``ontologies/mondo/mondo.obo``
* ``hpo``: ``ontologies/hpo/hp.obo``
* ``go``: ``ontologies/go/go.obo``
* ``reactome``: ``reactome/ReactomePathways.txt`` (and ``pathway2summation.txt``)

Each system loads in one transaction: delete the rows of the system, ``COPY`` the new
rows, write one ``episteme._audit`` row (object ``ontology terms <system>``), commit. A
failure rolls back the whole system, so the table never holds a half-loaded system.

Restart rule: a success marker is kept for each ``(system, input_key, release)``. The
marker also holds the target database and the size and modification time of the source
files. The load is skipped when the marker matches the same files, release and database and the
table holds the marker's row count for that system and release.
``--force`` loads again. A ``--sample`` load writes no marker, so it never hides a full load.

``text_norm`` is ``episteme.reference.term_norm.term_norm`` of the text. ``source_file`` is
``input_key`` of the main source file.
"""

from __future__ import annotations

import argparse
import itertools
import json
import sys
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from episteme import audit_trail
from episteme.data import checkpoint_markers
from episteme.data.ontologies.terms import TermRow, iter_obo_terms, obo_release
from episteme.data.reactome.terms import (
    PATHWAYS_FILE,
    SUMMATION_FILE,
    iter_reactome_terms,
    reactome_release,
)
from episteme.reference.term_norm import term_norm

SOURCE = "ontology_terms"
AUDIT_OBJECT_PREFIX = "ontology terms"
OBO_FILES = {
    "mondo": Path("ontologies") / "mondo" / "mondo.obo",
    "hpo": Path("ontologies") / "hpo" / "hp.obo",
    "go": Path("ontologies") / "go" / "go.obo",
}
SYSTEMS = (*OBO_FILES, "reactome")

_COLUMNS = (
    "element_id, system, label, text, text_norm, text_kind, definition, "
    "is_obsolete, replaced_by, release, source_file"
)


def marker_key(system: str, path: Path, raw_root: Path, release: str) -> str:
    """Marker name for one ``(system, input_key, release)``.

    The input key and the release are percent-encoded, so no two different triples give the
    same name and the name is safe as a file name (a release can hold ``/``).
    """
    key = checkpoint_markers.input_key(path, raw_root)
    return f"{system}__{quote(key, safe='')}__{quote(release, safe='')}"


def _source(raw_root: Path, system: str) -> tuple[Path, list[Path]]:
    """Return the main source file and every file the rows depend on."""
    if system == "reactome":
        base = raw_root / "reactome"
        files = [base / PATHWAYS_FILE, base / SUMMATION_FILE]
        main = files[0]
    elif system in OBO_FILES:
        main = raw_root / OBO_FILES[system]
        files = [main]
    else:
        raise ValueError(f"unknown system {system!r}; expected one of {list(SYSTEMS)}")
    if not main.is_file():
        raise FileNotFoundError(f"source file for {system} not found: {main}")
    return main, files


def _fingerprint(files: list[Path]) -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {}
    for f in files:
        if f.is_file():
            st = f.stat()
            out[f.name] = {"size": st.st_size, "mtime_ns": st.st_mtime_ns}
    return out


def _db_identity(conn: Any) -> str:
    """Name, server address and port of the connected database (no credentials)."""
    with conn.cursor() as cur:
        cur.execute("SELECT current_database(), inet_server_addr()::text, inet_server_port()")
        row = cur.fetchone()
    return "|".join(str(v) for v in row) if row else "unknown"


def _marker_matches(
    conn: Any, marker: Path, fingerprint: dict[str, Any], database: str, system: str, release: str
) -> bool:
    """True when the marker fits the files and database AND the table still holds the
    marker's rows. A later sample load or a wiped table leaves the marker behind, so the
    table is checked too."""
    if not marker.is_file():
        return False
    try:
        stats = json.loads(marker.read_text(encoding="utf-8")).get("stats", {})
    except (OSError, ValueError):
        return False
    if stats.get("files") != fingerprint or stats.get("database") != database:
        return False
    with conn.cursor() as cur:
        cur.execute(
            "SELECT count(*) FROM episteme.onto_term WHERE system = %s AND release = %s",
            (system, release),
        )
        row = cur.fetchone()
    return bool(row) and row[0] == stats.get("rows")


def _iter_rows(raw_root: Path, system: str, main: Path) -> Iterable[TermRow]:
    if system == "reactome":
        return iter_reactome_terms(main.parent)
    return iter_obo_terms(main, system)


def _release(raw_root: Path, system: str, main: Path) -> str:
    return reactome_release(main.parent) if system == "reactome" else obo_release(main)


def load_system(
    conn: Any,
    raw_root: Path,
    system: str,
    *,
    sample: int | None = None,
    force: bool = False,
    processed_root: Path | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    """Load the term rows of one system. Returns ``system``, ``release``, ``rows``, ``skipped``.

    ``skipped`` is true when a marker shows that the same files and release are loaded in
    this database and the table still holds the marker's rows; then ``rows`` is 0.
    ``sample`` loads only the first N rows and writes no marker.
    Markers are kept under ``processed_root`` (default: the configured processed root).
    ``force`` ignores the marker.
    """
    raw_root = Path(raw_root)
    if sample is not None and sample < 1:
        raise ValueError("sample must be at least 1")
    main, files = _source(raw_root, system)
    release = _release(raw_root, system, main)
    source_file = checkpoint_markers.input_key(main, raw_root)

    if processed_root is None:
        from episteme.config import get_settings

        processed_root = get_settings().processed_root
    marker = checkpoint_markers.load_success_marker_path(
        Path(processed_root), SOURCE, marker_key(system, main, raw_root, release)
    )
    fingerprint = _fingerprint(files)
    database = _db_identity(conn)
    if (
        sample is None
        and not force
        and _marker_matches(conn, marker, fingerprint, database, system, release)
    ):
        return {"system": system, "release": release, "rows": 0, "skipped": True}

    rows = _iter_rows(raw_root, system, main)
    if sample is not None:
        rows = itertools.islice(rows, sample)

    with audit_trail.deferred_mirror(conn):
        with conn.cursor() as cur:
            cur.execute("DELETE FROM episteme.onto_term WHERE system = %s", (system,))
            deleted = cur.rowcount
            n = 0
            with cur.copy(f"COPY episteme.onto_term ({_COLUMNS}) FROM STDIN") as cp:
                for r in rows:
                    cp.write_row(
                        (
                            r.element_id,
                            r.system,
                            r.label,
                            r.text,
                            term_norm(r.text),
                            r.text_kind,
                            r.definition,
                            r.is_obsolete,
                            r.replaced_by,
                            r.release,
                            source_file,
                        )
                    )
                    n += 1
        # The delete, the rows and the audit row commit together.
        audit_trail.record(
            "load_replace",
            conn=conn,
            object=f"{AUDIT_OBJECT_PREFIX} {system}",
            rows_affected=n,
            old_value={"deleted": deleted},
            new_value={
                "system": system,
                "release": release,
                "source_file": source_file,
                "rows": n,
                "sample": sample,
            },
            run_id=run_id,
        )
        audit_trail.commit(conn)

    if sample is None:
        checkpoint_markers.write_marker(
            marker,
            {
                "source": SOURCE,
                "system": system,
                "completed_at": datetime.now(UTC).isoformat(),
                "stats": {
                    "files": fingerprint,
                    "database": database,
                    "release": release,
                    "rows": n,
                },
            },
        )
    return {"system": system, "release": release, "rows": n, "skipped": False}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="load_terms", description=__doc__.splitlines()[0])
    p.add_argument("--raw-root", type=Path, required=True, help="raw data root (01_raw)")
    p.add_argument(
        "--system", choices=SYSTEMS, default=None, help="load one system (default: all four)"
    )
    p.add_argument("--sample", type=int, default=None, help="load only the first N rows (trial)")
    p.add_argument("--force", action="store_true", help="load again even if a marker exists")
    args = p.parse_args(argv)
    if args.sample is not None and args.sample < 1:
        p.error("--sample must be at least 1")

    from episteme.config import get_settings
    from episteme.data.db.connection import connection

    settings = get_settings()
    run_id = settings.run_id or f"onto-terms-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}"
    systems = [args.system] if args.system else list(SYSTEMS)
    try:
        with connection() as conn:
            for system in systems:
                res = load_system(
                    conn,
                    args.raw_root,
                    system,
                    sample=args.sample,
                    force=args.force,
                    processed_root=settings.processed_root,
                    run_id=run_id,
                )
                print(
                    f"{res['system']}: release={res['release']} rows={res['rows']} "
                    f"skipped={res['skipped']}"
                )
    except (FileNotFoundError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
