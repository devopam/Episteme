"""Ontology embed stage: texts, restart and stale delete, with a fake encoder and connection."""

from __future__ import annotations

import contextlib
import hashlib

import numpy as np
import pytest

from episteme.data.ontologies import embed_terms
from episteme.data.ontologies.embed_terms import embed, ontology_texts


class FakeEncoder:
    def __init__(self, revision: str = "rev-a") -> None:
        self.model_id = "fake/MedCPT-Article-Encoder"
        self.revision = revision
        self.calls: list[list[tuple[str, str]]] = []

    def encode_articles(self, pairs):
        self.calls.append(list(pairs))
        out = np.zeros((len(pairs), 768), dtype=np.float32)
        for i, (title, text) in enumerate(pairs):
            digest = hashlib.sha256(f"{title}\x00{text}".encode()).digest()
            out[i, :32] = np.frombuffer(digest, dtype=np.uint8) / 255.0
        return out


class FakeConn:
    """In-memory stand-in for the two tables; dispatches on the SQL text."""

    def __init__(self, terms, vecs=None) -> None:
        # terms: (element_id, system, text_kind, text, label, definition, is_obsolete, release)
        self.terms = list(terms)
        # vecs: dicts with element_id, system, text_kind, text, model_revision, release
        self.vecs: list[dict] = list(vecs or [])
        self.commits = 0
        self.audits: list[dict] = []

    def cursor(self):
        return _Cursor(self)


class _Cursor:
    def __init__(self, conn: FakeConn) -> None:
        self.conn = conn
        self.rows: list[tuple] = []
        self.rowcount = -1

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def fetchall(self):
        return self.rows

    def execute(self, sql, params=()):
        c = self.conn
        if sql.startswith("SELECT DISTINCT release"):
            (system,) = params
            self.rows = sorted({(t[7],) for t in c.terms if t[1] == system})
        elif sql.startswith("DELETE FROM episteme.onto_term_vec"):
            system, release, revision = params
            keep = [
                v
                for v in c.vecs
                if not (
                    v["system"] == system
                    and (v["release"] != release or v["model_revision"] != revision)
                )
            ]
            self.rowcount = len(c.vecs) - len(keep)
            c.vecs = keep
        elif sql.startswith("SELECT DISTINCT element_id FROM episteme.onto_term_vec"):
            (system,) = params
            self.rows = sorted({(v["element_id"],) for v in c.vecs if v["system"] == system})
        elif "FROM episteme.onto_term WHERE system" in sql:
            (system,) = params
            sel = [t for t in c.terms if t[1] == system and not t[6]]
            sel.sort(key=lambda t: (t[0], t[2] != "label", t[2], t[3]))
            self.rows = [(t[0], t[2], t[3], t[4], t[5]) for t in sel]
        else:  # pragma: no cover
            raise AssertionError(sql)

    @contextlib.contextmanager
    def copy(self, sql):
        assert "episteme.onto_term_vec" in sql
        conn = self.conn

        class _Copy:
            def write_row(self, row):
                eid, system, kind, text, _vec, _model, revision, release = row
                conn.vecs.append(
                    {
                        "element_id": eid,
                        "system": system,
                        "text_kind": kind,
                        "text": text,
                        "model_revision": revision,
                        "release": release,
                    }
                )

        yield _Copy()


@pytest.fixture(autouse=True)
def _fake_audit(monkeypatch):
    def record(event_type, *, conn, object, rows_affected, new_value, run_id):  # noqa: A002
        conn.audits.append({"object": object, "rows": rows_affected, **new_value})

    monkeypatch.setattr(embed_terms.audit_trail, "record", record)
    monkeypatch.setattr(
        embed_terms.audit_trail, "deferred_mirror", lambda conn: contextlib.nullcontext()
    )

    def commit(conn):
        conn.commits += 1

    monkeypatch.setattr(embed_terms.audit_trail, "commit", commit)


def _t(eid, system, kind, text, label, definition=None, obsolete=False, release="r1"):
    return (eid, system, kind, text, label, definition, obsolete, release)


def _terms():
    return [
        _t("MONDO:1", "mondo", "label", "diabetes", "diabetes", "A metabolic disease."),
        _t("MONDO:1", "mondo", "exact", "sugar diabetes", "diabetes", "A metabolic disease."),
        _t("MONDO:1", "mondo", "broad", "metabolic disease", "diabetes", "A metabolic disease."),
        _t("MONDO:2", "mondo", "label", "gout", "gout", None),
        _t("MONDO:9", "mondo", "label", "old thing", "old thing", None, obsolete=True),
        _t("MONDO:9", "mondo", "exact", "old syn", "old thing", None, obsolete=True),
        _t("HP:1", "hpo", "label", "fever", "fever", "Elevated temperature.", release="h1"),
    ]


def test_texts_per_element():
    conn = FakeConn(_terms())
    assert ontology_texts(conn, "mondo") == [
        ("MONDO:1", "label", "diabetes", "A metabolic disease."),
        ("MONDO:1", "broad", "metabolic disease", ""),
        ("MONDO:1", "exact", "sugar diabetes", ""),
        ("MONDO:2", "label", "gout", ""),
    ]
    enc = FakeEncoder()
    res = embed(conn, enc, system="mondo")
    assert res["mondo"]["embedded"] == 2 and res["mondo"]["texts"] == 4
    sent = [p for call in enc.calls for p in call]
    assert sent == [(t, x) for _e, _k, t, x in ontology_texts(conn, "mondo")]
    # text column keeps the title; obsolete element has no vectors.
    assert {v["element_id"] for v in conn.vecs} == {"MONDO:1", "MONDO:2"}
    assert {v["text"] for v in conn.vecs if v["element_id"] == "MONDO:1"} == {
        "diabetes",
        "sugar diabetes",
        "metabolic disease",
    }
    assert {v["release"] for v in conn.vecs} == {"r1"}


