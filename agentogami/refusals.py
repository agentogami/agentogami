"""How a refusal names a name that holds a character it may not (Issue 160).

Every refusal of a spec is written without the offending input, because a refused field may hold a pasted secret
(`error.errors(include_input=False)`). That left `version: String should match pattern '^[A-Za-z0-9._-]+$'` with no hint of
which character was wrong. `refusal_errors` adds that hint and nothing else, for the one pattern `contracts._SpecName` uses.
It imports nothing of the kernel, so any refusal writer (the agent.yaml loader, the BuildSpec compiler, the designer's
operations) can use it.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

from pydantic import ValidationError

_NAME_PATTERN = r"^[A-Za-z0-9._-]+$"
_NAME_CHARS_SHOWN = 5
_NAMED_CHARS = {"\n": "a newline", "\r": "a carriage return", "\t": "a tab", " ": "a space"}


def _bad_char(char: str) -> str:
    """One character outside a name's set, in words a reader can see: a space or a control character by name (a refusal
    never carries a raw newline), a plain printable one as itself, anything unprintable or combining by its code."""
    if char in _NAMED_CHARS:
        return _NAMED_CHARS[char]
    if char.isprintable() and unicodedata.category(char)[0] not in "MZC":
        return f"'{char}'"
    return f"a character with the code U+{ord(char):04X}"


def refusal_errors(error: ValidationError) -> list[Any]:
    """`error.errors(include_url=False, include_context=False, include_input=False)`, the form every refusal is written
    in (the input of a refused field may be a pasted secret), with one addition (Issue 160): a name that holds a
    character outside `[A-Za-z0-9._-]` says which characters, up to five distinct ones, and how many more there are.
    Only characters the pattern refuses are shown, so a secret's letters and digits never appear; the value never does.
    Every other error is returned exactly as it was."""
    plain = error.errors(include_url=False, include_context=False, include_input=False)
    full = error.errors(include_url=False, include_context=True, include_input=True)
    for item, seen in zip(plain, full):
        value = seen.get("input")
        if (item["type"] != "string_pattern_mismatch" or not isinstance(value, str)
                or (seen.get("ctx") or {}).get("pattern") != _NAME_PATTERN):
            continue
        bad = list(dict.fromkeys(re.findall(r"[^A-Za-z0-9._-]", value)))
        if bad:
            more = len(bad) - _NAME_CHARS_SHOWN
            item["msg"] += "; not allowed: " + ", ".join(_bad_char(char) for char in bad[:_NAME_CHARS_SHOWN]) + (
                f" and {more} more" if more > 0 else "")
    return plain
