import importlib
import logging
import os
from pathlib import Path

import pytest


@pytest.fixture
def fresh_config(tmp_path, monkeypatch):
    """Reload episteme.config with a controlled environment and cwd."""
    env_file = tmp_path / ".env"
    monkeypatch.chdir(tmp_path)
    snapshot = dict(os.environ)  # load_dotenv writes into os.environ; restore on teardown
    for var in list(os.environ):
        if var.startswith(("EPISTEME_", "PG", "OM_", "NCBI_")):
            monkeypatch.delenv(var, raising=False)

    def _load(text: str):
        toml_content = '[project]\nname = "episteme-test"\n'
        (tmp_path / "pyproject.toml").write_text(toml_content, encoding="utf-8")
        env_file.write_text(text, encoding="utf-8")
        import episteme.config as cfg

        importlib.reload(cfg)
        cfg.get_settings.cache_clear()
        from episteme.ops.profile import get_profile

        get_profile.cache_clear()
        return cfg

    yield _load

    os.environ.clear()
    os.environ.update(snapshot)
    try:
        import episteme.config as cfg

        cfg.get_settings.cache_clear()
    except Exception:  # pragma: no cover - best effort
        pass


def test_defaults_when_env_absent(fresh_config):
    cfg = fresh_config("")
    s = cfg.get_settings()
    assert s.raw_root == Path("./01_raw")
    assert s.pg_host == "localhost"
    assert s.pg_port == 5432
    assert s.download_threads is None
    assert s.actor is None
    assert s.pmc_s3_bucket == "pmc-oa-opendata"


def test_env_file_overrides(fresh_config):
    cfg = fresh_config(
        "EPISTEME_RAW_ROOT=/data/raw\n"
        "PGHOST=db.internal\n"
        "PGPORT=6543\n"
        "EPISTEME_DOWNLOAD_THREADS=8\n"
        "EPISTEME_ACTOR=alice\n"
    )
    s = cfg.get_settings()
    assert s.raw_root == Path("/data/raw")
    assert s.pg_host == "db.internal"
    assert s.pg_port == 6543
    assert s.download_threads == 8
    assert s.actor == "alice"


def test_require_actor_raises_when_unset(fresh_config):
    cfg = fresh_config("")
    with pytest.raises(cfg.ConfigError):
        cfg.require_actor()


def test_require_actor_returns_value(fresh_config):
    cfg = fresh_config("EPISTEME_ACTOR=ci-bot\n")
    assert cfg.require_actor() == "ci-bot"


def test_data_root_derives_the_three_roots(fresh_config):
    cfg = fresh_config("EPISTEME_DATA_ROOT=/mnt/ssd\n")
    s = cfg.get_settings()
    assert s.data_root == Path("/mnt/ssd")
    assert s.raw_root == Path("/mnt/ssd/01_raw")
    assert s.processed_root == Path("/mnt/ssd/02_processed")
    assert s.corpus_root == Path("/mnt/ssd/03_corpus")


def test_explicit_root_overrides_data_root(fresh_config):
    cfg = fresh_config("EPISTEME_DATA_ROOT=/mnt/ssd\nEPISTEME_RAW_ROOT=/other/raw\n")
    s = cfg.get_settings()
    assert s.raw_root == Path("/other/raw")  # explicit wins
    assert s.processed_root == Path("/mnt/ssd/02_processed")  # derived


def test_data_root_defaults_to_dot(fresh_config):
    cfg = fresh_config("")
    s = cfg.get_settings()
    assert s.data_root == Path(".")
    assert s.raw_root == Path("01_raw")  # Path(".") / "01_raw"


def test_db_password_from_env(fresh_config):
    cfg = fresh_config("EPISTEME_DB_PASSWORD=s3cr3t\n")
    assert cfg.get_settings().db_password == "s3cr3t"


_CHEMBL_DEFAULT = "https://ftp.ebi.ac.uk/pub/databases/chembl/ChEMBLdb/latest"


