import json

from episteme.compare.ours import rescore_ours


def _trace(tmp_path, name, final):
    p = tmp_path / f"{name}.json"
    p.write_text(
        json.dumps({"version": 1, "events": [{"kind": "question", "text": "q"}, final]}),
        encoding="utf-8",
    )
    return str(p)


def _final(text, status="answered"):
    return {"kind": "final", "status": status, "statements": [], "text": text}


def _write(tmp_path, rows):
    p = tmp_path / "results.json"
    p.write_text(json.dumps({"set": "s", "rows": rows}), encoding="utf-8")
    return p


def test_rescore_ours_reads_final_event(tmp_path):
    rows = [
        {
            "id": "a",
            "kind": "db_only",
            "tune": False,
            "trace": _trace(tmp_path, "a", _final("Microcephaly [term:HP:0000252]")),
        },
        {
            "id": "b",
            "kind": "no_answer_db",
            "tune": False,
            "trace": _trace(tmp_path, "b", _final("", "no_supported_answer")),
        },
        {
            "id": "c",
            "kind": "model_only",
            "tune": False,
            "model_only_ok": False,
            "trace": _trace(tmp_path, "c", _final("x")),
        },
    ]
    entries = [
        {"id": "a", "kind": "db_only", "expected_elements": ["HP:0000252"], "tune": False},
        {"id": "b", "kind": "no_answer_db", "tune": False},
        {"id": "c", "kind": "model_only", "tune": False},
    ]
    out = rescore_ours(_write(tmp_path, rows), entries)
    assert [r["label"] for r in out["rows"]] == ["correct", "correct", "wrong"]
    assert out["contestant"] == "ours-r3-lookups" and out["model"] == "qwen3-4b-r3"
    assert out["rows"][1]["text"].startswith("No supported answer.")
    assert out["summary"]["total"]["correct"] == 2
    assert out["rows"][0]["provider"] is None and out["rows"][0]["cost_usd"] == 0


def test_missing_trace_is_error_row(tmp_path):
    rows = [{"id": "a", "kind": "db_only", "tune": False, "trace": str(tmp_path / "nope.json")}]
    entries = [{"id": "a", "kind": "db_only", "expected_elements": ["HP:0000252"], "tune": False}]
    out = rescore_ours(_write(tmp_path, rows), entries)
    assert out["rows"][0]["status"] == "error"


def test_no_final_event_is_error_row(tmp_path):
    p = tmp_path / "t.json"
    p.write_text(json.dumps({"version": 1, "events": []}), encoding="utf-8")
    rows = [{"id": "a", "kind": "db_only", "tune": False, "trace": str(p)}]
    entries = [{"id": "a", "kind": "db_only", "expected_elements": ["HP:0000252"], "tune": False}]
    assert rescore_ours(_write(tmp_path, rows), entries)["rows"][0]["status"] == "error"


def test_final_event_without_text_is_error_row(tmp_path):
    final = {"kind": "final", "status": "answered", "statements": []}
    rows = [{"id": "a", "kind": "db_only", "tune": False, "trace": _trace(tmp_path, "a", final)}]
    entries = [{"id": "a", "kind": "db_only", "expected_elements": ["HP:0000252"], "tune": False}]
    row = rescore_ours(_write(tmp_path, rows), entries)["rows"][0]
    assert row["status"] == "error" and row["label"] is None
    assert "text" in row["error"]
