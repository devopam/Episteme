"""JATS passage parser: section paths, captions, tables, split/merge rules."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from episteme.data.pmc.passages import Passage, parse_jats_passages

FIXTURES = Path(__file__).parent / "fixtures" / "jats_passages"
NESTED = FIXTURES / "nested_fig_table.xml"
LABELLED = FIXTURES / "labelled_abstract.xml"
NO_SEC = FIXTURES / "no_sec.xml"

MIN_W = 20
MAX_W = 300


def _parse(path: Path, min_words: int = MIN_W, max_words: int = MAX_W) -> list[Passage]:
    return parse_jats_passages(path, min_words=min_words, max_words=max_words)


def _write(tmp_path: Path, front: str = "", body: str = "", back: str = "") -> Path:
    parts = ["<article><front><article-meta>", front, "</article-meta></front>"]
    if body:
        parts.append(f"<body>{body}</body>")
    if back:
        parts.append(f"<back>{back}</back>")
    parts.append("</article>")
    path = tmp_path / "a.xml"
    path.write_text("".join(parts), encoding="utf-8")
    return path


def _words(n: int, prefix: str = "w") -> str:
    return " ".join(f"{prefix}{i}" for i in range(n))


def test_nested_section_paths():
    passages = _parse(NESTED)
    paths = {p.section_path for p in passages}
    assert "Background" in paths
    assert "Materials and methods > Subjects" in paths
    assert "Materials and methods > DNA extraction and bisulfite genomic sequencing" in paths
    assert "Results > Analysis of hMSH2 methylation" in paths
    assert "Discussion" in paths
    assert passages[0] == Passage(
        ord=0,
        section_path="Title",
        kind="title",
        text=passages[0].text,
        n_words=len(passages[0].text.split()),
    )
    assert passages[0].text.startswith("Mapping of the methylation pattern")
    assert [p.kind for p in passages if p.section_path == "Abstract"] == ["abstract"]


def test_labelled_abstract_parts():
    passages = _parse(LABELLED)
    abstract = [p for p in passages if p.kind == "abstract"]
    assert [p.section_path for p in abstract] == [
        "Abstract > Background",
        "Abstract > Case presentation",
        "Abstract > Conclusion",
    ]
    assert abstract[0].text.startswith("The occurrence of calcitonin-s")
    # heading text is in the path, not glued into the text
    assert not abstract[0].text.startswith("Background")


def test_unlabelled_abstract_is_one_passage():
    passages = _parse(NO_SEC)
    abstract = [p for p in passages if p.kind == "abstract"]
    assert [p.section_path for p in abstract] == ["Abstract"]
    assert abstract[0].text.startswith("The goal of the e-Health Code of Ethics")


def test_captions_and_tables():
    passages = _parse(NESTED)
    captions = [p for p in passages if p.kind == "caption"]
    tables = [p for p in passages if p.kind == "table"]
    assert [c.text.split(" ")[0:2] for c in captions] == [
        ["Table", "1"],
        ["Table", "2"],
        ["Figure", "1"],
        ["Figure", "2"],
        ["Figure", "3"],
    ]
    assert "Primers used for bisulfite genomic sequencing" in captions[0].text
    assert (
        captions[0].section_path
        == "Materials and methods > DNA extraction and bisulfite genomic sequencing"
    )
    assert len(tables) == 2
    first = tables[0]
    assert first.section_path == captions[0].section_path
    assert first.text.startswith(
        "Name | Sequence | Number of CpG sites in PCR product | Size (bp); "
    )
    assert "MSH2-1F | AGGGGTTTTAAGTTTTGTAGTTGAG | 46 | 520" in first.text
    # the table follows its caption in document order
    assert first.ord == captions[0].ord + 1


def test_table_capped_at_max_words(tmp_path):
    rows = "".join(f"<tr><td>{_words(10, f'r{i}c')}</td></tr>" for i in range(30))
    body = (
        f"<sec><title>S</title><table-wrap><table><tbody>{rows}</tbody></table></table-wrap></sec>"
    )
    tables = [p for p in _parse(_write(tmp_path, body=body), max_words=50) if p.kind == "table"]
    assert len(tables) == 1
    assert tables[0].n_words == 50


def test_body_without_sections():
    passages = _parse(NO_SEC)
    body = [p for p in passages if p.kind == "paragraph"]
    assert body
    assert {p.section_path for p in body} == {"Body"}


def test_no_body_no_abstract(tmp_path):
    path = _write(
        tmp_path, front="<title-group><article-title>Only a title</article-title></title-group>"
    )
    assert _parse(path) == [Passage(0, "Title", "title", "Only a title", 3)]


def test_abstract_only_no_body(tmp_path):
    path = _write(
        tmp_path,
        front="<title-group><article-title>T</article-title></title-group>"
        f"<abstract><p>{_words(30)}</p></abstract>",
    )
    assert [(p.section_path, p.kind) for p in _parse(path)] == [
        ("Title", "title"),
        ("Abstract", "abstract"),
    ]


def test_long_paragraph_split_at_sentences(tmp_path):
    sentences = [f"Sentence {i} {_words(24, f's{i}x')}." for i in range(30)]
    original = " ".join(sentences)
    body = f"<sec><title>Methods</title><p>{original}</p></sec>"
    passages = [p for p in _parse(_write(tmp_path, body=body)) if p.kind == "paragraph"]
    assert len(passages) > 1
    assert all(p.n_words <= MAX_W for p in passages)
    assert all(p.text.endswith(".") for p in passages)
    assert " ".join(p.text for p in passages) == original
    assert {p.section_path for p in passages} == {"Methods"}


def test_long_sentence_without_boundary_is_hard_split(tmp_path):
    original = _words(700)
    body = f"<sec><title>S</title><p>{original}</p></sec>"
    passages = [p for p in _parse(_write(tmp_path, body=body)) if p.kind == "paragraph"]
    assert all(p.n_words <= MAX_W for p in passages)
    assert " ".join(p.text for p in passages) == original


def test_short_paragraph_merged(tmp_path):
    short = _words(5, "a")
    long_a = _words(40, "b")
    long_b = _words(40, "c")
    tail = _words(4, "d")
    body = f"<sec><title>S</title><p>{short}</p><p>{long_a}</p><p>{long_b}</p><p>{tail}</p></sec>"
    passages = [p for p in _parse(_write(tmp_path, body=body)) if p.kind == "paragraph"]
    # leading short -> merged into the next; trailing short -> merged into the previous
    assert [p.text for p in passages] == [f"{short} {long_a}", f"{long_b} {tail}"]


def test_short_paragraph_not_merged_across_sections(tmp_path):
    body = (
        f"<sec><title>A</title><p>{_words(5, 'a')}</p></sec>"
        f"<sec><title>B</title><p>{_words(40, 'b')}</p></sec>"
    )
    passages = [p for p in _parse(_write(tmp_path, body=body)) if p.kind == "paragraph"]
    assert [(p.section_path, p.n_words) for p in passages] == [("A", 5), ("B", 40)]


def test_ord_is_dense_and_ordered():
    for path in (NESTED, LABELLED, NO_SEC):
        passages = _parse(path)
        assert [p.ord for p in passages] == list(range(len(passages)))
        assert passages[0].kind == "title"
        assert all(p.n_words == len(p.text.split()) for p in passages)
        assert all(p.text == " ".join(p.text.split()) for p in passages)


def test_back_matter_excluded(tmp_path):
    passages = _parse(LABELLED)
    text = " ".join(p.text for p in passages)
    # the fixture's back holds a reference list and a display-objects section
    assert "Figures and Tables" not in {p.section_path for p in passages}
    assert not any(p.kind in {"caption", "table"} for p in passages)
    assert "Pre-publication history" in {p.section_path for p in passages}
    path = _write(
        tmp_path,
        body=f"<p>{_words(30)}</p>",
        back="<sec><title>Appendix</title><p>back matter words</p></sec>"
        "<ref-list><ref>cited work</ref></ref-list>",
    )
    assert "back matter" not in " ".join(p.text for p in _parse(path))
    assert "cited work" not in text


def test_malformed_xml_returns_empty(tmp_path):
    path = tmp_path / "bad.xml"
    path.write_text("<article><front><article-meta><title-group>", encoding="utf-8")
    assert _parse(path) == []


def test_missing_file_returns_empty(tmp_path):
    assert _parse(tmp_path / "absent.xml") == []


def test_headings_not_glued():
    for path in (NESTED, LABELLED):
        passages = _parse(path)
        text_only = [p for p in passages if p.kind in {"paragraph", "abstract"}]
        for p in text_only:
            leaf = p.section_path.rsplit(" > ", 1)[-1]
            # a heading run into the next word would read "BackgroundThe ..."
            assert not re.match(re.escape(leaf) + r"[A-Za-z]", p.text), (
                p.section_path,
                p.text[:60],
            )
    intro = [p for p in _parse(NESTED) if p.section_path == "Background"]
    assert intro
    assert intro[0].text.startswith("Methylation mapping")


def test_inline_markup_keeps_words_together(tmp_path):
    body = (
        f"<sec><title>S</title><p>{_words(15)} "
        f"<italic>in</italic><sup>2</sup> vitro and <bold>more</bold> {_words(5, 'z')}</p></sec>"
    )
    passages = [p for p in _parse(_write(tmp_path, body=body)) if p.kind == "paragraph"]
    assert "in2 vitro and more" in passages[0].text


def test_list_items_are_separated(tmp_path):
    items = (
        "<list><list-item><p>first item</p></list-item>"
        "<list-item><p>second item</p></list-item></list>"
    )
    body = f"<sec><title>S</title><p>{_words(25)}</p>{items}</sec>"
    text = " ".join(p.text for p in _parse(_write(tmp_path, body=body)) if p.kind == "paragraph")
    assert "first item second item" in text


def test_min_greater_than_max_rejected(tmp_path):
    path = _write(tmp_path)
    with pytest.raises(ValueError):
        _parse(path, min_words=50, max_words=10)


def test_parse_is_deterministic():
    assert _parse(NESTED) == _parse(NESTED)
