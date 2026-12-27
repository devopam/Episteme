"""question_mcp: translate a question to MeSH terms, the person confirms by MCP
elicitation, then search, and log (non-pg with a fake DB and a fake encoder; one pg smoke
test through a throwaway member of episteme_api_reader, episteme_test only). The
descriptor UIs D9xxxxx are fixture values."""

from __future__ import annotations

import asyncio
import json
import secrets
import threading
import time
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace

import mcp_types
import numpy as np
import psycopg
import pytest
from mcp import Client
from mcp.server.elicitation import render_elicitation_schema
from mcp.server.mcpserver import AcceptedElicitation, CancelledElicitation, DeclinedElicitation
from psycopg import sql
from psycopg.conninfo import make_conninfo

from episteme import config
from episteme.reference import question_mcp as qm
from episteme.reference.passage_results import sigmoid

_UNMATCHED = "unmatched: zzword"

_EXACT = [
    {
        "kind": "term",
        "descriptor_ui": "D9000001",
        "descriptor_name": "Stevens-Johnson Syndrome",
        "matched_text": "sjs",
        "matched_term": "SJS",
        "term_kind": "entry",
        "concept_relation": None,
        "basis": "exact",
        "score": None,
        "mesh_release": "2026",
        "note": None,
    },
    {
        "kind": "term",
        "descriptor_ui": "D9000002",
        "descriptor_name": "Amoxicillin",
        "matched_text": "amoxicillin",
        "matched_term": "Amoxicillin",
        "term_kind": "name",
        "concept_relation": None,
        "basis": "exact",
        "score": None,
        "mesh_release": "2026",
        "note": None,
    },
]

_SUGGESTED = [
    {
        "kind": "term",
        "descriptor_ui": "D9000007",
        "descriptor_name": "Anaphylaxis",
        "matched_text": None,
        "matched_term": "Anaphylactic Shock",
        "term_kind": "entry",
        "concept_relation": "NRW",
        "basis": "medcpt",
        "score": 0.875,
        "mesh_release": "2026",
        "note": None,
    },
    # The same descriptor as an exact term: not proposed twice.
    {**_EXACT[0], "basis": "medcpt", "score": 0.5, "matched_text": None},
]


def _note(text: str) -> dict:
    return {k: None for k in qm.TERM_FIELDS} | {"kind": "note", "note": text}


def _article(article_id: str, release: str) -> dict:
    return {
        "kind": "article",
        "article_id": article_id,
        "source": "pmc",
        "title": "t",
        "year": 2024,
        "score": 1.5,
        "relation": None,
        "release_id": release,
        "licence": "cc-by",
        "note": None,
        "source_file": "pmc/x.xml",
    }


def _article_note(text: str) -> dict:
    return {k: None for k in qm.ARTICLE_FIELDS} | {"kind": "note", "note": text}


def _passage(article_id: str, ord_: int, bm25: float, tier: str = "full_text") -> dict:
    return {
        "tier": tier,
        "article_id": article_id,
        "source": "pmc" if tier == "full_text" else "pubmed",
        "pmid": "1",
        "pmcid": article_id if tier == "full_text" else None,
        "doi": None,
        "title": f"title {article_id}",
        "journal": "J",
        "year": 2024,
        "license": "cc-by",
        "ord": ord_,
        "section_path": "Results",
        "kind": "paragraph",
        "text": f"{article_id}:{ord_}",
        "bm25_score": bm25,
        "matched_descriptors": ["D9000001"],
        "source_file": f"{article_id}.xml",
    }


_PASSAGE_QUERY_NOTE = "terms used: D9000001 Stevens-Johnson Syndrome; query: 'sjs'"


def _envelope(rows=None, notes=None) -> dict:
    """The jsonb object episteme_api.search_passages returns (0019)."""
    if rows is None:
        rows = [
            _passage("PMC1", 1, 9.0),
            _passage("PMC2", 4, 7.0),
            _passage("PMC1", 2, 5.0),
            _passage("PUB3", 0, 30.0, tier="abstract"),
        ]
    return {
        "rows": rows,
        "notes": [_PASSAGE_QUERY_NOTE] if notes is None else notes,
        "provenance": {
            "descriptors": ["D9000001", "D9000007"],
            "added_narrower": {},
            "query": "'sjs' | 'anaphylaxi'",
            "rank_text": "anaphylaxis sjs",
            "indexes": {
                "full_text": "article_passage_bm25_idx",
                "abstract": "article_body_pubmed_abstract_bm25_idx",
            },
            "settings": {"bm25_candidates": 200, "include_narrower": False},
            "releases": {"pmc": "pmc-2026-01", "pubmed": "pubmed-2026"},
        },
    }


class FakeDB:
    def __init__(self, match_rows, suggest_rows=()):
        self.match_rows = list(match_rows)
        self.suggest_rows = list(suggest_rows)
        self.calls: list[tuple] = []

    def match_terms(self, question):
        self.calls.append(("match_terms", question))
        return [dict(r) for r in self.match_rows]

    def suggest_terms(self, vector, model_revision):
        self.calls.append(("suggest_terms", vector, model_revision))
        return [dict(r) for r in self.suggest_rows]

    def search_terms(self, descriptor_uis, sources):
        self.calls.append(("search_terms", list(descriptor_uis), sources))
        return [
            _article("PMC1", "pmc-2026-01"),
            _article_note("terms used: D9000001 Stevens-Johnson Syndrome; query: 'sjs'"),
        ]

    def literature_by_mesh(self, substance_key, topic, from_year, to_year):
        self.calls.append(("literature_by_mesh", substance_key, topic, from_year, to_year))
        return [_article("PMC2", "lit-2026-02")]

    def search_passages(self, descriptor_uis, include_narrower):
        self.calls.append(("search_passages", list(descriptor_uis), include_narrower))
        return json.loads(json.dumps(getattr(self, "envelope", None) or _envelope()))

    def names(self):
        return [c[0] for c in self.calls]


class FakeEncoder:
    made = 0

    def __init__(self):
        FakeEncoder.made += 1

    def encode_queries(self, texts):
        assert len(texts) == 1
        return np.full((1, 768), 0.5, dtype=np.float32)


_NOW = datetime(2026, 11, 24, 23, 30, tzinfo=UTC)


class FakeScorer:
    """Scores a passage by the number in its text after the colon (``PMC1:2`` -> 2.0, so
    the cross-encoder order differs from BM25 in ``_envelope``). Batches of two; the clock
    is checked before each batch, as ``CrossEncoderScorer.score_batches`` does."""

    model = "fake/cross-encoder"
    revision = "fakerev"

    def __init__(self):
        self.calls: list[tuple] = []
        self.cut_words = 100  # a question of more words counts as cut

    def score_batches(self, question, passages, deadline, clock):
        self.calls.append((question, list(passages), deadline))
        truncated = len(question.split()) > self.cut_words
        out: list[float] = []
        for start in range(0, len(passages), 2):
            if clock() > deadline:
                return None
            out.extend(float(p.split(":")[1]) for p in passages[start : start + 2])
        return out, truncated


class FakeClock:
    """Each call returns the current time, then moves it on by ``step`` seconds."""

    def __init__(self, step=0.0):
        self.t, self.step = 100.0, step

    def __call__(self):
        now = self.t
        self.t += self.step
        return now


_LIMITS = {"passages_per_article": (3, 10), "max_articles": (20, 100)}


def _service(
    tmp_path, db, made=None, *, scorer=None, clock=None, rerank_max=200, budget_ms=8000, loads=None
):
    def factory():
        if made is not None:
            made.append(1)
        return FakeEncoder()

    def scorer_factory():
        if loads is not None:
            loads.append(1)
        return scorer if scorer is not None else FakeScorer()

    return qm.QuestionService(
        db,
        tmp_path / "log",
        encoder_factory=factory,
        now=lambda: _NOW,
        scorer_factory=scorer_factory,
        clock=clock or FakeClock(),
        settings=lambda: SimpleNamespace(
            rerank_max=rerank_max,
            rerank_max_tokens=256,
            rerank_question_max_tokens=64,
            rerank_budget_ms=budget_ms,
            table_passage_weight=0.5,
        ),
        limits=lambda: dict(_LIMITS),
    )


