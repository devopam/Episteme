"""Ontology embed stage: MedCPT article-encoder vectors of the ontology terms.

Reads ``episteme.onto_term`` (filled by ``load_terms``) and writes ``episteme.onto_term_vec``.
Obsolete elements (``is_obsolete``) get no vectors.

Rows per element:

* one ``label`` row: the pair ``(label, definition or '')``;
* one row per synonym (``exact``, ``related``, ``broad``, ``narrow``): the pair ``(text, '')``.

The ``text`` column of ``onto_term_vec`` keeps the title string (the label or the synonym).
The definition is encoder input only.

``ontology_texts`` is the single builder of these texts. ``embed`` encodes exactly what it
returns. Each system has its own release. Restart rule: an element whose rows already exist for
the same ``release`` and ``model_revision`` is skipped. Rows of the system with another release
or revision are deleted first. Each batch of elements is one transaction, so a kill leaves whole
elements only. The restart does not use an ``input_key`` checkpoint: the input is a database
table, and the rows already in ``onto_term_vec`` are the checkpoint.

Audit (GxP): the stale delete and each batch write one ``episteme._audit`` row in the same
transaction as their change (``new_value.step`` = ``delete_stale`` or ``batch``), so a run that
stops midway leaves a record of every committed change. A summary row (``step`` = ``summary``)
closes each system that finished. All rows have the object ``ontology embed``.

The batch size is the setting ``onto_embed_batch`` (``EPISTEME_ONTO_EMBED_BATCH``, default
``config.DEFAULT_ONTO_EMBED_BATCH``); the CLI ``--batch`` overrides it.
"""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime
from itertools import groupby
from typing import Any

from episteme import audit_trail
from episteme.config import get_settings
from episteme.data.ontologies.load_terms import SYSTEMS

AUDIT_OBJECT = "ontology embed"

_COLUMNS = "element_id, system, text_kind, text, embedding, model, model_revision, release"


def _release(conn: Any, system: str) -> str | None:
    """The one release of ``system`` in ``onto_term``, or ``None`` when it has no rows."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT DISTINCT release FROM episteme.onto_term WHERE system = %s ORDER BY 1",
            (system,),
        )
        rels = [r[0] for r in cur.fetchall()]
    if not rels:
        return None
    if len(rels) != 1:
        raise RuntimeError(
            f"episteme.onto_term must hold exactly one release of {system}, found {rels}; "
            "run the ontology load first"
        )
    return rels[0]


def ontology_texts(conn: Any, system: str) -> list[tuple[str, str, str, str]]:
    """All texts of one system as ``(element_id, text_kind, title, text)``.

    ``(title, text)`` is the pair given to ``encode_articles``. Order: element_id, then the
    label row, then the synonym rows by kind and text. Obsolete elements are not listed.
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT element_id, text_kind, text, label, definition "
            "FROM episteme.onto_term WHERE system = %s AND NOT is_obsolete "
            "ORDER BY element_id, (text_kind <> 'label'), text_kind, text",
            (system,),
        )
        rows = cur.fetchall()
    out: list[tuple[str, str, str, str]] = []
    for element_id, kind, text, label, definition in rows:
        if kind == "label":
            out.append((element_id, kind, label, definition or ""))
        else:
            out.append((element_id, kind, text, ""))
    return out


def _vec_text(vec: Any) -> str:
    return "[" + ",".join(f"{float(x):.8g}" for x in vec) + "]"


