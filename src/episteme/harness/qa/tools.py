"""The read-only tools of the question-answering harness (spec 5.2).

Every tool calls a public ``episteme_api.*`` function as the reader role, through one
reader connection with a lock (``PublicReader`` over ``ReaderDB``), or the passage search
of ``QuestionService``. No tool takes SQL text. Each tool:

* checks its arguments: a descriptor UI must come from ``translate_question``, a
  substance key from ``resolve_entity``, a label article id from ``current_label`` (all in
  this run); a date must be ``YYYY-MM-DD``. A bad argument raises ``ToolRefused`` with a
  message that tells the model what to fix;
* stores the full result in the ``EvidenceStore`` and records the call;
* returns a compact dict for the model, at most ``qa_tool_result_chars`` characters of
  JSON (ASCII escapes), that keeps every id, value, source, release and note; the full
  provenance and confidence basis stay in the store;
* turns a database error into a result ``{error}`` and the gap note
  ``tool error: <tool>: <first line>``; the run goes on.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Callable
from datetime import date
from typing import Any, Protocol

from episteme.harness.qa.evidence import Evidence, EvidenceStore
from episteme.reference import _api
from episteme.reference.claims import Claim, LookupResult
from episteme.reference.question_mcp import NOT_RUN_PREFIXES, ONTOLOGY_SYSTEMS, SYSTEMS_REFUSAL

# The first day of "all history" when a question gives no period (spec 5.2).
PERIOD_START = date(1900, 1, 1)
PASSAGE_BASIS = "retrieved: BM25 + MedCPT re-rank"
PASSAGE_BASIS_BM25 = "retrieved: BM25 (not re-ranked)"
LITERATURE_BASIS = "indexed: MeSH"
# The gap note of a dataset in coverage.missing (a GAP_PREFIXES entry).
MISSING_PREFIX = "missing dataset:"
_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
# Text lengths tried, longest first, when a result is over the size cap.
_TEXT_STEPS = (1000, 400, 160, 60, 0)
_ELLIPSIS = "..."
# Tools whose capped results keep texts at ``qa_tool_text_floor_chars`` (``compact``):
# passages are the evidence and hold no other value. The other tools keep the old order
# (texts cut to nothing first): their items keep a ``value``, and their order is no rank.
FLOOR_TOOLS = frozenset({"search_passages"})


class ToolRefused(Exception):
    """A tool call with a bad argument. The message tells the model what to fix."""


class ReaderProtocol(Protocol):
    def call(self, function: str, *args: object) -> list[tuple]: ...


class PublicReader:
    """``ReaderProtocol`` over a ``ReaderDB``: its lock and its one connection."""

    def __init__(self, db: Any) -> None:
        self._db = db

    def call(self, function: str, *args: object) -> list[tuple]:
        return self._db.call_public(function, *args)


def _first_line(exc: BaseException) -> str:
    return (str(exc).strip().splitlines() or [type(exc).__name__])[0].strip()


def _digest(value: Any) -> str:
    raw = json.dumps(value, sort_keys=True, default=str, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _shorten(value: Any, limit: int) -> Any:
    """``value`` with every ``text`` and ``title`` string cut to ``limit`` characters."""
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if k in ("text", "title") and isinstance(v, str) and len(v) > limit:
                out[k] = v[:limit] + _ELLIPSIS if limit else _ELLIPSIS
            else:
                out[k] = _shorten(v, limit) if k != "notes" else v
        return out
    if isinstance(value, list):
        return [_shorten(v, limit) for v in value]
    return value


def _is_key(value: str) -> bool:
    """True for a text of ASCII digits only (``str.isdigit`` is also true for other
    digits, such as Arabic-Indic ones, that ``int`` reads but no key has)."""
    return value.isascii() and value.isdecimal()


def compact(
    result: dict[str, Any], limit: int, floor: int = 0
) -> tuple[dict[str, Any], tuple[int, int] | None]:
    """``result`` within ``limit`` characters of JSON (ASCII escapes), and ``(kept,
    total)`` when items were dropped, else None.

    Texts and titles are cut first (``truncated``), but only down to ``floor``
    characters: a text cut to nothing gives the model an id it cannot read. Then items
    are dropped from the end (last in result order; ``omitted`` counts them, and the notes
    get ``drop_note``). Only the last item left is cut below ``floor``, and dropped when
    that is not enough; a result of one item gets no drop note until it is dropped.
    ``floor`` 0 (the tools outside ``FLOOR_TOOLS``) cuts every text to nothing before
    any item goes.
    Notes are never cut, so a result with more notes than ``limit`` stays over it; a
    result with no ``items`` is never given one."""

    def size(d: dict[str, Any]) -> int:
        return len(json.dumps(d, default=str))

    if size(result) <= limit:
        return result, None
    high = sorted({s for s in _TEXT_STEPS if s > floor} | {floor}, reverse=True)
    low = [s for s in _TEXT_STEPS if s < floor]
    out = result
    for step in high:
        out = _shorten(result, step)
        out["truncated"] = True
        if size(out) <= limit:
            return out, None
    if not out.get("items"):
        for step in low:
            out = _shorten(result, step)
            out["truncated"] = True
            if size(out) <= limit:
                break
        return out, None
    total = len(out["items"])
    notes = list(out.get("notes") or [])

    def keep(items: list[Any], base: dict[str, Any]) -> dict[str, Any]:
        note = drop_note(len(items), total)
        return {**base, "items": items, "omitted": total - len(items), "notes": [*notes, note]}

    items = list(out["items"])
    trial = out
    while len(items) > 1:
        items.pop()
        trial = keep(items, out)
        if size(trial) <= limit:
            return trial, (len(items), total)
    # One item left at the floor and still over: cut it further, then drop it. A result
    # of one item drops nothing until then, so it gets no drop note.
    first = result["items"][:1]
    for step in low:
        base = {**_shorten(result, step), "truncated": True}
        if total == 1:
            if size(base) <= limit:
                return base, None
            continue
        trial = keep(_shorten(first, step), base)
        if size(trial) <= limit:
            return trial, (1, total)
    return keep([], out), (0, total)


# The note of one result left out by ``QATools.exclude_pmids`` (no id: a trace that names
# the PMID would count as "own article seen" in the comparison report).
EXCLUDED_NOTE = "excluded: own article"


def drop_note(kept: int, total: int) -> str:
    """The gap note of a result whose items were dropped to meet the size cap."""
    return f"capped: {kept} of {total} items shown (result size)"


# Display names of the find_terms systems in the term evidence text.
SYSTEM_DISPLAY: dict[str, str] = {
    "mesh": "MeSH",
    "mondo": "MONDO",
    "hpo": "HPO",
    "go": "GO",
    "reactome": "Reactome",
}


def term_evidence_text(t: dict[str, Any]) -> str:
    """The evidence text of a find_terms element: what the lookup returned (controller
    ruling R13), ``<system> term <label> (<element_id>)`` and, when it differs from the
    label, ``; matched text: <matched_text>``. The answer's word-overlap check reads it."""
    system = SYSTEM_DISPLAY.get(str(t.get("system")), str(t.get("system")))
    text = f"{system} term {t.get('label')} ({t['element_id']})"
    matched = t.get("matched_text")
    if matched and str(matched).casefold() != str(t.get("label")).casefold():
        text += f"; matched text: {matched}"
    return text


