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


@pytest.fixture
def eval_fixture_files(tmp_path):
    pq = json.loads((FIXTURES / "pubmedqa_ori_pqal.json").read_text(encoding="utf-8"))
    first = next(iter(pq))
    pq[first]["CONTEXTS"].append(CTX)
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
    assert sample_percent(500, 1000, 1.0) == pytest.approx(60.0)


def test_eval_ngrams_needs_all_three(tmp_path):
    with pytest.raises(ValueError):
        eval_ngrams({"medqa": tmp_path / "x.jsonl"})


def test_eval_ngrams_includes_pubmedqa_contexts(eval_fixture_files):
    grams, hashes = eval_ngrams(eval_fixture_files)
    assert get_ngrams(normalize_text(CTX), 13) <= grams
    assert set(hashes) == {"medqa", "medmcqa", "pubmedqa"}
    p = eval_fixture_files["medqa"]
    assert hashes["medqa"] == hashlib.sha256(p.read_bytes()).hexdigest()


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


def _settings(**kw):
    base = {
        "corpus_pilot_percent": 0.05,
        "corpus_cursor_rows": 10,
        "corpus_part_rows": 3,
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


def _run(tmp_path, budget_words=50, *, seed=1, force=False, grams=frozenset(), settings=None):
    return materialize_sample(
        None,
        out_root=tmp_path,
        run_id="t1",
        budgets=[SourceBudget("pmc", 1.0, budget_words)],
        eval_grams=set(grams),
        eval_hashes={"medqa": "a", "medmcqa": "b", "pubmedqa": "c"},
        settings=settings or _settings(),
        seed=seed,
        force=force,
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


def test_duplicate_row_dropped(tmp_path, monkeypatch, audit_events):
    text = " ".join(f"word{j}" for j in range(40))
    rows = [_row(1, text), _row(2, text)]
    monkeypatch.setattr(corpus_sample, "_iter_sample", _fake_iter(rows))
    res = _run(tmp_path, budget_words=10_000)
    assert res["pmc"]["dropped_dup"] == 1
    assert res["pmc"]["rows_kept"] == 1
    assert _kept_ids(tmp_path) == ["id1"]


def test_budget_stops_read(tmp_path, monkeypatch, audit_events):
    monkeypatch.setattr(corpus_sample, "_iter_sample", _fake_iter(_unique_rows(100)))
    res = _run(tmp_path, budget_words=50)
    assert res["pmc"]["rows_kept"] == 5
    assert res["pmc"]["rows_read"] == 5
    assert res["pmc"]["words_kept"] == 50
    assert res["pmc"]["shortfall_words"] == 0
    assert len(_kept_ids(tmp_path)) == 5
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


def test_zero_pilot_rows_names_source_and_knob(tmp_path, monkeypatch, audit_events):
    monkeypatch.setattr(corpus_sample, "_iter_sample", _fake_iter([]))
    with pytest.raises(ValueError, match="pmc") as e:
        _run(tmp_path)
    assert "EPISTEME_CORPUS_PILOT_PERCENT" in str(e.value)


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
    assert marker["rows_kept"] == 5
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

    with pytest.raises(ValueError, match="force"):
        _run(tmp_path, budget_words=50, seed=2)

    redo = _run(tmp_path, budget_words=50, seed=2, force=True)
    assert redo["pmc"]["status"] == "written"
    assert json.loads(done.read_text("utf-8"))["config_hash"] != marker["config_hash"]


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

    def run(openalex_weight, force=False):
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
            force=force,
        )

    run(0.3)
    with pytest.raises(ValueError, match="openalex") as e:
        run(0.5)
    assert "pmc" not in str(e.value)
    res = run(0.5, force=True)
    assert res["pmc"]["status"] == "skipped_done"
    assert res["openalex"]["status"] == "written"


# --- Task 3: transaction, error handling, key names, CLI ------------------------------


class _Conn:
    def __init__(self, autocommit=False):
        self.autocommit = autocommit
        self.events = []

    def rollback(self):
        self.events.append("rollback")

    def commit(self):
        self.events.append("commit")


def test_each_source_read_ends_its_transaction(tmp_path, monkeypatch, audit_events):
    monkeypatch.setattr(corpus_sample, "_iter_sample", _fake_iter(_unique_rows(3)))
    conn = _Conn()
    materialize_sample(
        conn,
        out_root=tmp_path,
        run_id="t1",
        budgets=[SourceBudget("pmc", 1.0, 10_000)],
        eval_grams=set(),
        eval_hashes={},
        settings=_settings(),
    )
    # Rollback after the read, before the audit write; the caller commits the audit.
    assert conn.events == ["rollback"]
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
    assert kw["seed"] == 7 and kw["force"] is True
    assert kw["out_root"] == tmp_path
    assert kw["run_id"] == "cli1"
    assert set(kw["eval_hashes"]) == {"medqa", "medmcqa", "pubmedqa"}
    assert kw["eval_grams"]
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

    def fake_eval(files, *, cop_base=1, n=13):
        seen.update(files=files, cop_base=cop_base)
        return {("a",) * 13}, {k: "h" for k in files}

    monkeypatch.setattr(corpus_sample, "eval_ngrams", fake_eval)
    argv = ["--sampled", "--target-words", "1000", "--cop-base", "0"]
    assert cli["main"](argv + _eval_args(eval_fixture_files)) == 0
    assert seen["cop_base"] == 0
    assert set(seen["files"]) == {"medqa", "medmcqa", "pubmedqa"}
