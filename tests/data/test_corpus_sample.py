import hashlib
import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from episteme.data import corpus_sample
from episteme.data.corpus_sample import (
    PartWriter,
    SourceBudget,
    eval_ngrams,
    materialize_sample,
    plan_budgets,
    sample_percent,
)
from episteme.data.curate.decontaminate_benchmarks import get_ngrams, normalize_text

FIXTURES = Path(__file__).resolve().parents[1] / "train" / "data"
CTX = (
    "Patients given the novel zorbinol compound showed a marked reduction "
    "in all cause mortality over twelve months"
)
LONG_ANSWER = (
    "The quintovar regimen lowered relapse rates in every age group studied across "
    "the three participating centres"
)
# MedMCQA items written to their own file (cop_base=1): question and options joined.
MM_LONG = {  # 10 + 4 = 14 words joined: 13-grams cross the question/options border
    "question": "Which of the following drugs is first line for absence seizures",
    "opa": "Ethosuximide",
    "opb": "Phenytoin",
    "opc": "Carbamazepine",
    "opd": "Gabapentin",
}
MM_SHORT = {  # 5 + 4 = 9 words joined: under 13, at least 8 -> 8-gram set
    "question": "Which nerve supplies the deltoid?",
    "opa": "Axillary",
    "opb": "Radial",
    "opc": "Ulnar",
    "opd": "Median",
}
MM_TINY = {"question": "Deltoid nerve?", "opa": "A", "opb": "B", "opc": "C", "opd": "D"}


def _joined(item):
    return " ".join([item["question"], item["opa"], item["opb"], item["opc"], item["opd"]])


@pytest.fixture
def eval_fixture_files(tmp_path):
    pq = json.loads((FIXTURES / "pubmedqa_ori_pqal.json").read_text(encoding="utf-8"))
    first = next(iter(pq))
    pq[first]["CONTEXTS"].append(CTX)
    pq[first]["LONG_ANSWER"] = LONG_ANSWER
    pq_path = tmp_path / "pubmedqa.json"
    pq_path.write_text(json.dumps(pq), encoding="utf-8")
    medqa = tmp_path / "medqa.jsonl"
    shutil.copy(FIXTURES / "medqa_4opt.jsonl", medqa)
    medmcqa = tmp_path / "medmcqa.jsonl"
    shutil.copy(FIXTURES / "medmcqa_dev.jsonl", medmcqa)
    return {"medqa": medqa, "medmcqa": medmcqa, "pubmedqa": pq_path}


def test_plan_budgets_normalises_and_skips_excluded():
    b, skipped = plan_budgets(
        {"pmc": 0.7, "openalex": 0.3, "dailymed": 0.1},
        1_000_000,
        overshoot=1.5,
        excluded=("dailymed",),
    )
    assert {x.source: x.words for x in b} == {"pmc": 1_050_000, "openalex": 450_000}
    assert skipped == ["dailymed"]


def test_plan_budgets_drops_zero_weights_and_needs_a_kept_weight():
    b, _ = plan_budgets({"a": 1.0, "b": 0.0}, 100, overshoot=1.0, excluded=())
    assert [x.source for x in b] == ["a"]
    with pytest.raises(ValueError):
        plan_budgets({"dailymed": 1.0}, 100, overshoot=1.0, excluded=("dailymed",))


def test_sample_percent_bad_stats_name_the_problem():
    with pytest.raises(ValueError, match="est_rows"):
        sample_percent(1000, 0, 100.0)
    with pytest.raises(ValueError, match="mean_words"):
        sample_percent(1000, 10, 0.0)


def test_sample_percent_caps_at_100_and_floors():
    assert sample_percent(10**12, 10, 10.0) == 100.0
    assert sample_percent(1, 10**9, 1000.0) == 0.0001
    # No safety margin: the whole sample is read (I1).
    assert sample_percent(500, 1000, 1.0) == pytest.approx(50.0)


def test_eval_ngrams_needs_all_three(tmp_path):
    with pytest.raises(ValueError):
        eval_ngrams({"medqa": tmp_path / "x.jsonl"})


def test_eval_ngrams_includes_pubmedqa_contexts(eval_fixture_files):
    ev = eval_ngrams(eval_fixture_files)
    assert get_ngrams(normalize_text(CTX), 13) <= ev.grams
    assert set(ev.hashes) == {"medqa", "medmcqa", "pubmedqa"}
    p = eval_fixture_files["medqa"]
    assert ev.hashes["medqa"] == hashlib.sha256(p.read_bytes()).hexdigest()


def test_eval_ngrams_includes_pubmedqa_long_answer(eval_fixture_files):
    ev = eval_ngrams(eval_fixture_files)
    assert get_ngrams(normalize_text(LONG_ANSWER), 13) <= ev.grams


def _medmcqa_file(tmp_path, items):
    path = tmp_path / "mm_items.jsonl"
    lines = [json.dumps({"id": f"x{i}", "cop": 1, **it}) for i, it in enumerate(items)]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_eval_ngrams_joins_options_and_keeps_short_items(tmp_path, eval_fixture_files):
    files = {**eval_fixture_files, "medmcqa": _medmcqa_file(tmp_path, [MM_LONG, MM_SHORT, MM_TINY])}
    ev = eval_ngrams(files)
    # Question (10 words) alone gives no 13-gram; joined with the options it does.
    assert get_ngrams(normalize_text(_joined(MM_LONG)), 13) <= ev.grams
    # 9 words joined: its 8-grams go into the short set.
    assert get_ngrams(normalize_text(_joined(MM_SHORT)), 8) <= ev.short_grams
    # Under 8 words: not checked, counted.
    assert ev.unchecked == {"medqa": 0, "medmcqa": 1, "pubmedqa": 0}


# --- Task 2: sampled streaming writer -------------------------------------------------


