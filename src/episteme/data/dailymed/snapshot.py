#!/usr/bin/env python3
"""The ``dailymed snapshot`` stage: one fingerprint per DailyMed label section, per release.

    python -m episteme.data.dailymed.snapshot [--release-id YYYY-MM-DD] [--force --reason R]

Reads the loaded DailyMed labels (``episteme.articles`` with ``source = 'dailymed'``, their
``article_body.body_text`` and their ``label_section`` rows) and writes one partition of
``episteme.label_section_release`` (migration 0020) for the release, one partition of
``episteme.label_release`` (one row per label: version, effective date and the UNIIs of its
``label_substance`` rows), the ``reg_release`` row (``dataset = 'dailymed_sections'``) and a
``load_commit`` audit row, in one transaction. The EU labels in ``label_section`` and
``label_substance`` (``ema_epar``) are never read.

**Labels.** ``label_release`` keeps, per release, which labels exist and which substances
they name, so ``label_changes`` still finds a label that a later load dropped (the load
deletes its ``label_substance`` rows). Every loaded DailyMed article gets a row (also one
with no section); ``uniis`` is its distinct non-empty ``label_substance.unii`` values, sorted
(``[]`` for none). Count checks: the rows equal the DailyMed articles, and the UNIIs written
equal the distinct (article, UNII) links of ``label_substance``.

**Fingerprint.** For each section: its own text is its span of ``body_text`` minus the
spans of the sections strictly inside it (``own_spans``). Offsets are 0-based and
end-exclusive (``spl.parse_spl``: ``body_text[start:end]``; SQL
``substr(body_text, start + 1, end - start)``). Two sections with the same span are not
inside each other: both hash the whole span. The pieces are joined with one space and
then normalised, so a child in the middle of its parent leaves one space between the
parent's text before and after it (also a zero-length child: it splits the parent's text
at its offset, which adds one space there). The text is normalised (``normalise``:
whitespace runs made one space, trimmed; case and punctuation kept). When the text starts
with the section's own heading, the heading's leading number (``5.3``) is left out, so a
renumbered section keeps its hash. ``safety_loinc`` is the code of the nearest section
that holds it (itself included) whose code is in ``LABEL_SAFETY_LOINC`` (NULL for none):
a W&P subsection coded 42229-5 is a safety section. ``text_hash`` is
the sha256 (hex) of that text in UTF-8, ``n_chars`` its length.
The change rule: ``CHANGE_RULE``.

**Identity.** ``(set_id, loinc_code, title_norm, occurrence)``: ``title_norm`` is the
normalised title without its leading numbering (``5.3``), in lower case (``''`` for no
title; ``title`` is then ``''`` too);
``occurrence`` counts 1, 2, ... the sections of the label with the same code and
``title_norm`` in document order. Document order is ``(start_offset, end_offset``
descending, ``loinc_code, title)``: ``label_section`` keeps no order for DailyMed.

**Release id.** ``--release-id`` or, by default, ``release_id_of`` of the zips the extract
reads (``extract_dailymed.discover_outer_zips``): the newest input date, where a monthly
update ``dm_spl_monthly_update_<mon><yyyy>.zip`` dates to the last day of its month, a daily
update ``dm_spl_daily_update_<mmddyyyy>.zip`` to its own date, and a full release part
``dm_spl_release_*`` to the date (UTC) of its file modification time (the download date: the
file name holds none). A zip whose name gives no date (a weekly update) refuses the run:
give ``--release-id``.

**Refusals** (exit 1, the cause printed): a release id older than the newest kept one
that is not kept itself (never overridden); the re-run of a kept release that a newer
kept release follows (answers may cite it: ``--force --reason`` overrides it, with a
``force_override`` audit row; the newer release stays the latest); an incomplete last
DailyMed extract or load (``check_complete``: ``--force --reason`` overrides it, with a
``force_override`` audit row in the same transaction); a page or count mismatch inside
the transaction (rolled back).

**Partitions and locks.** A new release partition is created as a standalone table
(``new_partition_sql``: the parent's columns and a ``CHECK`` on the release id), filled,
and attached at the end of the transaction (``attach_partition_sql``). ATTACH PARTITION
takes SHARE UPDATE EXCLUSIVE on the parent (reads and writes of the parent go on) and
builds the partition's indexes; the CHECK lets it skip the validation scan.
``CREATE TABLE ... PARTITION OF`` would hold ACCESS EXCLUSIVE on the parent for the
whole fill, blocking every ``label_changes`` call. The re-run of an existing partition
keeps TRUNCATE + fill: that partition (only) is locked until the commit.

**Memory.** Labels are read in pages of ``Settings.dailymed_snapshot_batch_labels``
(``EPISTEME_DAILYMED_SNAPSHOT_BATCH_LABELS``) by ``articles.id`` (keyset), one COPY per
page. The transaction is REPEATABLE READ, so every page reads one state of the tables.
"""

