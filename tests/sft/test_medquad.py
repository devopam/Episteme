import hashlib
import io
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from episteme.sft import medquad
from episteme.sft.medquad import EXCLUDED_COLLECTIONS, MedQuADExample, iter_medquad

DATA = Path(__file__).parent / "data" / "medquad"


def test_iter_skips_excluded_and_empty():
    got = list(iter_medquad(DATA))
    assert [e.source_ref for e in got] == [
        "medquad:1_CancerGov_QA/0000001_1#1",
        "medquad:1_CancerGov_QA/0000001_1#3",
    ]
    assert all(e.collection not in EXCLUDED_COLLECTIONS for e in got)
    assert got[0].answer == "Fixture Cancer is a made-up disease for tests."


def test_source_ref_shape_and_chat():
    ex = next(iter_medquad(DATA))
    assert ex.source_ref == "medquad:1_CancerGov_QA/0000001_1#1"
    assert ex.collection == "1_CancerGov_QA"
    assert ex.to_chat() == [
        {"role": "user", "content": "What is Fixture Cancer?"},
        {"role": "assistant", "content": ex.answer},
    ]
    with pytest.raises(AttributeError):
        ex.answer = "x"  # frozen
    assert isinstance(ex, MedQuADExample)


def test_build_examples_deterministic(tmp_path):
    a = medquad.build_examples(DATA, tmp_path / "a", 1, 7)
    b = medquad.build_examples(DATA, tmp_path / "b", 1, 7)
    rows_a = (tmp_path / "a" / "examples.jsonl").read_text(encoding="utf-8").splitlines()
    rows_b = (tmp_path / "b" / "examples.jsonl").read_text(encoding="utf-8").splitlines()
    assert rows_a == rows_b and len(rows_a) == 1
    rec = json.loads(rows_a[0])
    assert rec["kind"] == "medquad" and rec["source_row"] == rec["source_ref"]
    man = json.loads((tmp_path / "a" / "manifest.json").read_text(encoding="utf-8"))
    assert man["kind"] == "batch" and man["teacher"] is None
    assert a == b and a["available"] == 2 and a["written"] == 1
    big = medquad.build_examples(DATA, tmp_path / "c", 99, 7)
    assert big["written"] == 2


def _zip_bytes(commit: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(f"MedQuAD-{commit}/1_CancerGov_QA/0000001_1.xml", "<Document/>")
        z.writestr(f"MedQuAD-{commit}/README.md", "x")
        z.writestr(f"MedQuAD-{commit}/../evil.xml", "<Document/>")
    return buf.getvalue()


def test_download_writes_lineage_and_refuses_second_time(tmp_path, monkeypatch):
    settings = SimpleNamespace(medquad_repo_url="https://h.invalid/o/r", medquad_commit="abc123")
    calls = []
    body = _zip_bytes("abc123")

    def fake_fetch(url):
        calls.append(url)
        return body

    monkeypatch.setattr(medquad, "_fetch", fake_fetch)
    folder = medquad.download(tmp_path, settings=settings)
    assert folder == tmp_path / "medquad" / "abc123"
    assert calls == ["https://h.invalid/o/r/archive/abc123.zip"]
    assert (folder / "1_CancerGov_QA" / "0000001_1.xml").is_file()
    assert not (tmp_path / "medquad" / "evil.xml").exists()
    assert not (folder / "README.md").exists()
    lineage = json.loads((folder / "_lineage.json").read_text(encoding="utf-8"))
    assert lineage["url"] == calls[0] and lineage["commit"] == "abc123"
    assert lineage["sha256"] == hashlib.sha256(body).hexdigest() and lineage["date"]

    with pytest.raises(FileExistsError):
        medquad.download(tmp_path, settings=settings)
    assert len(calls) == 1


def test_download_needs_settings_values(tmp_path):
    with pytest.raises(ValueError):
        medquad.download(tmp_path, settings=SimpleNamespace(medquad_repo_url="", medquad_commit=""))