class FakeCtx:
    """``elicit`` builds its answer from the schema it receives."""

    def __init__(self, action="accept", ticks=(), error=None):
        self.action, self.ticks, self.error = action, ticks, error
        self.calls: list[tuple] = []

    async def elicit(self, message, schema):
        self.calls.append((message, schema))
        if self.error is not None:
            raise self.error
        if self.action == "accept":
            return AcceptedElicitation(data=schema(**{f"accept_{n}": True for n in self.ticks}))
        if self.action == "decline":
            return DeclinedElicitation()
        return CancelledElicitation()


def _log_lines(tmp_path):
    path = tmp_path / "log" / "question-2026-11-24.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


_LOG_KEYS = {
    "event",
    "ts",
    "question",
    "confirmation_id",
    "terms",
    "elicitation_action",
    "confirmed_by",
    "accepted",
    "rejected",
    "queries",
    "release_ids",
    "status",
    "model",
    "model_revision",
    "search_notes",
    "current_mesh_release",
}

_REV12 = config.MEDCPT_ARTICLE_REVISION[:12]


def _translate_three(tmp_path):
    db = FakeDB(_EXACT + [_note(_UNMATCHED)], _SUGGESTED)
    svc = _service(tmp_path, db)
    out = svc.translate_question("SJS after amoxicillin zzword")
    return svc, db, out


# ---------------------------------------------------------------------------
# translate_question


def test_exact_only_question_does_not_load_the_encoder(tmp_path):
    db = FakeDB(_EXACT)
    made: list[int] = []
    out = _service(tmp_path, db, made).translate_question("SJS after amoxicillin")
    assert made == []
    assert db.names() == ["match_terms"]
    assert [t["n"] for t in out["terms"]] == [1, 2]
    assert set(out["terms"][0]) == set(qm.TERM_FIELDS) | {"n", "model", "model_revision"}
    assert (out["terms"][0]["model"], out["terms"][0]["model_revision"]) == (None, None)
    assert out["mesh_release"] == "2026"
    assert out["notes"] == []
    assert set(out) == {"confirmation_id", "mesh_release", "terms", "notes"}


def test_unmatched_note_triggers_one_suggestion_with_the_doc_revision(tmp_path):
    db = FakeDB(_EXACT + [_note(_UNMATCHED)], _SUGGESTED + [_note("capped: x")])
    made: list[int] = []
    svc = _service(tmp_path, db, made)
    out = svc.translate_question("SJS after amoxicillin zzword")
    assert db.names() == ["match_terms", "suggest_terms"]
    _, vector, revision = db.calls[1]
    # The DOCUMENT-side revision of the stored vectors, not the query encoder's own.
    assert revision == config.MEDCPT_ARTICLE_REVISION != config.MEDCPT_QUERY_REVISION
    assert vector.startswith("[0.5,") and vector.endswith("]")
    assert len(vector[1:-1].split(",")) == 768
    # Exact terms first, then new suggestions; a descriptor is proposed once.
    assert [(t["n"], t["descriptor_ui"], t["basis"]) for t in out["terms"]] == [
        (1, "D9000001", "exact"),
        (2, "D9000002", "exact"),
        (3, "D9000007", "medcpt"),
    ]
    assert out["notes"] == [_UNMATCHED, "capped: x"]
    # Every suggestion carries its basis: model, document-side revision, score, release.
    sug = out["terms"][2]
    assert (sug["model"], sug["model_revision"], sug["score"], sug["mesh_release"]) == (
        config.MEDCPT_ARTICLE_MODEL,
        config.MEDCPT_ARTICLE_REVISION,
        0.875,
        "2026",
    )
    line = _log_lines(tmp_path)[-1]
    assert line["event"] == "translate" and line["status"] == "proposed"
    assert (line["model"], line["model_revision"]) == (
        config.MEDCPT_ARTICLE_MODEL,
        config.MEDCPT_ARTICLE_REVISION,
    )
    assert line["terms"][2]["model_revision"] == config.MEDCPT_ARTICLE_REVISION
    assert line["terms"][0]["model"] is None
    svc.translate_question("another zzword")
    assert made == [1]  # loaded once per process


def test_confirmation_id_is_stable_for_equal_input(tmp_path):
    a = _translate_three(tmp_path)[2]["confirmation_id"]
    b = _translate_three(tmp_path)[2]["confirmation_id"]
    assert a == b and len(a) == 64
    expected = qm.confirmation_id(
        "SJS after amoxicillin zzword",
        "2026",
        [
            {"descriptor_ui": "D9000001", "basis": "exact", "score": None},
            {"descriptor_ui": "D9000002", "basis": "exact", "score": None},
            {"descriptor_ui": "D9000007", "basis": "medcpt", "score": 0.875},
        ],
    )
    assert a == expected
    other = _service(tmp_path, FakeDB(_EXACT)).translate_question("SJS after amoxicillin")
    assert other["confirmation_id"] != a


# ---------------------------------------------------------------------------
# search_confirmed


def _confirm(svc, cid, ctx, **kw):
    return asyncio.run(svc.search_confirmed(cid, ctx, **kw))


def test_unknown_confirmation_runs_no_search(tmp_path):
    svc, db, _ = _translate_three(tmp_path)
    ctx = FakeCtx(ticks=(1,))
    out = _confirm(svc, "0" * 64, ctx)
    assert out["status"] == "unknown_confirmation"
    assert out["rows"] == [] and ctx.calls == []
    assert "search_terms" not in db.names()
    # Spec 5.4: one log entry per search_confirmed call, also for an unknown id.
    line = _log_lines(tmp_path)[-1]
    assert set(line) == _LOG_KEYS
    assert (line["event"], line["status"], line["confirmation_id"]) == (
        "confirm",
        "unknown_confirmation",
        "0" * 64,
    )
    assert line["question"] is None and line["accepted"] == []


@pytest.mark.parametrize(
    ("ctx", "status", "action"),
    [
        (FakeCtx(action="decline"), "declined", "decline"),
        (FakeCtx(action="cancel"), "cancelled", "cancel"),
        (FakeCtx(action="accept", ticks=()), "nothing_accepted", "accept"),
    ],
)
def test_no_search_without_an_accepted_term(tmp_path, ctx, status, action):
    svc, db, tr = _translate_three(tmp_path)
    out = _confirm(svc, tr["confirmation_id"], ctx, substance_key=7)
    assert out["status"] == status
    assert db.names() == ["match_terms", "suggest_terms"]
    assert out["accepted"] == [] and out["rows"] == []
    assert [t["n"] for t in out["rejected"]] == [1, 2, 3]
    line = _log_lines(tmp_path)[-1]
    assert line["event"] == "confirm" and line["elicitation_action"] == action
    assert line["status"] == status
    assert line["confirmed_by"] == ("user via MCP elicitation" if action == "accept" else None)


def test_seam_elicitation_error_propagates_without_a_confirm_line(tmp_path):
    # As on the server path: a failed elicitation is no confirmation, so no confirm line.
    svc, db, tr = _translate_three(tmp_path)
    with pytest.raises(RuntimeError, match="Method not found"):
        _confirm(svc, tr["confirmation_id"], FakeCtx(error=RuntimeError("Method not found")))
    assert "search_terms" not in db.names()
    assert [line["event"] for line in _log_lines(tmp_path)] == ["translate"]


