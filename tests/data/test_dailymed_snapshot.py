"""The ``dailymed snapshot`` stage (label section fingerprints per DailyMed release).

The unmarked tests need no database: the pure functions, the completeness check of the
last extract and load (on the files the real extract writes), and the refusals of the
command line before any connection. The pg-marked tests run against ``episteme_test``
only (the controller runs them).
"""

from __future__ import annotations

import contextlib
import hashlib
import os
from datetime import datetime, timezone
from pathlib import Path

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict

from episteme import config
from episteme.data import load_articles, parts_retire, postgres_loader
from episteme.data.checkpoint_markers import (
    failed_marker_path,
    load_success_marker_path,
    mark_failed,
    write_marker,
    write_run_manifest,
)
from episteme.data.dailymed import extract_dailymed as dm
from episteme.data.dailymed import snapshot as snap
from episteme.data.dailymed import spl

from ._dailymed_fixtures import inner_zip, outer_zip, section, set_id, spl_xml

REPO_ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS = REPO_ROOT / "src/episteme/data/db/migrations"
KINDS = ("prescription", "otc")
OUTER = "dm_spl_release_human_rx_part1.zip"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sections(parsed: dict) -> list[dict]:
    """The label_section rows of a parsed label, as the loader stores them."""
    return [
        {
            "loinc_code": s["loinc"],
            "title": s["title"],
            "start_offset": s["start"],
            "end_offset": s["end"],
        }
        for s in parsed["sections"]
    ]


# ---------------------------------------------------------------------------
# Pure functions
# ---------------------------------------------------------------------------
def test_normalise_collapses_whitespace_keeps_case():
    assert snap.normalise("  Take 5 mg\n\n\tDAILY ,  with food. ") == (
        "Take 5 mg DAILY , with food."
    )
    assert snap.normalise("") == "" and snap.normalise(None) == ""
    assert snap.normalise("Dose: 5 MG") != snap.normalise("dose: 5 mg")


def test_own_spans_excludes_children():
    assert snap.own_spans([(0, 100), (20, 40)]) == [[(0, 20), (40, 100)], [(20, 40)]]


def test_own_spans_grandchildren_equal_spans_and_order():
    # A grandchild inside a child is covered by the child; the input order does not matter.
    spans = [(50, 60), (0, 100), (10, 70), (80, 100)]
    assert snap.own_spans(spans) == [
        [(50, 60)],
        [(0, 10), (70, 80)],
        [(10, 50), (60, 70)],
        [(80, 100)],
    ]
    # Two sections with the same span are not inside each other: both keep the whole span.
    assert snap.own_spans([(0, 10), (0, 10)]) == [[(0, 10)], [(0, 10)]]
    # A parent wholly covered by its children has no own text.
    assert snap.own_spans([(0, 10), (0, 4), (4, 10)]) == [[], [(0, 4)], [(4, 10)]]


def _keys(rows: list[dict]) -> dict[tuple, str]:
    return {(r["loinc_code"], r["title_norm"], r["occurrence"]): r["text_hash"] for r in rows}


def test_occurrence_keeps_repeated_codes_stable():
    unclassified = "42229-5"
    one = spl.parse_spl(
        spl_xml(
            set_id("ab", 1),
            sections=[
                section(unclassified, None, ["First unclassified text."]),
                section(unclassified, None, ["Second unclassified text."]),
            ],
        )
    )
    two = spl.parse_spl(
        spl_xml(
            set_id("ab", 1),
            version=2,
            sections=[
                section(unclassified, None, ["First unclassified text."]),
                section("34067-9", "1 INDICATIONS", ["A section inserted between them."]),
                section(unclassified, None, ["Second unclassified text."]),
            ],
        )
    )
    k1 = _keys(snap.fingerprint(one["body_text"], _sections(one)))
    k2 = _keys(snap.fingerprint(two["body_text"], _sections(two)))
    assert {k[2] for k in k1 if k[0] == unclassified} == {1, 2}
    added = set(k2) - set(k1)
    assert added == {("34067-9", "indications", 1)}
    assert set(k1) - set(k2) == set()
    assert all(k1[k] == k2[k] for k in k1)  # no false "changed"


def test_subsection_change_changes_only_child_hash():
    def label(child_text: str) -> list[dict]:
        parsed = spl.parse_spl(
            spl_xml(
                set_id("ab", 2),
                sections=[
                    section(
                        "43685-7",
                        "5 WARNINGS AND PRECAUTIONS",
                        ["General warning."],
                        children=[
                            section("42229-5", "5.1 Liver", [child_text]),
                            section("42229-5", "5.2 Kidney", ["Kidney text."]),
                        ],
                    )
                ],
            )
        )
        return snap.fingerprint(parsed["body_text"], _sections(parsed))

    before, after = (
        _keys(label("Monitor liver tests.")),
        _keys(label("Monitor liver tests weekly.")),
    )
    assert set(before) == set(after)
    changed = {k for k in before if before[k] != after[k]}
    assert changed == {("42229-5", "liver", 1)}


def _wp_label(children: list[tuple[str, str, str]], *, extra: list | None = None) -> list[dict]:
    """Fingerprint rows of a label with a W&P section (43685-7) holding ``children``
    (code, title, text) and, after it, the sections in ``extra``."""
    parsed = spl.parse_spl(
        spl_xml(
            set_id("ab", 4),
            sections=[
                section(
                    "43685-7",
                    "5 WARNINGS AND PRECAUTIONS",
                    ["General warning."],
                    children=[section(c, t, [x]) for c, t, x in children],
                ),
                *(extra or []),
            ],
        )
    )
    return snap.fingerprint(parsed["body_text"], _sections(parsed))