def test_sources_env_load_order(tmp_path, monkeypatch):
    # M2: chdir to an isolated dir with a stub pyproject.toml and NO .env, so
    # _find_project_dotenv() finds nothing and load_dotenv never writes the real
    # ./.env into os.environ for the rest of the pytest session.
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "episteme-test"\n', encoding="utf-8"
    )
    monkeypatch.chdir(tmp_path)

    # sources.env default is visible
    import episteme.config as cfg

    monkeypatch.delenv("CHEMBL_BASE", raising=False)
    importlib.reload(cfg)
    cfg.get_settings.cache_clear()
    s = cfg.get_settings()
    assert getattr(s, "chembl_base", None) == _CHEMBL_DEFAULT

    # real environment overrides sources.env
    monkeypatch.setenv("CHEMBL_BASE", "https://mirror.example/chembl")
    importlib.reload(cfg)
    cfg.get_settings.cache_clear()
    assert cfg.get_settings().chembl_base == "https://mirror.example/chembl"


_EUROPEPMC_PREPRINT_DEFAULT = "https://ftp.ebi.ac.uk/pub/databases/pmc/preprints"


def test_europepmc_preprint_base_from_sources_env(tmp_path, monkeypatch):
    # PF-3: europepmc_preprint_base has NO literal default in config.py — its
    # value comes from scripts/data/_lib/sources.env (EUROPEPMC_PREPRINT_BASE).
    # Same isolation ritual as test_sources_env_load_order (M2): stub
    # pyproject.toml + chdir + no .env so the real ./.env never leaks.
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "episteme-test"\n', encoding="utf-8"
    )
    monkeypatch.chdir(tmp_path)

    import episteme.config as cfg

    monkeypatch.delenv("EUROPEPMC_PREPRINT_BASE", raising=False)
    importlib.reload(cfg)
    cfg.get_settings.cache_clear()
    assert cfg.get_settings().europepmc_preprint_base == _EUROPEPMC_PREPRINT_DEFAULT

    # real environment overrides sources.env
    monkeypatch.setenv("EUROPEPMC_PREPRINT_BASE", "https://mirror.example/preprints")
    importlib.reload(cfg)
    cfg.get_settings.cache_clear()
    assert cfg.get_settings().europepmc_preprint_base == "https://mirror.example/preprints"


def test_dotenv_overrides_sources_env(fresh_config, monkeypatch):
    # middle leg of the load order: ./.env beats sources.env, loses to real env
    monkeypatch.delenv("CHEMBL_BASE", raising=False)
    cfg = fresh_config("CHEMBL_BASE=https://dotenv.example/chembl\n")
    assert cfg.get_settings().chembl_base == "https://dotenv.example/chembl"

    # top leg: real env beats ./.env for the same endpoint var
    monkeypatch.setenv("CHEMBL_BASE", "https://realenv.example/chembl")
    cfg.get_settings.cache_clear()
    assert cfg.get_settings().chembl_base == "https://realenv.example/chembl"


class TestFreshConfigNoLeak:
    """fresh_config must not leak load_dotenv-written vars into os.environ.

    test_a loads an env file with a marker value; test_b asserts no marker value is left in
    os.environ. Keyed on the marker, not on variable names, so a leak of the same names from
    some unrelated earlier test cannot fail this check.
    """

    _MARK = "/mnt/fresh-config-leak-probe"
    _ran = False

    def test_a_loads_env_file(self, fresh_config):
        fresh_config(f"EPISTEME_DATA_ROOT={self._MARK}\nEPISTEME_RAW_ROOT={self._MARK}/raw\n")
        type(self)._ran = True

    def test_b_nothing_leaked_afterwards(self):
        if not self._ran:
            pytest.skip("needs test_a to have run first (file order)")
        assert not [k for k, v in os.environ.items() if self._MARK in v]


def test_duckdb_memory_limit_default(fresh_config):
    assert fresh_config("").get_settings().duckdb_memory_limit is None


def test_duckdb_memory_limit_override(fresh_config):
    cfg = fresh_config("EPISTEME_DUCKDB_MEMORY_LIMIT=2GB\n")
    assert cfg.get_settings().duckdb_memory_limit == "2GB"


def test_extract_workers_default(fresh_config):
    assert fresh_config("").get_settings().extract_workers is None


def test_extract_workers_override(fresh_config):
    assert fresh_config("EPISTEME_EXTRACT_WORKERS=5\n").get_settings().extract_workers == 5


