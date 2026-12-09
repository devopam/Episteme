"""PMC JATS -> ordered passages with section paths.

One pure function, no database: ``parse_jats_passages`` turns one JATS file
into ``Passage`` rows (title, abstract parts, body paragraphs, figure and
table captions, table text). Section headings go into ``section_path`` and
never into ``text``. Back matter (``<back>``, references) is not read.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import defusedxml.ElementTree as ET

from episteme.data.jats import local_name

TITLE_PATH = "Title"
ABSTRACT_PATH = "Abstract"
BODY_PATH = "Body"
PATH_SEP = " > "

# Elements whose text must not run into the text next to them.
_BLOCK_TAGS = frozenset(
    {
        "p",
        "title",
        "label",
        "caption",
        "list",
        "list-item",
        "disp-quote",
        "boxed-text",
        "def-list",
        "def-item",
        "term",
        "def",
        "statement",
        "table",
        "tr",
        "td",
        "th",
        "sec",
        "abstract",
        "kwd-group",
        "kwd",
    }
)
# Elements that become their own passages; they are skipped inside paragraph text.
_OWN_PASSAGE_TAGS = frozenset({"fig", "table-wrap"})

_SENTENCE_END = re.compile(r"(?<=\.)\s+(?=[A-Z0-9])")


@dataclass(frozen=True)
class Passage:
    ord: int
    section_path: str
    kind: str  # "title" | "abstract" | "paragraph" | "caption" | "table"
    text: str
    n_words: int


def _words(text: str) -> int:
    return len(text.split())


def _raw_text(el, skip: frozenset[str] = frozenset()) -> str:
    """Text of ``el`` with block elements separated by a space (whitespace not yet normalised)."""
    out: list[str] = []

    def walk(node) -> None:
        name = local_name(node.tag) if isinstance(node.tag, str) else ""
        block = name in _BLOCK_TAGS
        if block:
            out.append(" ")
        if node.text:
            out.append(node.text)
        for child in node:
            cname = local_name(child.tag) if isinstance(child.tag, str) else ""
            if cname not in skip:
                walk(child)
            if child.tail:
                out.append(child.tail)
        if block:
            out.append(" ")

    walk(el)
    return "".join(out)


def _text(el, skip: frozenset[str] = frozenset()) -> str:
    return " ".join(_raw_text(el, skip).split())


def _child(el, name: str):
    for c in el:
        if isinstance(c.tag, str) and local_name(c.tag) == name:
            return c
    return None


def _children(el, name: str) -> Iterator:
    for c in el:
        if isinstance(c.tag, str) and local_name(c.tag) == name:
            yield c


def _split_text(text: str, max_words: int) -> list[str]:
    """Split ``text`` at sentence ends into pieces of at most ``max_words`` words.

    A sentence longer than ``max_words`` is cut at word boundaries. Joining the
    pieces with one space gives back the (whitespace-normalised) input.
    """
    if _words(text) <= max_words:
        return [text]
    pieces: list[str] = []
    current: list[str] = []
    current_words = 0

    def flush() -> None:
        nonlocal current, current_words
        if current:
            pieces.append(" ".join(current))
        current, current_words = [], 0

    for sentence in _SENTENCE_END.split(text):
        n = _words(sentence)
        if n > max_words:
            flush()
            tokens = sentence.split()
            for i in range(0, len(tokens), max_words):
                pieces.append(" ".join(tokens[i : i + max_words]))
            continue
        if current_words + n > max_words:
            flush()
        current.append(sentence)
        current_words += n
    flush()
    return pieces


def _merge_short(texts: list[str], min_words: int) -> list[str]:
    """Merge a short paragraph into the next one; a short last one into the previous."""
    merged: list[str] = []
    carry = ""
    last = len(texts) - 1
    for i, text in enumerate(texts):
        if carry:
            text = f"{carry} {text}"
            carry = ""
        if _words(text) < min_words and i < last:
            carry = text
        else:
            merged.append(text)
    if len(merged) >= 2 and _words(merged[-1]) < min_words:
        tail = merged.pop()
        merged[-1] = f"{merged[-1]} {tail}"
    return merged


def chunk_paragraphs(paragraphs: list[str], *, min_words: int, max_words: int) -> list[str]:
    """The passage texts of a run of body paragraphs, as passage search cuts them: a
    short paragraph is merged into the next one (``min_words``), then each text is split
    at sentence ends into pieces of at most ``max_words`` words. Paragraphs are given
    whitespace-normalised."""
    return [
        piece
        for merged in _merge_short(paragraphs, min_words)
        for piece in _split_text(merged, max_words)
    ]


class _Collector:
    """Collects raw items in document order, then applies merge/split."""

    def __init__(self, min_words: int, max_words: int) -> None:
        self.min_words = min_words
        self.max_words = max_words
        self.items: list[tuple[str, str, str]] = []  # (path, kind, text)

    def add(self, path: str, kind: str, text: str) -> None:
        if text:
            self.items.append((path, kind, text))

    def passages(self) -> list[Passage]:
        out: list[Passage] = []

        def emit(path: str, kind: str, text: str) -> None:
            out.append(Passage(len(out), path, kind, text, _words(text)))

        i = 0
        items = self.items
        while i < len(items):
            path, kind, text = items[i]
            if kind == "paragraph":
                j = i
                run: list[str] = []
                while j < len(items) and items[j][0] == path and items[j][1] == "paragraph":
                    run.append(items[j][2])
                    j += 1
                for piece in chunk_paragraphs(
                    run, min_words=self.min_words, max_words=self.max_words
                ):
                    emit(path, "paragraph", piece)
                i = j
                continue
            if kind == "table":
                tokens = text.split()
                emit(path, kind, " ".join(tokens[: self.max_words]))
            elif kind == "title":
                emit(path, kind, text)
            else:  # abstract, caption
                for piece in _split_text(text, self.max_words):
                    emit(path, kind, piece)
            i += 1
        return out


def _table_text(table) -> str:
    rows: list[str] = []
    for tr in table.iter():
        if not isinstance(tr.tag, str) or local_name(tr.tag) != "tr":
            continue
        cells = [
            _text(c) for c in tr if isinstance(c.tag, str) and local_name(c.tag) in {"td", "th"}
        ]
        cells = [c for c in cells if c]
        if cells:
            rows.append(" | ".join(cells))
    return "; ".join(rows)


def _walk_body(el, path: str, col: _Collector) -> None:
    """Walk children of ``el`` (body or sec) in document order."""
    for child in el:
        if not isinstance(child.tag, str):
            continue
        name = local_name(child.tag)
        if name == "sec":
            title = _child(child, "title")
            heading = _text(title) if title is not None else ""
            sub = f"{path}{PATH_SEP}{heading}" if heading and path != BODY_PATH else heading or path
            _walk_body(child, sub, col)
        elif name == "p":
            col.add(path, "paragraph", _text(child, _OWN_PASSAGE_TAGS))
            _emit_floats(child, path, col)
        elif name in _OWN_PASSAGE_TAGS:
            _emit_float(child, path, col)
        elif name in {"title", "label"}:
            continue
        else:
            # list, disp-quote, boxed-text, ...: look for paragraphs and floats inside
            _walk_body(child, path, col)


def _emit_floats(el, path: str, col: _Collector) -> None:
    for child in el.iter():
        if (
            child is not el
            and isinstance(child.tag, str)
            and local_name(child.tag) in _OWN_PASSAGE_TAGS
        ):
            _emit_float(child, path, col)


def _emit_float(el, path: str, col: _Collector) -> None:
    label = _child(el, "label")
    caption = _child(el, "caption")
    parts = [
        _text(label) if label is not None else "",
        _text(caption) if caption is not None else "",
    ]
    col.add(path, "caption", " ".join(p for p in parts if p))
    for table in el.iter():
        if isinstance(table.tag, str) and local_name(table.tag) == "table":
            col.add(path, "table", _table_text(table))


def _find_article(root):
    if local_name(root.tag) == "article":
        return root
    for el in root.iter():
        if isinstance(el.tag, str) and local_name(el.tag) == "article":
            return el
    return root


def _abstracts(article_meta, col: _Collector) -> None:
    for abstract in _children(article_meta, "abstract"):
        secs = list(_children(abstract, "sec"))
        if not secs:
            col.add(ABSTRACT_PATH, "abstract", _abstract_body(abstract))
            continue
        for sec in secs:
            title = _child(sec, "title")
            heading = _text(title) if title is not None else ""
            path = f"{ABSTRACT_PATH}{PATH_SEP}{heading}" if heading else ABSTRACT_PATH
            col.add(path, "abstract", _abstract_body(sec))


def _abstract_body(el) -> str:
    """Abstract text without its heading."""
    return " ".join(
        _text(c)
        for c in el
        if isinstance(c.tag, str) and local_name(c.tag) not in {"title", "label"}
    ).strip()


def parse_jats_passages(xml_path: Path, *, min_words: int, max_words: int) -> list[Passage]:
    """Parse one JATS file into ordered passages.

    Returns ``[]`` when the file does not parse; the caller records it as failed.
    Raises ``ValueError`` when ``min_words > max_words`` or ``max_words < 1``.
    """
    if max_words < 1 or min_words > max_words:
        raise ValueError(
            f"need 0 <= min_words <= max_words, got min_words={min_words}, max_words={max_words}"
        )
    try:
        root = ET.parse(xml_path).getroot()
    except Exception:
        return []

    article = _find_article(root)
    col = _Collector(min_words, max_words)

    front = _child(article, "front")
    article_meta = _child(front, "article-meta") if front is not None else None
    if article_meta is not None:
        title_group = _child(article_meta, "title-group")
        title = _child(title_group, "article-title") if title_group is not None else None
        if title is not None:
            col.add(TITLE_PATH, "title", _text(title))
        _abstracts(article_meta, col)

    body = _child(article, "body")
    if body is not None:
        _walk_body(body, BODY_PATH, col)

    return col.passages()
