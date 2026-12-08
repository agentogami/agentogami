"""A key pasted into a chat message, found at admission so that it is never kept or sent in clear.

`find_pasted_keys(text)` lists the key-shaped values in a person's or a visitor's message: first the common shapes people paste
(each with a plain label the conversation can name), then every pattern of the platform's own redactor (`redact._SECRET_PATTERNS`,
so a shape added there is caught here too), then a long, high-entropy token next to a word such as key, token, secret or
password (English or Persian). Ordinary business text (order numbers, dates, prices, URLs, product codes, base64 images) is
left alone: `tests/kernel/events/test_pasted_keys.py` pins that set.

`mask_pasted_keys(text, replace)` puts `replace(found, n)` (n counts from 1) in place of each one. Run admission
(`Runtime._start_with_origin`, `fresh.continue_fresh`) masks every input with the default, `DROPPED`, so no key reaches
`messages`, the events or a model request whatever route admitted it; a person's own Studio routes first move each key into
their vault and put a reference in its place (`agentogami/hosts/pasted_keys.py`).

Standard library only, like `redact`.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from dataclasses import dataclass, field

from agentogami.kernel.events.redact import _SECRET_PATTERNS, sanitize_untrusted_text

__all__ = ["DROPPED", "Found", "find_pasted_keys", "mask_pasted_keys"]

# What stands where a key was when it could not be stored for its owner (a visitor's message, or a host with no vault):
# the reader (the model, the transcript) learns that a key was there and that it was not kept, never any part of it.
DROPPED = "[a key was removed from this message: keys are not kept in chats]"


@dataclass(frozen=True)
class Found:
    start: int
    end: int
    label: str
    value: str = field(repr=False, compare=False)


# Not after a letter or digit (and for most shapes not inside a longer token), so a shape inside a base64 blob or a word is not
# taken for a key; after "=" it is ("OPENAI_API_KEY=sk-...", "consumer_key=ck_...").
_B = r"(?<![A-Za-z0-9+/_-])"
_E = r"(?![A-Za-z0-9+/=_-])"
_SHAPES: tuple[tuple[str, re.Pattern[str]], ...] = tuple((label, re.compile(pattern)) for label, pattern in (
    ("private key", r"-----BEGIN [A-Z ]*PRIVATE KEY-----(?:[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----|[\s\S]*)"),
    ("Anthropic key", _B + r"sk-ant-[A-Za-z0-9_\-]{20,}"),
    ("OpenAI key", _B + r"sk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_\-]{20,}"),
    ("Stripe key", _B + r"(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,}" + _E),
    ("WooCommerce consumer key", _B + r"ck_[0-9a-f]{40}" + _E),
    ("WooCommerce consumer secret", _B + r"cs_[0-9a-f]{40}" + _E),
    ("GitHub token", _B + r"(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})" + _E),
    ("AWS access key", _B + r"(?:AKIA|ASIA)[0-9A-Z]{16}" + _E),
    ("Google API key", _B + r"AIza[0-9A-Za-z_\-]{35}" + _E),
    ("Slack token", _B + r"xox[baprs]-[A-Za-z0-9\-]{10,}"),
    ("access token", _B + r"eyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}"),
))

# The generic rule. A candidate is a run of token characters (no dot, so a domain, a file name or a version splits) of at least
# `_GENERIC_MIN` characters, with a key word at most `_BEFORE` characters before it or `_AFTER` after it on the same line.
# NET-NEW (docs/REFERENCE-PARAMETERS.md has no detector row): 20 characters is the shortest common API key (Stripe's
# restricted keys and most vendor tokens are longer); the windows cover "API key for the shop is: <key>" and "<key> is the token".
_GENERIC_MIN = 20
_BEFORE = 40
_AFTER = 24
_CANDIDATE = re.compile(r"(?<![A-Za-z0-9_\-+/=])[A-Za-z0-9_\-+/=]{%d,}(?![A-Za-z0-9_\-+/=])" % _GENERIC_MIN)
_KEY_WORD = re.compile(r"(?i)api[\s_-]?key|key|token|secret|password|passwd|passcode|pwd|bearer|credential"
                       r"|کلید|رمز|توکن|گذرواژه|پسورد|کد\s*دسترسی")
_HEX = re.compile(r"[0-9a-f]{32,}|[0-9A-F]{32,}")


def _random_looking(token: str) -> bool:
    """Whether `token` reads like a generated secret, not a word, a slug or a code: letters and digits in it, and both cases (or a
    long hex string), with at least 3 bits of entropy a character."""
    body = token.strip("=")
    if not (any(c.isdigit() for c in body) and any(c.isalpha() for c in body)):
        return False
    if not (_HEX.fullmatch(body) or (any(c.islower() for c in body) and any(c.isupper() for c in body))):
        return False
    counts = {c: body.count(c) for c in set(body)}
    entropy = -sum(n / len(body) * math.log2(n / len(body)) for n in counts.values())
    return entropy >= 3.0


def _near_key_word(text: str, start: int, end: int) -> bool:
    line_start = text.rfind("\n", 0, start) + 1
    line_end = text.find("\n", end)
    before = text[max(line_start, start - _BEFORE):start]
    after = text[end:min(len(text) if line_end == -1 else line_end, end + _AFTER)]
    return bool(_KEY_WORD.search(before) or _KEY_WORD.search(after))


def _generic(text: str, start: int, end: int) -> bool:
    token = text[start:end]
    if token.startswith("/") or (start and text[start - 1] in "./@"):
        return False   # a URL's path or host, a file name, an e-mail address
    if text[max(0, start - 7):start].lower() == "base64,":
        return False   # a data: URI's payload
    return _random_looking(token) and _near_key_word(text, start, end)


def _find(text: str) -> list[Found]:
    taken: list[Found] = []

    def free(start: int, end: int) -> bool:
        return all(end <= item.start or start >= item.end for item in taken)

    for label, pattern in (*_SHAPES, *(("key", pattern) for pattern in _SECRET_PATTERNS)):
        for match in pattern.finditer(text):
            if match.end() > match.start() and free(match.start(), match.end()):
                taken.append(Found(match.start(), match.end(), label, match.group()))
    for match in _CANDIDATE.finditer(text):
        if free(match.start(), match.end()) and _generic(text, match.start(), match.end()):
            taken.append(Found(match.start(), match.end(), "key", match.group()))
    return sorted(taken, key=lambda item: item.start)


def find_pasted_keys(text: str) -> list[Found]:
    """The key-shaped values in `text`, in order and not overlapping (the module docstring)."""
    if not isinstance(text, str) or not text:
        return []
    return _find(text)


def mask_pasted_keys(text: str, replace: Callable[[Found, int], str] | None = None) -> str:
    """`text` with `replace(found, n)` (default: `DROPPED`) in place of each key. A key split by an invisible character (a
    zero-width space inside it) is found in the text without those characters, and that text is the one masked, as
    `redact.scrub_hidden` does; a text with no hidden key keeps every character it had (ZWNJ is mandatory in Persian)."""
    if not isinstance(text, str) or not text:
        return text
    replace = replace or (lambda _found, _n: DROPPED)
    clean = sanitize_untrusted_text(text)
    as_is = _masked(text, replace)
    if clean == text:
        return as_is
    hidden = _masked(clean, replace)
    return as_is if hidden == sanitize_untrusted_text(as_is) else hidden


def _masked(text: str, replace: Callable[[Found, int], str]) -> str:
    parts, at = [], 0
    for n, item in enumerate(find_pasted_keys(text), start=1):
        parts += [text[at:item.start], replace(item, n)]
        at = item.end
    parts.append(text[at:])
    return "".join(parts)