class QATools:
    """The tools of one question run. ``question`` is the run's question: the passage
    search re-ranks against it. ``exclude_pmids`` (empty by default; set by the caller, as
    ``question`` is) names PMIDs whose articles the article tools leave out: passage search
    by the article ``pmid``, the literature tools by a ``pubmed`` row's PMID. Each result
    left out adds the note ``excluded: own article``. An empty set changes nothing."""

    def __init__(
        self,
        reader: ReaderProtocol,
        service: Any,
        store: EvidenceStore,
        settings: Any,
        today: date,
        *,
        question: str = "",
    ) -> None:
        self._reader = reader
        self._service = service
        self.store = store
        self._settings = settings
        self._today = today
        self.question = question
        self.exclude_pmids: frozenset[str] = frozenset()

    # -- argument checks -------------------------------------------------------------
    def _descriptors(self, descriptor_uis: list[str]) -> list[str]:
        if not isinstance(descriptor_uis, list | tuple) or not descriptor_uis:
            raise ToolRefused("give 1 or more descriptor UIs from translate_question")
        uis: list[str] = []
        for ui in descriptor_uis:
            if not isinstance(ui, str) or not ui.strip():
                raise ToolRefused(f"a descriptor UI must be a text such as D008107, not {ui!r}")
            norm = ui.strip().upper()
            if norm not in uis:
                uis.append(norm)
        cap = self._settings.qa_max_descriptors
        if len(uis) > cap:
            raise ToolRefused(
                f"give at most {cap} descriptor UIs, not {len(uis)}; keep the most specific"
            )
        unknown = [ui for ui in uis if ui not in self.store.descriptor_uis()]
        if unknown:
            raise ToolRefused(
                f"descriptor UI {', '.join(unknown)} did not come from translate_question in "
                "this run; call translate_question and use the UIs it returns"
            )
        return uis

    def _substance(self, substance_key: Any) -> int:
        key: int | None = None
        if isinstance(substance_key, int) and not isinstance(substance_key, bool):
            key = substance_key
        elif isinstance(substance_key, str) and _is_key(substance_key.strip()):
            key = int(substance_key.strip())
        if key is None:
            raise ToolRefused(
                f"substance_key must be a whole number from resolve_entity, not {substance_key!r}"
            )
        if key not in self.store.substance_keys():
            raise ToolRefused(
                f"substance_key {key} did not come from resolve_entity in this run; "
                "call resolve_entity with the drug name and use a substance_key it returns"
            )
        return key

    @staticmethod
    def _date(name: str, value: Any) -> date | None:
        if value is None:
            return None
        if isinstance(value, str) and _ISO_DATE.fullmatch(value.strip()):
            try:
                return date.fromisoformat(value.strip())
            except ValueError:
                pass
        raise ToolRefused(f"{name} must be an ISO date YYYY-MM-DD, not {value!r}")

    def _period(self, names: tuple[str, str], start: Any, end: Any) -> tuple[date, date, list[str]]:
        d_from = self._date(names[0], start)
        d_to = self._date(names[1], end)
        notes: list[str] = []
        if d_from is None or d_to is None:
            d_from = d_from or PERIOD_START
            d_to = d_to or self._today
            notes.append(f"period not given; used {d_from.isoformat()} to {d_to.isoformat()}")
        if d_from > d_to:
            raise ToolRefused(
                f"{names[0]} {d_from.isoformat()} is after {names[1]} {d_to.isoformat()}"
            )
        return d_from, d_to, notes

    # -- common path -----------------------------------------------------------------
    def _run(
        self,
        tool: str,
        args: dict[str, Any],
        fetch: Callable[[], dict[str, Any]],
        pre_notes: list[str] | None = None,
    ) -> dict[str, Any]:
        """Run ``fetch`` (which stores its evidence and returns the full result with its
        ``notes``); record the notes and the call; return the compact result. Any error
        of ``fetch`` (database, row mapping) becomes a ``tool error:`` gap and an
        ``{error}`` result: the run goes on (controller ruling R6)."""
        t0 = time.perf_counter()
        try:
            full = fetch()
        except Exception as exc:  # noqa: BLE001 - every tool error is a gap (R6)
            first = _first_line(exc)
            note = f"tool error: {tool}: {first}"
            full = {"tool": tool, "error": first, "notes": [*(pre_notes or []), note]}
        else:
            full = {"tool": tool, **full}
            full["notes"] = [*(pre_notes or []), *full.get("notes", [])]
        floor = self._settings.qa_tool_text_floor_chars if tool in FLOOR_TOOLS else 0
        out, dropped = compact(full, self._settings.qa_tool_result_chars, floor)
        if dropped is not None:
            full["notes"].append(drop_note(*dropped))
        for n in full["notes"]:
            self.store.add_note(tool, n)
        ms = round((time.perf_counter() - t0) * 1000, 1)
        self.store.record_call(tool, args, _digest(full), full["notes"], ms)
        return out

    def _claims(
        self, tool: str, result: LookupResult, kind: str = "claim"
    ) -> tuple[list[dict[str, Any]], list[Claim]]:
        """Store each claim (and each alternative) of ``result``; return the model items
        and the claims in item order."""
        flat: list[Claim] = []
        for c in result.claims:
            flat.append(c)
            flat.extend(c.alternatives)
        return self._store_claims(tool, flat, kind), flat

    def _store_claims(self, tool: str, claims: list[Claim], kind: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for pos, c in enumerate(claims, start=1):
            prov = {
                **c.provenance.to_json(),
                "method": c.method,
                "confidence": c.confidence,
                "value": c.value,
            }
            if c.flags:
                prov["flags"] = list(c.flags)
            key = c.provenance.record_key or str(pos)
            eid = self.store.add_claim(tool, key, kind, c.text, prov, c.confidence_basis)  # type: ignore[arg-type]
            items.append(
                {
                    "id": eid,
                    "text": c.text,
                    "value": c.value,
                    "source": c.provenance.source,
                    "release": c.provenance.release,
                }
            )
        return items

    @staticmethod
    def _lookup_out(
        items: list[dict[str, Any]], result: LookupResult, notes: list[str] | None = None
    ) -> dict[str, Any]:
        """The result of a lookup. Each dataset in ``coverage.missing`` also gives the gap
        note ``missing dataset: <name>`` (controller ruling R5)."""
        missing = list(result.coverage.missing)
        all_notes = list(result.coverage.notes if notes is None else notes)
        all_notes += [f"{MISSING_PREFIX} {name}" for name in missing]
        out: dict[str, Any] = {"items": items, "notes": all_notes}
        if missing:
            out["missing"] = missing
        return out

    def _lookup(
        self,
        tool: str,
        args: dict[str, Any],
        fetch: Callable[[], LookupResult],
        pre_notes: list[str] | None = None,
    ) -> dict[str, Any]:
        def run() -> dict[str, Any]:
            result = fetch()
            items, _ = self._claims(tool, result)
            return self._lookup_out(items, result)

        return self._run(tool, args, run, pre_notes)

    def _articles(self, tool: str, rows: list[tuple], describe: Callable[[dict], str]) -> dict:
        result = _api.article_rows_to_result(
            rows, describe=describe, confidence_basis=LITERATURE_BASIS
        )
        notes = list(result.coverage.notes)
        claims = result.claims
        if any(n.startswith(NOT_RUN_PREFIXES) for n in notes):
            claims = ()  # never partial (question_mcp decision 2a)
        if self.exclude_pmids:
            kept = [
                c
                for c in claims
                if not (c.provenance.source == "pubmed" and c.value in self.exclude_pmids)
            ]
            notes += [EXCLUDED_NOTE] * (len(claims) - len(kept))
            claims = tuple(kept)
        items: list[dict[str, Any]] = []
        for c in claims:
            eid = c.provenance.record_key or c.value
            if not eid or eid.endswith(":"):
                continue  # a row with no id cannot be cited
            prov = {**c.provenance.to_json(), "method": c.method, "score": c.confidence}
            self.store.add_article(Evidence(eid, "article", c.text, prov, c.confidence_basis, tool))
            items.append(
                {
                    "id": eid,
                    "text": c.text,
                    "source": c.provenance.source,
                    "release": c.provenance.release,
                }
            )
        return self._lookup_out(items, result, notes)

    # -- MeSH terms and literature ---------------------------------------------------
    def translate_question(self, question: str) -> dict[str, Any]:
        """MeSH descriptors for ``question`` (exact matches, then model suggestions)."""
        if not isinstance(question, str) or not question.strip():
            raise ToolRefused("question must be a non-empty text")

        def run() -> dict[str, Any]:
            out = self._service.translate_question(question)
            terms = list(out.get("terms") or [])
            notes = list(out.get("notes") or [])
            cap = self._settings.harness_max_candidates
            if len(terms) > cap:
                notes.append(f"capped: {cap} of {len(terms)} terms")
                terms = terms[:cap]
            self.store.allow_descriptors([t["descriptor_ui"] for t in terms])
            items = []
            for t in terms:
                ui, name = t["descriptor_ui"], t.get("descriptor_name")
                prov = {
                    k: t.get(k)
                    for k in (
                        "descriptor_ui",
                        "descriptor_name",
                        "matched_text",
                        "concept_relation",
                        "score",
                        "model",
                        "model_revision",
                        "mesh_release",
                    )
                }
                prov["mesh_release"] = prov["mesh_release"] or out.get("mesh_release")
                text = f"{name} ({ui})"
                self.store.add(
                    Evidence(f"mesh:{ui}", "term", text, prov, t.get("basis"), "translate_question")
                )
                items.append(
                    {
                        "descriptor_ui": ui,
                        "name": name,
                        "basis": t.get("basis"),
                        "score": t.get("score"),
                    }
                )
            return {"terms": items, "notes": notes}

        return self._run("translate_question", {"question": question}, run)

    def find_terms(self, text: str, systems: list[str] | None = None) -> dict[str, Any]:
        """Ontology terms for a text. systems: some of mesh, mondo, hpo, go, reactome."""
        if not isinstance(text, str) or not text.strip():
            raise ToolRefused("text must be a non-empty text")
        if systems is not None and (
            not isinstance(systems, list | tuple)
            or not systems
            or any(s not in ONTOLOGY_SYSTEMS for s in systems)
        ):
            raise ToolRefused(SYSTEMS_REFUSAL)
        chosen = None if systems is None else list(systems)

        def run() -> dict[str, Any]:
            out = self._service.find_terms(text, chosen)
            terms = list(out.get("terms") or [])
            for t in terms:
                eid = f"term:{t['element_id']}"
                prov = {k: t.get(k) for k in ("system", "release", "source_file", "licence")}
                prov["label"] = t.get("label")
                basis = f"{t.get('match')} match"
                if t.get("score") is not None:
                    basis += f", score {float(t['score']):.3f}"
                self.store.add(
                    Evidence(
                        eid,
                        "term",
                        term_evidence_text(t),
                        prov,
                        basis,
                        "find_terms",
                    )
                )
            return {
                "terms": [dict(t, id=f"term:{t['element_id']}") for t in terms],
                "conclusive": bool(out.get("conclusive")),
                "notes": list(out.get("notes") or []),
            }

        return self._run("find_terms", {"text": text, "systems": chosen}, run)

    def search_passages(
        self, descriptor_uis: list[str], include_narrower: bool = False
    ) -> dict[str, Any]:
        """Passages of open articles indexed with the descriptors, re-ranked against the
        run's question."""
        uis = self._descriptors(descriptor_uis)
        narrower = bool(include_narrower)
        args = {"descriptor_uis": uis, "include_narrower": narrower}

        def run() -> dict[str, Any]:
            out = self._service._search_passages_for(uis, self.question, narrower, None)
            prov = dict(out.get("provenance") or {})
            notes = [str(n) for n in prov.get("notes") or []]
            # The search's release ids (envelope provenance) and re-rank model: provenance
            # of every article and passage of the result.
            common = {
                "releases": prov.get("releases"),
                "rerank_model": prov.get("rerank_model"),
                "rerank_revision": prov.get("rerank_revision"),
            }
            articles = list(out.get("articles") or [])
            if self.exclude_pmids:
                kept = [
                    a
                    for a in articles
                    if str(a.get("pmid") or "").strip() not in self.exclude_pmids
                ]
                notes += [EXCLUDED_NOTE] * (len(articles) - len(kept))
                articles = kept
            items = [self._store_article(a, common) for a in articles]
            status = out.get("status")
            if status == "searched" and len(items) < self._settings.qa_min_articles:
                notes.append(self._few_results(uis))
            return {"status": status, "items": items, "notes": notes}

        return self._run("search_passages", args, run)

    def _store_article(self, article: dict[str, Any], common: dict[str, Any]) -> dict[str, Any]:
        aid = article["article_id"]
        meta = {
            k: article.get(k)
            for k in (
                "article_id",
                "source",
                "pmid",
                "pmcid",
                "doi",
                "source_file",
                "journal",
                "year",
                "license",
                "tier",
                "basis",
            )
        }
        passages = list(article.get("passages") or [])
        reranked = any(p.get("scored_by") == "cross_encoder" for p in passages)
        basis = PASSAGE_BASIS if reranked else PASSAGE_BASIS_BM25
        title = article.get("title") or ""
        self.store.add_article(
            Evidence(aid, "article", title, {**meta, **common}, basis, "search_passages")
        )
        out_passages = []
        for p in passages:
            pid = f"{aid}#{p['ord']}"
            p_basis = PASSAGE_BASIS if p.get("scored_by") == "cross_encoder" else PASSAGE_BASIS_BM25
            prov = {
                **meta,
                **common,
                **{
                    k: p.get(k)
                    for k in (
                        "ord",
                        "section_path",
                        "kind",
                        "score",
                        "scored_by",
                        "bm25_score",
                        "cross_encoder_score",
                    )
                },
            }
            self.store.add(
                Evidence(pid, "passage", p.get("text") or "", prov, p_basis, "search_passages")
            )
            out_passages.append(
                {"id": pid, "section": p.get("section_path"), "text": p.get("text")}
            )
        return {"id": aid, "title": title, "year": article.get("year"), "passages": out_passages}

    def _few_results(self, uis: list[str]) -> str:
        """The hint for a thin result: drop the least specific descriptor. With no article
        counts from the API, that is the one ``translate_question`` gave last."""
        if len(uis) < 2:
            return "few results: try other descriptors from translate_question"
        order = self.store.descriptor_order()
        least = max(uis, key=lambda ui: order.index(ui) if ui in order else -1)
        return f"few results: drop {least}"

    def literature_by_terms(self, descriptor_uis: list[str]) -> dict[str, Any]:
        """Article records indexed with the descriptors (``episteme_api.search_terms``)."""
        uis = self._descriptors(descriptor_uis)

        def describe(row: dict) -> str:
            return f"{row['title'] or 'untitled'} ({row['year'] or 'year unknown'})"

        def run() -> dict[str, Any]:
            return self._articles(
                "literature_by_terms", self._reader.call("search_terms", uis, None), describe
            )

        return self._run("literature_by_terms", {"descriptor_uis": uis}, run)

    def literature_by_substance(
        self, substance_key: int, topic: str | None = None
    ) -> dict[str, Any]:
        """PubMed records indexed with the substance (``episteme_api.literature_by_mesh``),
        newest first; ``topic`` is a MeSH descriptor or qualifier name."""
        key = self._substance(substance_key)
        topic_text = (topic or "").strip()

        def describe(row: dict) -> str:
            return (
                f"{row['title'] or 'untitled'} ({row['year'] or 'year unknown'}); "
                f"MeSH {row['relation'] or ''}" + (f"; topic {topic_text}" if topic_text else "")
            )

        def run() -> dict[str, Any]:
            rows = self._reader.call("literature_by_mesh", key, topic_text, None, None)
            return self._articles("literature_by_substance", rows, describe)

        args = {"substance_key": key, "topic": topic_text or None}
        return self._run("literature_by_substance", args, run)

    # -- drug facts ------------------------------------------------------------------
    def resolve_entity(self, text: str) -> dict[str, Any]:
        """Substances for a drug name or UNII; their ``substance_key`` values are the keys
        the other drug tools accept."""
        if not isinstance(text, str) or not text.strip():
            raise ToolRefused("text must be a drug name or UNII")
        raw = text.replace("\x00", "")

        def run() -> dict[str, Any]:
            result = _api.rows_to_result(self._reader.call("resolve_entity", raw))
            flat: list[Claim] = []
            for c in result.claims:
                flat.extend((c, *c.alternatives))
            notes = list(result.coverage.notes)
            cap = self._settings.harness_max_candidates
            if len(flat) > cap:
                notes.append(f"capped: {cap} of {len(flat)} candidates")
                flat = flat[:cap]
            items = self._store_claims("resolve_entity", flat, "entity")
            keys = []
            for item, c in zip(items, flat, strict=True):
                item["substance_key"] = int(c.value) if c.value and _is_key(c.value) else None
                if item["substance_key"] is not None:
                    keys.append(item["substance_key"])
            self.store.allow_substance_keys(keys)
            return self._lookup_out(items, result, notes)

        return self._run("resolve_entity", {"text": raw}, run)

    def approval_status(self, substance_key: int) -> dict[str, Any]:
        """Marketing records per jurisdiction (Drugs@FDA, EMA)."""
        key = self._substance(substance_key)
        return self._lookup(
            "approval_status",
            {"substance_key": key},
            lambda: _api.rows_to_result(self._reader.call("approval_status", key)),
        )

    def safety_actions(
        self, substance_key: int, start: str | None = None, end: str | None = None
    ) -> dict[str, Any]:
        """Recalls, referrals, DHPCs and PSUSA outcomes in ``[start, end]``."""
        key = self._substance(substance_key)
        d_from, d_to, notes = self._period(("start", "end"), start, end)
        return self._lookup(
            "safety_actions",
            {"substance_key": key, "start": d_from.isoformat(), "end": d_to.isoformat()},
            lambda: _api.rows_to_result(self._reader.call("safety_actions", key, d_from, d_to)),
            notes,
        )

    def current_label(self, substance_key: int) -> dict[str, Any]:
        """Sections of the current labels; each item names its label article id."""
        key = self._substance(substance_key)

        def run() -> dict[str, Any]:
            result = _api.rows_to_result(self._reader.call("current_label", key))
            items, claims = self._claims("current_label", result)
            article_ids = []
            for item, c in zip(items, claims, strict=True):
                aid = (c.provenance.record_key or "").split("#", 1)[0]
                if aid:
                    item["article_id"] = aid
                    article_ids.append(aid)
            self.store.allow_label_articles(article_ids)
            return self._lookup_out(items, result)

        return self._run("current_label", {"substance_key": key}, run)

    def label_section_text(self, article_id: str, section: str) -> dict[str, Any]:
        """The text of one section (section code or title) of a label from current_label."""
        aid = (article_id or "").strip() if isinstance(article_id, str) else ""
        if aid not in self.store.label_article_ids():
            raise ToolRefused(
                f"article_id {article_id!r} did not come from current_label in this run; "
                "call current_label and use an article_id it returns"
            )
        if not isinstance(section, str) or not section.strip():
            raise ToolRefused("section must be a LOINC code or a section title")
        sec = section.strip()
        return self._lookup(
            "label_section_text",
            {"article_id": aid, "section": sec},
            lambda: _api.rows_to_result(self._reader.call("label_section_text", aid, sec)),
        )

    def label_changes(
        self, substance_key: int, from_date: str | None = None, to_date: str | None = None
    ) -> dict[str, Any]:
        """Label changes between kept releases (US by section, EU revision dates)."""
        key = self._substance(substance_key)
        d_from, d_to, notes = self._period(("from_date", "to_date"), from_date, to_date)
        return self._lookup(
            "label_changes",
            {"substance_key": key, "from_date": d_from.isoformat(), "to_date": d_to.isoformat()},
            lambda: _api.envelope_to_result(self._reader.call("label_changes", key, d_from, d_to)),
            notes,
        )

    def trials(self, substance_key: int) -> dict[str, Any]:
        """Registered trials (AACT) of the substance."""
        key = self._substance(substance_key)
        return self._lookup(
            "trials",
            {"substance_key": key},
            lambda: _api.rows_to_result(self._reader.call("trials", key)),
        )

    def faers_counts(
        self, substance_key: int, start: str | None = None, end: str | None = None
    ) -> dict[str, Any]:
        """FAERS report counts for the quarters that overlap ``[start, end]``."""
        key = self._substance(substance_key)
        d_from, d_to, notes = self._period(("start", "end"), start, end)
        return self._lookup(
            "faers_counts",
            {"substance_key": key, "start": d_from.isoformat(), "end": d_to.isoformat()},
            lambda: _api.rows_to_result(self._reader.call("faers_counts", key, d_from, d_to)),
            notes,
        )
