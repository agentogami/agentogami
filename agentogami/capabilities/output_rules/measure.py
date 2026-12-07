"""Measure an answer's format by code: sections by their label, items by a closed set of markers, words and characters.

uc21 (content repurposing): the self-test's judge passed word and character criteria by estimating ("roughly 200 characters") while
every answer carried an extra closing line; a judge model does not count. A limit the client states in numbers is measured here and
the result is a fact, never the judge's.

Definitions (the scoping plan of 2026-11-21, step 1):
- Section: starts at a line of at most MAX_LABEL_CHARS characters that, after stripping `#`, `*`, `_`, `>`, numbering (`1.`, `1)`,
  `1/`) and a trailing `:`, begins with the label (case folded, ending at a word boundary); it holds the lines after that heading up
  to the next declared label's heading or the end of the answer.
- Items: split by one of a closed set of markers at the start of a line: `slash` (1/), `dot` (1.), `paren` (1)), `bullet` (-, *,
  •), or `line` (each non-empty line). An item runs from its marker to the next one; text before the first marker is no item.
- Word: a whitespace-separated token holding a letter or a digit. ZWNJ (U+200C) is not whitespace, so a Persian half-space word
  counts once. A scope with a letter of a script written without spaces (Chinese, Japanese, Thai, Lao, Khmer, Myanmar) cannot be
  counted in words: the result is `cannot_count`, never a fail.
- Character: an NFC code point.
Literal text only (`contains`, `not_contains`, `last_line_starts`): no pattern from a model is ever compiled.
Benchmark: the uc21 kit's own matcher (docs/use-cases/kits/measure.py: parts by heading line, posts by `1/`), with the definitions
above made exact (a Unicode word, NFC characters, no-space scripts never failed).
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Literal, Mapping, Sequence

# NET-NEW (docs/REFERENCE-PARAMETERS.md "Self-test text checks"): a heading line is short; a paragraph that happens to start with
# the label's words is not one. A literal is a phrase, not a document.
MAX_LABEL_CHARS = 80
MAX_LITERAL_CHARS = 256
SPLITS = ('slash', 'dot', 'paren', 'bullet', 'line')
CHECKS = ('words', 'chars_max', 'items', 'last_line_starts', 'absent', 'contains', 'not_contains')

_MARKERS = {'slash': re.compile(r'^\s*\d+/\d*(?=\s|$)'), 'dot': re.compile(r'^\s*\d+\.(?=\s|$)'),
            'paren': re.compile(r'^\s*\d+\)(?=\s|$)'), 'bullet': re.compile(r'^\s*[-*•](?=\s|$)')}
_HEADING_LEAD = re.compile(r'^[\s#*_>]*(?:\(?\d+[./)]\d*\s*)?[\s#*_>]*')
_HEADING_TAIL = re.compile(r'[\s*_:]*$')
# Scripts written without spaces between words (Unicode blocks): Thai, Lao, Myanmar, Khmer, Hiragana, Katakana, the CJK ideographs.
_NO_SPACE = ((0x0E00, 0x0EFF), (0x1000, 0x109F), (0x1780, 0x17FF), (0x3040, 0x30FF), (0x31F0, 0x31FF), (0x3400, 0x4DBF),
             (0x4E00, 0x9FFF), (0xF900, 0xFAFF), (0xFF66, 0xFF9F), (0x20000, 0x2FA1F))


@dataclass(frozen=True)
class Outcome:
    """One check's measured result and the reason that says what was counted."""
    result: Literal['passed', 'failed', 'cannot_count']
    reason: str


def _nfc(text: str) -> str:
    return unicodedata.normalize('NFC', text)


def heading_text(line: str) -> str:
    """A line as a heading reads: the markdown marks, numbering and a trailing colon stripped."""
    return _HEADING_TAIL.sub('', _HEADING_LEAD.sub('', line))


def _heads(line: str, label: str) -> bool:
    if len(line.strip()) > MAX_LABEL_CHARS:
        return False
    head, want = heading_text(line).casefold(), label.strip().casefold()
    return bool(want) and head.startswith(want) and (len(head) == len(want) or not head[len(want)].isalnum())


def section(answer: str, label: str, labels: Sequence[str]) -> str | None:
    """The text of the section `label` (the lines after its first heading line, up to the next heading of another of `labels`, or
    the end), stripped; None when no line heads it."""
    lines = _nfc(answer).splitlines()
    starts = {}
    for name in dict.fromkeys((*labels, label)):
        found = next((index for index, line in enumerate(lines) if _heads(line, name)), None)
        if found is not None:
            starts[name] = found
    if label not in starts:
        return None
    begin = starts[label]
    end = min((index for name, index in starts.items() if index > begin), default=len(lines))
    return '\n'.join(lines[begin + 1:end]).strip()