def test_part_writer_rolls_parts(tmp_path):
    w = PartWriter(tmp_path / "source=pmc", part_rows=2)
    for i in range(5):
        w.add(("t w x", "pmc", 2020, f"id{i}", None, None, "CC BY", f"h{i}"))
    paths = w.close()
    assert [p.name for p in paths] == ["part-000.parquet", "part-001.parquet", "part-002.parquet"]
    assert all(p.parent.name == "year=2020" for p in paths)


def test_part_writer_schema_is_stable_with_null_columns(tmp_path):
    import pyarrow.parquet as pq

    w = PartWriter(tmp_path / "source=pmc", part_rows=1)
    w.add(("a b", "pmc", 2020, "i1", None, None, "CC BY", "h1"))
    w.add(("a b", "pmc", 2020, "i2", "123", "10.1/x", "CC BY", "h2"))
    first, second = w.close()
    assert pq.read_schema(first) == pq.read_schema(second)
    assert str(pq.read_schema(first).field("pmid").type) == "string"


def test_part_writer_flushes_largest_buffer_at_byte_cap(tmp_path):
    import pyarrow.parquet as pq

    # Unequal buffers: 2001 holds one small row, 2000 grows; no buffer reaches part_rows.
    out = tmp_path / "source=pmc"
    w = PartWriter(out, part_rows=1_000, part_bytes=100)
    w.add(("y" * 5, "pmc", 2001, "small", None, None, "CC BY", "hs"))
    for i in range(3):
        w.add(("x" * 30, "pmc", 2000, f"id{i}", None, None, "CC BY", f"h{i}"))
    assert not list(out.glob("year=*/part-*.parquet"))  # 95 bytes: under the cap
    w.add(("x" * 30, "pmc", 2000, "id3", None, None, "CC BY", "h3"))  # 125 bytes: over
    # The largest buffer (2000, 120 bytes) is written first; the small 2001 buffer stays.
    assert [p.relative_to(out).as_posix() for p in out.glob("year=*/part-*.parquet")] == [
        "year=2000/part-000.parquet"
    ]
    assert pq.read_metadata(out / "year=2000" / "part-000.parquet").num_rows == 4
    assert w.buffered_bytes == 5
    paths = w.close()
    assert sum(pq.read_metadata(p).num_rows for p in paths) == 5


def test_part_writer_bounds_row_groups(tmp_path):
    import pyarrow.parquet as pq

    w = PartWriter(tmp_path / "source=pmc", part_rows=100, row_group_rows=2)
    for i in range(5):
        w.add(("a b", "pmc", 2020, f"id{i}", None, None, "CC BY", f"h{i}"))
    (path,) = w.close()
    meta = pq.ParquetFile(path).metadata
    sizes = [meta.row_group(i).num_rows for i in range(meta.num_row_groups)]
    assert all(n <= 2 for n in sizes), sizes
    assert sum(sizes) == 5


def _settings(**kw):
    base = {
        "corpus_pilot_percent": 0.05,
        "corpus_pilot_min_rows": 1,
        "corpus_cursor_rows": 10,
        "corpus_part_rows": 3,
        "corpus_part_bytes": 256 * 1024 * 1024,
        "corpus_row_group_rows": 2048,
        "corpus_overshoot": 1.5,
        "corpus_excluded_sources": ("dailymed",),
    }
    base.update(kw)
    return SimpleNamespace(**base)


def _row(i, text, source="pmc", year=2020):
    return (f"id{i}", source, year, None, None, "CC BY", f"h{i}", text)


def _unique_rows(n, words=10, source="pmc"):
    """``n`` rows of ``words`` words, no word shared between rows (no near-dups)."""
    return [_row(i, " ".join(f"r{i}w{j}" for j in range(words)), source) for i in range(n)]


@pytest.fixture(autouse=True)
def _actor(monkeypatch):
    """The audit actor check (``audit_trail.require_actor``) passes unless a test says no."""
    monkeypatch.setattr(corpus_sample.audit_trail, "require_actor", lambda: "test-actor")


@pytest.fixture
def audit_events(monkeypatch):
    events = []
    monkeypatch.setattr(
        corpus_sample.audit_trail, "record", lambda *a, **k: events.append((a, k)) or "h"
    )
    return events


def _fake_iter(rows, *, crash_after=None):
    """A fake ``_iter_sample``: every call (pilot and main) yields ``rows``; the main
    read (not the pilot) raises after ``crash_after`` rows when set."""
    calls = []

    def fake(conn, source, percent, seed, settings):
        calls.append(percent)
        is_main = len(calls) > 1
        for k, r in enumerate(rows):
            if is_main and crash_after is not None and k == crash_after:
                raise RuntimeError("simulated crash")
            yield r

    fake.calls = calls
    return fake


def _run(
    tmp_path,
    budget_words=50,
    *,
    seed=1,
    force_sources=(),
    grams=frozenset(),
    short_grams=frozenset(),
    unchecked=None,
    settings=None,
):
    return materialize_sample(
        None,
        out_root=tmp_path,
        run_id="t1",
        budgets=[SourceBudget("pmc", 1.0, budget_words)],
        eval_grams=set(grams),
        eval_short_grams=set(short_grams),
        eval_unchecked=unchecked,
        eval_hashes={"medqa": "a", "medmcqa": "b", "pubmedqa": "c"},
        settings=settings or _settings(),
        seed=seed,
        force_sources=force_sources,
    )


def _kept_ids(tmp_path, source="pmc"):
    import pyarrow.parquet as pq

    ids = []
    for p in sorted((tmp_path / "pretrain" / f"source={source}").glob("year=*/part-*.parquet")):
        ids += pq.read_table(p).column("id").to_pylist()
    return ids


def test_contaminated_row_dropped(tmp_path, monkeypatch, audit_events):
    grams = get_ngrams(normalize_text(CTX), 13)
    rows = _unique_rows(3) + [_row(99, "Background text. " + CTX + " More text here.")]
    monkeypatch.setattr(corpus_sample, "_iter_sample", _fake_iter(rows))
    res = _run(tmp_path, budget_words=10_000, grams=grams)
    assert res["pmc"]["dropped_contam"] == 1
    assert res["pmc"]["rows_kept"] == 3
    assert "id99" not in _kept_ids(tmp_path)