from __future__ import annotations

import argparse
import calendar
import hashlib
import json
import re
import sys
from collections import Counter
from collections.abc import Iterable, Iterator
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from episteme import audit_trail
from episteme.config import DAILYMED_DISCARDED_SET_IDS, LABEL_SAFETY_LOINC, get_settings
from episteme.data.checkpoint_markers import (
    failed_marker_path,
    load_success_marker_path,
    ops_root,
)
from episteme.ops.stop import stage_guard

SOURCE = "dailymed"
STAGE = "snapshot"
DATASET = "dailymed_sections"
PARENT_TABLE = "label_section_release"
LABEL_TABLE = "label_release"
LABEL_COLUMNS = ("release_id", "set_id", "spl_version", "effective_date", "uniis")
CHANGE_RULE = (
    "changed = different sha256 of the whitespace-normalised section text, "
    "its own heading number left out"
)
FAILED_INPUTS_FILE = "failed_inputs.json"
COLUMNS = (
    "release_id",
    "set_id",
    "spl_version",
    "effective_date",
    "loinc_code",
    "title",
    "title_norm",
    "occurrence",
    "text_hash",
    "n_chars",
    "safety_loinc",
)
ID_PREFIX = "dailymed:"
# At most this many causes are printed per kind of check.
_CAUSES_LISTED = 20

_WS_RE = re.compile(r"\s+")
# Leading section numbering of a title ("5.3 ", "12. "): not part of the section identity.
_NUMBERING_RE = re.compile(r"^\d+(\.\d+)*\.?\s*")
# The characters trimmed from a UNII, in Python (label_row) and in SQL (the count check,
# btrim(s.unii, UNII_TRIM)): the same set on both sides.
UNII_TRIM = " \t\r\n"
_RELEASE_ID_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MONTHLY_RE = re.compile(r"^dm_spl_monthly_update_([a-z]{3})(\d{4})\.zip$", re.IGNORECASE)
_DAILY_RE = re.compile(r"^dm_spl_daily_update_(\d{2})(\d{2})(\d{4})\.zip$", re.IGNORECASE)
_RELEASE_RE = re.compile(r"^dm_spl_release_.+\.zip$", re.IGNORECASE)
_MONTHS = {m.lower(): i for i, m in enumerate(calendar.month_abbr) if m}
# Bucket and part markers of the extract (``dailymed_bXX``, ``dailymed_bXX__partNNNNN``);
# every other failed marker is a label (its ``label_key``).
_BUCKET_MARKER_RE = re.compile(r"^dailymed_b[0-9a-f]{2}(__part\d+)?\.json$")


class SnapshotRefused(RuntimeError):
    """The snapshot is refused; nothing was written."""


# ---------------------------------------------------------------------------
# Pure functions
# ---------------------------------------------------------------------------
def normalise(text: str | None) -> str:
    """Whitespace runs made one space, leading and trailing space removed. Case and
    punctuation are kept."""
    return _WS_RE.sub(" ", text or "").strip()


def own_spans(sections: list[tuple[int, int]]) -> list[list[tuple[int, int]]]:
    """For each ``(start, end)`` span: the span minus the spans strictly inside it (a
    span inside another, not equal to it), as sorted ``(start, end)`` pieces. Spans
    that overlap without one holding the other do not cut each other."""
    n = len(sections)
    order = sorted(range(n), key=lambda k: (sections[k][0], -sections[k][1]))
    out: list[list[tuple[int, int]]] = [[] for _ in range(n)]
    for pos, k in enumerate(order):
        s, e = sections[k]
        pieces: list[tuple[int, int]] = []
        cur = s
        for k2 in order[pos + 1 :]:
            cs, ce = sections[k2]
            if cs >= e:
                break
            if ce > e or (cs, ce) == (s, e):
                continue
            if cs > cur:
                pieces.append((cur, cs))
            cur = max(cur, ce)
        if cur < e:
            pieces.append((cur, e))
        out[k] = pieces
    return out


def title_norm(title: str | None) -> str:
    """The title of a section as its identity: normalised, the leading numbering
    (``5.3``, ``12.``) removed, lower case (``''`` for no title). A new subsection that
    renumbers the ones after it then changes no identity."""
    return _NUMBERING_RE.sub("", normalise(title)).lower()


