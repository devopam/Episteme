"""Evaluation-only benchmark scoring: MedQA, MedMCQA and PubMedQA.

``python -m episteme.train mcq --model <path or Hub id> --benchmark medqa|medmcqa|pubmedqa
--data <file> --out <file.json> [--limit N]``

These benchmarks are evaluation only: no item of them enters a training file.
The loaders read files the operator downloads on the pod; they refuse a path
under ``01_raw``, because the benchmarks are never stored with the sources.

File formats:

- MedQA: the 4-option test split, JSONL with ``question``, ``options``
  (``A``..``D``) and ``answer_idx``. The file has no id: the id is ``medqa-<line>``.
- MedMCQA: the dev split of the original release, JSONL with ``id``,
  ``question``, ``opa``..``opd`` and ``cop``. ``cop`` is 1..4 in that release
  (``cop_base=1``); a 0-based export (for example the HF mirror) needs
  ``cop_base=0``. A value out of range raises, so a wrong base is not silent.
- PubMedQA PQA-L: ``ori_pqal.json``, a JSON object id ->
  ``{QUESTION, CONTEXTS, final_decision}``. The prompt holds the contexts and the
  question, never ``LONG_ANSWER`` (it gives the answer away).

Scoring: the prompt is rendered with the chat template, thinking off; the
answer is the option whose first token has the highest next-token log-probability.
For PubMedQA the options are ``yes``, ``no`` and ``maybe``; the log-probability of
an option is the logsumexp over the first tokens of its lower- and capitalised
forms (``yes``/``Yes``). Accuracy in the output JSON is a fraction (0 to 1);
``accuracy_percent`` is the same value in points.

``--model`` is a Hub id (the base model; pin it with ``--revision <commit>``) or
a local directory (the tuned model: the export's ``merged/`` directory).
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

LETTERS = ("A", "B", "C", "D")
PUBMEDQA_OPTIONS = ("yes", "no", "maybe")
MCQ_INSTRUCTION = "Answer with the letter of the correct option only."
PUBMEDQA_INSTRUCTION = "Answer with yes, no or maybe only."


@dataclass(frozen=True)
class MCQItem:
    id: str
    question: str
    options: dict[str, str]
    answer: str


def _eval_path(path: Path) -> Path:
    path = Path(path)
    if "01_raw" in path.resolve().parts:
        raise ValueError(f"{path}: evaluation-only benchmarks are never read from 01_raw")
    return path


def _jsonl(path: Path) -> list[dict]:
    text = _eval_path(path).read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def load_medqa(path: Path) -> list[MCQItem]:
    """MedQA 4-option test split (JSONL)."""
    items = []
    for n, row in enumerate(_jsonl(path)):
        options = row["options"]
        if sorted(options) != list(LETTERS):
            raise ValueError(f"{path}:{n + 1}: not a 4-option item: {sorted(options)}")
        if row["answer_idx"] not in options:
            raise ValueError(f"{path}:{n + 1}: answer_idx {row['answer_idx']!r} not an option")
        items.append(
            MCQItem(
                id=f"medqa-{n}",
                question=row["question"],
                options={k: options[k] for k in LETTERS},
                answer=row["answer_idx"],
            )
        )
    return items


def load_medmcqa(path: Path, *, cop_base: int = 1) -> list[MCQItem]:
    """MedMCQA dev split (JSONL). ``cop`` is 1..4 (``cop_base=1``) or 0..3."""
    if cop_base not in (0, 1):
        raise ValueError(f"cop_base must be 0 or 1, got {cop_base}")
    items = []
    for n, row in enumerate(_jsonl(path)):
        cop = row["cop"]
        index = cop - cop_base if isinstance(cop, int) and not isinstance(cop, bool) else -1
        if not 0 <= index < len(LETTERS):
            raise ValueError(
                f"{path}:{n + 1}: cop {row['cop']!r} out of range for cop_base={cop_base}"
            )
        options = {k: row[f"op{k.lower()}"] for k in LETTERS}
        items.append(
            MCQItem(
                id=str(row["id"]), question=row["question"], options=options, answer=LETTERS[index]
            )
        )
    return items


def load_pubmedqa(path: Path) -> list[MCQItem]:
    """PubMedQA PQA-L (``ori_pqal.json``); the contexts go into the question."""
    data = json.loads(_eval_path(path).read_text(encoding="utf-8"))
    items = []
    for pmid, row in data.items():
        if row["final_decision"] not in PUBMEDQA_OPTIONS:
            raise ValueError(f"{path}: {pmid}: final_decision {row['final_decision']!r}")
        context = "\n".join(row["CONTEXTS"])
        items.append(
            MCQItem(
                id=str(pmid),
                question=f"Context:\n{context}\n\nQuestion: {row['QUESTION']}",
                options={o: o for o in PUBMEDQA_OPTIONS},
                answer=row["final_decision"],
            )
        )
    return items


LOADERS: dict[str, Callable[..., list[MCQItem]]] = {
    "medqa": load_medqa,
    "medmcqa": load_medmcqa,
    "pubmedqa": load_pubmedqa,
}


def load_items(benchmark: str, path: Path, **kwargs) -> list[MCQItem]:
    if benchmark not in LOADERS:
        raise ValueError(f"unknown benchmark {benchmark!r}; one of {sorted(LOADERS)}")
    return LOADERS[benchmark](path, **kwargs)


def format_prompt(item: MCQItem) -> str:
    """The fixed user prompt for an item."""
    if tuple(item.options) == PUBMEDQA_OPTIONS:
        return f"{item.question}\n\n{PUBMEDQA_INSTRUCTION}"
    options = "\n".join(f"{k}. {v}" for k, v in item.options.items())
    return f"Question: {item.question}\n\nOptions:\n{options}\n\n{MCQ_INSTRUCTION}"


def pick(logprobs: dict[str, float]) -> str:
    """The option with the highest log-probability; a tie goes to the first key in sort order."""
    if not logprobs:
        raise ValueError("no options to pick from")
    return min(logprobs, key=lambda k: (-logprobs[k], k))


def score(items: Iterable[MCQItem], predictions: dict[str, str]) -> dict:
    """``{"n", "correct", "accuracy"}``; a missing prediction counts as wrong."""
    items = list(items)
    if not items:
        raise ValueError("no items to score")
    correct = sum(predictions.get(i.id) == i.answer for i in items)
    return {"n": len(items), "correct": correct, "accuracy": correct / len(items)}


def option_token_ids(tokenizer, keys: Iterable[str]) -> dict[str, list[int]]:
    """First token id of each option's lower and capitalised form.

    Raises ``ValueError`` when two options share a first token.
    """
    out: dict[str, list[int]] = {}
    owner: dict[int, str] = {}
    for key in keys:
        ids: list[int] = []
        for variant in dict.fromkeys((key, key.capitalize())):
            tid = tokenizer.encode(variant, add_special_tokens=False)[0]
            if owner.get(tid, key) != key:
                raise ValueError(f"options {owner[tid]!r} and {key!r} share first token {tid}")
            owner[tid] = key
            if tid not in ids:
                ids.append(tid)
        out[key] = ids
    return out


def _logsumexp(values: list[float]) -> float:
    top = max(values)
    return top + math.log(sum(math.exp(v - top) for v in values))


def option_logprobs(
    token_logprob: Callable[[int], float], ids: dict[str, list[int]]
) -> dict[str, float]:
    """Log-probability per option: logsumexp over its token ids."""
    return {key: _logsumexp([token_logprob(t) for t in tids]) for key, tids in ids.items()}


def evaluate(items: list[MCQItem], logprobs_for: Callable[[MCQItem], dict[str, float]]) -> dict:
    """Score ``items``; ``logprobs_for`` gives each item's option log-probabilities."""
    rows, predictions = [], {}
    for item in items:
        lp = logprobs_for(item)
        predictions[item.id] = pick(lp)
        rows.append(
            {
                "id": item.id,
                "answer": item.answer,
                "prediction": predictions[item.id],
                "logprobs": lp,
            }
        )
    result = score(items, predictions)
    result["accuracy_unit"] = "fraction"
    result["accuracy_percent"] = 100 * result["accuracy"]
    result["items"] = rows
    return result