@pytest.mark.parametrize("bad", ["abc", "0", "-2", "2.5"])
def test_extract_workers_invalid_falls_back_with_warning(fresh_config, caplog, bad):
    cfg = fresh_config(f"EPISTEME_EXTRACT_WORKERS={bad}\n")
    with caplog.at_level(logging.WARNING, logger="episteme.config"):
        assert cfg.get_settings().extract_workers is None
    assert "EPISTEME_EXTRACT_WORKERS" in caplog.text


def test_new_override_keys_are_read(fresh_config):
    s = fresh_config(
        "EPISTEME_IO_CONCURRENCY=8\nEPISTEME_PMC_THREADS=24\nEPISTEME_BATCH_ROWS=20000\n"
        "EPISTEME_PART_ROWS=500000\nEPISTEME_PART_BYTES=256MB\nEPISTEME_PG_SHARED_BUFFERS=1GB\n"
        "EPISTEME_PG_MAINTENANCE_WORK_MEM=512MB\nEPISTEME_PG_WORK_MEM=16MB\n"
        "EPISTEME_DOWNLOAD_THREADS=8\n"
    ).get_settings()
    assert (s.io_concurrency, s.pmc_threads, s.batch_rows, s.part_rows, s.download_threads) == (
        8,
        24,
        20000,
        500000,
        8,
    )
    assert (s.part_bytes, s.pg_shared_buffers, s.pg_maintenance_work_mem, s.pg_work_mem) == (
        "256MB",
        "1GB",
        "512MB",
        "16MB",
    )


def test_sys_admin_password_read(fresh_config):
    s = fresh_config("EPISTEME_SYS_ADMIN_PASSWORD=s3cret\n").get_settings()
    assert s.sys_admin_password == "s3cret"


def test_sys_admin_password_default_empty(fresh_config):
    assert fresh_config("").get_settings().sys_admin_password == ""


def test_duckdb_temp_dir_default_is_none(fresh_config):
    assert fresh_config("").get_settings().duckdb_temp_dir is None


def test_duckdb_temp_dir_override(fresh_config, tmp_path):
    cfg = fresh_config(f"EPISTEME_DUCKDB_TEMP_DIR={tmp_path.as_posix()}\n")
    assert cfg.get_settings().duckdb_temp_dir == tmp_path


def test_runner_pid_default_is_none(fresh_config):
    assert fresh_config("").get_settings().runner_pid is None


def test_runner_pid_is_read(fresh_config):
    assert fresh_config("EPISTEME_RUNNER_PID=4321\n").get_settings().runner_pid == 4321


@pytest.mark.parametrize("bad", ["abc", "0", "-5", "12.5"])
def test_runner_pid_invalid_warns_and_gives_none(fresh_config, caplog, bad):
    cfg = fresh_config(f"EPISTEME_RUNNER_PID={bad}\n")
    with caplog.at_level(logging.WARNING, logger="episteme.config"):
        assert cfg.get_settings().runner_pid is None  # no ConfigError
    assert "EPISTEME_RUNNER_PID" in caplog.text


def test_run_dir_default_is_none(fresh_config):
    assert fresh_config("").get_settings().run_dir is None


def test_run_dir_is_read(fresh_config, tmp_path):
    cfg = fresh_config(f"EPISTEME_RUN_DIR={tmp_path}\n")
    assert cfg.get_settings().run_dir == tmp_path


def test_no_wait_default_is_false(fresh_config):
    assert fresh_config("").get_settings().no_wait is False


def test_no_wait_is_read(fresh_config):
    assert fresh_config("EPISTEME_NO_WAIT=1\n").get_settings().no_wait is True


_PASSAGE_DEFAULTS = {
    "passage_min_words": 20,
    "passage_max_words": 300,
    "rerank_max": 10,
    "rerank_max_tokens": 256,
    "rerank_question_max_tokens": 64,
    "rerank_budget_ms": 8000,
}
_PASSAGE_ENV = {
    "passage_min_words": "EPISTEME_PASSAGE_MIN_WORDS",
    "passage_max_words": "EPISTEME_PASSAGE_MAX_WORDS",
    "rerank_max": "EPISTEME_RERANK_MAX",
    "rerank_max_tokens": "EPISTEME_RERANK_MAX_TOKENS",
    "rerank_question_max_tokens": "EPISTEME_RERANK_QUESTION_MAX_TOKENS",
    "rerank_budget_ms": "EPISTEME_RERANK_BUDGET_MS",
}