def test_subsection_of_a_safety_section_carries_the_safety_code():
    rows = _wp_label(
        [("42229-5", "5.3 Hepatotoxicity", "Liver text."), ("34084-4", "5.4 AR", "AR text.")],
        extra=[section("34067-9", "1 INDICATIONS", ["Use it."])],
    )
    by_title = {r["title_norm"]: r for r in rows}
    # Self included: the W&P section is its own nearest safety section.
    assert by_title["warnings and precautions"]["safety_loinc"] == "43685-7"
    # An unclassified subsection (42229-5) under W&P is a safety section.
    assert by_title["hepatotoxicity"]["safety_loinc"] == "43685-7"
    # The nearest safety ancestor wins (self, a safety code, before the parent).
    assert by_title["ar"]["safety_loinc"] == "34084-4"
    # Not under a safety section: NULL.
    assert by_title["indications"]["safety_loinc"] is None


def test_section_numbers_are_not_part_of_the_identity():
    before = _keys(
        _wp_label([("42229-5", "5.1 Liver", "Liver text."), ("42229-5", "5.2 Kidney", "K.")])
    )
    after = _keys(
        _wp_label(
            [
                ("42229-5", "5.1 Heart", "Heart text."),
                ("42229-5", "5.2 Liver", "Liver text."),
                ("42229-5", "5.3 Kidney", "K."),
            ]
        )
    )
    # Inserting 5.1 renumbers Liver and Kidney: no removed/added pair for them.
    assert set(before) - set(after) == set()
    assert set(after) - set(before) == {("42229-5", "heart", 1)}
    assert before[("42229-5", "liver", 1)] == after[("42229-5", "liver", 1)]
    assert snap.title_norm("5.3. Hepatotoxicity") == "hepatotoxicity"
    assert snap.title_norm("  12   CLINICAL  PHARMACOLOGY ") == "clinical pharmacology"
    assert snap.title_norm("BOXED WARNING") == "boxed warning"
    assert snap.title_norm(None) == ""


def test_fingerprint_offsets_are_zero_based_end_exclusive():
    parsed = spl.parse_spl(
        spl_xml(
            set_id("ab", 3),
            sections=[
                section(
                    "34071-1",
                    "WARNINGS",
                    ["Parent   text."],
                    children=[section("34084-4", "ADVERSE  REACTIONS", ["Child text."])],
                ),
            ],
        )
    )
    body = parsed["body_text"]
    rows = {r["loinc_code"]: r for r in snap.fingerprint(body, _sections(parsed))}
    child = next(s for s in parsed["sections"] if s["loinc"] == "34084-4")
    parent = next(s for s in parsed["sections"] if s["loinc"] == "34071-1")
    # The child is a leaf: its own text is body[start:end] (spl.py's offsets).
    assert body[child["start"] : child["end"]] == child["text"]
    assert rows["34084-4"]["text_hash"] == _sha(snap.normalise(child["text"]))
    assert rows["34084-4"]["n_chars"] == len(snap.normalise(child["text"]))
    # The parent's own text leaves out the child.
    own = snap.normalise(
        body[parent["start"] : child["start"]] + " " + body[child["end"] : parent["end"]]
    )
    assert own == "WARNINGS Parent text."
    assert rows["34071-1"]["text_hash"] == _sha(own)
    assert rows["34084-4"]["title"] == "ADVERSE REACTIONS"  # spl.py's one-line title
    assert rows["34084-4"]["title_norm"] == "adverse reactions"


def test_fingerprint_title_none_is_empty_and_rows_follow_document_order():
    body = "abcdefghij"
    rows = snap.fingerprint(
        body,
        [
            {"loinc_code": "B", "title": "Second", "start_offset": 5, "end_offset": 10},
            {"loinc_code": "A", "title": None, "start_offset": 0, "end_offset": 5},
        ],
    )
    assert [(r["loinc_code"], r["title"], r["title_norm"]) for r in rows] == [
        ("A", "", ""),
        ("B", "Second", "second"),
    ]
    assert rows[0]["text_hash"] == _sha("abcde") and rows[0]["occurrence"] == 1


def test_release_id_of_naming(tmp_path):
    def touch(name: str, when: datetime | None = None) -> Path:
        p = tmp_path / name
        p.write_bytes(b"")
        if when is not None:
            ts = when.timestamp()
            os.utime(p, (ts, ts))
        return p

    monthly = touch("dm_spl_monthly_update_oct2026.zip")
    daily = touch("dm_spl_daily_update_11042026.zip")
    assert snap.release_id_of([monthly]) == "2026-10-31"
    assert snap.release_id_of([daily]) == "2026-11-04"
    assert snap.release_id_of([monthly, daily]) == "2026-11-04"  # newest wins
    feb = touch("dm_spl_monthly_update_feb2028.zip")
    assert snap.release_id_of([feb]) == "2028-02-29"
    release = touch(
        "dm_spl_release_human_rx_part1.zip", datetime(2026, 11, 10, 16, 19, tzinfo=timezone.utc)
    )
    assert snap.release_id_of([release, monthly, daily]) == "2026-11-10"
    with pytest.raises(ValueError, match="--release-id"):
        snap.release_id_of([touch("dm_spl_weekly_update_111725_112125.zip")])
    with pytest.raises(ValueError, match="--release-id"):
        snap.release_id_of([])


def test_release_id_check_and_partition_name():
    assert snap.partition_name("2026-11-10") == "label_section_release_20261110"
    assert snap.label_partition_name("2026-11-10") == "label_release_20261110"
    with pytest.raises(ValueError):
        snap.label_partition_name("2026-11-1")
    for bad in ("2026-13-01", "2026-11-1", "20261110", "2026-11-10'; DROP", ""):
        with pytest.raises(ValueError):
            snap.check_release_id(bad)