def _embed_system(
    conn: Any,
    encoder: Any,
    system: str,
    release: str,
    *,
    limit: int | None,
    batch: int,
    run_id: str | None,
) -> dict[str, Any]:
    model, revision = encoder.model_id, encoder.revision
    basis = {"system": system, "release": release, "model": model, "model_revision": revision}

    def audit(step: str, rows: int, **extra: Any) -> None:
        audit_trail.record(
            "graph_commit",
            conn=conn,
            object=AUDIT_OBJECT,
            rows_affected=rows,
            new_value={"step": step, **basis, **extra},
            run_id=run_id,
        )

    # deferred_mirror: a JSONL mirror line is written only after its row commits.
    with audit_trail.deferred_mirror(conn):
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM episteme.onto_term_vec WHERE system = %s "
                "AND (release IS DISTINCT FROM %s OR model_revision IS DISTINCT FROM %s)",
                (system, release, revision),
            )
            deleted_stale = cur.rowcount
            cur.execute(
                "SELECT DISTINCT element_id FROM episteme.onto_term_vec WHERE system = %s",
                (system,),
            )
            done = {r[0] for r in cur.fetchall()}
        # The delete and its audit row commit together.
        audit("delete_stale", deleted_stale, deleted_stale=deleted_stale)
        audit_trail.commit(conn)

    rows = ontology_texts(conn, system)
    groups = [(eid, list(g)) for eid, g in groupby(rows, key=lambda r: r[0])]
    skipped_done = sum(1 for eid, _ in groups if eid in done)
    todo = [g for g in groups if g[0] not in done]
    if limit is not None:
        todo = todo[: max(limit, 0)]

    embedded = 0
    texts = 0
    with audit_trail.deferred_mirror(conn):
        for start in range(0, len(todo), batch):
            chunk = todo[start : start + batch]
            flat = [r for _, grp in chunk for r in grp]
            vecs = encoder.encode_articles([(r[2], r[3]) for r in flat])
            if len(vecs) != len(flat):
                raise RuntimeError(f"encoder returned {len(vecs)} vectors for {len(flat)} texts")
            with conn.cursor() as cur:
                with cur.copy(f"COPY episteme.onto_term_vec ({_COLUMNS}) FROM STDIN") as cp:
                    for (eid, kind, title, _text), vec in zip(flat, vecs, strict=True):
                        cp.write_row(
                            (eid, system, kind, title, _vec_text(vec), model, revision, release)
                        )
            # The batch rows and their audit row commit together.
            audit(
                "batch",
                len(flat),
                elements=len(chunk),
                first_element=chunk[0][0],
                last_element=chunk[-1][0],
            )
            audit_trail.commit(conn)
            embedded += len(chunk)
            texts += len(flat)

        audit(
            "summary",
            embedded,
            embedded=embedded,
            texts=texts,
            skipped_done=skipped_done,
            deleted_stale=deleted_stale,
        )
        audit_trail.commit(conn)
    return {
        "release": release,
        "deleted_stale": deleted_stale,
        "embedded": embedded,
        "texts": texts,
        "skipped_done": skipped_done,
    }


def embed(
    conn: Any,
    encoder: Any,
    *,
    system: str | None = None,
    limit: int | None = None,
    batch: int | None = None,
    run_id: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Embed the ontology terms. Returns one result dict per system.

    Each result has ``release``, ``deleted_stale``, ``embedded``, ``texts`` and
    ``skipped_done``. ``embedded`` and ``skipped_done`` count elements. ``system`` limits the
    run to one system; ``None`` runs all four in turn (a system without rows is skipped).
    ``limit`` caps the elements embedded per system. ``batch`` is the number of elements per
    transaction; None reads the setting ``onto_embed_batch``.
    """
    if batch is None:
        batch = get_settings().onto_embed_batch
    if batch < 1:
        raise ValueError("batch must be at least 1")
    if system is not None and system not in SYSTEMS:
        raise ValueError(f"unknown system {system!r}; expected one of {list(SYSTEMS)}")
    results: dict[str, dict[str, Any]] = {}
    for name in [system] if system else SYSTEMS:
        release = _release(conn, name)
        if release is None:
            if system:
                raise RuntimeError(f"episteme.onto_term has no rows for {name}; load it first")
            continue
        results[name] = _embed_system(
            conn, encoder, name, release, limit=limit, batch=batch, run_id=run_id
        )
    return results


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="embed_terms", description=__doc__.splitlines()[0])
    p.add_argument(
        "--system", choices=SYSTEMS, default=None, help="embed one system (default: all four)"
    )
    p.add_argument("--limit", type=int, default=None, help="embed at most N elements per system")
    p.add_argument(
        "--batch",
        type=int,
        default=None,
        help="elements per transaction (default: setting EPISTEME_ONTO_EMBED_BATCH)",
    )
    args = p.parse_args(argv)
    if args.limit is not None and args.limit < 1:
        p.error("--limit must be at least 1")
    if args.batch is not None and args.batch < 1:
        p.error("--batch must be at least 1")

    from episteme.data.db.connection import connection
    from episteme.reference.medcpt import MedCPTEncoder

    run_id = get_settings().run_id or (
        f"ontology-embed-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}"
    )
    encoder = MedCPTEncoder.article()
    try:
        with connection() as conn:
            results = embed(
                conn,
                encoder,
                system=args.system,
                limit=args.limit,
                batch=args.batch,
                run_id=run_id,
            )
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    for name, res in results.items():
        print(
            f"done: system={name} release={res['release']} embedded={res['embedded']} "
            f"texts={res['texts']} skipped_done={res['skipped_done']} "
            f"deleted_stale={res['deleted_stale']}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