def test_short_item_row_dropped_and_unchecked_in_manifest(tmp_path, monkeypatch, audit_events):
    short = get_ngrams(normalize_text(_joined(MM_SHORT)), 8)
    hit = "Case notes. " + _joined(MM_SHORT) + " Follow up in clinic."
    rows = _unique_rows(3) + [_row(98, hit)]
    monkeypatch.setattr(corpus_sample, "_iter_sample", _fake_iter(rows))
    res = _run(tmp_path, budget_words=10_000, short_grams=short, unchecked={"medmcqa": 6})
    assert res["pmc"]["dropped_contam"] == 1
    assert "id98" not in _kept_ids(tmp_path)
    manifest = json.loads(corpus_sample.manifest_path(tmp_path, "t1").read_text("utf-8"))
    assert manifest["eval_unchecked"] == {"medmcqa": 6}


def test_duplicate_row_dropped(tmp_path, monkeypatch, audit_events):
    text = " ".join(f"word{j}" for j in range(40))
    rows = [_row(1, text), _row(2, text)]
    monkeypatch.setattr(corpus_sample, "_iter_sample", _fake_iter(rows))
    res = _run(tmp_path, budget_words=10_000)
    assert res["pmc"]["dropped_dup"] == 1
    assert res["pmc"]["rows_kept"] == 1
    assert _kept_ids(tmp_path) == ["id1"]


def test_whole_sample_read_past_budget(tmp_path, monkeypatch, audit_events):
    # No stop at the budget: a stop would drop the physical tail of the sample (I1).
    monkeypatch.setattr(corpus_sample, "_iter_sample", _fake_iter(_unique_rows(100)))
    res = _run(tmp_path, budget_words=50)
    assert res["pmc"]["rows_read"] == 100
    assert res["pmc"]["rows_kept"] == 100
    assert res["pmc"]["words_kept"] == 1000
    assert res["pmc"]["shortfall_words"] == 0
    assert len(_kept_ids(tmp_path)) == 100
    assert len(audit_events) == 1
    assert audit_events[0][0][0] == "corpus_materialize"


def test_shortfall_recorded(tmp_path, monkeypatch, audit_events):
    monkeypatch.setattr(corpus_sample, "_iter_sample", _fake_iter(_unique_rows(3)))
    res = _run(tmp_path, budget_words=50)
    assert res["pmc"]["words_kept"] == 30
    assert res["pmc"]["shortfall_words"] == 20
    manifest = json.loads(corpus_sample.manifest_path(tmp_path, "t1").read_text("utf-8"))
    assert manifest["kind"] == "corpus"
    assert manifest["sources"]["pmc"]["shortfall_words"] == 20
    assert manifest["config"]["eval_hashes"] == {"medqa": "a", "medmcqa": "b", "pubmedqa": "c"}


def test_pilot_never_written_and_percent_from_pilot(tmp_path, monkeypatch, audit_events):
    fake = _fake_iter(_unique_rows(4))
    monkeypatch.setattr(corpus_sample, "_iter_sample", fake)
    res = _run(tmp_path, budget_words=10_000)
    assert fake.calls[0] == 0.05
    # est_rows = 4 / (0.05 / 100) = 8000, mean 10 words -> capped percent below 100
    assert res["pmc"]["sample_percent"] == pytest.approx(sample_percent(10_000, 8000, 10.0))
    assert fake.calls[1] == res["pmc"]["sample_percent"]
    assert sorted(_kept_ids(tmp_path)) == ["id0", "id1", "id2", "id3"]


def test_zero_pilot_rows_at_100_percent_names_source(tmp_path, monkeypatch, audit_events):
    fake = _fake_iter([])
    monkeypatch.setattr(corpus_sample, "_iter_sample", fake)
    with pytest.raises(ValueError, match="pmc") as e:
        _run(tmp_path)
    # The pilot escalated x10 up to 100 percent before it gave up.
    assert fake.calls == pytest.approx([0.05, 0.5, 5.0, 50.0, 100.0])
    assert "100 percent" in str(e.value)


def test_pilot_escalates_until_min_rows(tmp_path, monkeypatch, audit_events):
    calls = []
    rows = _unique_rows(10)

    def fake(conn, source, percent, seed, settings):
        calls.append(percent)
        if percent >= 5:  # a rare source: no row in the small pilots
            yield from rows

    monkeypatch.setattr(corpus_sample, "_iter_sample", fake)
    res = _run(tmp_path, budget_words=10_000, settings=_settings(corpus_pilot_min_rows=5))
    assert calls[:3] == pytest.approx([0.05, 0.5, 5.0])
    assert len(calls) == 4  # three pilots, one main read
    marker = json.loads((tmp_path / "pretrain" / "source=pmc" / "_DONE.json").read_text("utf-8"))
    assert marker["pilot_percent"] == pytest.approx(5.0)
    assert marker["pilot_rows"] == 10
    assert res["pmc"]["est_rows"] == 200


def test_pilot_stops_at_100_percent_with_few_rows(tmp_path, monkeypatch, audit_events):
    fake = _fake_iter(_unique_rows(3))
    monkeypatch.setattr(corpus_sample, "_iter_sample", fake)
    res = _run(tmp_path, budget_words=10_000, settings=_settings(corpus_pilot_min_rows=200))
    assert fake.calls[:5] == pytest.approx([0.05, 0.5, 5.0, 50.0, 100.0])
    assert res["pmc"]["pilot_rows"] == 3
    assert res["pmc"]["rows_kept"] == 3