def split_items(text: str, split: str) -> list[str]:
    """The items of `text` by the marker `split` (SPLITS), each stripped."""
    lines = _nfc(text).splitlines()
    if split == 'line':
        return [line.strip() for line in lines if line.strip()]
    marker = _MARKERS[split]
    items, current = [], None
    for line in lines:
        if marker.match(line):
            if current is not None:
                items.append('\n'.join(current).strip())
            current = [line]
        elif current is not None:
            current.append(line)
    if current is not None:
        items.append('\n'.join(current).strip())
    return items


def _no_space_script(text: str) -> bool:
    return any(low <= ord(char) <= high for char in text for low, high in _NO_SPACE)


def count_words(text: str) -> int | None:
    """Whitespace-separated tokens that hold a letter or a digit; None for a script written without spaces."""
    if _no_space_script(text):
        return None
    return sum(any(char.isalnum() for char in token) for token in _nfc(text).split())


def count_chars(text: str) -> int:
    return len(_nfc(text))


def last_line(text: str) -> str:
    """The last non-empty line, stripped of whitespace and markdown emphasis at its ends."""
    found = [line for line in _nfc(text).splitlines() if line.strip()]
    return found[-1].strip().strip('*_').strip() if found else ''


def _clip(text: str, size: int = 60) -> str:
    return text if len(text) <= size else text[:size].rstrip() + '...'


def _limit(low, high) -> str:
    if low is not None and high is not None:
        return f'{low}-{high}' if low != high else str(low)
    return str(high) if high is not None else f'at least {low}'


def _outside(value: int, low, high) -> bool:
    return (low is not None and value < low) or (high is not None and value > high)


def _check(answer: str, check: Mapping, labels: Sequence[str]) -> Outcome:
    kind, label, split = check.get('check'), check.get('section'), check.get('split')
    low, high, text = check.get('min'), check.get('max'), check.get('text')
    scope = label or 'the answer'
    body = _nfc(answer).strip() if label is None else section(answer, label, labels)
    if kind == 'absent':
        return Outcome('passed', f'{scope}: not there') if body is None else Outcome('failed', f'{scope}: is there, and must not be')
    if body is None:
        return Outcome('failed', f'{scope}: not found')
    if kind == 'items':
        count = len(split_items(body, split))
        return Outcome('failed' if _outside(count, low, high) else 'passed', f'{scope}: {count} items, limit {_limit(low, high)}')
    if kind in ('words', 'chars_max'):
        parts = split_items(body, split) if split else [body]
        unit = 'words' if kind == 'words' else 'characters'
        if kind == 'chars_max':
            low = None
        counts = [count_words(part) if kind == 'words' else count_chars(part) for part in parts]
        if any(count is None for count in counts):
            return Outcome('cannot_count', f'{scope}: words cannot be counted in a script written without spaces')
        misses = [(place, count) for place, count in enumerate(counts, 1) if _outside(count, low, high)]
        if not misses:
            shown = counts[0] if len(counts) == 1 else f'{min(counts, default=0)} to {max(counts, default=0)}'
            return Outcome('passed', f'{scope}: {shown} {unit}, limit {_limit(low, high)}')
        place, count = misses[0]
        more = f' (and {len(misses) - 1} more)' if len(misses) > 1 else ''
        where = f'{scope}: item {place} has {count}' if split else f'{scope}: {count}'
        return Outcome('failed', f'{where} {unit}, limit {_limit(low, high)}{more}')
    literal = _nfc(text or '')
    if kind == 'last_line_starts':
        line = last_line(body)
        return (Outcome('passed', f"{scope}: last line starts '{_clip(literal)}'") if line.startswith(literal)
                else Outcome('failed', f"{scope}: last line is '{_clip(line)}', must start '{_clip(literal)}'"))
    found = literal.casefold() in body.casefold()
    if kind == 'contains':
        return Outcome('passed' if found else 'failed', f"{scope}: {'contains' if found else 'does not contain'} '{_clip(literal)}'")
    if kind == 'not_contains':
        return Outcome('failed' if found else 'passed', f"{scope}: {'contains' if found else 'does not contain'} '{_clip(literal)}'")
    raise ValueError('unknown text check')


def measure(answer: str, checks: Sequence[Mapping]) -> list[Outcome]:
    """Each check's outcome, in order. The declared labels (every `section` a check names) bound one another's sections."""
    labels = tuple(dict.fromkeys(check.get('section') for check in checks if check.get('section')))
    return [_check(answer, check, labels) for check in checks]