def test_label_rows():
    secs = [{"loinc_code": "34067-9", "title": "1 USE", "start_offset": 0, "end_offset": 6}]
    rows = snap.label_rows("2026-11-10", "dailymed:abc", "3", "2024-01-15", "Use it", secs)
    assert len(rows) == 1
    r = dict(zip(snap.COLUMNS, rows[0], strict=True))
    assert (r["release_id"], r["set_id"], r["spl_version"], str(r["effective_date"])) == (
        "2026-11-10",
        "abc",
        3,
        "2024-01-15",
    )
    assert (r["title"], r["title_norm"], r["safety_loinc"]) == ("1 USE", "use", None)
    # A label loaded before the effective date was kept: NULL, no error.
    assert snap.label_rows("2026-11-10", "dailymed:abc", 3, None, "Use it", secs)[0][3] is None
    assert snap.label_rows("2026-11-10", "dailymed:abc", 3, None, None, []) == []
    with pytest.raises(RuntimeError, match="no stored body text"):
        snap.label_rows("2026-11-10", "dailymed:abc", 3, None, None, secs)
    with pytest.raises(RuntimeError, match="no usable version"):
        snap.label_rows("2026-11-10", "dailymed:abc", None, None, "x", secs)
    with pytest.raises(RuntimeError, match="not a DailyMed article id"):
        snap.label_rows("2026-11-10", "ema_epar:x", 1, None, "x", secs)


def test_label_row():
    row = snap.label_row(
        "2026-11-10", "dailymed:abc", "3", "2024-01-15", ["U2", None, " U1 ", "U2", ""]
    )
    r = dict(zip(snap.LABEL_COLUMNS, row, strict=True))
    assert (r["release_id"], r["set_id"], r["spl_version"], str(r["effective_date"])) == (
        "2026-11-10",
        "abc",
        3,
        "2024-01-15",
    )
    assert r["uniis"] == ["U1", "U2"]
    # Tabs and line ends are trimmed as the SQL count check trims them (btrim with
    # UNII_TRIM): no false count refusal.
    tabbed = snap.label_row("2026-11-10", "dailymed:abc", 3, None, ["\tU3\n", "\r\n"])
    assert tabbed[4] == ["U3"]
    assert snap.UNII_TRIM == " \t\r\n"
    # No link and no effective date: an empty array and NULL, no error.
    assert snap.label_row("2026-11-10", "dailymed:abc", 3, None, [])[3:] == (None, [])
    with pytest.raises(RuntimeError, match="no usable version"):
        snap.label_row("2026-11-10", "dailymed:abc", None, None, [])
    with pytest.raises(RuntimeError, match="not a DailyMed article id"):
        snap.label_row("2026-11-10", "ema_epar:x", 1, None, [])
    with pytest.raises(RuntimeError, match="effective_date is not YYYY-MM-DD"):
        snap.label_row("2026-11-10", "dailymed:abc", 1, "2024", [])


def test_unii_count_check_trims_like_python():
    import inspect

    src = inspect.getsource(snap.snapshot)
    assert "btrim(s.unii, %s)" in src and "btrim(s.unii)" not in src


def test_new_partition_is_filled_alone_then_attached():
    """A new release partition is a standalone table while it is filled; ATTACH PARTITION
    (SHARE UPDATE EXCLUSIVE on the parent) joins it at the end, so readers of the parent
    are not blocked for the fill (CREATE TABLE ... PARTITION OF would hold ACCESS
    EXCLUSIVE on the parent until the commit)."""
    create = [q.as_string(None) for q in snap.new_partition_sql(snap.PARENT_TABLE, "2026-11-10")]
    assert create == [
        'CREATE TABLE "episteme"."label_section_release_20261110" '
        '(LIKE "episteme"."label_section_release" INCLUDING DEFAULTS)',
        'ALTER TABLE "episteme"."label_section_release_20261110" ADD CONSTRAINT '
        '"label_section_release_20261110_release_id" '
        "CHECK (release_id IS NOT NULL AND release_id = '2026-11-10')",
    ]
    assert snap.attach_partition_sql(snap.LABEL_TABLE, "2026-11-10").as_string(None) == (
        'ALTER TABLE "episteme"."label_release" ATTACH PARTITION '
        '"episteme"."label_release_20261110" FOR VALUES IN (\'2026-11-10\')'
    )
    import inspect

    src = inspect.getsource(snap.snapshot)
    assert "PARTITION OF" not in src


def test_safety_loinc_list():
    assert config.LABEL_SAFETY_LOINC == (
        "34066-1",
        "34070-3",
        "43685-7",
        "34071-1",
        "42232-9",
        "34084-4",
        "34073-7",
        "43684-0",
    )
    assert len(config.DAILYMED_DISCARDED_SET_IDS) == 6


# ---------------------------------------------------------------------------
# Completeness of the last extract and load (files only)
# ---------------------------------------------------------------------------
@pytest.fixture
def _run_id(monkeypatch):
    monkeypatch.setenv("EPISTEME_RUN_ID", "run-1")
    config.get_settings.cache_clear()
    yield
    config.get_settings.cache_clear()


def _mark_loaded(out: Path) -> None:
    for shard in (out / "staging" / "dailymed").glob("*.parquet"):
        write_marker(load_success_marker_path(out, "dailymed", shard.name), {"stats": {}})


def _extract(tmp_path: Path, members: dict[str, bytes]) -> tuple[Path, Path, dict]:
    raw, out = tmp_path / "raw", tmp_path / "out"
    outer_zip(raw / OUTER, members)
    res = dm.extract_dailymed(raw, out, release_kinds=KINDS)
    dm._write_failed_inputs(out, res)
    return raw, out, res


def _member(sid: str) -> str:
    return f"prescription/20240101_{sid}.zip"


