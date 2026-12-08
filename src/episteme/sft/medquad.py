"""MedQuAD source for SFT: NIH question-answer pairs (Ben Abacha and Demner-Fushman, 2019).

Licence: CC BY 4.0. Attribution: "MedQuAD, Ben Abacha and Demner-Fushman (2019), CC BY 4.0".
The repository removed the answers of three collections (``EXCLUDED_COLLECTIONS``); the
other nine are used. The data is fetched once, at a pinned commit, by ``download``.
"""

from __future__ import annotations

import hashlib
import json
import random
import shutil
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from typing import Any

from defusedxml import ElementTree

from episteme.sft.examples import example_to_json
from episteme.sft.manifest import write_manifest

EXCLUDED_COLLECTIONS: tuple[str, ...] = (
    "10_MPlus_ADAM_QA",
    "11_MPlusDrugs_QA",
    "12_MPlusHerbsSupplements_QA",
)
_FETCH_TIMEOUT_S = 300


@dataclass(frozen=True)
class MedQuADExample:
    question: str
    answer: str
    source_ref: str
    collection: str

    def to_chat(self) -> list[dict]:
        return [
            {"role": "user", "content": self.question},
            {"role": "assistant", "content": self.answer},
        ]


def iter_medquad(root: Path) -> Iterator[MedQuADExample]:
    """Yield the answered pairs under ``root`` (one folder per collection), in path order.

    Skips excluded collections, pairs without a question or an answer, and strips
    whitespace. ``source_ref`` is ``medquad:<collection>/<file stem>#<pid>``."""
    root = Path(root)
    for path in sorted(root.glob("*/*.xml")):
        collection = path.parent.name
        if collection in EXCLUDED_COLLECTIONS:
            continue
        tree = ElementTree.parse(str(path))
        for pair in tree.getroot().iterfind("QAPairs/QAPair"):
            question = (pair.findtext("Question") or "").strip()
            answer = (pair.findtext("Answer") or "").strip()
            pid = pair.get("pid")
            if not question or not answer or not pid:
                continue
            yield MedQuADExample(
                question, answer, f"medquad:{collection}/{path.stem}#{pid}", collection
            )


def _fetch(url: str) -> bytes:
    import requests

    resp = requests.get(url, timeout=_FETCH_TIMEOUT_S)
    resp.raise_for_status()
    return resp.content


def download(dest: Path, *, settings: Any) -> Path:
    """Fetch the repository archive at the pinned commit into ``dest/medquad/<commit>/``.

    ``dest`` is the raw root. One fetch only: raises ``FileExistsError`` when the folder
    exists (no repeated external downloads). Keeps the ``.xml`` files, drops the archive's
    top folder, and writes ``_lineage.json`` (URL, commit, sha256, date)."""
    repo, commit = settings.medquad_repo_url, settings.medquad_commit
    if not repo or not commit:
        raise ValueError("MEDQUAD_REPO_URL and MEDQUAD_COMMIT must be set (sources.env)")
    folder = Path(dest) / "medquad" / commit
    if folder.exists():
        raise FileExistsError(f"{folder} exists; MedQuAD is fetched once per commit")
    url = f"{repo.rstrip('/')}/archive/{commit}.zip"
    body = _fetch(url)
    folder.mkdir(parents=True)
    try:
        with zipfile.ZipFile(BytesIO(body)) as zf:
            for info in zf.infolist():
                parts = Path(info.filename).parts[1:]  # drop the archive's top folder
                if info.is_dir() or not parts or ".." in parts or not parts[-1].endswith(".xml"):
                    continue
                target = folder.joinpath(*parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(zf.read(info))
        lineage = {
            "url": url,
            "commit": commit,
            "sha256": hashlib.sha256(body).hexdigest(),
            "date": datetime.now(timezone.utc).isoformat(),
        }
        (folder / "_lineage.json").write_text(json.dumps(lineage, indent=2), encoding="utf-8")
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)  # a failed fetch must not block the retry guard
        raise
    return folder


def build_examples(root: Path, out_dir: Path, n: int, seed: int) -> dict:
    """Write ``examples.jsonl`` and ``manifest.json`` for a seeded sample of ``n`` pairs.

    The sample is deterministic for a given ``seed`` and ``root``. Returns the counts."""
    root, out_dir = Path(root), Path(out_dir)
    pool = sorted(iter_medquad(root), key=lambda e: e.source_ref)
    chosen = random.Random(seed).sample(pool, min(n, len(pool)))
    out_dir.mkdir(parents=True, exist_ok=True)
    with (out_dir / "examples.jsonl").open("w", encoding="utf-8", newline="\n") as fh:
        for ex in chosen:
            rec = {**example_to_json(ex), "kind": "medquad", "source_row": ex.source_ref}  # type: ignore[arg-type]
            fh.write(json.dumps(rec, ensure_ascii=False, sort_keys=True) + "\n")
    counts = {"available": len(pool), "written": len(chosen)}
    lineage = root / "_lineage.json"
    inputs = [{"path": str(root), "source": "medquad"}]
    if lineage.is_file():
        inputs[0]["lineage"] = json.loads(lineage.read_text(encoding="utf-8"))
    write_manifest(
        out_dir / "manifest.json",
        "batch",
        inputs=inputs,
        counts=counts,
        config={"n": n, "seed": seed, "excluded": sorted(EXCLUDED_COLLECTIONS)},
        teacher=None,
    )
    return counts
