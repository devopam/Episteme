"""No-such-term generator: determinism, balance, verify-set and real-term exclusion."""

from __future__ import annotations

import io
import json

import pytest

from episteme.sft import __main__ as sft_main
from episteme.sft import no_such_term as nst
from episteme.sft.examples import ToolQuestion
from episteme.sft.trajectories import load_verification, too_close


class FakeService:
    def __init__(self, exact_for=lambda text, system: False):
        self.exact_for = exact_for
        self.calls: list[tuple[str, list[str]]] = []

    def find_terms(self, text, systems=None):
        self.calls.append((text, systems))
        if self.exact_for(text, systems[0]):
            return {"terms": [{"label": text, "score": None}], "conclusive": True}
        return {"terms": [], "conclusive": False, "notes": ["no conclusive match"]}


def test_default_count_is_300_and_balanced():
    rows, manifest = nst.generate()
    assert len(rows) == 300 == nst.DEFAULT_COUNT
    per = {s: 0 for s in nst.SYSTEMS}
    for r in rows:
        per[r["source_row"]["subset"]] += 1
    assert set(per.values()) == {60}
    assert manifest["per_system"] == per


def test_uneven_count_spreads_the_rest():
    rows, _ = nst.generate(7)
    per = [sum(r["source_row"]["subset"] == s for r in rows) for s in nst.SYSTEMS]
    assert sorted(per) == [1, 1, 1, 2, 2] and len(rows) == 7


def test_deterministic_and_seed_changes_output():
    a, _ = nst.generate(40, seed=5)
    b, _ = nst.generate(40, seed=5)
    c, _ = nst.generate(40, seed=6)
    assert a == b
    assert a != c


def test_format_matches_capture_and_names_system():
    rows, _ = nst.generate(25)
    for r in rows:
        assert r["kind"] == "tool_question"
        q = ToolQuestion(**r["example"])  # what the capture does
        assert q.kind == "no_answer_db"
        assert q.seed in q.question
        label = nst.LABEL[r["source_row"]["subset"]].lower()
        full = {"hpo": "human phenotype ontology", "go": "gene ontology"}
        assert label in q.question.lower() or full.get(r["source_row"]["subset"], label) in (
            q.question.lower()
        )
        assert "\n" not in q.question


def test_concepts_and_questions_unique():
    rows, _ = nst.generate(300)
    assert len({r["example"]["seed"].lower() for r in rows}) == 300
    assert len({r["example"]["question"] for r in rows}) == 300


def test_none_touches_the_verify_sets():
    verification = load_verification(1) + load_verification(2)
    rows, _ = nst.generate(300)
    for r in rows:
        assert not too_close(ToolQuestion(**r["example"]), verification)
    verify_text = " ".join(
        str(e.get("question", "")) + str(e.get("find_text", "")) for e in verification
    )
    for r in rows:
        assert r["example"]["seed"].lower() not in verify_text.lower()


def test_verify_concept_is_dropped():
    verification = [
        {"id": "x", "kind": "no_answer_db", "question": "Q?", "find_text": "NEVER MATCHES"}
    ]
    rows, _ = nst.generate(5, verification=verification)
    banned = rows[0]["example"]["seed"]
    verification[0]["find_text"] = banned
    rows2, manifest = nst.generate(5, verification=verification)
    assert banned not in [r["example"]["seed"] for r in rows2]
    assert manifest["dropped"]["verification"] >= 1


def test_exact_match_drops_concept_and_count_still_reached():
    first, _ = nst.generate(10)
    banned = {r["example"]["seed"] for r in first[:4]}
    svc = FakeService(lambda text, system: text in banned)
    rows, manifest = nst.generate(10, service=svc)
    assert len(rows) == 10
    assert banned.isdisjoint(r["example"]["seed"] for r in rows)
    assert manifest["dropped"]["real_term"] >= 1 and manifest["term_checked"] is True
    assert all(len(systems) == 1 for _, systems in svc.calls)


def test_conclusive_vector_match_drops_concept():
    first, _ = nst.generate(6)
    banned = {r["example"]["seed"] for r in first[:3]}
    svc = FakeService()
    svc.find_terms = lambda text, systems=None: (
        {"terms": [{"label": "x", "score": 0.97}], "conclusive": True}
        if text in banned
        else {"terms": [], "conclusive": False}
    )
    rows, manifest = nst.generate(6, service=svc)
    assert len(rows) == 6 and banned.isdisjoint(r["example"]["seed"] for r in rows)
    assert manifest["dropped"]["real_term"] >= 1


def test_close_matches_keeps_concept():
    svc = FakeService()
    svc.find_terms = lambda text, systems=None: {
        "terms": [{"label": "x", "score": 0.96}],
        "conclusive": False,
        "notes": [f'close matches: "{text}" in {systems[0]}; choose by the label'],
    }
    first, _ = nst.generate(5)
    rows, manifest = nst.generate(5, service=svc)
    assert rows == first and manifest["dropped"]["real_term"] == 0


def test_all_exact_raises():
    svc = FakeService(lambda text, system: True)
    with pytest.raises(nst.NoSuchTermError):
        nst.generate(5, service=svc)


def test_bad_count():
    with pytest.raises(nst.NoSuchTermError):
        nst.generate(0)


def test_cli_dry_run_writes_file_and_manifest(tmp_path):
    out_path = tmp_path / "sub" / "s.jsonl"
    out, err = io.StringIO(), io.StringIO()
    code = sft_main.main(
        ["no-such-term", "--out", str(out_path), "--count", "20", "--dry"], out=out, err=err
    )
    assert code == 0, err.getvalue()
    lines = out_path.read_text("utf-8").splitlines()
    assert len(lines) == 20
    manifest = json.loads(out_path.with_suffix(".manifest.json").read_text("utf-8"))
    assert manifest["count"] == 20 and manifest["term_checked"] is False
    assert json.loads(out.getvalue())["count"] == 20