def test_check_complete_reads_what_the_extract_and_load_write(tmp_path, _run_id):
    good = [set_id("ab", 1), set_id("cd", 2)]
    members = {_member(s): inner_zip(spl_xml(s)) for s in good}
    members[_member("bad")] = inner_zip(spl_xml("not-a-uuid"))
    raw, out, res = _extract(tmp_path, members)
    assert res["failed_labels_count"] == 1
    raw_paths = dm.discover_outer_zips(raw, KINDS)
    # Not loaded yet: every shard is named.
    causes = snap.check_complete(out, raw_paths, discarded=("not-a-uuid",))
    assert len(causes) == 1 and "staging shards not loaded" in causes[0]
    _mark_loaded(out)
    # Loaded, and the one failure is a discarded setId: complete.
    assert snap.check_complete(out, raw_paths, discarded=("not-a-uuid",)) == []
    # The same failure, not accepted: refused, named by its marker and in failed_inputs.
    causes = snap.check_complete(out, raw_paths, discarded=())
    assert any("1 failed inputs; 0 are accepted" in c for c in causes)
    assert any("failed label markers of the extract (not accepted)" in c for c in causes)
    assert any("failed inputs of the last extract (not accepted)" in c for c in causes)
    # A zip modified after the extract run has not been extracted.
    later = datetime.now(timezone.utc).timestamp() + 3600
    os.utime(raw / OUTER, (later, later))
    causes = snap.check_complete(out, raw_paths, discarded=("not-a-uuid",))
    assert causes == [f"raw zips newer than the last extract (extract and load them): {OUTER}"]


def test_check_complete_a_held_bucket_refuses(tmp_path, _run_id):
    sids = [set_id("ab", 1), set_id("ab", 2)]
    good = {_member(s): inner_zip(spl_xml(s)) for s in sids}
    raw, out, _ = _extract(tmp_path, good)
    _mark_loaded(out)
    assert snap.check_complete(out, discarded=()) == []
    # The next release holds a corrupt copy of one label: its bucket is held.
    outer_zip(raw / OUTER, {**good, _member(sids[0]): b"damaged in the download"})
    res = dm.extract_dailymed(raw, out, release_kinds=KINDS)
    dm._write_failed_inputs(out, res)
    causes = snap.check_complete(out, discarded=())
    assert any("failed bucket or part markers of the extract: dailymed_bab" in c for c in causes)
    assert any("held buckets of the last extract: dailymed_bab" in c for c in causes)


def _todays_state(out: Path) -> None:
    """The production state of 2026-11-30: the full extract of 2026-11-10 with the six
    discarded setIds (failed_inputs.json has no failed_files), every shard loaded."""
    for i, v in enumerate(config.DAILYMED_DISCARDED_SET_IDS):
        mark_failed(
            out,
            "dailymed",
            f"{OUTER}__prescription__2007010{i}_L{v}.zip",
            error_class="scan_error",
            message=f"setId is missing or not a UUID: {v!r}",
        )
    write_marker(
        out / "_ops" / "dailymed" / "failed_inputs.json",
        {"run_id": "dailymed-20261110T162331Z", "failed_inputs": 6},
    )
    write_run_manifest(
        out,
        "dailymed",
        "dailymed-20261110T162331Z",
        config={},
        totals={"failed": 0, "held_buckets": [], "failed_labels_count": 6},
    )
    staging = out / "staging" / "dailymed"
    staging.mkdir(parents=True, exist_ok=True)
    for b in ("00", "01"):
        name = f"dailymed_b{b}__part00001.parquet"
        (staging / name).write_bytes(b"")
        write_marker(load_success_marker_path(out, "dailymed", name), {"stats": {}})


def test_check_complete_todays_state_passes_and_a_seventh_failure_refuses(tmp_path):
    out = tmp_path / "out"
    _todays_state(out)
    assert snap.check_complete(out) == []
    # A seventh failed input with no accepted marker.
    write_marker(
        out / "_ops" / "dailymed" / "failed_inputs.json",
        {"run_id": "r2", "failed_inputs": 7},
    )
    assert snap.check_complete(out) == [
        "the last extract has 7 failed inputs; 6 are accepted (discarded setIds)"
    ]
    write_marker(out / "_ops" / "dailymed" / "failed_inputs.json", {"failed_inputs": 6})
    # A seventh marker of a label that failed to parse.
    mark_failed(
        out, "dailymed", "x.zip__prescription__y.zip", error_class="parse_error", message="bad"
    )
    causes = snap.check_complete(out)
    assert causes == [
        "failed label markers of the extract (not accepted): x.zip__prescription__y.zip"
    ]
    failed_marker_path(out, "dailymed", "x.zip__prescription__y.zip").unlink()
    assert snap.check_complete(out) == []


def test_check_complete_each_load_signal(tmp_path):
    out = tmp_path / "out"
    _todays_state(out)
    # A failed part marker of the extract.
    mark_failed(out, "dailymed", "dailymed_b01__part00002", error_class="X", message="boom")
    assert snap.check_complete(out) == [
        "failed bucket or part markers of the extract: dailymed_b01__part00002"
    ]
    failed_marker_path(out, "dailymed", "dailymed_b01__part00002").unlink()
    # A shard without its load marker.
    load_success_marker_path(out, "dailymed", "dailymed_b01__part00001.parquet").unlink()
    assert snap.check_complete(out) == [
        "staging shards not loaded (the last load did not finish): dailymed_b01__part00001.parquet"
    ]
    write_marker(load_success_marker_path(out, "dailymed", "dailymed_b01__part00001.parquet"), {})
    # Parts wait to be retired.
    parts_retire.add_retire_pending(
        out, "dailymed", ["dailymed_b02__part00001"], unit="dailymed_b02"
    )
    assert snap.check_complete(out) == [
        "parts wait to be retired (run dailymed load again): dailymed_b02__part00001"
    ]


def test_check_complete_no_records(tmp_path):
    causes = snap.check_complete(tmp_path / "empty")
    assert any("no DailyMed extract record" in c for c in causes)
    assert any("no DailyMed extract run record" in c for c in causes)
    assert any("no DailyMed staging shard" in c for c in causes)


# ---------------------------------------------------------------------------
# Command line (no database)
# ---------------------------------------------------------------------------
class _Handle:
    def exit_code(self, rc: int) -> None:
        self.rc = rc


@contextlib.contextmanager
def _no_guard(*_a, **_k):
    yield _Handle()