def test_all_systems_when_no_flag_and_empty_systems_skipped():
    conn = FakeConn(_terms())
    res = embed(conn, FakeEncoder())
    assert list(res) == ["mondo", "hpo"]
    assert {v["release"] for v in conn.vecs if v["system"] == "hpo"} == {"h1"}
    with pytest.raises(RuntimeError, match="no rows for go"):
        embed(conn, FakeEncoder(), system="go")


def test_restart_skips_done_elements():
    conn = FakeConn(_terms())
    embed(conn, FakeEncoder(), system="mondo")
    enc2 = FakeEncoder()
    res = embed(conn, enc2, system="mondo")
    assert res["mondo"]["embedded"] == 0 and res["mondo"]["skipped_done"] == 2
    assert res["mondo"]["deleted_stale"] == 0
    assert enc2.calls == []
    assert len(conn.vecs) == 4


def test_limit_and_resume_after_partial():
    conn = FakeConn(_terms())
    res = embed(conn, FakeEncoder(), system="mondo", limit=1)
    assert res["mondo"]["embedded"] == 1 and len(conn.vecs) == 3
    res = embed(conn, FakeEncoder(), system="mondo")
    assert res["mondo"]["embedded"] == 1 and res["mondo"]["skipped_done"] == 1
    assert len(conn.vecs) == 4


def test_stale_revision_deleted_first():
    conn = FakeConn(_terms())
    embed(conn, FakeEncoder("rev-a"))
    res = embed(conn, FakeEncoder("rev-b"), system="mondo")
    assert res["mondo"]["deleted_stale"] == 4 and res["mondo"]["embedded"] == 2
    assert {v["model_revision"] for v in conn.vecs if v["system"] == "mondo"} == {"rev-b"}
    # The other system is untouched by a mondo-only run.
    assert {v["model_revision"] for v in conn.vecs if v["system"] == "hpo"} == {"rev-a"}


def test_stale_release_deleted_per_system():
    conn = FakeConn(_terms())
    embed(conn, FakeEncoder())
    conn.terms = [(*t[:7], "r2") if t[1] == "mondo" else t for t in conn.terms]
    res = embed(conn, FakeEncoder())
    assert res["mondo"]["deleted_stale"] == 4 and res["mondo"]["embedded"] == 2
    assert res["hpo"]["deleted_stale"] == 0 and res["hpo"]["skipped_done"] == 1


def test_two_releases_in_one_system_fail():
    terms = _terms() + [_t("MONDO:3", "mondo", "label", "x", "x", release="r2")]
    with pytest.raises(RuntimeError, match="exactly one release"):
        embed(FakeConn(terms), FakeEncoder(), system="mondo")


def test_audit_steps_and_batches():
    conn = FakeConn(_terms())
    embed(conn, FakeEncoder(), system="mondo", batch=1)
    assert [(a["step"], a["rows"]) for a in conn.audits] == [
        ("delete_stale", 0),
        ("batch", 3),
        ("batch", 1),
        ("summary", 2),
    ]
    assert all(a["object"] == "ontology embed" and a["system"] == "mondo" for a in conn.audits)
    assert conn.audits[1]["first_element"] == "MONDO:1"
    assert conn.audits[-1]["model_revision"] == "rev-a"
    assert conn.commits == 4


def test_encoder_count_mismatch_raises():
    class Short(FakeEncoder):
        def encode_articles(self, pairs):
            return super().encode_articles(pairs)[:-1]

    with pytest.raises(RuntimeError, match="vectors for"):
        embed(FakeConn(_terms()), Short(), system="mondo")


def test_main_rejects_bad_args():
    with pytest.raises(SystemExit):
        embed_terms.main(["--limit", "0"])
    with pytest.raises(SystemExit):
        embed_terms.main(["--system", "snomed"])


def test_batch_default_comes_from_settings(monkeypatch):
    # Owner rule: parameters in config. EPISTEME_ONTO_EMBED_BATCH sets the default batch.
    from episteme import config

    assert config.get_settings().onto_embed_batch == config.DEFAULT_ONTO_EMBED_BATCH
    monkeypatch.setenv("EPISTEME_ONTO_EMBED_BATCH", "1")
    config.get_settings.cache_clear()
    try:
        conn = FakeConn(_terms())
        embed(conn, FakeEncoder(), system="mondo")
        assert [a["step"] for a in conn.audits].count("batch") == 2
    finally:
        monkeypatch.undo()
        config.get_settings.cache_clear()


def test_cli_batch_overrides_settings(monkeypatch):
    seen = {}

    def fake_embed(conn, encoder, **kw):
        seen.update(kw)
        return {}

    class _Enc:
        @staticmethod
        def article():
            return object()

    import sys
    import types

    import episteme.data.db.connection as dbc

    # A stand-in module: the real one loads torch (slow) and the model.
    monkeypatch.setitem(
        sys.modules, "episteme.reference.medcpt", types.SimpleNamespace(MedCPTEncoder=_Enc)
    )
    monkeypatch.setattr(embed_terms, "embed", fake_embed)
    monkeypatch.setattr(dbc, "connection", lambda: contextlib.nullcontext(object()))
    embed_terms.main(["--batch", "7"])
    assert seen["batch"] == 7
    embed_terms.main([])
    assert seen["batch"] is None  # embed reads the setting
    with pytest.raises(SystemExit):
        embed_terms.main(["--batch", "0"])
