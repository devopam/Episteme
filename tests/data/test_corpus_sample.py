import hashlib
import json
import shutil
from pathlib import Path

import pytest

from episteme.data.corpus_sample import eval_ngrams, plan_budgets, sample_percent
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