def _doc_order(sec: dict[str, Any]) -> tuple[int, int, str, str]:
    return (
        int(sec["start_offset"]),
        -int(sec["end_offset"]),
        str(sec["loinc_code"]),
        sec.get("title") or "",
    )


def fingerprint(body_text: str, sections: list[dict]) -> list[dict]:
    """The fingerprint rows of one label, in document order. ``sections``: dicts with
    ``loinc_code``, ``title`` (may be None), ``start_offset``, ``end_offset`` (0-based,
    end-exclusive offsets into ``body_text``). Rows: ``loinc_code``, ``title``,
    ``title_norm``, ``occurrence``, ``text_hash``, ``n_chars``, ``safety_loinc``.

    ``safety_loinc``: the code of the nearest section that holds this one (itself
    included) whose code is in ``LABEL_SAFETY_LOINC``, else None. A W&P or adverse
    reactions subsection coded 42229-5 is then a safety section too."""
    ordered = sorted(sections, key=_doc_order)
    bounds = [(int(s["start_offset"]), int(s["end_offset"])) for s in ordered]
    spans = own_spans(bounds)
    safety = [
        (i, s, e)
        for i, (s, e) in enumerate(bounds)
        if str(ordered[i]["loinc_code"]) in LABEL_SAFETY_LOINC
    ]
    seen: Counter[tuple[str, str]] = Counter()
    rows: list[dict] = []
    for idx, (sec, pieces) in enumerate(zip(ordered, spans, strict=True)):
        text = normalise(" ".join(body_text[a:b] for a, b in pieces))
        title = sec.get("title") or ""
        tnorm = title_norm(title)
        # The heading's own number is not hashed either: a renumbered section is unchanged.
        heading = normalise(title)
        number = _NUMBERING_RE.match(heading)
        if number and number.end() and text.startswith(heading):
            text = text[number.end() :]
        # Nearest holder: the smallest span; itself first, then document order.
        s0, e0 = bounds[idx]
        holders = [(e - s, i != idx, i) for i, s, e in safety if s <= s0 and e0 <= e]
        safety_loinc = str(ordered[min(holders)[2]]["loinc_code"]) if holders else None
        key = (str(sec["loinc_code"]), tnorm)
        seen[key] += 1
        rows.append(
            {
                "loinc_code": key[0],
                "title": title,
                "title_norm": tnorm,
                "occurrence": seen[key],
                "text_hash": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                "n_chars": len(text),
                "safety_loinc": safety_loinc,
            }
        )
    return rows


def _date_of(path: Path) -> date:
    name = path.name
    m = _MONTHLY_RE.match(name)
    if m:
        month = _MONTHS.get(m.group(1).lower())
        if month is None:
            raise ValueError(f"{name}: unknown month {m.group(1)!r}")
        year = int(m.group(2))
        return date(year, month, calendar.monthrange(year, month)[1])
    m = _DAILY_RE.match(name)
    if m:
        try:
            return date(int(m.group(3)), int(m.group(1)), int(m.group(2)))
        except ValueError as e:
            raise ValueError(f"{name}: not a date ({e})") from None
    if _RELEASE_RE.match(name):
        return datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).date()
    raise ValueError(f"{name}: the release date cannot be read from the name; use --release-id")


def release_id_of(paths: list[Path]) -> str:
    """``YYYY-MM-DD`` of the newest input (see the module docstring for the rules).
    ``ValueError`` for no input or for a zip that cannot be dated."""
    if not paths:
        raise ValueError("no DailyMed zip to date the release; use --release-id")
    return max(_date_of(Path(p)) for p in paths).isoformat()


def check_release_id(release_id: str) -> str:
    """``release_id`` when it is a real ``YYYY-MM-DD`` date; ``ValueError`` otherwise."""
    if not isinstance(release_id, str) or not _RELEASE_ID_RE.match(release_id):
        raise ValueError(f"release id must be YYYY-MM-DD: {release_id!r}")
    date.fromisoformat(release_id)
    return release_id


def partition_name(release_id: str) -> str:
    return f"{PARENT_TABLE}_{check_release_id(release_id).replace('-', '')}"


def label_partition_name(release_id: str) -> str:
    return f"{LABEL_TABLE}_{check_release_id(release_id).replace('-', '')}"


def _part_name(parent: str, release_id: str) -> str:
    return f"{parent}_{check_release_id(release_id).replace('-', '')}"