def test_excluded_source_refused(tmp_path, monkeypatch, audit_events):
    monkeypatch.setattr(corpus_sample, "_iter_sample", _fake_iter(_unique_rows(3)))
    with pytest.raises(ValueError, match="dailymed"):
        materialize_sample(
            None,
            out_root=tmp_path,
            run_id="t1",
            budgets=[SourceBudget("dailymed", 1.0, 50)],
            eval_grams=set(),
            eval_hashes={},
            settings=_settings(),
        )


def test_rerun_skips_done_and_refuses_changed_hash(tmp_path, monkeypatch, audit_events):
    monkeypatch.setattr(corpus_sample, "_iter_sample", _fake_iter(_unique_rows(10)))
    first = _run(tmp_path, budget_words=50)
    done = tmp_path / "pretrain" / "source=pmc" / "_DONE.json"
    marker = json.loads(done.read_text("utf-8"))
    assert marker["rows_kept"] == 10
    assert set(marker) >= {
        "config_hash",
        "rows_read",
        "rows_kept",
        "dropped_dup",
        "dropped_contam",
        "words_kept",
        "shortfall_words",
        "sample_percent",
    }

    second_iter = _fake_iter(_unique_rows(10))
    monkeypatch.setattr(corpus_sample, "_iter_sample", second_iter)
    second = _run(tmp_path, budget_words=50)
    assert second_iter.calls == []  # skipped: no pilot, no read
    assert second["pmc"]["status"] == "skipped_done"
    assert second["pmc"]["rows_kept"] == first["pmc"]["rows_kept"]

    with pytest.raises(ValueError, match="--force-source pmc"):
        _run(tmp_path, budget_words=50, seed=2)

    redo = _run(tmp_path, budget_words=50, seed=2, force_sources=("pmc",))
    assert redo["pmc"]["status"] == "written"
    assert json.loads(done.read_text("utf-8"))["config_hash"] != marker["config_hash"]


def test_force_source_redoes_a_done_source_with_the_same_hash(tmp_path, monkeypatch, audit_events):
    # The shortfall recovery path: raise an unhashed pilot knob, redo one source (I4).
    monkeypatch.setattr(corpus_sample, "_iter_sample", _fake_iter(_unique_rows(3)))
    _run(tmp_path, budget_words=50)
    again = _fake_iter(_unique_rows(6))
    monkeypatch.setattr(corpus_sample, "_iter_sample", again)
    res = _run(tmp_path, budget_words=50, force_sources=("pmc",))
    assert again.calls  # read again
    assert res["pmc"]["status"] == "written"
    assert res["pmc"]["rows_kept"] == 6


def test_force_source_unknown_name_refused(tmp_path, monkeypatch, audit_events):
    monkeypatch.setattr(corpus_sample, "_iter_sample", _fake_iter(_unique_rows(3)))
    with pytest.raises(ValueError, match="pcm"):
        _run(tmp_path, budget_words=50, force_sources=("pcm",))


def test_rename_failure_keeps_finished_tmp_and_rerun_finishes(tmp_path, monkeypatch, audit_events):
    monkeypatch.setattr(corpus_sample, "_iter_sample", _fake_iter(_unique_rows(3)))
    monkeypatch.setattr(corpus_sample, "_RENAME_WAIT_S", 0.0)
    tries = []

    def locked(src, dst):
        tries.append(src)
        raise PermissionError("file in use")

    monkeypatch.setattr(corpus_sample, "_rename", locked)
    with pytest.raises(RuntimeError, match="run again"):
        _run(tmp_path, budget_words=10_000)
    assert len(tries) == corpus_sample._RENAME_TRIES
    pretrain = tmp_path / "pretrain"
    assert (pretrain / ".tmp-source=pmc" / "_DONE.json").is_file()
    assert list((pretrain / ".tmp-source=pmc").glob("year=*/part-*.parquet"))
    assert not (pretrain / "source=pmc").exists()

    monkeypatch.setattr(corpus_sample, "_rename", lambda src, dst: src.rename(dst))

    def no_read(*a, **k):
        raise AssertionError("the finished source must not be read again")

    monkeypatch.setattr(corpus_sample, "_iter_sample", no_read)
    res = _run(tmp_path, budget_words=10_000)
    assert res["pmc"]["status"] == "skipped_done"
    assert not (pretrain / ".tmp-source=pmc").exists()
    assert sorted(_kept_ids(tmp_path)) == ["id0", "id1", "id2"]


def test_failed_delete_of_old_final_never_looks_done(tmp_path, monkeypatch, audit_events):
    # A forced redo with the same hash; the delete of the old folder stops halfway.
    monkeypatch.setattr(corpus_sample, "_iter_sample", _fake_iter(_unique_rows(3)))
    _run(tmp_path, budget_words=10_000)
    rows = [_row(i, " ".join(f"n{i}w{j}" for j in range(10))) for i in range(10, 14)]
    monkeypatch.setattr(corpus_sample, "_iter_sample", _fake_iter(rows))
    real_rmtree = shutil.rmtree
    final = tmp_path / "pretrain" / "source=pmc"

    def half_rmtree(path, *a, **k):
        if Path(path) == final:
            next(final.glob("year=*/part-*.parquet")).unlink()
            raise PermissionError("file in use")
        return real_rmtree(path, *a, **k)

    monkeypatch.setattr(corpus_sample.shutil, "rmtree", half_rmtree)
    with pytest.raises(PermissionError):
        _run(tmp_path, budget_words=10_000, force_sources=("pmc",))
    monkeypatch.setattr(corpus_sample.shutil, "rmtree", real_rmtree)

    def no_read(*a, **k):
        raise AssertionError("the finished source must not be read again")

    monkeypatch.setattr(corpus_sample, "_iter_sample", no_read)
    res = _run(tmp_path, budget_words=10_000)
    assert res["pmc"]["status"] == "skipped_done"
    assert sorted(_kept_ids(tmp_path)) == ["id10", "id11", "id12", "id13"]
    assert not (tmp_path / "pretrain" / ".tmp-source=pmc").exists()