@pytest.fixture
def _cli(monkeypatch):
    """No lock, an admin DSN that is never real, and no connection at all."""
    import episteme.data.db.connection as conn_mod

    monkeypatch.setattr(snap, "stage_guard", _no_guard)
    monkeypatch.setattr(conn_mod, "admin_dsn_from_settings", lambda: "ADMIN-DSN")

    def _no_db(*_a, **_k):
        raise AssertionError("no connection may be opened")

    monkeypatch.setattr(psycopg, "connect", _no_db)
    monkeypatch.setattr(conn_mod, "connection", _no_db)


def test_main_refuses_an_incomplete_load_before_any_connection(tmp_path, _cli, capsys):
    out = tmp_path / "out"
    _todays_state(out)
    write_marker(out / "_ops" / "dailymed" / "failed_inputs.json", {"failed_inputs": 7})
    rc = snap.main(
        [
            "--processed-dir",
            str(out),
            "--raw-dir",
            str(tmp_path / "raw"),
            "--release-id",
            "2026-11-10",
        ]
    )
    assert rc == 1
    err = capsys.readouterr().err
    assert "the last DailyMed extract or load is incomplete" in err
    assert "7 failed inputs; 6 are accepted" in err


def test_main_argument_errors(tmp_path):
    with pytest.raises(SystemExit) as e:
        snap.main(["--force"])
    assert e.value.code == 2
    with pytest.raises(SystemExit) as e:
        snap.main(["--release-id", "2026-11-31"])
    assert e.value.code == 2


def test_main_refuses_an_undatable_input(tmp_path, _cli, capsys):
    out = tmp_path / "out"
    _todays_state(out)
    raw = tmp_path / "raw"
    raw.mkdir()
    zp = raw / "dm_spl_weekly_update_111725_112125.zip"
    zp.write_bytes(b"")
    old = datetime(2026, 11, 1, tzinfo=timezone.utc).timestamp()
    os.utime(zp, (old, old))
    rc = snap.main(["--processed-dir", str(out), "--raw-dir", str(raw)])
    assert rc == 1
    assert "use --release-id" in capsys.readouterr().err


class _FakeConn:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _complete_args(tmp_path: Path) -> list[str]:
    out = tmp_path / "out"
    _todays_state(out)
    return [
        "--processed-dir",
        str(out),
        "--raw-dir",
        str(tmp_path / "raw"),
        "--release-id",
        "2026-11-10",
    ]


def test_main_connects_as_the_table_owner(tmp_path, monkeypatch, _cli, capsys):
    """CREATE TABLE ... PARTITION OF and TRUNCATE need the owner (episteme_sys_admin):
    the run and its advisory lock use the admin DSN, never the app pool."""
    guard_kw: dict = {}

    @contextlib.contextmanager
    def _guard(*_a, **kw):
        guard_kw.update(kw)
        yield _Handle()

    connects: list = []

    def _connect(dsn, **kw):
        connects.append((dsn, kw.get("autocommit")))
        return _FakeConn()

    seen: list = []

    def _snapshot(conn, release_id, **kw):
        seen.append((type(conn).__name__, release_id))
        return {
            "release_id": release_id,
            "partition": snap.partition_name(release_id),
            "rows": 5,
            "labels": 1,
            "replaced": False,
        }

    monkeypatch.setattr(snap, "stage_guard", _guard)
    monkeypatch.setattr(psycopg, "connect", _connect)
    monkeypatch.setattr(snap, "snapshot", _snapshot)
    assert snap.main(_complete_args(tmp_path)) == 0
    assert guard_kw["dsn"] == "ADMIN-DSN" and guard_kw["db_lock"] is True
    assert connects == [("ADMIN-DSN", False)]
    assert seen == [("_FakeConn", "2026-11-10")]
    assert "done release_id=2026-11-10" in capsys.readouterr().out


def test_main_passes_force_for_a_rerun_without_completeness_causes(tmp_path, monkeypatch, _cli):
    """--force --reason reaches snapshot() also when the load is complete: it may then
    allow the re-run of a release that a newer one follows (audited there)."""
    seen: list[dict] = []
    monkeypatch.setattr(psycopg, "connect", lambda dsn, **kw: _FakeConn())

    def _snapshot(conn, release_id, **kw):
        seen.append(kw)
        return {
            "release_id": release_id,
            "partition": "p",
            "rows": 1,
            "labels": 1,
            "replaced": True,
        }

    monkeypatch.setattr(snap, "snapshot", _snapshot)
    assert snap.main([*_complete_args(tmp_path), "--force", "--reason", "re-run R1"]) == 0
    assert (seen[0]["force_reason"], seen[0]["allow_rerun"], seen[0]["overridden"]) == (
        "re-run R1",
        True,
        None,
    )
    assert snap.main(_complete_args(tmp_path)) == 0
    assert (seen[1]["force_reason"], seen[1]["allow_rerun"]) == (None, False)


def test_main_exits_1_on_an_unusable_label(tmp_path, monkeypatch, _cli, capsys):
    monkeypatch.setattr(psycopg, "connect", lambda dsn, **kw: _FakeConn())

    def _snapshot(conn, release_id, **kw):
        secs = [{"loinc_code": "A", "title": None, "start_offset": 0, "end_offset": 1}]
        return snap.label_rows(release_id, "dailymed:abc", None, None, "x", secs)

    monkeypatch.setattr(snap, "snapshot", _snapshot)
    assert snap.main(_complete_args(tmp_path)) == 1
    assert "dailymed:abc: book_meta has no usable version" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# pg (run by the controller, not in the cloud sandbox)
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def _schema():
    dsn = os.environ.get("TEST_PG_DSN")
    if not dsn:
        pytest.skip("TEST_PG_DSN not set")
    if conninfo_to_dict(dsn).get("dbname") != "episteme_test":
        pytest.fail("TEST_PG_DSN does not target episteme_test; refusing to DROP SCHEMA")
    conn = psycopg.connect(dsn, autocommit=False)
    try:
        with conn.cursor() as cur:
            cur.execute("DROP SCHEMA IF EXISTS episteme CASCADE")
            cur.execute((REPO_ROOT / "src/episteme/data/db/extensions.sql").read_text("utf-8"))
            # schema.sql holds label_section_release (the 0020 mirror).
            cur.execute((REPO_ROOT / "src/episteme/data/db/schema.sql").read_text("utf-8"))
            for name in (
                "0002_container_and_book_parts.sql",
                "0010_regulatory_sources.sql",
                "0011_label_section_ordinal.sql",
            ):
                cur.execute((MIGRATIONS / name).read_text(encoding="utf-8"))
        conn.commit()
    finally:
        conn.close()