def new_partition_sql(parent: str, release_id: str) -> list[Any]:
    """The statements that create the partition of ``parent`` for ``release_id`` as a
    standalone table (not yet attached): the parent's columns, NOT NULLs and defaults,
    and a CHECK on the release id that lets ATTACH PARTITION skip its validation scan."""
    from psycopg import sql

    part = _part_name(parent, release_id)
    ident = sql.Identifier("episteme", part)
    return [
        sql.SQL("CREATE TABLE {} (LIKE {} INCLUDING DEFAULTS)").format(
            ident, sql.Identifier("episteme", parent)
        ),
        sql.SQL(
            "ALTER TABLE {} ADD CONSTRAINT {} CHECK (release_id IS NOT NULL AND release_id = {})"
        ).format(ident, sql.Identifier(f"{part}_release_id"), sql.Literal(release_id)),
    ]


def attach_partition_sql(parent: str, release_id: str) -> Any:
    """ATTACH PARTITION of the filled standalone table (it builds the indexes of the
    parent's partitioned indexes on it)."""
    from psycopg import sql

    return sql.SQL("ALTER TABLE {} ATTACH PARTITION {} FOR VALUES IN ({})").format(
        sql.Identifier("episteme", parent),
        sql.Identifier("episteme", _part_name(parent, release_id)),
        sql.Literal(release_id),
    )


def _label_head(article_id: str, version: Any, effective_date: Any) -> tuple[str, int, date | None]:
    """``(set_id, spl_version, effective_date)`` of one loaded label; ``SnapshotRefused``
    names the label when its id, version or effective date cannot be used."""
    if not article_id.startswith(ID_PREFIX):
        raise SnapshotRefused(f"{article_id}: not a DailyMed article id")
    try:
        spl_version = int(str(version).strip())
    except (TypeError, ValueError):
        raise SnapshotRefused(
            f"{article_id}: book_meta has no usable version ({version!r})"
        ) from None
    eff: date | None = None
    if effective_date not in (None, ""):
        try:
            eff = date.fromisoformat(str(effective_date))
        except ValueError:
            raise SnapshotRefused(
                f"{article_id}: book_meta effective_date is not YYYY-MM-DD ({effective_date!r})"
            ) from None
    return article_id[len(ID_PREFIX) :], spl_version, eff


def label_row(
    release_id: str, article_id: str, version: Any, effective_date: Any, uniis: Iterable[Any]
) -> tuple:
    """The ``label_release`` row (``LABEL_COLUMNS`` order) of one loaded label: the distinct
    non-empty UNIIs, sorted (``[]`` for none)."""
    set_id, spl_version, eff = _label_head(article_id, version, effective_date)
    trimmed = (str(u).strip(UNII_TRIM) for u in uniis if u is not None)
    clean = sorted({u for u in trimmed if u})
    return (release_id, set_id, spl_version, eff, clean)


def label_rows(
    release_id: str,
    article_id: str,
    version: Any,
    effective_date: Any,
    body_text: str | None,
    sections: list[dict],
) -> list[tuple]:
    """The COPY rows (``COLUMNS`` order) of one loaded label. ``SnapshotRefused`` names
    the label when its id, version, effective date or text cannot be used (the run exits
    1 with the cause; the transaction is rolled back)."""
    set_id, spl_version, eff = _label_head(article_id, version, effective_date)
    if not sections:
        return []
    if body_text is None:
        raise SnapshotRefused(f"{article_id}: has label sections but no stored body text")
    return [
        (
            release_id,
            set_id,
            spl_version,
            eff,
            r["loinc_code"],
            r["title"],
            r["title_norm"],
            r["occurrence"],
            r["text_hash"],
            r["n_chars"],
            r["safety_loinc"],
        )
        for r in fingerprint(body_text, sections)
    ]


# ---------------------------------------------------------------------------
# Completeness of the last DailyMed extract and load (files only)
# ---------------------------------------------------------------------------
def _accepted_messages(discarded: Iterable[str]) -> frozenset[str]:
    return frozenset(f"setId is missing or not a UUID: {v!r}" for v in discarded)


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _newest_run(ops: Path) -> dict[str, Any] | None:
    runs = sorted((ops / "runs").glob("run_*.json")) if (ops / "runs").is_dir() else []
    best: dict[str, Any] | None = None
    for p in runs:
        d = _read_json(p)
        if not isinstance(d, dict):
            continue
        if best is None or str(d.get("started_or_recorded_at") or "") > str(
            best.get("started_or_recorded_at") or ""
        ):
            best = d
    return best


