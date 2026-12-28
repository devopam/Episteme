# Gap ontology id fix — plan

Spec: `docs/superpowers/specs/2026-12-28-sft-round3-design.md` section 7.

## Global constraints

- Change only `src/episteme/harness/qa/answer.py` and add tests in `tests/harness/qa/test_r2_harness_fixes.py`. Do not change `src/episteme/harness/check.py`.
- Run `ruff format` and `ruff check` on the changed Python; run `pytest -m "not pg" tests/harness`.
- `git add` explicit paths only; never `--no-verify`.

## Task 1: take out stated ontology ids before the gap value scan

In `src/episteme/harness/qa/answer.py`, below `_ONTOLOGY_ID`, add:

```python
# An ontology id in a gap, also written as ``term:<id>``; group 1 is the bare id.
_GAP_ONTOLOGY_ID = re.compile(r"(?<![\w:/.#-])(?:term:)?([A-Z][A-Za-z]{1,9}:\d{3,})(?!\w)")
```

Above `gap_findings`, add:

```python
def _without_stated_ids(gap: str, hay: str) -> str:
    """``gap`` without the ontology ids (``GO:0005739``, also as ``term:GO:0005739``) that
    ``hay`` writes exactly, case ignored: their digits are not values. An id that ``hay``
    does not write stays, so its digits still count as unstated (spec round 3 section 7)."""
    known = {m.group(1).lower() for m in _GAP_ONTOLOGY_ID.finditer(hay)}
    return _GAP_ONTOLOGY_ID.sub(
        lambda m: " " if m.group(1).lower() in known else m.group(0), gap
    )
```

In `gap_findings`, replace

```python
        values = _unstated(strip_checker_text(gap) if checker else gap, hay)
```

with

```python
        scan = strip_checker_text(gap) if checker else gap
        values = _unstated(_without_stated_ids(scan, hay), hay)
```

Note: the evidence id `term:GO:0005739` in the hay matches with group 1 `GO:0005739`; the evidence text `GO term mitochondrion (GO:0005739)` matches too.

Tests (add to `tests/harness/qa/test_r2_harness_fixes.py`, using its `_term` and `_store` helpers):

1. `test_gap_with_a_returned_term_id_is_not_unstated`: store `_store(_term("GO:0005739", "mitochondrion", "GO"))`; gap `close matches: the exact match returned for "mitochondrion" is term:GO:0005739, but no term id was given`; `gap_findings(...) == []` and `finalize(a, store, "q", 0.5).gaps_removed == []`.
2. `test_gap_with_a_bare_returned_term_id_is_not_unstated`: same store; gap `no conclusive match: "x" in go; GO:0005739 is the nearest`; `gap_findings(...) == []`.
3. `test_gap_with_an_id_no_tool_returned_still_fails`: same store; gap `the term is GO:0005740`; one finding whose problems name `value 0005740 is not stated`.
4. `test_gap_id_match_ignores_case`: same store; gap `term:go:0005739 fits`... skip if `_GAP_ONTOLOGY_ID` needs an upper first letter; instead test `GO:0005739` in the gap against a store whose evidence text writes `go:0005739` lower case — expect `[]`.