def _drop_partitions(cur) -> None:
    for parent in ("label_section_release", "label_release"):
        cur.execute(
            "SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid "
            "WHERE i.inhparent = %s::regclass",
            (f"episteme.{parent}",),
        )
        for (name,) in cur.fetchall():
            cur.execute(f'DROP TABLE episteme."{name}"')


@pytest.fixture
def db(_schema, pg_conn, monkeypatch, tmp_path):
    monkeypatch.setenv("EPISTEME_ACTOR", "test")
    monkeypatch.setenv("EPISTEME_PROCESSED_ROOT", str(tmp_path / "audit_root"))
    config.get_settings.cache_clear()
    with pg_conn.cursor() as cur:
        cur.execute("TRUNCATE episteme.label_section, episteme.label_substance")
        cur.execute("DELETE FROM episteme.article_body WHERE source IN ('dailymed', 'ema_epar')")
        cur.execute("DELETE FROM episteme.articles WHERE source IN ('dailymed', 'ema_epar')")
        cur.execute("DELETE FROM episteme.reg_release WHERE dataset = %s", (snap.DATASET,))
        _drop_partitions(cur)
    pg_conn.commit()
    yield pg_conn


def _nested_label(sid: str, version: int = 1, child: str = "Monitor liver tests.") -> bytes:
    return spl_xml(
        sid,
        version,
        sections=[
            section("34067-9", "1 INDICATIONS", ["Indicated for testing."]),
            section(
                "43685-7",
                "5 WARNINGS AND PRECAUTIONS",
                ["General warning."],
                children=[section("42229-5", "5.1 Liver", [child])],
            ),
            section("42229-5", None, ["Unclassified one."]),
            section("42229-5", None, ["Unclassified two."]),
        ],
    )


def _extract_and_load(conn, tmp_path: Path, labels: dict[str, bytes]) -> Path:
    raw, out = tmp_path / "raw", tmp_path / "out"
    outer_zip(raw / OUTER, {_member(s): inner_zip(x) for s, x in labels.items()})
    res = dm.extract_dailymed(raw, out, release_kinds=KINDS)
    dm._write_failed_inputs(out, res)
    for shard in sorted((out / "staging" / "dailymed").glob("*.parquet")):
        load_articles._pre_load(conn, "dailymed", shard)
        postgres_loader.load_source_file(conn, source="dailymed", staging_path=shard, run_id="t")
        conn.commit()
        write_marker(load_success_marker_path(out, "dailymed", shard.name), {"stats": {}})
    return out


def _snap(conn, *args, **kw):
    """``snapshot`` needs a connection with no open transaction (the reads of the test
    leave one open)."""
    conn.rollback()
    return snap.snapshot(conn, *args, **kw)


def _dailymed_section_rows(conn) -> int:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT count(*) FROM episteme.label_section s JOIN episteme.articles a "
            "ON a.id = s.article_id AND a.source = 'dailymed'"
        )
        return cur.fetchone()[0]


def _add_eu_label(conn) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO episteme.label_section (article_id, loinc_code, title, start_offset, "
            "end_offset, ordinal, product) VALUES "
            "('ema_epar:EMEA-H-C-000001', '4.4', 'Special warnings', 0, 10, 1, 'X'), "
            "('ema_epar:EMEA-H-C-000001', '4.8', 'Undesirable effects', 10, 20, 2, 'X')"
        )
    conn.commit()


def _partition_rows(conn, release_id: str) -> list[tuple]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT set_id, loinc_code, title_norm, occurrence, text_hash, spl_version, "
            "effective_date FROM episteme.label_section_release WHERE release_id = %s "
            "ORDER BY 1, 2, 3, 4",
            (release_id,),
        )
        return cur.fetchall()


def _label_partition_rows(conn, release_id: str) -> list[tuple]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT set_id, spl_version, effective_date, uniis FROM episteme.label_release "
            "WHERE release_id = %s ORDER BY 1",
            (release_id,),
        )
        return cur.fetchall()