def _listed(kind: str, names: list[str]) -> list[str]:
    head = names[:_CAUSES_LISTED]
    more = f" (and {len(names) - len(head)} more)" if len(names) > len(head) else ""
    return [f"{kind}: {', '.join(head)}{more}"] if names else []


def check_complete(
    processed_dir: Path,
    raw_paths: list[Path] | None = None,
    *,
    discarded: Iterable[str] = DAILYMED_DISCARDED_SET_IDS,
) -> list[str]:
    """The causes that make the last DailyMed extract and load incomplete; ``[]`` when it
    is complete. Read from ``<processed>/_ops/dailymed`` and ``<processed>/staging``:

    - ``failed_inputs.json`` (the extract) is missing, or counts more failed inputs than
      the accepted label markers (the discarded setIds), or names one that is not accepted;
    - a failed marker of a bucket or part, or of a label that is not accepted;
    - the newest extract run record has failed or held buckets (or there is none);
    - a staging shard has no ``load_success`` marker (the load did not finish), or there
      is no shard;
    - parts wait in the retire pending files (the retire after the load did not run);
    - with ``raw_paths``: a zip modified after the newest extract run (not extracted yet).
    """
    from episteme.data import parts_retire

    processed_dir = Path(processed_dir)
    ops = ops_root(processed_dir, SOURCE)
    accepted = _accepted_messages(discarded)
    causes: list[str] = []

    # Failed markers: buckets and parts always count; labels unless accepted.
    fail_dir = failed_marker_path(processed_dir, SOURCE, "x").parent
    bucket_marks: list[str] = []
    label_bad: list[str] = []
    label_ok = 0
    if fail_dir.is_dir():
        for p in sorted(fail_dir.glob("*.json")):
            if _BUCKET_MARKER_RE.match(p.name):
                bucket_marks.append(p.stem)
                continue
            d = _read_json(p)
            if isinstance(d, dict) and str(d.get("message") or "") in accepted:
                label_ok += 1
            else:
                label_bad.append(p.stem)
    causes += _listed("failed bucket or part markers of the extract", bucket_marks)
    causes += _listed("failed label markers of the extract (not accepted)", label_bad)

    fi = _read_json(ops / FAILED_INPUTS_FILE)
    if not isinstance(fi, dict):
        causes.append(f"no DailyMed extract record ({ops / FAILED_INPUTS_FILE} missing or bad)")
    else:
        n_failed = int(fi.get("failed_inputs") or 0)
        if n_failed > label_ok:
            causes.append(
                f"the last extract has {n_failed} failed inputs; {label_ok} are accepted "
                "(discarded setIds)"
            )
        files = fi.get("failed_files")
        if isinstance(files, list):
            bad = [
                str(f.get("file"))
                for f in files
                if not (isinstance(f, dict) and str(f.get("error") or "") in accepted)
            ]
            causes += _listed("failed inputs of the last extract (not accepted)", bad)

    run = _newest_run(ops)
    run_at: datetime | None = None
    if run is None:
        causes.append(f"no DailyMed extract run record under {ops / 'runs'}")
    else:
        totals = run.get("totals") if isinstance(run.get("totals"), dict) else {}
        if int(totals.get("failed") or 0):
            causes.append(
                f"the last extract run {run.get('run_id')} has {totals.get('failed')} failed "
                "buckets"
            )
        causes += _listed(
            "held buckets of the last extract", list(totals.get("held_buckets") or [])
        )
        try:
            run_at = datetime.fromisoformat(
                str(run.get("started_or_recorded_at")).replace("Z", "+00:00")
            )
        except ValueError:
            run_at = None

    staging = processed_dir / "staging" / SOURCE
    shards = sorted(staging.glob("*.parquet")) if staging.is_dir() else []
    if not shards:
        causes.append(f"no DailyMed staging shard under {staging}")
    unloaded = [
        s.name
        for s in shards
        if not load_success_marker_path(processed_dir, SOURCE, s.name).is_file()
    ]
    causes += _listed("staging shards not loaded (the last load did not finish)", unloaded)

    try:
        pending = parts_retire.read_retire_pending(processed_dir, SOURCE)
    except ValueError as e:
        pending = [f"unreadable retire pending file ({e})"]
    causes += _listed("parts wait to be retired (run dailymed load again)", pending)

    if raw_paths and run_at is not None:
        # The run record is written at the end of the extract, in whole seconds: compare
        # whole seconds, so a zip of the same second is not "newer".
        newer = [
            Path(p).name for p in raw_paths if int(Path(p).stat().st_mtime) > run_at.timestamp()
        ]
        causes += _listed("raw zips newer than the last extract (extract and load them)", newer)
    return causes


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------
def _pages(
    conn: Any, batch: int
) -> Iterator[list[tuple[str, Any, Any, str | None, list[dict], list[str]]]]:
    """Pages of ``(article_id, version, effective_date, body_text, sections, uniis)``, by
    id. ``uniis``: the ``label_substance.unii`` values of the label (repeats and NULLs
    included; ``label_row`` cleans them)."""
    last = ""
    while True:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT a.id, a.book_meta ->> 'version', a.book_meta ->> 'effective_date' "
                "FROM episteme.articles a WHERE a.source = %s AND a.id > %s "
                "ORDER BY a.id LIMIT %s",
                (SOURCE, last, batch),
            )
            heads = cur.fetchall()
            if not heads:
                return
            ids = [h[0] for h in heads]
            cur.execute(
                "SELECT b.article_id, b.body_text FROM episteme.article_body b "
                "WHERE b.source = %s AND b.article_id = ANY(%s)",
                (SOURCE, ids),
            )
            bodies = dict(cur.fetchall())
            cur.execute(
                "SELECT s.article_id, s.loinc_code, s.title, s.start_offset, s.end_offset "
                "FROM episteme.label_section s WHERE s.article_id = ANY(%s)",
                (ids,),
            )
            secs: dict[str, list[dict]] = {}
            for aid, code, title, start, end in cur.fetchall():
                secs.setdefault(aid, []).append(
                    {"loinc_code": code, "title": title, "start_offset": start, "end_offset": end}
                )
            cur.execute(
                "SELECT s.article_id, s.unii FROM episteme.label_substance s "
                "WHERE s.article_id = ANY(%s)",
                (ids,),
            )
            links: dict[str, list[str]] = {}
            for aid, unii in cur.fetchall():
                links.setdefault(aid, []).append(unii)
        yield [
            (h[0], h[1], h[2], bodies.get(h[0]), secs.get(h[0], []), links.get(h[0], []))
            for h in heads
        ]
        last = ids[-1]


