"""Secret redaction of a tool result's structure (G2-sbx-C4), shared by the presentation step and the stored receipt.

One walker, so what the model reads, what the history keeps and what the operation row stores are redacted the same way.
"""
from __future__ import annotations

from dataclasses import is_dataclass
from typing import Any

from pydantic import BaseModel
from pydantic_core import to_jsonable_python

from agentogami.contracts import LimitReached
from agentogami.kernel.events.redact import (  # noqa: F401 - the names other dispatch modules import from here
    _BIDI_CONTROLS,
    _INVISIBLE_UNICODE,
    sanitize_untrusted_text,
    scrub_hidden,
)

# How deep `_redacted` walks. pydantic's JSON writer refuses a structure nested a few hundred levels (about 256), so
# a result it would send the model is walked whole; a deeper one is refused here, never partly redacted.
REDACT_DEPTH = 200

# The invisible-character handling moved to `agentogami.kernel.events.redact` (the run result's redaction needs it too, and
# runtime cannot import dispatch): `_INVISIBLE_UNICODE`, `sanitize_untrusted_text`, `_BIDI_CONTROLS` and `scrub_hidden`
# (this module's `_scrub`: a secret split by a zero-width or bidi character is redacted too). Ported from agentogami
# tools.py:_INVISIBLE_UNICODE and sanitize_untrusted_text (L575-590), unchanged; `test_the_sanitizer_strips_the_invisible_and_bidi_characters`
# pins the table.
_scrub = scrub_hidden


def redacted(value: Any, _path: frozenset = frozenset(), _depth: int = 0) -> Any:
    """`value` with every vault-registered secret and secret-shaped token in its text made `[REDACTED]` (G2-sbx-C4: the text is a
    record too). The legacy loop redacted every tool result in its settle step; a successful native result is presented in
    `_present`, so it is redacted there, after normalization (which only replaces lone surrogates) and before it is measured,
    spilled, stored or shown to the model. A secret split by a zero-width or bidi character is redacted too (`_scrub`), in strings
    and in the keys and members of a structure alike. Structure is kept and only text changes: strings, the string
    keys of a mapping, the members of lists, tuples and sets. A pydantic model or a dataclass is read as the plain data the JSON
    writer would send (`to_jsonable_python`), so its fields are redacted too, and is returned as it is when nothing changed.
    The SDK's own content (images, files) and numbers pass untouched; a cyclic structure is left for the JSON guard that
    refuses it. Nesting deeper than `REDACT_DEPTH` raises `LimitReached("context")`, the refusal an unmeasurable result gets."""
    if isinstance(value, str):
        return _scrub(value)
    if value is None or isinstance(value, (bool, int, float, bytes, bytearray)):
        return value
    if type(value).__module__.partition(".")[0] == "pydantic_ai":
        return value
    if _depth > REDACT_DEPTH:
        raise LimitReached("context")
    if isinstance(value, (list, tuple, dict, set, frozenset)):
        if id(value) in _path:
            return value
        path, depth = _path | {id(value)}, _depth + 1
        if isinstance(value, list):
            return [redacted(item, path, depth) for item in value]
        if isinstance(value, tuple):
            return tuple(redacted(item, path, depth) for item in value)
        if isinstance(value, dict):
            return {redacted(key, path, depth): redacted(item, path, depth) for key, item in value.items()}
        members = [redacted(item, path, depth) for item in value]
        return set(members) if isinstance(value, set) else frozenset(members)
    if isinstance(value, BaseModel) or (is_dataclass(value) and not isinstance(value, type)):
        try:
            plain = to_jsonable_python(value, bytes_mode="base64")
        except Exception:  # no JSON form (a cycle, an unserializable field): the JSON guard refuses it
            return value
        clean = redacted(plain, _path, _depth + 1)
        return value if clean == plain else clean
    return value