def test_passage_settings_defaults(fresh_config):
    cfg = fresh_config("")
    s = cfg.get_settings()
    for field, value in _PASSAGE_DEFAULTS.items():
        assert getattr(s, field) == value
    assert cfg.MEDCPT_CROSS_MODEL == "ncbi/MedCPT-Cross-Encoder"
    assert cfg.MEDCPT_CROSS_REVISION == "71caf65d4927987813984f54c284405a13fcca49"


def test_passage_settings_env_override(fresh_config):
    q_env = _PASSAGE_ENV["rerank_question_max_tokens"]
    m_env = _PASSAGE_ENV["rerank_max_tokens"]
    text = "".join(f"{env}=7\n" for env in _PASSAGE_ENV.values() if env not in (q_env, m_env))
    text += f"{q_env}=3\n{m_env}=100\n"  # question limit <= pair length - 16
    cfg = fresh_config(text)
    s = cfg.get_settings()
    expected = {"rerank_question_max_tokens": 3, "rerank_max_tokens": 100}
    for field in _PASSAGE_ENV:
        assert getattr(s, field) == expected.get(field, 7)


def test_rerank_question_max_tokens_240_of_256_is_ok(fresh_config):
    cfg = fresh_config("EPISTEME_RERANK_QUESTION_MAX_TOKENS=240\n")
    assert cfg.get_settings().rerank_question_max_tokens == 240


@pytest.mark.parametrize("q", ["241", "256", "300"])
def test_rerank_question_max_tokens_needs_room_for_the_passage(fresh_config, q):
    cfg = fresh_config(f"EPISTEME_RERANK_QUESTION_MAX_TOKENS={q}\n")
    with pytest.raises(cfg.ConfigError, match="special tokens"):
        cfg.get_settings()


def test_lowering_pair_length_alone_needs_a_lower_question_limit(fresh_config):
    cfg = fresh_config("EPISTEME_RERANK_MAX_TOKENS=79\n")  # the default question limit is 64
    with pytest.raises(cfg.ConfigError, match="EPISTEME_RERANK_QUESTION_MAX_TOKENS"):
        cfg.get_settings()


def test_table_passage_weight_default(fresh_config):
    assert fresh_config("").get_settings().table_passage_weight == 0.5


@pytest.mark.parametrize(("raw", "value"), [("1", 1.0), ("0.25", 0.25), ("1e-3", 0.001)])
def test_table_passage_weight_is_read(fresh_config, raw, value):
    cfg = fresh_config(f"EPISTEME_TABLE_PASSAGE_WEIGHT={raw}\n")
    assert cfg.get_settings().table_passage_weight == value


@pytest.mark.parametrize("bad", ["0", "-0.5", "1.01", "2", "abc", "nan", "inf"])
def test_table_passage_weight_outside_range_is_refused(fresh_config, bad):
    cfg = fresh_config(f"EPISTEME_TABLE_PASSAGE_WEIGHT={bad}\n")
    with pytest.raises(cfg.ConfigError, match="EPISTEME_TABLE_PASSAGE_WEIGHT"):
        cfg.get_settings()


@pytest.mark.parametrize("field", sorted(_PASSAGE_ENV))
@pytest.mark.parametrize("bad", ["0", "-3", "abc"])
def test_passage_settings_reject_non_positive(fresh_config, field, bad):
    cfg = fresh_config(f"{_PASSAGE_ENV[field]}={bad}\n")
    with pytest.raises(cfg.ConfigError):
        cfg.get_settings()


def test_harness_disable_thinking_defaults_to_true(fresh_config):
    assert fresh_config("").get_settings().harness_disable_thinking is True


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("0", False), ("false", False), ("No", False), ("1", True), ("TRUE", True), ("Yes", True)],
)
def test_harness_disable_thinking_override(fresh_config, raw, expected):
    cfg = fresh_config(f"EPISTEME_HARNESS_DISABLE_THINKING={raw}\n")
    assert cfg.get_settings().harness_disable_thinking is expected


def test_harness_disable_thinking_bad_value_warns_and_uses_default(fresh_config, caplog):
    cfg = fresh_config("EPISTEME_HARNESS_DISABLE_THINKING=maybe\n")
    with caplog.at_level("WARNING"):
        assert cfg.get_settings().harness_disable_thinking is True
    assert "EPISTEME_HARNESS_DISABLE_THINKING" in caplog.text