def snapshot(
    conn: Any,
    release_id: str,
    *,
    batch_labels: int,
    run_id: str | None = None,
    force_reason: str | None = None,
    overridden: list[str] | None = None,
    allow_rerun: bool = False,
) -> dict[str, Any]:
    """Write the partitions of ``release_id`` (sections and labels) and its
    ``reg_release`` row, with the audit row(s), in one transaction (REPEATABLE READ).
    ``overridden``: the completeness causes that ``--force --reason`` overrides (a
    ``force_override`` row). ``allow_rerun`` (``--force``, needs ``force_reason``): the
    re-run of a kept release that a newer kept release follows (a cause in the same
    ``force_override`` row). ``SnapshotRefused`` for an older release id that is not
    kept, for such a re-run without ``allow_rerun``, or a count mismatch; any error
    rolls everything back."""
    from psycopg import pq, sql

    release_id = check_release_id(release_id)
    if batch_labels < 1:
        raise ValueError("batch_labels must be at least 1")
    if allow_rerun and not force_reason:
        raise ValueError("allow_rerun needs a force_reason (audited)")
    overrides = list(overridden or [])
    part = partition_name(release_id)
    part_ident = sql.Identifier("episteme", part)
    lpart = label_partition_name(release_id)
    lpart_ident = sql.Identifier("episteme", lpart)
    if conn.info.transaction_status != pq.TransactionStatus.IDLE:
        raise RuntimeError("snapshot needs a connection with no open transaction")
    with audit_trail.deferred_mirror(conn):
        try:
            with conn.cursor() as cur:
                cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                cur.execute(
                    'SELECT max(release_id COLLATE "C"), coalesce(bool_or(release_id = %s), '
                    "false) FROM episteme.reg_release WHERE dataset = %s",
                    (release_id, DATASET),
                )
                newest, kept = cur.fetchone()
                is_newest = newest is None or release_id >= newest
                if not is_newest and not kept:
                    raise SnapshotRefused(
                        f"release {release_id} is older than the newest kept release {newest}; "
                        "snapshots are taken in load order"
                    )
                if not is_newest:
                    cause = (
                        f"re-run of kept release {release_id} while the newer release "
                        f"{newest} exists (answers may cite the snapshot it replaces)"
                    )
                    if not allow_rerun:
                        raise SnapshotRefused(f"{cause}; use --force --reason (audited)")
                    overrides.append(cause)
                replaced = False
                to_attach: list[str] = []
                for ident, name, parent in (
                    (part_ident, part, PARENT_TABLE),
                    (lpart_ident, lpart, LABEL_TABLE),
                ):
                    cur.execute("SELECT to_regclass(%s) IS NOT NULL", (f"episteme.{name}",))
                    if cur.fetchone()[0]:
                        replaced = True
                        cur.execute(sql.SQL("TRUNCATE {}").format(ident))
                    else:
                        # Filled as a standalone table; attached after the checks.
                        for stmt in new_partition_sql(parent, release_id):
                            cur.execute(stmt)
                        to_attach.append(parent)
                cur.execute(
                    "SELECT count(*) FROM episteme.label_section s "
                    "JOIN episteme.articles a ON a.id = s.article_id AND a.source = %s",
                    (SOURCE,),
                )
                expected = int(cur.fetchone()[0])
                cur.execute(
                    "SELECT count(*) FROM episteme.articles a WHERE a.source = %s", (SOURCE,)
                )
                expected_labels = int(cur.fetchone()[0])
                cur.execute(
                    "SELECT count(DISTINCT (s.article_id, btrim(s.unii, %s))) "
                    "FROM episteme.label_substance s "
                    "JOIN episteme.articles a ON a.id = s.article_id AND a.source = %s "
                    "WHERE coalesce(btrim(s.unii, %s), '') <> ''",
                    (UNII_TRIM, SOURCE, UNII_TRIM),
                )
                expected_links = int(cur.fetchone()[0])
            written = labels = label_count = links = 0
            copy_sql = sql.SQL("COPY {} ({}) FROM STDIN").format(
                part_ident, sql.SQL(", ").join(sql.Identifier(c) for c in COLUMNS)
            )
            label_copy_sql = sql.SQL("COPY {} ({}) FROM STDIN").format(
                lpart_ident, sql.SQL(", ").join(sql.Identifier(c) for c in LABEL_COLUMNS)
            )
            for page in _pages(conn, batch_labels):
                rows = [r for lab in page for r in label_rows(release_id, *lab[:5])]
                heads = [label_row(release_id, lab[0], lab[1], lab[2], lab[5]) for lab in page]
                labels += sum(1 for lab in page if lab[4])
                with conn.cursor() as cur:
                    with cur.copy(label_copy_sql) as cp:
                        for h in heads:
                            cp.write_row(h)
                    if rows:
                        with cur.copy(copy_sql) as cp:
                            for r in rows:
                                cp.write_row(r)
                label_count += len(heads)
                links += sum(len(h[4]) for h in heads)
                written += len(rows)
            if written == 0:
                raise SnapshotRefused("no DailyMed label section is loaded; nothing to snapshot")
            if written != expected:
                raise SnapshotRefused(
                    f"wrote {written} fingerprints but label_section holds {expected} DailyMed "
                    "rows; rolled back"
                )
            if label_count != expected_labels:
                raise SnapshotRefused(
                    f"wrote {label_count} label rows but articles holds {expected_labels} "
                    "DailyMed labels; rolled back"
                )
            if links != expected_links:
                raise SnapshotRefused(
                    f"wrote {links} label UNIIs but label_substance holds {expected_links} "
                    "DailyMed links; rolled back"
                )
            with conn.cursor() as cur:
                for parent in to_attach:
                    cur.execute(attach_partition_sql(parent, release_id))
                cur.execute(
                    "SELECT release_id FROM episteme.reg_release WHERE dataset = %s AND is_latest",
                    (DATASET,),
                )
                prev = cur.fetchone()
                # A forced re-run of an older release leaves the newer one the latest.
                if is_newest:
                    cur.execute(
                        "UPDATE episteme.reg_release SET is_latest = false "
                        "WHERE dataset = %s AND is_latest AND release_id <> %s",
                        (DATASET, release_id),
                    )
                cur.execute(
                    "INSERT INTO episteme.reg_release "
                    "(dataset, release_id, loaded_at, rows, status, is_latest) "
                    "VALUES (%s, %s, now(), %s, 'loaded', %s) "
                    "ON CONFLICT (dataset, release_id) DO UPDATE SET loaded_at = now(), "
                    "rows = EXCLUDED.rows, status = 'loaded', is_latest = EXCLUDED.is_latest",
                    (DATASET, release_id, written, is_newest),
                )
            summary = {
                "release_id": release_id,
                "partition": part,
                "label_partition": lpart,
                "label_rows": label_count,
                "label_uniis": links,
                "rows": written,
                "labels": labels,
                "replaced": replaced,
                "previous_latest": prev[0] if prev else None,
                "change_rule": CHANGE_RULE,
            }
            if overrides:
                audit_trail.record(
                    "force_override",
                    conn=conn,
                    object=f"{SOURCE} {STAGE} {release_id}",
                    new_value={"overridden": overrides},
                    reason=force_reason,
                    run_id=run_id,
                )
            audit_trail.record(
                "load_commit",
                conn=conn,
                object=f"{SOURCE} {STAGE} {release_id}",
                rows_affected=written,
                new_value=summary,
                run_id=run_id,
            )
            audit_trail.commit(conn)
        except BaseException:
            audit_trail.rollback(conn)
            raise
    # Planner statistics for the new partitions (after the commit; best effort).
    try:
        with conn.cursor() as cur:
            cur.execute(sql.SQL("ANALYZE {}").format(part_ident))
            cur.execute(sql.SQL("ANALYZE {}").format(lpart_ident))
        conn.commit()
    except Exception as e:  # noqa: BLE001 - the snapshot is committed; say so and go on
        conn.rollback()
        print(f"WARNING: ANALYZE {part} failed: {e}", file=sys.stderr)
    return summary


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------
def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    settings = get_settings()
    p = argparse.ArgumentParser(
        prog="python -m episteme.data.dailymed.snapshot",
        description="DailyMed label section fingerprints to episteme.label_section_release",
    )
    p.add_argument("--release-id", default=None, help="YYYY-MM-DD (default: newest raw input)")
    p.add_argument(
        "--force",
        action="store_true",
        help=(
            "go on when the last DailyMed load is incomplete, or re-run a kept release that "
            "a newer one follows (needs --reason; audited)"
        ),
    )
    p.add_argument("--reason", default=None)
    p.add_argument("--raw-dir", type=Path, default=settings.raw_root / SOURCE)
    p.add_argument("--processed-dir", type=Path, default=settings.processed_root)
    args = p.parse_args(argv)
    if args.force and not args.reason:
        p.error("--force requires --reason")
    if args.release_id is not None:
        try:
            check_release_id(args.release_id)
        except ValueError as e:
            p.error(str(e))
    return args