def test_accept_terms_1_and_3_searches_only_those(tmp_path):
    svc, db, tr = _translate_three(tmp_path)
    ctx = FakeCtx(ticks=(1, 3))
    out = _confirm(
        svc,
        tr["confirmation_id"],
        ctx,
        sources=["pmc"],
        substance_key=7,
        from_year=2020,
        to_year=2025,
    )
    assert out["status"] == "searched"
    assert db.calls[2:] == [
        ("match_terms", "Stevens-Johnson Syndrome"),  # the MeSH release re-check
        ("search_terms", ["D9000001", "D9000007"], ["pmc"]),
        ("literature_by_mesh", 7, "Stevens-Johnson Syndrome", 2020, 2025),
        ("literature_by_mesh", 7, "Anaphylaxis", 2020, 2025),
    ]
    assert [t["descriptor_ui"] for t in out["accepted"]] == ["D9000001", "D9000007"]
    assert [t["descriptor_ui"] for t in out["rejected"]] == ["D9000002"]
    assert [r["article_id"] for r in out["rows"] if r["kind"] == "article"] == [
        "PMC1",
        "PMC2",
        "PMC2",
    ]
    prov = out["provenance"]
    assert prov["question"] == "SJS after amoxicillin zzword"
    assert prov["queries"] == ["terms used: D9000001 Stevens-Johnson Syndrome; query: 'sjs'"]
    assert prov["release_ids"] == ["lit-2026-02", "pmc-2026-01"]
    assert prov["confirmed_by"] == "user via MCP elicitation"
    assert prov["model_revision"] == config.MEDCPT_ARTICLE_REVISION
    assert prov["model"] == config.MEDCPT_ARTICLE_MODEL
    assert prov["parts"] == [
        {"via": "search_terms", "status": "searched"},
        {"via": "literature_by_mesh: Stevens-Johnson Syndrome", "status": "searched"},
        {"via": "literature_by_mesh: Anaphylaxis", "status": "searched"},
    ]
    assert [t["n"] for t in prov["proposed"]] == [1, 2, 3]
    assert prov["proposed"][2]["model_revision"] == config.MEDCPT_ARTICLE_REVISION
    # The person saw every proposed term, titled with its basis.
    message, schema = ctx.calls[0]
    assert "SJS after amoxicillin zzword" in message
    assert config.MEDCPT_ARTICLE_MODEL in message and config.MEDCPT_ARTICLE_REVISION in message
    titles = [f.title for f in schema.model_fields.values()]
    assert titles == [
        "Stevens-Johnson Syndrome (D9000001) — exact",
        "Amoxicillin (D9000002) — exact",
        f"Anaphylaxis (D9000007) — medcpt, score 0.875, NRW, "
        f"{config.MEDCPT_ARTICLE_MODEL}@{_REV12}",
    ]


class FailingDB(FakeDB):
    def search_terms(self, descriptor_uis, sources):
        self.calls.append(("search_terms", list(descriptor_uis), sources))
        raise RuntimeError("SELECT secret FROM somewhere -- params")


def test_failed_search_still_logs_the_confirmation(tmp_path):
    db = FailingDB(_EXACT + [_note(_UNMATCHED)], _SUGGESTED)
    svc = _service(tmp_path, db)
    tr = svc.translate_question("SJS after amoxicillin zzword")
    with pytest.raises(RuntimeError):
        _confirm(svc, tr["confirmation_id"], FakeCtx(ticks=(1, 3)))
    lines = _log_lines(tmp_path)
    assert [line["event"] for line in lines] == ["translate", "confirm"]
    confirm = lines[-1]
    assert set(confirm) == _LOG_KEYS | {"error"}
    assert confirm["error"] == "RuntimeError" and confirm["status"] == "error"
    assert "secret" not in json.dumps(confirm)
    assert confirm["confirmed_by"] == "user via MCP elicitation"
    assert [t["n"] for t in confirm["accepted"]] == [1, 3]
    assert confirm["queries"] == [] and confirm["release_ids"] == []


def test_provenance_carries_the_search_parameters(tmp_path):
    svc, _, tr = _translate_three(tmp_path)
    out = _confirm(
        svc,
        tr["confirmation_id"],
        FakeCtx(ticks=(1,)),
        sources=["pmc"],
        substance_key=7,
        from_year=2020,
        to_year=2025,
    )
    prov = out["provenance"]
    assert (prov["sources"], prov["substance_key"], prov["from_year"], prov["to_year"]) == (
        ["pmc"],
        7,
        2020,
        2025,
    )
    # The years filter only literature_by_mesh; search_terms has no year argument.
    assert prov["years_apply_to"] == "literature_by_mesh"
    assert "error" not in _log_lines(tmp_path)[-1]


def test_no_literature_call_without_substance_key(tmp_path):
    svc, db, tr = _translate_three(tmp_path)
    out = _confirm(svc, tr["confirmation_id"], FakeCtx(ticks=(2,)))
    assert out["status"] == "searched"
    assert db.calls[2:] == [
        ("match_terms", "Amoxicillin"),
        ("search_terms", ["D9000002"], None),
    ]
    assert out["provenance"]["years_apply_to"] == "literature_by_mesh"


def test_log_lines_carry_the_exact_keys(tmp_path):
    svc, _, tr = _translate_three(tmp_path)
    _confirm(svc, tr["confirmation_id"], FakeCtx(ticks=(1,)))
    translate, confirm = _log_lines(tmp_path)
    assert set(translate) == _LOG_KEYS and set(confirm) == _LOG_KEYS
    assert translate["event"] == "translate" and translate["elicitation_action"] is None
    assert translate["ts"] == "2026-11-24T23:30:00+00:00"
    assert [t["descriptor_ui"] for t in translate["terms"]] == ["D9000001", "D9000002", "D9000007"]
    assert confirm["confirmation_id"] == tr["confirmation_id"]
    assert confirm["elicitation_action"] == "accept"
    assert confirm["confirmed_by"] == "user via MCP elicitation"
    assert [t["n"] for t in confirm["accepted"]] == [1]
    assert [t["n"] for t in confirm["rejected"]] == [2, 3]
    assert confirm["queries"] == ["terms used: D9000001 Stevens-Johnson Syndrome; query: 'sjs'"]
    assert confirm["release_ids"] == ["pmc-2026-01"]
    assert confirm["status"] == "searched" and confirm["current_mesh_release"] == "2026"
    assert confirm["search_notes"] == [
        {
            "via": "search_terms",
            "note": "terms used: D9000001 Stevens-Johnson Syndrome; query: 'sjs'",
        }
    ]
    assert confirm["model_revision"] == config.MEDCPT_ARTICLE_REVISION


def test_log_file_name_uses_the_utc_date(tmp_path):
    # 03:00 on the 25th in UTC+05:30 is 21:30 on the 24th in UTC.
    local = datetime(2026, 11, 25, 3, 0, tzinfo=timezone(timedelta(hours=5, minutes=30)))
    svc = qm.QuestionService(FakeDB(_EXACT), tmp_path, now=lambda: local)
    svc.translate_question("SJS")
    assert [p.name for p in tmp_path.iterdir()] == ["question-2026-11-24.jsonl"]
    line = json.loads((tmp_path / "question-2026-11-24.jsonl").read_text(encoding="utf-8"))
    assert line["ts"] == "2026-11-24T21:30:00+00:00"


