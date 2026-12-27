"""Tests for the ontology and Reactome term parsers (round 2, Part A)."""

from __future__ import annotations

from pathlib import Path

from episteme.data.ontologies.terms import TermRow, iter_obo_terms, obo_release
from episteme.data.reactome.terms import iter_reactome_terms, reactome_release

FIX = Path(__file__).parent / "fixtures" / "ontology_terms"
FIX_R = Path(__file__).parent / "fixtures" / "reactome_terms"


def test_obo_label_and_synonyms():
    rows = list(iter_obo_terms(FIX / "mini_mondo.obo", "mondo"))
    t2d = [r for r in rows if r.element_id == "MONDO:0005148"]
    assert {(r.text_kind, r.text) for r in t2d} >= {
        ("label", "type 2 diabetes mellitus"),
        ("exact", "T2DM"),
    }
    assert all(r.release == "releases/2026-11-04" for r in rows)
    assert all(r.system == "mondo" for r in rows)


def test_synonym_scopes_map_to_text_kind():
    rows = list(iter_obo_terms(FIX / "mini_mondo.obo", "mondo"))
    kinds = {r.text: r.text_kind for r in rows if r.element_id == "MONDO:0005148"}
    assert kinds["adult-onset diabetes"] == "related"
    assert kinds["metabolic disorder"] == "broad"
    assert kinds["insulin-resistant type"] == "narrow"


def test_shared_exact_synonym_kept_on_both_terms():
    rows = list(iter_obo_terms(FIX / "mini_mondo.obo", "mondo"))
    owners = {r.element_id for r in rows if r.text == "diabetes" and r.text_kind == "exact"}
    assert owners == {"MONDO:0005015", "MONDO:0005148"}


def test_definition_is_carried_on_every_row_of_a_term():
    rows = [
        r
        for r in iter_obo_terms(FIX / "mini_mondo.obo", "mondo")
        if r.element_id == "MONDO:0005148"
    ]
    assert rows and all(
        r.definition == "A diabetes mellitus with insulin resistance." for r in rows
    )


def test_obsolete_kept_with_replacement():
    obs = next(
        r
        for r in iter_obo_terms(FIX / "mini_mondo.obo", "mondo")
        if r.element_id == "MONDO:0009999"
    )
    assert obs.is_obsolete and obs.replaced_by == "MONDO:0005148"
    live = next(r for r in iter_obo_terms(FIX / "mini_mondo.obo", "mondo") if not r.is_obsolete)
    assert live.replaced_by is None


def test_release_falls_back_to_sha_prefix():
    rel = obo_release(FIX / "mini_hp_noversion.obo")
    assert len(rel) == 12 and all(c in "0123456789abcdef" for c in rel)


def test_term_without_definition_has_none():
    rows = list(iter_obo_terms(FIX / "mini_hp_noversion.obo", "hpo"))
    root = next(r for r in rows if r.element_id == "HP:0000001")
    assert root.definition is None and isinstance(root, TermRow)


def test_reactome_human_only_with_summation():
    rows = list(iter_reactome_terms(FIX_R))
    assert rows and all(r.element_id.startswith("R-HSA-") for r in rows)
    assert rows[0].definition
    assert all(r.system == "reactome" and r.text_kind == "label" for r in rows)


def test_reactome_duplicate_summation_is_deterministic_and_no_fanout():
    rows = list(iter_reactome_terms(FIX_R))
    tlr = [r for r in rows if r.element_id == "R-HSA-166016"]
    assert len(tlr) == 1
    assert tlr[0].definition == "A second paragraph."


def test_reactome_pathway_without_summation_has_none():
    rows = {r.element_id: r for r in iter_reactome_terms(FIX_R)}
    assert rows["R-HSA-999999"].definition is None


def test_reactome_release_is_sha_prefix():
    rel = reactome_release(FIX_R)
    assert len(rel) == 12 and all(c in "0123456789abcdef" for c in rel)
    assert all(r.release == rel for r in iter_reactome_terms(FIX_R))


def test_reactome_summation_with_embedded_tab_is_kept(tmp_path):
    (tmp_path / "ReactomePathways.txt").write_text(
        "R-HSA-212436\tGeneric Transcription Pathway\tHomo sapiens\n", encoding="utf-8"
    )
    (tmp_path / "pathway2summation.txt").write_text(
        "Identifier\tName\tSummation\n"
        "R-HSA-212436\tGeneric Transcription Pathway\tPart one\tpart two\n",
        encoding="utf-8",
    )
    (row,) = iter_reactome_terms(tmp_path)
    assert row.definition == "Part one\tpart two"


def test_foreign_prefix_terms_are_not_yielded():
    rows = list(iter_obo_terms(FIX / "mini_mondo.obo", "mondo"))
    assert rows and all(r.element_id.startswith("MONDO:") for r in rows)
    assert not any(r.text in ("brain", "encephalon", "imported iri term") for r in rows)


def test_replaced_by_outside_the_file_is_kept_without_error():
    rows = list(iter_obo_terms(FIX / "mini_mondo.obo", "mondo"))
    obs = next(r for r in rows if r.element_id == "MONDO:0009998")
    assert obs.is_obsolete and obs.replaced_by == "ENVO:03000144"


def test_utf8_text_is_decoded_exactly():
    rows = list(iter_obo_terms(FIX / "mini_utf8.obo", "hpo"))
    assert {r.text for r in rows} == {"Kienb\u00f6ck's disease", "Folie \u00e0 deux"}