def _main(args: argparse.Namespace, holder: list, dsn: str) -> int:
    from episteme.data.dailymed.extract_dailymed import discover_outer_zips

    settings = get_settings()
    raw_paths = discover_outer_zips(args.raw_dir, settings.dailymed_kinds)
    causes = check_complete(args.processed_dir, raw_paths)
    if causes and not args.force:
        print("ERROR: the last DailyMed extract or load is incomplete:", file=sys.stderr)
        for c in causes:
            print(f"  - {c}", file=sys.stderr)
        print("Fix it and load again, or use --force --reason (audited).", file=sys.stderr)
        return 1
    try:
        release_id = args.release_id or release_id_of(raw_paths)
    except ValueError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    run_id = settings.run_id or (
        f"dailymed-snapshot-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
    )
    import psycopg

    from episteme.data.db.guard import pool_kwargs

    print(f"source={SOURCE} stage={STAGE} release_id={release_id}")
    # The table owner (episteme_sys_admin): ATTACH PARTITION and TRUNCATE need it;
    # episteme_app has neither right.
    with psycopg.connect(dsn, autocommit=False, **pool_kwargs(settings)) as conn:
        holder[0] = conn
        try:
            res = snapshot(
                conn,
                release_id,
                batch_labels=settings.dailymed_snapshot_batch_labels,
                run_id=run_id,
                force_reason=args.reason if args.force else None,
                overridden=causes or None,
                allow_rerun=bool(args.force),
            )
        except SnapshotRefused as e:
            print(f"ERROR: {e}", file=sys.stderr)
            return 1
        finally:
            holder[0] = None
    print(
        f"done release_id={res['release_id']} partition={res['partition']} rows={res['rows']} "
        f"labels={res['labels']} replaced={res['replaced']}"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    # Bad arguments exit 2 before any lock or status is taken.
    args = _parse_args(argv)
    from episteme.data.db import connection as db_connection

    holder: list = [None]
    dsn = db_connection.admin_dsn_from_settings()
    # The checks run under the heavy lock: a load in progress finishes first.
    with stage_guard(
        lambda: holder[0], lock_stage=STAGE, db_lock=True, argv=argv, source=SOURCE, dsn=dsn
    ) as g:
        rc = _main(args, holder, dsn)
        g.exit_code(rc)
        return rc


if __name__ == "__main__":
    raise SystemExit(main())