@pytest.mark.parametrize("bad", ["../x", "a/b", "a\\b", "PMC", "", "pmc "])
def test_unsafe_source_names_refused(tmp_path, monkeypatch, audit_events, bad):
    monkeypatch.setattr(corpus_sample, "_iter_sample", _fake_iter(_unique_rows(3)))
    with pytest.raises(ValueError, match="source name"):
        plan_budgets({bad: 1.0}, 100, overshoot=1.0, excluded=())
    with pytest.raises(ValueError, match="source name"):
        materialize_sample(
            None,
            out_root=tmp_path,
            run_id="t1",
            budgets=[SourceBudget(bad, 1.0, 50)],
            eval_grams=set(),
            eval_hashes={},
            settings=_settings(),
        )
    assert not (tmp_path / "pretrain").exists()


def test_sampled_unsafe_source_name_exits_2(cli, capsys):
    cli["weights"].clear()
    cli["weights"]["../x"] = 1.0
    assert cli["main"](["--sampled", "--target-words", "1000", "--mock-eval"]) == 2
    assert "source name" in capsys.readouterr().err
    assert cli["calls"] == []


def test_end_read_error_has_no_dsn():
    import psycopg

    class Bad:
        def rollback(self):
            raise psycopg.OperationalError("connection to postgresql://u:secret@host/db lost")

    with pytest.raises(RuntimeError) as e:
        corpus_sample._end_read(Bad())
    assert "secret" not in str(e.value)


def test_crash_leaves_no_partial_parts(tmp_path, monkeypatch, audit_events):
    settings = _settings(corpus_part_rows=2)
    monkeypatch.setattr(corpus_sample, "_iter_sample", _fake_iter(_unique_rows(10), crash_after=6))
    with pytest.raises(RuntimeError, match="simulated crash"):
        _run(tmp_path, budget_words=10_000, settings=settings)
    pretrain = tmp_path / "pretrain"
    assert not (pretrain / "source=pmc").exists()
    assert audit_events == []
    assert not corpus_sample.manifest_path(tmp_path, "t1").exists()

    monkeypatch.setattr(corpus_sample, "_iter_sample", _fake_iter(_unique_rows(10)))
    res = _run(tmp_path, budget_words=10_000, settings=settings)
    assert res["pmc"]["rows_kept"] == 10
    assert not (pretrain / ".tmp-source=pmc").exists()
    assert sorted(_kept_ids(tmp_path)) == sorted(f"id{i}" for i in range(10))


def test_stale_final_dir_without_marker_is_redone(tmp_path, monkeypatch, audit_events):
    stale = tmp_path / "pretrain" / "source=pmc" / "year=1999"
    stale.mkdir(parents=True)
    (stale / "part-000.parquet").write_bytes(b"junk")
    monkeypatch.setattr(corpus_sample, "_iter_sample", _fake_iter(_unique_rows(3)))
    res = _run(tmp_path, budget_words=10_000)
    assert res["pmc"]["status"] == "written"
    assert not stale.exists()


def test_done_source_reindexed_for_cross_source_dedup(tmp_path, monkeypatch, audit_events):
    text = " ".join(f"shared{j}" for j in range(40))
    budgets = [SourceBudget("pmc", 0.5, 10_000), SourceBudget("openalex", 0.5, 10_000)]

    def fake(conn, source, percent, seed, settings):
        yield _row(1 if source == "pmc" else 2, text, source)

    monkeypatch.setattr(corpus_sample, "_iter_sample", fake)
    kw = dict(
        out_root=tmp_path,
        run_id="t1",
        budgets=budgets,
        eval_grams=set(),
        eval_hashes={},
        settings=_settings(),
    )
    first = materialize_sample(None, **kw)
    assert first["openalex"]["dropped_dup"] == 1
    # Kill openalex's output: a rerun redoes it with pmc's rows still in the index.
    shutil.rmtree(tmp_path / "pretrain" / "source=openalex")
    second = materialize_sample(None, **kw)
    assert second["pmc"]["status"] == "skipped_done"
    assert second["openalex"]["dropped_dup"] == 1
    assert second["openalex"]["rows_kept"] == 0


def test_done_hash_is_per_source(tmp_path, monkeypatch, audit_events):
    def fake(conn, source, percent, seed, settings):
        base = 0 if source == "pmc" else 100
        for i in range(3):
            yield _row(base + i, " ".join(f"{source}{i}w{j}" for j in range(10)), source)

    monkeypatch.setattr(corpus_sample, "_iter_sample", fake)

    def run(openalex_weight, force_sources=()):
        return materialize_sample(
            None,
            out_root=tmp_path,
            run_id="t1",
            budgets=[
                SourceBudget("pmc", 0.7, 10_000),
                SourceBudget("openalex", openalex_weight, 10_000),
            ],
            eval_grams=set(),
            eval_hashes={},
            settings=_settings(),
            force_sources=force_sources,
        )

    run(0.3)
    with pytest.raises(ValueError, match="openalex") as e:
        run(0.5)
    assert "'pmc'" not in str(e.value)
    res = run(0.5, force_sources=("openalex",))
    assert res["pmc"]["status"] == "skipped_done"
    assert res["openalex"]["status"] == "written"


# --- Task 3: transaction, error handling, key names, CLI ------------------------------


class _Conn:
    def __init__(self, autocommit=False, database="episteme_test"):
        self.autocommit = autocommit
        self.database = database
        self.events = []

    def execute(self, sql, params=None):
        assert sql.strip().lower() == "select current_database()"
        return SimpleNamespace(fetchone=lambda: (self.database,))

    def rollback(self):
        self.events.append("rollback")

    def commit(self):
        self.events.append("commit")