def run_mcq(
    model_path: str,
    benchmark: str,
    data_path: Path,
    out: Path,
    *,
    limit: int | None,
    cop_base: int = 1,
    revision: str | None = None,
) -> dict:
    """Score one model on one benchmark; write the result JSON to ``out``.

    ``revision`` pins a Hub model to a commit (the base model); a local
    directory takes ``None``. Returns the result without the per-item rows.
    """
    kwargs = {"cop_base": cop_base} if benchmark == "medmcqa" else {}
    items = load_items(benchmark, data_path, **kwargs)
    if limit is not None:
        items = items[:limit]

    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer

    tokenizer = AutoTokenizer.from_pretrained(model_path, revision=revision)
    model = AutoModelForCausalLM.from_pretrained(
        model_path, revision=revision, dtype="auto", device_map="auto"
    )
    model.eval()
    ids = option_token_ids(tokenizer, items[0].options) if items else {}

    def logprobs_for(item: MCQItem) -> dict[str, float]:
        text = tokenizer.apply_chat_template(
            [{"role": "user", "content": format_prompt(item)}],
            tokenize=False,
            add_generation_prompt=True,
            enable_thinking=False,
        )
        enc = tokenizer(text, return_tensors="pt", add_special_tokens=False).to(model.device)
        with torch.no_grad():
            logits = model(**enc).logits[0, -1].float()
        lp = torch.log_softmax(logits, dim=-1)
        return option_logprobs(lambda t: lp[t].item(), ids)

    result = {
        "benchmark": benchmark,
        "model": model_path,
        "revision": revision,
        "data": str(data_path),
        "limit": limit,
    }
    result.update(evaluate(items, logprobs_for))
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=2), encoding="utf-8")
    return {k: v for k, v in result.items() if k != "items"}
