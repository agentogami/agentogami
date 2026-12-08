"""The model service's name is shown to no customer. A model is named in words; a text that quotes a
model id or a provider has the deployment's own provider names taken out. The Studio's `ui/src/components/modelName.ts` is the same
rule for what it prints. Exact names only: a general `word:word` pattern would also eat `host:8080`."""
from __future__ import annotations

import re
from collections.abc import Iterable

_SHAPE = re.compile(r'^(?:(?P<provider>[A-Za-z0-9_.-]+):)?(?P<path>(?:[A-Za-z0-9_.-]+/)*)(?P<name>[A-Za-z0-9_.-]+)$')
_STARTS = r'(?:(?<![\w.-])|(?<=\\n)|(?<=\\r)|(?<=\\t))'   # the text may be JSON: the "n" of an escaped line break ends no word
_CLAUDE = re.compile(r'^claude-(opus|sonnet|haiku|fable)-(\d+)(?:-(\d{1,2}))?(?:-\d{8})?$', re.IGNORECASE)


def model_words(model_id: str) -> str:
    """`anthropic:claude-opus-4-6` is `Claude Opus 5.5`; `acme:gpt-x` is `gpt-x`; anything not shaped like an id comes back as it was."""
    shape = _SHAPE.match(model_id)
    if shape is None:
        return model_id
    claude = _CLAUDE.match(shape['name'])
    if claude is not None:
        return f"Claude {claude[1].capitalize()} {claude[2]}{f'.{claude[3]}' if claude[3] else ''}"
    return shape['name'] if shape['provider'] or shape['path'] else model_id


def hide_providers(text: str, providers: Iterable[str]) -> str:
    """`text` with each name in `providers` gone: as a model id's prefix it is dropped, anywhere else it reads "the model service"."""
    for name in sorted(providers, key=len, reverse=True):
        text = re.sub(rf'{_STARTS}{re.escape(name)}:', '', text)
        text = re.sub(rf'{_STARTS}{re.escape(name)}(?![\w-])', 'the model service', text)
    return text