def test_each_source_read_ends_its_transaction(tmp_path, monkeypatch, audit_events):
    conn = _Conn()

    def fake(c, source, percent, seed, settings):
        c.events.append("read_start")
        yield from _unique_rows(3)
        c.events.append("read_end")

    monkeypatch.setattr(corpus_sample, "_iter_sample", fake)
    materialize_sample(
        conn,
        out_root=tmp_path,
        run_id="t1",
        budgets=[SourceBudget("pmc", 1.0, 10_000)],
        eval_grams=set(),
        eval_hashes={},
        settings=_settings(),
    )
    # Pilot read, main read, then the rollback after the main read is complete and
    # before the audit write; the caller commits the audit.
    assert conn.events == ["read_start", "read_end", "read_start", "read_end", "rollback"]
    assert len(audit_events) == 1


def test_autocommit_connection_refused_for_named_cursor():
    conn = _Conn(autocommit=True)
    with pytest.raises(RuntimeError, match="autocommit"):
        list(corpus_sample._iter_sample(conn, "pmc", 1.0, 1, _settings()))


def test_audit_error_has_no_dsn(tmp_path, monkeypatch):
    import psycopg

    monkeypatch.setattr(corpus_sample, "_iter_sample", _fake_iter(_unique_rows(3)))

    def boom(*a, **k):
        raise psycopg.OperationalError("connection to postgresql://u:secret@host/db failed")

    monkeypatch.setattr(corpus_sample.audit_trail, "record", boom)
    with pytest.raises(RuntimeError) as e:
        _run(tmp_path, budget_words=10_000)
    assert "secret" not in str(e.value)
    assert "postgresql://" not in str(e.value)
    assert "audit" in str(e.value)


def test_excluded_skips_named_in_manifest(tmp_path, monkeypatch, audit_events):
    monkeypatch.setattr(corpus_sample, "_iter_sample", _fake_iter(_unique_rows(3)))
    materialize_sample(
        None,
        out_root=tmp_path,
        run_id="t1",
        budgets=[SourceBudget("pmc", 1.0, 10_000)],
        eval_grams=set(),
        eval_hashes={},
        settings=_settings(),
        skipped_excluded=["dailymed"],
    )
    doc = json.loads(corpus_sample.manifest_path(tmp_path, "t1").read_text(encoding="utf-8"))
    assert doc["skipped_excluded"] == ["dailymed"]


def test_eval_ngrams_error_names_missing_and_extra(tmp_path):
    with pytest.raises(ValueError, match=r"missing.*pubmedqa") as e:
        eval_ngrams({"medqa": tmp_path / "a", "medmcqa": tmp_path / "b", "other": tmp_path / "c"})
    assert "other" in str(e.value)


def _cli_settings(tmp_path, weights):
    return SimpleNamespace(
        corpus_root=tmp_path,
        run_id="cli1",
        sft_mix_weights=weights,
        corpus_overshoot=1.5,
        corpus_excluded_sources=("dailymed",),
    )


@pytest.fixture
def cli(tmp_path, monkeypatch):
    import contextlib

    from episteme.data import corpus_materializer

    state = {"weights": {"pmc": 0.7, "openalex": 0.3, "dailymed": 0.1}, "calls": []}
    monkeypatch.setattr(
        "episteme.config.get_settings", lambda: _cli_settings(tmp_path, state["weights"])
    )
    conn = _Conn()

    @contextlib.contextmanager
    def fake_connection():
        yield conn

    monkeypatch.setattr("episteme.data.db.connection.connection", fake_connection)

    def fake_materialize(c, **kw):
        state["calls"].append(kw)
        return {
            "pmc": {
                "status": "written",
                "rows_read": 5,
                "rows_kept": 4,
                "dropped_dup": 1,
                "dropped_contam": 0,
                "words_kept": 40,
                "budget_words": 40,
                "shortfall_words": 0,
            }
        }

    monkeypatch.setattr(corpus_sample, "materialize_sample", fake_materialize)
    state["conn"] = conn
    state["main"] = corpus_materializer.main
    return state


def _eval_args(files):
    out = []
    for k, v in files.items():
        out += ["--eval-file", f"{k}={v}"]
    return out


def test_sampled_requires_eval_files(cli, capsys):
    assert cli["main"](["--sampled", "--target-words", "1000"]) == 2
    assert "--eval-file" in capsys.readouterr().err
    assert cli["calls"] == []


def test_sampled_requires_weights(cli, capsys):
    cli["weights"].clear()
    assert cli["main"](["--sampled", "--target-words", "1000", "--mock-eval"]) == 2
    assert "EPISTEME_SFT_MIX_WEIGHTS" in capsys.readouterr().err
    assert cli["calls"] == []


def test_sampled_requires_target_words(cli, capsys):
    assert cli["main"](["--sampled", "--mock-eval"]) == 2
    assert "--target-words" in capsys.readouterr().err


def test_sampled_routes_to_materialize_sample(cli, eval_fixture_files, tmp_path, capsys):
    argv = ["--sampled", "--target-words", "1000", "--seed", "7", "--force"]
    argv += _eval_args(eval_fixture_files)
    assert cli["main"](argv) == 0
    (kw,) = cli["calls"]
    assert {b.source: b.words for b in kw["budgets"]} == {"pmc": 1050, "openalex": 450}
    assert kw["skipped_excluded"] == ["dailymed"]
    assert kw["seed"] == 7
    # --force alone redoes every source.
    assert tuple(kw["force_sources"]) == ("pmc", "openalex")
    assert kw["out_root"] == tmp_path
    assert kw["run_id"] == "cli1"
    assert set(kw["eval_hashes"]) == {"medqa", "medmcqa", "pubmedqa"}
    assert kw["eval_grams"]
    assert kw["eval_short_grams"]  # the fixture MedMCQA items are under 13 words joined
    assert set(kw["eval_unchecked"]) == {"medqa", "medmcqa", "pubmedqa"}
    assert cli["conn"].events == ["commit"]
    out = capsys.readouterr().out
    assert "pmc" in out and "manifest" in out
    assert str(corpus_sample.manifest_path(tmp_path, "cli1")) in out


def test_sampled_mock_eval_needs_no_files(cli):
    assert cli["main"](["--sampled", "--target-words", "1000", "--mock-eval"]) == 0
    (kw,) = cli["calls"]
    assert kw["eval_grams"]
    assert "mock" in kw["eval_hashes"]