def _current_links(conn) -> dict[str, list[str]]:
    """set_id -> the sorted distinct UNIIs of its DailyMed label_substance rows."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT substr(s.article_id, 10), array_agg(DISTINCT s.unii ORDER BY s.unii) "
            "FROM episteme.label_substance s WHERE s.article_id LIKE 'dailymed:%' "
            "AND coalesce(s.unii, '') <> '' GROUP BY 1"
        )
        return dict(cur.fetchall())


def _releases(conn) -> list[tuple]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT release_id, rows, status, is_latest FROM episteme.reg_release "
            "WHERE dataset = %s ORDER BY release_id",
            (snap.DATASET,),
        )
        return cur.fetchall()


def _audit_count(conn, release_id: str) -> int:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT count(*) FROM episteme._audit WHERE event_type = 'load_commit' AND object = %s",
            (f"dailymed snapshot {release_id}",),
        )
        return cur.fetchone()[0]


@pytest.mark.pg
def test_snapshot_writes_partition_and_release(db, tmp_path, monkeypatch):
    from episteme import audit_trail

    sids = [set_id("ab", 1), set_id("cd", 2)]
    _extract_and_load(db, tmp_path, {s: _nested_label(s) for s in sids})
    expected = _dailymed_section_rows(db)
    assert expected == 2 * 5

    # The commit fails after the audit row is written: no partition, no release, no audit.
    real_commit = audit_trail.commit

    def failing_commit(conn):
        raise RuntimeError("commit failed")

    monkeypatch.setattr(audit_trail, "commit", failing_commit)
    with pytest.raises(RuntimeError, match="commit failed"):
        _snap(db, "2026-11-10", batch_labels=1, run_id="t")
    db.rollback()
    with db.cursor() as cur:
        cur.execute("SELECT to_regclass('episteme.label_section_release_20261110')")
        assert cur.fetchone()[0] is None
        cur.execute("SELECT to_regclass('episteme.label_release_20261110')")
        assert cur.fetchone()[0] is None
    assert _releases(db) == [] and _audit_count(db, "2026-11-10") == 0

    monkeypatch.setattr(audit_trail, "commit", real_commit)
    res = _snap(db, "2026-11-10", batch_labels=1, run_id="t")
    assert (res["rows"], res["labels"], res["replaced"]) == (expected, 2, False)
    rows = _partition_rows(db, "2026-11-10")
    assert len(rows) == expected
    assert {r[0] for r in rows} == set(sids)
    assert {(r[1], r[2], r[3]) for r in rows if r[0] == sids[0]} == {
        ("34067-9", "indications", 1),
        ("43685-7", "warnings and precautions", 1),
        ("42229-5", "liver", 1),
        ("42229-5", "", 1),
        ("42229-5", "", 2),
    }
    with db.cursor() as cur:
        cur.execute(
            "SELECT title_norm, safety_loinc FROM episteme.label_section_release "
            "WHERE release_id = '2026-11-10' AND set_id = %s AND title_norm <> ''",
            (sids[0],),
        )
        # The W&P subsection carries the code of its safety ancestor.
        assert dict(cur.fetchall()) == {
            "indications": None,
            "warnings and precautions": "43685-7",
            "liver": "43685-7",
        }
    assert {(r[5], str(r[6])) for r in rows} == {(1, "2024-01-15")}
    # label_release: one row per label, with the UNIIs of its label_substance rows.
    labels = _label_partition_rows(db, "2026-11-10")
    links = _current_links(db)
    assert [lab[0] for lab in labels] == sorted(sids)
    assert all(links.get(lab[0]) for lab in labels)
    assert {lab[0]: lab[3] for lab in labels} == {s: links[s] for s in sids}
    assert {(lab[1], str(lab[2])) for lab in labels} == {(1, "2024-01-15")}
    assert (res["label_partition"], res["label_rows"]) == ("label_release_20261110", 2)
    assert res["label_uniis"] == sum(len(v) for v in links.values())
    assert _releases(db) == [("2026-11-10", expected, "loaded", True)]
    assert _audit_count(db, "2026-11-10") == 1
    with db.cursor() as cur:
        cur.execute(
            "SELECT rows_affected, new_value FROM episteme._audit WHERE event_type = "
            "'load_commit' AND object = 'dailymed snapshot 2026-11-10'"
        )
        n, new_value = cur.fetchone()
    assert n == expected and new_value["change_rule"] == snap.CHANGE_RULE
    # The hash in the table is the one of the pure function over the stored text.
    with db.cursor() as cur:
        cur.execute(
            "SELECT b.body_text FROM episteme.article_body b WHERE b.article_id = %s",
            (f"dailymed:{sids[0]}",),
        )
        body = cur.fetchone()[0]
        cur.execute(
            "SELECT loinc_code, title, start_offset, end_offset FROM episteme.label_section "
            "WHERE article_id = %s",
            (f"dailymed:{sids[0]}",),
        )
        secs = [
            dict(zip(("loinc_code", "title", "start_offset", "end_offset"), r, strict=True))
            for r in cur.fetchall()
        ]
    want = {
        (r["loinc_code"], r["title_norm"], r["occurrence"]): r["text_hash"]
        for r in snap.fingerprint(body, secs)
    }
    assert {(r[1], r[2], r[3]): r[4] for r in rows if r[0] == sids[0]} == want


@pytest.mark.pg
def test_snapshot_rerun_replaces_partition_only(db, tmp_path):
    sids = [set_id("ab", 1), set_id("cd", 2)]
    _extract_and_load(db, tmp_path, {s: _nested_label(s) for s in sids})
    _snap(db, "2026-11-10", batch_labels=1)
    first = _partition_rows(db, "2026-11-10")
    _snap(db, "2026-11-20", batch_labels=50)
    assert [r[0] for r in _releases(db)] == ["2026-11-10", "2026-11-20"]
    # The tables change; the same release is taken again: only its partition is replaced.
    with db.cursor() as cur:
        cur.execute(
            "DELETE FROM episteme.label_section WHERE article_id = %s AND title IS NULL",
            (f"dailymed:{sids[1]}",),
        )
    db.commit()
    first_labels = _label_partition_rows(db, "2026-11-10")
    # A label link that a later load drops: the new snapshot of 2026-11-20 holds the label
    # without it; 2026-11-10 keeps it.
    with db.cursor() as cur:
        cur.execute(
            "DELETE FROM episteme.label_substance WHERE article_id = %s", (f"dailymed:{sids[0]}",)
        )
    db.commit()
    res = _snap(db, "2026-11-20", batch_labels=50)
    assert res["replaced"] is True and res["previous_latest"] == "2026-11-20"
    assert _partition_rows(db, "2026-11-10") == first
    assert _label_partition_rows(db, "2026-11-10") == first_labels
    assert {lab[0]: lab[3] for lab in _label_partition_rows(db, "2026-11-20")}[sids[0]] == []
    second = _partition_rows(db, "2026-11-20")
    assert len(second) == len(first) - 2
    assert _releases(db) == [
        ("2026-11-10", len(first), "loaded", False),
        ("2026-11-20", len(second), "loaded", True),
    ]
    assert _audit_count(db, "2026-11-20") == 2


@pytest.mark.pg
def test_snapshot_refuses_older_release(db, tmp_path):
    sid = set_id("ab", 1)
    _extract_and_load(db, tmp_path, {sid: _nested_label(sid)})
    _snap(db, "2026-11-20", batch_labels=10)
    with pytest.raises(snap.SnapshotRefused, match="older than the newest kept release 2026-11-20"):
        _snap(db, "2026-11-10", batch_labels=10)
    db.rollback()
    with db.cursor() as cur:
        cur.execute("SELECT to_regclass('episteme.label_section_release_20261110')")
        assert cur.fetchone()[0] is None
    assert [r[0] for r in _releases(db)] == ["2026-11-20"]


@pytest.mark.pg
def test_snapshot_rerun_of_an_older_kept_release_needs_force(db, tmp_path):
    """A kept release that a newer one follows may have been cited: its re-run is refused,
    unless forced with a reason (force_override audit row); the newer release stays the
    latest. Its own release ids (2026-10-*): the audit rows of the other tests stay apart."""
    sid = set_id("ab", 1)
    _extract_and_load(db, tmp_path, {sid: _nested_label(sid)})
    _snap(db, "2026-10-10", batch_labels=10)
    _snap(db, "2026-10-20", batch_labels=10)
    first = _partition_rows(db, "2026-10-10")
    with pytest.raises(snap.SnapshotRefused, match="newer release 2026-10-20"):
        _snap(db, "2026-10-10", batch_labels=10)
    db.rollback()
    assert _partition_rows(db, "2026-10-10") == first
    with pytest.raises(ValueError, match="reason"):
        _snap(db, "2026-10-10", batch_labels=10, allow_rerun=True)
    db.rollback()
    res = _snap(
        db, "2026-10-10", batch_labels=10, allow_rerun=True, force_reason="parser fix", run_id="t"
    )
    assert res["replaced"] is True
    assert [(r[0], r[3]) for r in _releases(db)] == [("2026-10-10", False), ("2026-10-20", True)]
    with db.cursor() as cur:
        cur.execute(
            "SELECT reason, new_value FROM episteme._audit WHERE event_type = 'force_override' "
            "AND object = 'dailymed snapshot 2026-10-10' ORDER BY seq DESC LIMIT 1"
        )
        reason, new_value = cur.fetchone()
    assert reason == "parser fix"
    assert any("newer release 2026-10-20" in c for c in new_value["overridden"])
    # An older release that is not kept is refused even with force.
    with pytest.raises(snap.SnapshotRefused, match="older than the newest kept release"):
        _snap(db, "2026-10-01", batch_labels=10, allow_rerun=True, force_reason="x")
    db.rollback()


@pytest.mark.pg
def test_new_partitions_are_attached_with_the_parent_indexes(db, tmp_path):
    sid = set_id("ab", 1)
    _extract_and_load(db, tmp_path, {sid: _nested_label(sid)})
    _snap(db, "2026-11-10", batch_labels=10)
    with db.cursor() as cur:
        for part, n_idx in (("label_section_release_20261110", 2), ("label_release_20261110", 2)):
            cur.execute(
                "SELECT count(*) FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid "
                "WHERE c.relname = %s",
                (part,),
            )
            assert cur.fetchone()[0] == 1, part
            cur.execute(
                "SELECT count(*) FROM pg_indexes WHERE schemaname = 'episteme' AND tablename = %s",
                (part,),
            )
            assert cur.fetchone()[0] == n_idx, part
    db.rollback()


@pytest.mark.pg
def test_snapshot_refuses_incomplete_load(db, tmp_path, capsys):
    sid = set_id("ab", 1)
    out = _extract_and_load(db, tmp_path, {sid: _nested_label(sid), "bad": spl_xml("not-a-uuid")})
    raw = tmp_path / "raw"
    args = ["--processed-dir", str(out), "--raw-dir", str(raw), "--release-id", "2026-11-10"]
    assert snap.main(args) == 1
    err = capsys.readouterr().err
    assert "1 failed inputs; 0 are accepted" in err
    db.rollback()
    assert _releases(db) == []
    with db.cursor() as cur:
        cur.execute("SELECT to_regclass('episteme.label_section_release_20261110')")
        assert cur.fetchone()[0] is None
    # --force --reason goes on, with a force_override audit row.
    assert snap.main([*args, "--force", "--reason", "test override"]) == 0
    db.rollback()
    assert [r[0] for r in _releases(db)] == ["2026-11-10"]
    with db.cursor() as cur:
        cur.execute(
            "SELECT reason, new_value FROM episteme._audit WHERE event_type = 'force_override' "
            "AND object = 'dailymed snapshot 2026-11-10' ORDER BY seq DESC LIMIT 1"
        )
        reason, new_value = cur.fetchone()  # this test's row: the newest one
    assert reason == "test override"
    assert any("1 failed inputs" in c for c in new_value["overridden"])


@pytest.mark.pg
def test_eu_labels_not_fingerprinted(db, tmp_path):
    sid = set_id("ab", 1)
    _extract_and_load(db, tmp_path, {sid: _nested_label(sid)})
    _add_eu_label(db)
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO episteme.label_substance (article_id, unii) "
            "VALUES ('ema_epar:EMEA-H-C-000001', 'EUUNII0001')"
        )
    db.commit()
    res = _snap(db, "2026-11-10", batch_labels=10)
    assert res["rows"] == _dailymed_section_rows(db) == 5
    assert {r[0] for r in _partition_rows(db, "2026-11-10")} == {sid}
    labels = _label_partition_rows(db, "2026-11-10")
    assert [lab[0] for lab in labels] == [sid]
    assert "EUUNII0001" not in labels[0][3]


@pytest.mark.pg
def test_snapshot_label_without_sections_still_gets_a_label_row(db, tmp_path):
    sids = [set_id("ab", 1), set_id("cd", 2)]
    _extract_and_load(db, tmp_path, {s: _nested_label(s) for s in sids})
    with db.cursor() as cur:
        cur.execute(
            "DELETE FROM episteme.label_section WHERE article_id = %s", (f"dailymed:{sids[1]}",)
        )
    db.commit()
    res = _snap(db, "2026-11-10", batch_labels=1)
    assert (res["labels"], res["label_rows"]) == (1, 2)
    assert [lab[0] for lab in _label_partition_rows(db, "2026-11-10")] == sorted(sids)