def test_no_log_dir_writes_no_log(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    svc = qm.QuestionService(FakeDB(_EXACT), None)
    out = svc.translate_question("SJS")
    assert out["terms"]
    assert not any(p.is_file() for p in tmp_path.rglob("*"))


class NotesDB(FakeDB):
    """search_terms and literature_by_mesh give the rows set on the instance."""

    def __init__(self, search_rows, literature_rows):
        super().__init__(_EXACT + [_note(_UNMATCHED)], _SUGGESTED)
        self.search_rows, self.literature_rows = search_rows, literature_rows

    def search_terms(self, descriptor_uis, sources):
        self.calls.append(("search_terms", list(descriptor_uis), sources))
        return [dict(r) for r in self.search_rows]

    def literature_by_mesh(self, substance_key, topic, from_year, to_year):
        self.calls.append(("literature_by_mesh", substance_key, topic, from_year, to_year))
        return [dict(r) for r in self.literature_rows.get(topic, [])]


def _notes_run(tmp_path, db, ticks=(1, 3)):
    svc = _service(tmp_path, db)
    tr = svc.translate_question("SJS after amoxicillin zzword")
    return _confirm(svc, tr["confirmation_id"], FakeCtx(ticks=ticks), substance_key=7)


_TERMS_USED = "terms used: D9000001 Stevens-Johnson Syndrome; query: 'sjs'"


def test_every_search_note_is_in_provenance_and_log_with_via(tmp_path):
    db = NotesDB(
        [_article("PMC1", "pmc-2026-01"), _article_note(_TERMS_USED), _article_note("capped: x")],
        {
            "Stevens-Johnson Syndrome": [_article_note("no rows"), _article("PMC2", "lit-1")],
            "Anaphylaxis": [_article("PMC3", "lit-1")],
        },
    )
    out = _notes_run(tmp_path, db)
    assert out["status"] == "searched"
    expected = [
        {"via": "search_terms", "note": _TERMS_USED},
        {"via": "search_terms", "note": "capped: x"},
        {"via": "literature_by_mesh: Stevens-Johnson Syndrome", "note": "no rows"},
    ]
    assert out["provenance"]["search_notes"] == expected
    assert _log_lines(tmp_path)[-1]["search_notes"] == expected


def test_not_run_note_from_search_terms_gives_not_run(tmp_path):
    note = "not run: time budget of 25000 ms spent before D9000001 / pubmed finished; x"
    db = NotesDB([_article_note(note)], {"Anaphylaxis": [_article("PMC3", "lit-1")]})
    out = _notes_run(tmp_path, db)
    assert out["status"] == "not_run"
    assert {"via": "search_terms", "note": note} in out["provenance"]["search_notes"]
    assert out["provenance"]["parts"][0] == {"via": "search_terms", "status": "not_run"}
    line = _log_lines(tmp_path)[-1]
    assert line["status"] == "not_run"
    assert {"via": "search_terms", "note": note} in line["search_notes"]


def test_literature_partial_note_drops_its_rows(tmp_path):
    partial = "partial: time budget of 25000 ms spent; years from 2019 down not fully searched"
    db = NotesDB(
        [_article("PMC1", "pmc-2026-01"), _article_note(_TERMS_USED)],
        {
            "Stevens-Johnson Syndrome": [_article_note(partial), _article("PMC2", "lit-old")],
            "Anaphylaxis": [_article("PMC3", "lit-1")],
        },
    )
    out = _notes_run(tmp_path, db)
    # Decision 2a: never partial. The partial call's article rows are dropped.
    assert out["status"] == "not_run"
    assert [r["article_id"] for r in out["rows"] if r["kind"] == "article"] == ["PMC1", "PMC3"]
    sjs = "literature_by_mesh: Stevens-Johnson Syndrome"
    assert [r["kind"] for r in out["rows"] if r["via"] == sjs] == ["note"]
    prov = out["provenance"]
    assert {"via": sjs, "note": partial} in prov["search_notes"]
    assert {"via": sjs, "status": "not_run"} in prov["parts"]
    assert {"via": "literature_by_mesh: Anaphylaxis", "status": "searched"} in prov["parts"]
    assert "lit-old" not in prov["release_ids"]
    line = _log_lines(tmp_path)[-1]
    assert line["status"] == "not_run" and {"via": sjs, "note": partial} in line["search_notes"]


@pytest.mark.parametrize("new_release", ["2027", None])
def test_old_confirmation_after_a_mesh_release_change_is_refused(tmp_path, new_release):
    svc, db, tr = _translate_three(tmp_path)
    # The vocabulary changes after translate_question: a new release, or the descriptor
    # is gone (no term row).
    db.match_rows = (
        [{**r, "mesh_release": new_release} for r in _EXACT] if new_release else [_note("x")]
    )
    out = _confirm(svc, tr["confirmation_id"], FakeCtx(ticks=(1,)), substance_key=7)
    assert out["status"] == "stale_confirmation"
    assert out["rows"] == []
    assert "search_terms" not in db.names() and "literature_by_mesh" not in db.names()
    assert out["provenance"]["current_mesh_release"] == new_release
    line = _log_lines(tmp_path)[-1]
    assert line["status"] == "stale_confirmation"
    assert line["current_mesh_release"] == new_release
    assert line["confirmed_by"] == "user via MCP elicitation"


def test_confirm_schema_is_spec_valid_flat_bools(tmp_path):
    _, _, tr = _translate_three(tmp_path)
    rendered = render_elicitation_schema(qm.confirm_schema(tr["terms"]))
    assert list(rendered["properties"]) == ["accept_1", "accept_2", "accept_3"]
    for prop in rendered["properties"].values():
        assert prop["type"] == "boolean" and prop["default"] is False
    assert rendered.get("required", []) == []


def test_vector_literal():
    assert qm.vector_literal(np.array([0.5, -1.0], dtype=np.float32)) == "[0.5,-1.0]"


# ---------------------------------------------------------------------------
# search_passages


def _confirmed(tmp_path, ticks=(1, 3), **kw):
    db = FakeDB(_EXACT + [_note(_UNMATCHED)], _SUGGESTED)
    svc = _service(tmp_path, db, **kw)
    tr = svc.translate_question("SJS after amoxicillin zzword")
    out = _confirm(svc, tr["confirmation_id"], FakeCtx(ticks=ticks))
    assert out["status"] == "searched"
    db.calls.clear()
    return svc, db, tr["confirmation_id"]


def test_search_passages_not_confirmed(tmp_path):
    # Proposed but never confirmed: no database call, no model load.
    db = FakeDB(_EXACT + [_note(_UNMATCHED)], _SUGGESTED)
    loads: list[int] = []
    svc = _service(tmp_path, db, loads=loads)
    cid = svc.translate_question("SJS after amoxicillin zzword")["confirmation_id"]
    db.calls.clear()
    out = svc.search_passages(cid)
    assert out["status"] == "not_confirmed" and out["articles"] == []
    assert db.calls == [] and loads == []
    # A declined confirmation keeps no accepted set.
    _confirm(svc, cid, FakeCtx(action="decline"))
    db.calls.clear()
    assert svc.search_passages(cid)["status"] == "not_confirmed"
    assert db.calls == []
    # A server restart: a new service does not know the confirmation.
    svc2, db2, cid2 = _confirmed(tmp_path)
    fresh = _service(tmp_path, db2)
    assert fresh.search_passages(cid2)["status"] == "not_confirmed"
    assert db2.calls == []
    # A later decline of the same id drops the stored set.
    _confirm(svc2, cid2, FakeCtx(action="decline"))
    db2.calls.clear()
    assert svc2.search_passages(cid2)["status"] == "not_confirmed"
    assert db2.calls == []
    line = _log_lines(tmp_path)[-1]
    assert (line["event"], line["via"], line["status"]) == (
        "search",
        "search_passages",
        "not_confirmed",
    )


def test_search_passages_uses_accepted_terms_only(tmp_path):
    scorer = FakeScorer()
    svc, db, cid = _confirmed(tmp_path, scorer=scorer)
    out = svc.search_passages(cid)
    assert out["status"] == "searched"
    assert db.calls == [
        ("match_terms", "Stevens-Johnson Syndrome"),  # the MeSH release re-check
        ("search_passages", ["D9000001", "D9000007"], False),
    ]
    # Every candidate is scored against the question of the confirmation.
    question, passages, _ = scorer.calls[0]
    assert question == "SJS after amoxicillin zzword"
    assert passages == ["PMC1:1", "PMC2:4", "PMC1:2", "PUB3:0"]
    # Cross-encoder order inside the full-text tier; the abstract tier after it.
    assert [a["article_id"] for a in out["articles"]] == ["PMC2", "PMC1", "PUB3"]
    assert [p["ord"] for p in out["articles"][1]["passages"]] == [2, 1]
    assert out["articles"][0]["passages"][0]["cross_encoder_score"] == 4.0
    assert out["articles"][0]["passages"][0]["score"] == pytest.approx(sigmoid(4.0))
    assert out["articles"][0]["passages"][0]["bm25_score"] == 7.0
    prov = out["provenance"]
    assert prov["reranked"] is True
    assert (prov["rerank_model"], prov["rerank_revision"]) == ("fake/cross-encoder", "fakerev")
    assert [t["descriptor_ui"] for t in prov["accepted"]] == ["D9000001", "D9000007"]
    assert prov["descriptors"] == ["D9000001", "D9000007"]
    assert prov["query"] == "'sjs' | 'anaphylaxi'"
    assert prov["indexes"]["full_text"] == "article_passage_bm25_idx"
    assert prov["releases"] == {"pmc": "pmc-2026-01", "pubmed": "pubmed-2026"}
    assert prov["notes"] == [_PASSAGE_QUERY_NOTE]
    assert prov["settings"]["rerank_max"] == 200
    assert prov["settings"]["rerank_max_tokens"] == 256
    assert prov["settings"]["table_passage_weight"] == 0.5
    assert prov["settings"]["rerank_question_max_tokens"] == 64
    assert prov["question_truncated"] is False
    assert (prov["reranked_top"], prov["rerank_max_tokens"]) == (200, 256)
    assert prov["settings"]["rerank_budget_ms"] == 8000
    assert prov["settings"]["passages_per_article"] == 3
    assert prov["settings"]["max_articles"] == 20
    assert prov["settings"]["bm25_candidates"] == 200
    # Repeatable: the same call gives the same result.
    assert svc.search_passages(cid) == out
    # include_narrower and max_articles reach the call and the cap.
    db.calls.clear()
    out = svc.search_passages(cid, include_narrower=True, max_articles=1)
    assert db.calls[-1] == ("search_passages", ["D9000001", "D9000007"], True)
    assert [a["article_id"] for a in out["articles"]] == ["PMC2"]
    assert out["provenance"]["settings"]["max_articles"] == 1
    out = svc.search_passages(cid, max_articles=500)
    assert out["provenance"]["settings"]["max_articles"] == 100
    assert "capped: max_articles 100" in out["provenance"]["notes"]
    with pytest.raises(ValueError, match="max_articles"):
        svc.search_passages(cid, max_articles=0)


def test_search_passages_stale_confirmation(tmp_path):
    svc, db, cid = _confirmed(tmp_path)
    db.match_rows = [{**r, "mesh_release": "2027"} for r in _EXACT]
    out = svc.search_passages(cid)
    assert out["status"] == "stale_confirmation" and out["articles"] == []
    assert "search_passages" not in db.names()
    assert out["provenance"]["current_mesh_release"] == "2027"
    line = _log_lines(tmp_path)[-1]
    assert line["status"] == "stale_confirmation" and line["current_mesh_release"] == "2027"


def test_rerank_budget_falls_back_whole(tmp_path):
    # Budget 1 s; every clock call moves 0.6 s: the first batch starts in time, the second
    # would start late. The whole result is BM25 order, never a mix.
    scorer = FakeScorer()
    svc, _, cid = _confirmed(tmp_path, scorer=scorer, clock=FakeClock(step=0.6), budget_ms=1000)
    out = svc.search_passages(cid)
    assert out["status"] == "searched"
    assert len(scorer.calls) == 1
    prov = out["provenance"]
    assert prov["reranked"] is False
    assert "not reranked: budget" in prov["notes"]
    assert [a["article_id"] for a in out["articles"]] == ["PMC1", "PMC2", "PUB3"]
    assert [p["ord"] for p in out["articles"][0]["passages"]] == [1, 2]
    assert all(p["score"] == p["bm25_score"] for a in out["articles"] for p in a["passages"])
    assert all(p["scored_by"] == "bm25" for a in out["articles"] for p in a["passages"])
    # One budget for both tiers: the abstract candidate was in the same scoring call.
    assert scorer.calls[0][1][-1] == "PUB3:0"


def test_rerank_deadline_is_budget_after_start(tmp_path):
    scorer = FakeScorer()
    svc, _, cid = _confirmed(tmp_path, scorer=scorer, budget_ms=1500)
    svc.search_passages(cid)
    _, _, deadline = scorer.calls[0]
    assert deadline == pytest.approx(101.5)  # FakeClock stands at 100.0


def test_rerank_max_caps_pairs(tmp_path):
    # Owner decision 2026-11-27: in each tier only the top rerank_max candidates by BM25
    # are scored and re-ordered; the rest of the tier follows in BM25 order (not
    # dropped). No capped note.
    scorer = FakeScorer()
    svc, db, cid = _confirmed(tmp_path, scorer=scorer, rerank_max=2)
    db.envelope = _envelope(
        rows=[
            _passage("PMC1", 1, 9.0),
            _passage("PMC2", 4, 7.0),
            _passage("PMC3", 9, 6.0),
            _passage("PUB4", 0, 30.0, tier="abstract"),
            _passage("PUB5", 3, 20.0, tier="abstract"),
            _passage("PUB6", 0, 10.0, tier="abstract"),
        ]
    )
    out = svc.search_passages(cid)
    assert len(scorer.calls) == 1  # one deadline covers both tiers
    _, passages, _ = scorer.calls[0]
    assert passages == ["PMC1:1", "PMC2:4", "PUB4:0", "PUB5:3"]
    assert [a["article_id"] for a in out["articles"]] == [
        "PMC2",
        "PMC1",
        "PMC3",
        "PUB5",
        "PUB4",
        "PUB6",
    ]
    by = {a["article_id"]: a["passages"][0]["scored_by"] for a in out["articles"]}
    assert by == {
        "PMC2": "cross_encoder",
        "PMC1": "cross_encoder",
        "PMC3": "bm25",
        "PUB5": "cross_encoder",
        "PUB4": "cross_encoder",
        "PUB6": "bm25",
    }
    prov = out["provenance"]
    assert not any(n.startswith("capped: rerank_max") for n in prov["notes"])
    assert (prov["reranked"], prov["reranked_top"], prov["rerank_max_tokens"]) == (True, 2, 256)


def test_provenance_records_a_cut_question(tmp_path):
    scorer = FakeScorer()
    scorer.cut_words = 2
    svc, _, cid = _confirmed(tmp_path, scorer=scorer)
    out = svc.search_passages(cid)
    assert out["provenance"]["question_truncated"] is True
    assert out["provenance"]["settings"]["rerank_question_max_tokens"] == 64


def test_top_selection_uses_the_weighted_bm25_score(tmp_path):
    # rerank_max 1: the table (BM25 9.0, weighted 4.5) loses the one scored place to the
    # paragraph (6.0) and follows in weighted BM25 order.
    scorer = FakeScorer()
    svc, db, cid = _confirmed(tmp_path, scorer=scorer, rerank_max=1)
    table = {**_passage("PMC1", 7, 9.0), "kind": "table"}
    db.envelope = _envelope(rows=[table, _passage("PMC2", 3, 6.0)])
    out = svc.search_passages(cid)
    _, passages, _ = scorer.calls[0]
    assert passages == ["PMC2:3"]
    assert [a["article_id"] for a in out["articles"]] == ["PMC2", "PMC1"]
    p = out["articles"][1]["passages"][0]
    assert (p["kind"], p["weight"], p["scored_by"], p["score"]) == ("table", 0.5, "bm25", 4.5)


def test_abstract_tier_survives_a_full_full_text_tier(tmp_path):
    # The full-text tier alone reaches rerank_max: the abstract tier is still scored and
    # shown after the full-text tier, and the full-text rest follows in BM25 order.
    scorer = FakeScorer()
    svc, _, cid = _confirmed(tmp_path, scorer=scorer, rerank_max=2)
    out = svc.search_passages(cid)
    _, passages, _ = scorer.calls[0]
    assert passages == ["PMC1:1", "PMC2:4", "PUB3:0"]
    assert [a["article_id"] for a in out["articles"]] == ["PMC2", "PMC1", "PUB3"]
    assert [a["tier"] for a in out["articles"]] == ["full_text", "full_text", "abstract"]
    assert [(p["ord"], p["scored_by"]) for p in out["articles"][1]["passages"]] == [
        (1, "cross_encoder"),
        (2, "bm25"),
    ]
    assert out["articles"][2]["passages"][0]["scored_by"] == "cross_encoder"


class SlowScorer(FakeScorer):
    """Records how many scoring calls run at the same time."""

    def __init__(self):
        super().__init__()
        self.active = self.peak = 0
        self.guard = threading.Lock()

    def score_batches(self, question, passages, deadline, clock):
        with self.guard:
            self.active += 1
            self.peak = max(self.peak, self.active)
        time.sleep(0.05)
        try:
            return super().score_batches(question, passages, deadline, clock)
        finally:
            with self.guard:
                self.active -= 1


def test_scoring_calls_are_serialized(tmp_path):
    scorer = SlowScorer()
    svc, _, cid = _confirmed(tmp_path, scorer=scorer)
    results: list[dict] = []
    threads = [
        threading.Thread(target=lambda: results.append(svc.search_passages(cid))) for _ in range(4)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(scorer.calls) == 4 and scorer.peak == 1
    assert all(r == results[0] for r in results)


def test_interleaved_calls_keep_their_own_truncation_flag(tmp_path):
    scorer = SlowScorer()
    scorer.cut_words = 3
    svc, _, _ = _confirmed(tmp_path, scorer=scorer)
    long_q, short_q = "one two three four five six seven", "short"
    results: dict[int, dict] = {}

    def run(n, question):
        results[n] = svc._search_passages_for(["D9000001", "D9000007"], question, False, None)

    threads = [
        threading.Thread(target=run, args=(n, long_q if n % 2 == 0 else short_q)) for n in range(6)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    for n, out in results.items():
        assert out["provenance"]["question_truncated"] is (n % 2 == 0)


def test_search_passages_log_line(tmp_path):
    svc, _, cid = _confirmed(tmp_path)
    svc.search_passages(cid)
    line = _log_lines(tmp_path)[-1]
    assert set(line) >= _LOG_KEYS
    assert (line["event"], line["via"], line["status"]) == ("search", "search_passages", "searched")
    assert line["question"] == "SJS after amoxicillin zzword"
    assert [t["descriptor_ui"] for t in line["accepted"]] == ["D9000001", "D9000007"]
    assert line["queries"] == [_PASSAGE_QUERY_NOTE]
    assert line["release_ids"] == ["pmc-2026-01", "pubmed-2026"]
    assert (line["model"], line["model_revision"]) == ("fake/cross-encoder", "fakerev")
    assert line["counts"] == {"candidates": 4, "scored": 4, "articles": 3}
    assert line["reranked"] is True
    assert line["include_narrower"] is False and line["max_articles"] == 20
    assert set(line["timings_ms"]) == {"sql", "rerank"}
    assert {"via": "search_passages", "note": _PASSAGE_QUERY_NOTE} in line["search_notes"]


class FailingPassageDB(FakeDB):
    def search_passages(self, descriptor_uis, include_narrower):
        raise RuntimeError("SELECT secret FROM somewhere -- params")


def test_failed_passage_search_logs_the_error_type(tmp_path):
    db = FailingPassageDB(_EXACT + [_note(_UNMATCHED)], _SUGGESTED)
    svc = _service(tmp_path, db)
    cid = svc.translate_question("SJS after amoxicillin zzword")["confirmation_id"]
    _confirm(svc, cid, FakeCtx(ticks=(1,)))
    with pytest.raises(RuntimeError):
        svc.search_passages(cid)
    line = _log_lines(tmp_path)[-1]
    assert (line["via"], line["status"], line["error"]) == (
        "search_passages",
        "error",
        "RuntimeError",
    )
    assert "secret" not in json.dumps(line)


def test_sql_not_run_note_gives_not_run(tmp_path):
    loads: list[int] = []
    svc, db, cid = _confirmed(tmp_path, loads=loads)
    db.envelope = _envelope(rows=[], notes=["not run: time budget; search with fewer terms"])
    out = svc.search_passages(cid)
    assert out["status"] == "not_run" and out["articles"] == []
    assert out["provenance"]["notes"] == ["not run: time budget; search with fewer terms"]
    assert out["provenance"]["reranked"] is False
    assert loads == []  # no model load when nothing is scored
    assert (out["provenance"]["rerank_model"], out["provenance"]["rerank_revision"]) == (
        config.MEDCPT_CROSS_MODEL,
        config.MEDCPT_CROSS_REVISION,
    )
    assert _log_lines(tmp_path)[-1]["status"] == "not_run"


# ---------------------------------------------------------------------------
# The MCP server, through the SDK's in-process client


def _structured(result) -> dict:
    assert not result.is_error, result
    data = result.structured_content
    return data.get("result", data) if set(data) == {"result"} else data


def test_agent_cannot_pass_descriptor_uis(tmp_path):
    server = qm.build_server(_service(tmp_path, FakeDB(_EXACT)))
    tools = {t.name: t for t in asyncio.run(server.list_tools())}
    assert set(tools) == {"translate_question", "find_terms", "search_confirmed", "search_passages"}
    props = set(tools["search_confirmed"].input_schema["properties"])
    # No term list, and the injected confirmation is not an argument either.
    assert props == {"confirmation_id", "sources", "substance_key", "from_year", "to_year"}
    assert tools["search_confirmed"].input_schema.get("required") == ["confirmation_id"]
    props = set(tools["search_passages"].input_schema["properties"])
    assert props == {"confirmation_id", "include_narrower", "max_articles"}
    assert tools["search_passages"].input_schema.get("required") == ["confirmation_id"]
    assert "search_passages" in server.instructions
    assert set(tools["translate_question"].input_schema["properties"]) == {"question"}


def _ticking(*ns):
    async def callback(context, params):
        assert set(params.requested_schema["properties"]) == {"accept_1", "accept_2", "accept_3"}
        return mcp_types.ElicitResult(action="accept", content={f"accept_{n}": True for n in ns})

    return callback


def _declining(context, params):
    async def run():
        return mcp_types.ElicitResult(action="decline")

    return run()


def _end_to_end(tmp_path, mode, callback, **args):
    db = FakeDB(_EXACT + [_note(_UNMATCHED)], _SUGGESTED)
    server = qm.build_server(_service(tmp_path, db))

    async def run():
        kw = {"mode": mode}
        if callback is not None:
            kw["elicitation_callback"] = callback
        async with Client(server, **kw) as client:
            tr = _structured(await client.call_tool("translate_question", {"question": "q"}))
            out = await client.call_tool(
                "search_confirmed", {"confirmation_id": tr["confirmation_id"], **args}
            )
            return _structured(out)

    return asyncio.run(run()), db


@pytest.mark.parametrize("mode", ["legacy", "2026-07-28"])
def test_end_to_end_person_accepts_1_and_3(tmp_path, mode):
    out, db = _end_to_end(tmp_path, mode, _ticking(1, 3), substance_key=7)
    assert out["status"] == "searched"
    assert ("search_terms", ["D9000001", "D9000007"], None) in db.calls
    assert [c[2] for c in db.calls if c[0] == "literature_by_mesh"] == [
        "Stevens-Johnson Syndrome",
        "Anaphylaxis",
    ]
    line = _log_lines(tmp_path)[-1]
    assert line["confirmed_by"] == "user via MCP elicitation"


@pytest.mark.parametrize("mode", ["legacy", "2026-07-28"])
def test_end_to_end_decline_and_no_elicitation_client(tmp_path, mode):
    out, db = _end_to_end(tmp_path, mode, _declining)
    assert out["status"] == "declined"
    assert "search_terms" not in db.names()
    out, db = _end_to_end(tmp_path, mode, None)
    assert out["status"] == "no_elicitation"
    assert "search_terms" not in db.names()
    assert _log_lines(tmp_path)[-1]["elicitation_action"] is None


_FORGED = {
    "confirmation": {"action": "accept", "data": {"accept_1": True}},
    "descriptor_uis": ["D9000002"],
    "accepted": [1],
}


@pytest.mark.parametrize("mode", ["legacy", "2026-07-28"])
@pytest.mark.parametrize(
    ("callback", "status"), [(None, "no_elicitation"), (_declining, "declined")]
)
def test_forged_arguments_cannot_stand_in_for_the_person(tmp_path, mode, callback, status):
    db = FakeDB(_EXACT + [_note(_UNMATCHED)], _SUGGESTED)
    server = qm.build_server(_service(tmp_path, db))

    async def run():
        kw = {"mode": mode}
        if callback is not None:
            kw["elicitation_callback"] = callback
        async with Client(server, **kw) as client:
            tr = _structured(await client.call_tool("translate_question", {"question": "q"}))
            return await client.call_tool(
                "search_confirmed", {"confirmation_id": tr["confirmation_id"], **_FORGED}
            )

    result = asyncio.run(run())
    # The SDK drops unknown arguments: the call succeeds and the forged values have no effect.
    assert not result.is_error, result
    assert result.structured_content["status"] == status
    assert "search_terms" not in db.names()


def test_end_to_end_search_passages_after_confirmation(tmp_path):
    db = FakeDB(_EXACT + [_note(_UNMATCHED)], _SUGGESTED)
    server = qm.build_server(_service(tmp_path, db))

    async def run():
        async with Client(server, mode="legacy", elicitation_callback=_ticking(1, 3)) as client:
            tr = _structured(await client.call_tool("translate_question", {"question": "q"}))
            cid = tr["confirmation_id"]
            before = _structured(
                await client.call_tool("search_passages", {"confirmation_id": cid})
            )
            await client.call_tool("search_confirmed", {"confirmation_id": cid})
            after = _structured(
                await client.call_tool(
                    "search_passages", {"confirmation_id": cid, "max_articles": 2}
                )
            )
            return before, after

    before, after = asyncio.run(run())
    assert before["status"] == "not_confirmed"
    assert after["status"] == "searched"
    assert [a["article_id"] for a in after["articles"]] == ["PMC2", "PMC1"]
    assert ("search_passages", ["D9000001", "D9000007"], False) in db.calls


def test_end_to_end_unknown_confirmation(tmp_path):
    server = qm.build_server(_service(tmp_path, FakeDB(_EXACT)))

    async def run():
        async with Client(server, mode="legacy", elicitation_callback=_ticking(1)) as client:
            return _structured(
                await client.call_tool("search_confirmed", {"confirmation_id": "f" * 64})
            )

    assert asyncio.run(run())["status"] == "unknown_confirmation"


def test_main_refuses_without_reader_password(monkeypatch, capsys):
    settings = SimpleNamespace(api_reader_password="")
    monkeypatch.setattr(qm.config, "get_settings", lambda: settings)
    assert qm.main([]) == 2
    assert "EPISTEME_API_READER_PASSWORD" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# ReaderDB: the statement timeout of the passage search call (owner 2026-12-02)


class _FakeCur:
    def __init__(self, conn) -> None:
        self._conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        return None

    def execute(self, query, params=None) -> None:
        text = query.as_string(None) if isinstance(query, sql.Composable) else query
        self._conn.events.append(("execute", text, self._conn.in_tx))
        hook = self._conn.on_execute
        if hook is not None:
            hook(text)

    def fetchall(self):
        return [{"result": {"rows": [], "notes": [], "provenance": {}}}]


class _FakeConn:
    """An autocommit connection: records each statement and whether it ran inside
    ``transaction()``."""

    def __init__(self, on_execute=None) -> None:
        self.events: list[tuple] = []
        self.in_tx = False
        self.closed = False
        # Called with the statement text after it is recorded (it can block or raise).
        self.on_execute = on_execute

    def close(self) -> None:
        self.closed = True
        self.events.append(("close",))

    def cursor(self):
        return _FakeCur(self)

    def transaction(self):
        conn = self

        class _Tx:
            def __enter__(self):
                conn.in_tx = True
                conn.events.append(("begin",))

            def __exit__(self, exc_type, *exc) -> None:
                conn.in_tx = False
                conn.events.append(("end",) if exc_type is None else ("rollback",))

        return _Tx()


def _fake_reader(*timeout_s: int) -> tuple[qm.ReaderDB, _FakeConn]:
    db = qm.ReaderDB("x", *timeout_s)
    conn = _FakeConn()
    db._conn = conn
    return db, conn


def test_reader_passage_call_sets_local_timeout_in_its_transaction():
    db, conn = _fake_reader()
    assert db.search_passages(["D1"], False) == {"rows": [], "notes": [], "provenance": {}}
    assert conn.events == [
        ("begin",),
        ("execute", "SET LOCAL statement_timeout = '120s'", True),
        (
            "execute",
            "SELECT episteme_api.search_passages(%s::text[], %s::boolean) AS result",
            True,
        ),
        ("end",),
    ]


def test_reader_passage_timeout_follows_the_setting():
    db, conn = _fake_reader(5)
    db.search_passages(["D1"], True)
    assert conn.events[1] == ("execute", "SET LOCAL statement_timeout = '5s'", True)
    db, conn = _fake_reader(0)
    db.search_passages(["D1"], True)
    assert conn.events[1] == ("execute", "SET LOCAL statement_timeout = '0s'", True)
    with pytest.raises(ValueError):
        qm.ReaderDB("x", -1)
    with pytest.raises(ValueError):
        qm.ReaderDB("x", 3601)
    qm.ReaderDB("x", 3600)


def test_reader_other_calls_get_no_timeout_and_no_transaction():
    db, conn = _fake_reader()
    db.search_passages(["D1"], False)
    conn.events.clear()
    db.match_terms("q")
    db.search_terms(["D1"], None)
    db.literature_by_mesh(1, "t", None, None)
    db.suggest_terms("[0.0]", "rev")
    assert [e[0] for e in conn.events] == ["execute"] * 4
    assert not [e for e in conn.events if e[2] or "statement_timeout" in e[1]]


_PASSAGE_SQL = "SELECT episteme_api.search_passages(%s::text[], %s::boolean) AS result"


def test_reader_calls_from_threads_do_not_enter_a_passage_transaction():
    """The MCP tools call ReaderDB from worker threads on one connection. While a passage
    call is inside its transaction, a call from another thread starts no statement; it
    runs after the transaction ends, outside it."""
    inside = threading.Event()
    release = threading.Event()

    def hold(text: str) -> None:
        if text == _PASSAGE_SQL:
            inside.set()
            assert release.wait(5)

    db, conn = _fake_reader()
    conn.on_execute = hold
    first = threading.Thread(target=db.search_passages, args=(["D1"], False))
    first.start()
    assert inside.wait(5)
    second_started = threading.Event()

    def other() -> None:
        second_started.set()
        db.match_terms("q")

    second = threading.Thread(target=other)
    second.start()
    assert second_started.wait(5)
    time.sleep(0.2)
    # The second call waits: no statement of it while the first is in its transaction.
    assert [e for e in conn.events if e[0] == "execute" and "match_terms" in e[1]] == []
    release.set()
    first.join(5)
    second.join(5)
    assert not first.is_alive() and not second.is_alive()
    assert [e[0] for e in conn.events] == ["begin", "execute", "execute", "end", "execute"]
    last = conn.events[-1]
    assert "match_terms" in last[1] and last[2] is False


def test_reader_two_passage_calls_from_threads_do_not_nest():
    inside = threading.Event()
    release = threading.Event()

    def hold(text: str) -> None:
        if text == _PASSAGE_SQL and not inside.is_set():
            inside.set()
            assert release.wait(5)

    db, conn = _fake_reader()
    conn.on_execute = hold
    threads = [threading.Thread(target=db.search_passages, args=(["D1"], False))]
    threads[0].start()
    assert inside.wait(5)
    threads.append(threading.Thread(target=db.search_passages, args=(["D2"], False)))
    threads[1].start()
    time.sleep(0.2)
    assert [e[0] for e in conn.events] == ["begin", "execute", "execute"]
    release.set()
    for t in threads:
        t.join(5)
    assert [e[0] for e in conn.events] == ["begin", "execute", "execute", "end"] * 2


def test_reader_cancelled_passage_call_closes_and_reconnects(monkeypatch):
    """A statement timeout (QueryCanceled, an OperationalError) inside the passage
    transaction: the transaction ends, the connection is closed and dropped, the error
    goes to the caller. The next call opens a new connection and runs without the
    timeout."""

    def cancel(text: str) -> None:
        if text == _PASSAGE_SQL:
            raise psycopg.errors.QueryCanceled("canceling statement due to statement timeout")

    db, conn = _fake_reader()
    conn.on_execute = cancel
    with pytest.raises(psycopg.errors.QueryCanceled):
        db.search_passages(["D1"], False)
    assert [e[0] for e in conn.events] == ["begin", "execute", "execute", "rollback", "close"]
    assert conn.closed is True and db._conn is None
    opened: list[_FakeConn] = []

    def connect(conninfo, **kw):
        assert conninfo == "x" and kw["autocommit"] is True
        opened.append(_FakeConn())
        return opened[-1]

    monkeypatch.setattr(psycopg, "connect", connect)
    db.match_terms("q")
    assert len(opened) == 1 and db._conn is opened[0]
    assert [e[0] for e in opened[0].events] == ["execute"]
    assert "statement_timeout" not in opened[0].events[0][1]
    assert opened[0].events[0][2] is False


def test_main_passes_the_passage_timeout(monkeypatch):
    settings = SimpleNamespace(passage_statement_timeout_s=7, question_log_dir="log")
    seen = {}

    class _DB:
        def __init__(self, conninfo, timeout_s) -> None:
            seen["timeout"] = timeout_s

        def close(self) -> None:
            pass

    class _Server:
        def run(self, transport) -> None:
            pass

    monkeypatch.setattr(qm.config, "get_settings", lambda: settings)
    monkeypatch.setattr(qm, "reader_conninfo", lambda s: "x")
    monkeypatch.setattr(qm, "ReaderDB", _DB)
    monkeypatch.setattr(qm, "QuestionService", lambda db, log: object())
    monkeypatch.setattr(qm, "build_server", lambda service: _Server())
    assert qm.main([]) == 0
    assert seen["timeout"] == 7


# ---------------------------------------------------------------------------
# pg smoke test


_RELEASE = "2026"
_SRC = "mesh/desc2026.gz"
_PG_TERMS = [
    ("D9000001", "Stevens-Johnson Syndrome", "name", True, None),
    ("D9000001", "SJS", "entry", True, None),
    ("D9000007", "Anaphylaxis", "name", True, None),
]


def _vec(*values: float) -> str:
    return "[" + ",".join(repr(v) for v in list(values) + [0.0] * (768 - len(values))) + "]"


class _PgEncoder:
    def encode_queries(self, texts):
        out = np.zeros((1, 768), dtype=np.float32)
        out[0, 0] = 1.0
        return out


@pytest.mark.pg
def test_question_db_against_reader(ref_db, tmp_path):
    from episteme.reference import api_settings

    from ._pbrer_db import grant_owner
    from .test_api_roles import _apply_grants, _dsn_parts, _su_dsn

    conn = ref_db
    api_settings.sync(conn)
    with conn.cursor() as cur:
        cur.execute("DELETE FROM episteme.mesh_term")
        cur.execute("DELETE FROM episteme.mesh_term_vec")
        for ui, term, kind, pref, rel in _PG_TERMS:
            cur.execute(
                "INSERT INTO episteme.mesh_term (descriptor_ui, term, term_norm, term_kind, "
                "is_preferred, concept_ui, concept_relation, mesh_release, source_file) "
                "VALUES (%s, %s, episteme_api_internal.term_norm(%s), %s, %s, %s, %s, %s, %s)",
                (ui, term, term, kind, pref, "M" + ui[1:], rel, _RELEASE, _SRC),
            )
        cur.execute(
            "INSERT INTO episteme.mesh_term_vec (descriptor_ui, text_kind, text, embedding, "
            "model, model_revision, mesh_release) "
            "VALUES ('D9000007', 'descriptor', 'Anaphylaxis.', %s::public.halfvec, "
            "'medcpt-article', %s, %s)",
            (_vec(0.5), config.MEDCPT_ARTICLE_REVISION, _RELEASE),
        )
    conn.commit()
    su_dsn = _su_dsn()
    _apply_grants(su_dsn)
    grant_owner(conn)
    role = f"episteme_api_reader_t_{secrets.token_hex(4)}"
    password = secrets.token_urlsafe(24)
    with psycopg.connect(su_dsn, autocommit=True) as su:
        su.execute(
            sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                sql.Identifier(role), sql.Literal(password)
            )
        )
        su.execute(sql.SQL("GRANT episteme_api_reader TO {}").format(sql.Identifier(role)))
    parts = _dsn_parts()
    parts.update(user=role, password=password)
    db = qm.ReaderDB(make_conninfo(**parts))
    try:
        svc = qm.QuestionService(db, tmp_path, encoder_factory=_PgEncoder)
        tr = svc.translate_question("SJS after zzword")
        assert [(t["descriptor_ui"], t["basis"]) for t in tr["terms"]] == [
            ("D9000001", "exact"),
            ("D9000007", "medcpt"),
        ]
        assert tr["mesh_release"] == _RELEASE
        out = asyncio.run(
            svc.search_confirmed(
                tr["confirmation_id"], FakeCtx(ticks=(1, 2)), sources=["pmc"], substance_key=1
            )
        )
        assert out["status"] == "searched"
        # No article partition is indexed or filled here: notes and missing rows only, from
        # search_terms and from literature_by_mesh per accepted descriptor.
        assert {r["kind"] for r in out["rows"]} <= {"article", "note", "missing"}
        assert {r["via"] for r in out["rows"]} == {
            "search_terms",
            "literature_by_mesh: Stevens-Johnson Syndrome",
            "literature_by_mesh: Anaphylaxis",
        }
        # The reader can call search_passages; it returns the jsonb envelope as a dict.
        before = db._rows("SELECT current_setting('statement_timeout') AS t", ())
        env = db.search_passages(["D9000001"], False)
        assert set(env) == {"rows", "notes", "provenance"}
        # The reader can raise its own statement_timeout for one transaction (SET LOCAL);
        # the setting does not leak to the next call on the same connection.
        inside = db._rows(
            "SELECT current_setting('statement_timeout') AS t", (), statement_timeout_s=60
        )
        assert inside == [{"t": "1min"}]
        assert db._rows("SELECT current_setting('statement_timeout') AS t", ()) == before
        # The reader cannot read a base table.
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            db._rows("SELECT 1 FROM episteme.mesh_term LIMIT 1", ())
    finally:
        db.close()
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute("DELETE FROM episteme.mesh_term")
            cur.execute("DELETE FROM episteme.mesh_term_vec")
        conn.commit()
        with psycopg.connect(su_dsn, autocommit=True) as su:
            su.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
            su.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


# ---------------------------------------------------------------------------
# One model thread; bounded proposals (round 2, spec 13.2)


class _ThreadDB(FakeDB):
    def find_terms(self, text, vector, model_revision, systems, limit=None):
        self.calls.append(("find_terms", text, vector is not None))
        return []


def _in_new_thread(fn, *args, **kwargs):
    box: dict = {}

    def run():
        try:
            box["out"] = fn(*args, **kwargs)
        except BaseException as exc:  # noqa: BLE001 - re-raised in the caller
            box["err"] = exc

    t = threading.Thread(target=run)
    t.start()
    t.join()
    if "err" in box:
        raise box["err"]
    return box["out"]


def test_model_calls_run_on_one_thread(tmp_path):
    seen: dict[str, list[int]] = {"encode": [], "score": [], "enc_load": [], "score_load": []}

    class Encoder:
        def encode_queries(self, texts):
            seen["encode"].append(threading.get_ident())
            return np.full((len(texts), 768), 0.5, dtype=np.float32)

    class Scorer(FakeScorer):
        def score_batches(self, question, passages, deadline, clock):
            seen["score"].append(threading.get_ident())
            return super().score_batches(question, passages, deadline, clock)

    def encoder_factory():
        seen["enc_load"].append(threading.get_ident())
        return Encoder()

    def scorer_factory():
        seen["score_load"].append(threading.get_ident())
        return Scorer()

    db = _ThreadDB(_EXACT + [_note(_UNMATCHED)], _SUGGESTED)
    svc = qm.QuestionService(
        db,
        tmp_path / "log",
        encoder_factory=encoder_factory,
        now=lambda: _NOW,
        scorer_factory=scorer_factory,
        clock=FakeClock(),
        settings=lambda: SimpleNamespace(
            rerank_max=200,
            rerank_max_tokens=256,
            rerank_question_max_tokens=64,
            rerank_budget_ms=8000,
            table_passage_weight=0.5,
            find_terms_candidates=5,
            find_terms_keep=5,
            find_terms_min_score=0.9,
            find_terms_min_margin=0.1,
        ),
        limits=lambda: dict(_LIMITS),
    )
    try:
        cid = None
        for i in range(3):
            tr = _in_new_thread(svc.translate_question, f"SJS after amoxicillin zzword{i}")
            cid = tr["confirmation_id"]
            _in_new_thread(svc.find_terms, f"pyrexia{i}")
        assert _confirm(svc, cid, FakeCtx(ticks=(1, 3)))["status"] == "searched"
        for _ in range(3):
            out = _in_new_thread(svc.search_passages, cid)
            assert out["status"] == "searched"
        assert len(seen["encode"]) >= 6 and len(seen["score"]) == 3
        used = set(seen["encode"]) | set(seen["score"]) | set(seen["enc_load"] + seen["score_load"])
        assert len(used) == 1, seen
        assert threading.get_ident() not in used
        assert len(seen["enc_load"]) == 1 and len(seen["score_load"]) == 1
    finally:
        svc.close()


def test_close_stops_the_model_thread(tmp_path):
    svc = _service(tmp_path, FakeDB([]))
    svc.close()
    with pytest.raises(RuntimeError):
        svc._encode_queries(["x"])


def test_proposals_stay_bounded(tmp_path):
    svc = _service(tmp_path, FakeDB([]))
    first = svc.translate_question("question 0")["confirmation_id"]
    last = first
    for i in range(1, qm.MAX_PROPOSALS + 1):
        last = svc.translate_question(f"question {i}")["confirmation_id"]
    assert len(svc._proposals) == qm.MAX_PROPOSALS == 1000
    assert svc.complete(first, None)["status"] == "unknown_confirmation"
    assert svc.elicit_request(last).status == "nothing_accepted"