def test_sampled_passes_cop_base(cli, monkeypatch, eval_fixture_files):
    seen = {}

    def fake_eval(files, *, cop_base=1, **kw):
        seen.update(files=files, cop_base=cop_base)
        return corpus_sample.EvalNgrams(
            grams={("a",) * 13},
            short_grams=set(),
            hashes={k: "h" for k in files},
            unchecked={k: 0 for k in files},
        )

    monkeypatch.setattr(corpus_sample, "eval_ngrams", fake_eval)
    argv = ["--sampled", "--target-words", "1000", "--cop-base", "0"]
    assert cli["main"](argv + _eval_args(eval_fixture_files)) == 0
    assert seen["cop_base"] == 0
    assert set(seen["files"]) == {"medqa", "medmcqa", "pubmedqa"}


def test_sampled_force_source_names_sources(cli, eval_fixture_files):
    argv = ["--sampled", "--target-words", "1000", "--force-source", "openalex"]
    assert cli["main"](argv + _eval_args(eval_fixture_files)) == 0
    (kw,) = cli["calls"]
    assert tuple(kw["force_sources"]) == ("openalex",)


def test_sampled_no_force_redoes_nothing(cli):
    assert cli["main"](["--sampled", "--target-words", "1000", "--mock-eval"]) == 0
    (kw,) = cli["calls"]
    assert tuple(kw["force_sources"]) == ()


def test_sampled_unknown_force_source_refused(cli, capsys):
    argv = ["--sampled", "--target-words", "1000", "--mock-eval", "--force-source", "pcm"]
    assert cli["main"](argv) == 2
    assert "pcm" in capsys.readouterr().err
    assert cli["calls"] == []


@pytest.mark.parametrize(
    ("extra", "flag"),
    [
        (["--pg-dsn", "postgresql://x/episteme_test"], "--pg-dsn"),
        (["--no-sample-only"], "--no-sample-only"),
    ],
)
def test_sampled_refuses_flags_of_the_old_path(cli, capsys, extra, flag):
    argv = ["--sampled", "--target-words", "1000", "--mock-eval", *extra]
    assert cli["main"](argv) == 2
    err = capsys.readouterr().err
    assert flag in err
    assert "episteme_test" not in err
    assert cli["calls"] == []


# --- PR 143 review fixes -----------------------------------------------------------------


@pytest.mark.parametrize("bad", ["../../evil", "a/b", "a\\b", "..", "x..y", "", "a b", "c:x"])
def test_unsafe_run_id_refused(tmp_path, monkeypatch, audit_events, bad):
    fake = _fake_iter(_unique_rows(3))
    monkeypatch.setattr(corpus_sample, "_iter_sample", fake)
    with pytest.raises(ValueError, match="run_id"):
        materialize_sample(
            None,
            out_root=tmp_path / "corpus",
            run_id=bad,
            budgets=[SourceBudget("pmc", 1.0, 10_000)],
            eval_grams=set(),
            eval_hashes={},
            settings=_settings(),
        )
    assert fake.calls == []
    assert not list(tmp_path.rglob("_manifest-*"))
    with pytest.raises(ValueError, match="run_id"):
        corpus_sample.manifest_path(tmp_path, bad)


def test_safe_run_id_manifest_under_pretrain(tmp_path):
    path = corpus_sample.manifest_path(tmp_path, "materialize-20261217T010203Z.v1_a")
    assert path.parent == tmp_path / "pretrain"


def test_sampled_unsafe_run_id_exits_2(cli, monkeypatch, tmp_path, capsys):
    s = _cli_settings(tmp_path, cli["weights"])
    s.run_id = "../../evil"
    monkeypatch.setattr("episteme.config.get_settings", lambda: s)
    assert cli["main"](["--sampled", "--target-words", "1000", "--mock-eval"]) == 2
    assert "run_id" in capsys.readouterr().err
    assert cli["calls"] == []


def test_sampled_mock_eval_refused_outside_episteme_test(cli, capsys):
    cli["conn"].database = "episteme"
    assert cli["main"](["--sampled", "--target-words", "1000", "--mock-eval"]) == 2
    err = capsys.readouterr().err
    assert "--mock-eval" in err and "episteme_test" in err
    assert cli["calls"] == []


def test_contaminated_row_does_not_block_clean_near_duplicate(tmp_path, monkeypatch, audit_events):
    words = [f"a{j}" for j in range(100)]
    dirty = " ".join(words)
    clean = " ".join(["zz" if j == 50 else w for j, w in enumerate(words)])
    grams = {tuple(words[44:57])}  # in the dirty row only
    assert get_ngrams(normalize_text(clean), 13).isdisjoint(grams)
    rows = [_row(1, dirty), _row(2, clean)]
    monkeypatch.setattr(corpus_sample, "_iter_sample", _fake_iter(rows))
    res = _run(tmp_path, budget_words=10_000, grams=grams)
    assert res["pmc"]["dropped_contam"] == 1
    assert res["pmc"]["dropped_dup"] == 0
    assert _kept_ids(tmp_path) == ["id2"]


def test_redone_source_dedups_against_later_done_source(tmp_path, monkeypatch, audit_events):
    shared = " ".join(f"shared{j}" for j in range(40))
    state = {"pmc_text": " ".join(f"own{j}" for j in range(40))}

    def fake(conn, source, percent, seed, settings):
        yield _row(1 if source == "pmc" else 2, state["pmc_text"] if source == "pmc" else shared)

    monkeypatch.setattr(corpus_sample, "_iter_sample", fake)
    kw = dict(
        out_root=tmp_path,
        run_id="t1",
        budgets=[SourceBudget("pmc", 0.5, 10_000), SourceBudget("openalex", 0.5, 10_000)],
        eval_grams=set(),
        eval_hashes={},
        settings=_settings(),
    )
    first = materialize_sample(None, **kw)
    assert first["openalex"]["rows_kept"] == 1
    # pmc (earlier in the budgets) is redone; openalex (later) is done and in the index.
    state["pmc_text"] = shared
    second = materialize_sample(None, force_sources=("pmc",), **kw)
    assert second["openalex"]["status"] == "skipped_done"
    assert second["pmc"]["dropped_dup"] == 1
    assert second["pmc"]["rows_kept"] == 0


