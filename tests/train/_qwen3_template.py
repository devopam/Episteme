"""A tokenizer stand-in that renders the real Qwen3 chat template with jinja2.

The template text ``data/qwen3_chat_template.jinja`` is the ``tokenizer.chat_template``
of the baseline GGUF ``Qwen3-4B-Q4_K_M.gguf`` (folder
``D:/episteme/_installers/models/qwen3-4b-gguf``, ``revision.txt``
``bc640142c66e1fdd12af0bd68f40445458f3869b``), read from the GGUF metadata unchanged
except for one final newline (the end-of-file hook adds it; jinja drops one trailing
newline, so the render is the same).
llama-server renders this template with ``--jinja`` at inference. The environment is
the one transformers builds (``ImmutableSandboxedEnvironment``, ``trim_blocks``,
``lstrip_blocks``, ``loopcontrols``, a ``tojson`` without HTML escapes), so a record
that fails here fails in ``apply_chat_template`` too.

The token ids are the Unicode code points: one "token" per character, enough to test
lengths and masks.
"""

from __future__ import annotations

import json
from pathlib import Path

from jinja2.exceptions import TemplateError
from jinja2.sandbox import ImmutableSandboxedEnvironment

TEMPLATE_PATH = Path(__file__).parent / "data" / "qwen3_chat_template.jinja"
TEMPLATE_SHA256 = "fa6b521e1694a93cd29b37ede66f37b29c2905e9188782b0275adb14b2adac6e"
GENERATION_PROMPT = "<|im_start|>assistant\n<think>\n\n</think>\n\n"


def _raise(message: str) -> None:
    raise TemplateError(message)


def _tojson(x, ensure_ascii=False, indent=None, separators=None, sort_keys=False):
    return json.dumps(
        x, ensure_ascii=ensure_ascii, indent=indent, separators=separators, sort_keys=sort_keys
    )


class Qwen3TemplateTokenizer:
    def __init__(self) -> None:
        env = ImmutableSandboxedEnvironment(
            trim_blocks=True, lstrip_blocks=True, extensions=["jinja2.ext.loopcontrols"]
        )
        env.filters["tojson"] = _tojson
        env.globals["raise_exception"] = _raise
        self._template = env.from_string(TEMPLATE_PATH.read_text(encoding="utf-8"))
        self.calls: list[dict] = []

    def apply_chat_template(
        self, messages, *, tools=None, tokenize=False, add_generation_prompt=False, **kwargs
    ) -> str:
        assert tokenize is False
        self.calls.append({"add_generation_prompt": add_generation_prompt, **kwargs})
        return self._template.render(
            messages=messages, tools=tools, add_generation_prompt=add_generation_prompt, **kwargs
        )

    def __call__(self, text: str, add_special_tokens: bool = True) -> dict:
        assert add_special_tokens is False
        return {"input_ids": [ord(c) for c in text]}