def test_missing_actor_fails_before_any_read(tmp_path, monkeypatch, audit_events):
    from episteme.config import ConfigError

    def no_actor():
        raise ConfigError("EPISTEME_ACTOR is not set")

    monkeypatch.setattr(corpus_sample.audit_trail, "require_actor", no_actor)
    fake = _fake_iter(_unique_rows(3))
    monkeypatch.setattr(corpus_sample, "_iter_sample", fake)
    with pytest.raises(ConfigError, match="EPISTEME_ACTOR"):
        _run(tmp_path, budget_words=10_000)
    assert fake.calls == []
    assert not (tmp_path / "pretrain" / "source=pmc").exists()


def test_stale_source_folder_warned_and_in_manifest(tmp_path, monkeypatch, audit_events, caplog):
    (tmp_path / "pretrain" / "source=oldsrc" / "year=2020").mkdir(parents=True)
    monkeypatch.setattr(corpus_sample, "_iter_sample", _fake_iter(_unique_rows(3)))
    with caplog.at_level("WARNING", logger=corpus_sample.__name__):
        _run(tmp_path, budget_words=10_000)
    doc = json.loads(corpus_sample.manifest_path(tmp_path, "t1").read_text(encoding="utf-8"))
    assert doc["stale_sources"] == ["oldsrc"]
    assert any("oldsrc" in r.getMessage() for r in caplog.records)
    assert (tmp_path / "pretrain" / "source=oldsrc").is_dir()  # warned, not deleted


def test_no_stale_sources_is_an_empty_list(tmp_path, monkeypatch, audit_events):
    monkeypatch.setattr(corpus_sample, "_iter_sample", _fake_iter(_unique_rows(3)))
    _run(tmp_path, budget_words=10_000)
    doc = json.loads(corpus_sample.manifest_path(tmp_path, "t1").read_text(encoding="utf-8"))
    assert doc["stale_sources"] == []


def test_second_run_refused_while_lock_held(tmp_path, monkeypatch, audit_events):
    lock = tmp_path / "pretrain" / corpus_sample.LOCK_NAME
    lock.parent.mkdir(parents=True)
    lock.write_text('{"pid": 1, "started": "x"}', encoding="utf-8")
    fake = _fake_iter(_unique_rows(3))
    monkeypatch.setattr(corpus_sample, "_iter_sample", fake)
    with pytest.raises(corpus_sample.RunLocked) as e:
        _run(tmp_path, budget_words=10_000)
    assert str(lock) in str(e.value)
    assert fake.calls == []
    assert lock.is_file()  # the other run's lock is not removed


def test_lock_holds_pid_and_is_removed_after_run(tmp_path, monkeypatch, audit_events):
    import os

    lock = tmp_path / "pretrain" / corpus_sample.LOCK_NAME
    seen = {}

    def fake(conn, source, percent, seed, settings):
        seen.update(json.loads(lock.read_text(encoding="utf-8")))
        yield from _unique_rows(3)

    monkeypatch.setattr(corpus_sample, "_iter_sample", fake)
    _run(tmp_path, budget_words=10_000)
    assert seen["pid"] == os.getpid()
    assert seen["started"]
    assert not lock.exists()


def test_lock_removed_after_error(tmp_path, monkeypatch, audit_events):
    monkeypatch.setattr(corpus_sample, "_iter_sample", _fake_iter(_unique_rows(5), crash_after=2))
    with pytest.raises(RuntimeError, match="simulated crash"):
        _run(tmp_path, budget_words=10_000)
    assert not (tmp_path / "pretrain" / corpus_sample.LOCK_NAME).exists()


def test_sampled_lock_held_exits_2(cli, monkeypatch, capsys):
    def locked(c, **kw):
        raise corpus_sample.RunLocked("another run holds the lock file X/_RUN.lock")

    monkeypatch.setattr(corpus_sample, "materialize_sample", locked)
    assert cli["main"](["--sampled", "--target-words", "1000", "--mock-eval"]) == 2
    assert "_RUN.lock" in capsys.readouterr().err


def test_done_marker_written_atomically(tmp_path, monkeypatch, audit_events):
    import os

    replaced = []
    real = os.replace

    def spy(src, dst):
        replaced.append((Path(src).name, Path(dst).name))
        real(src, dst)

    monkeypatch.setattr(corpus_sample.os, "replace", spy)
    monkeypatch.setattr(corpus_sample, "_iter_sample", _fake_iter(_unique_rows(3)))
    _run(tmp_path, budget_words=10_000)
    assert ("_DONE.json.tmp", "_DONE.json") in replaced
    assert not list((tmp_path / "pretrain").rglob("_DONE.json.tmp"))


@pytest.mark.parametrize("junk", ['{"config_hash": "ab', "[1, 2]", "\xff\xfe"])
def test_unparseable_marker_is_redone(tmp_path, monkeypatch, audit_events, caplog, junk):
    monkeypatch.setattr(corpus_sample, "_iter_sample", _fake_iter(_unique_rows(3)))
    _run(tmp_path, budget_words=10_000)
    marker = tmp_path / "pretrain" / "source=pmc" / "_DONE.json"
    marker.write_bytes(junk.encode("latin-1"))
    with caplog.at_level("WARNING", logger=corpus_sample.__name__):
        res = _run(tmp_path, budget_words=10_000)
    assert res["pmc"]["status"] == "written"
    assert json.loads(marker.read_text(encoding="utf-8"))["config_hash"]
    assert any("_DONE.json" in r.getMessage() for r in caplog.records)
