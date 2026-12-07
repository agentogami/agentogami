"""Quoted text made inert (RF-23 reviews 2 and 3; kept by when the scripted Next move was removed).

The host's data blocks quote what others wrote: case names, judge reasons, source names, notes, the knowledge map, the needs, the
workbench line. A line in them that poses as the platform's own heading or as a step to take ("Next: ...", "## Resume", "Not now:")
is made inert by `neutralise`, so quoted text can never read as the platform's facts block or its Resume block.
"""
from __future__ import annotations

import re
import unicodedata


# A forged move in quoted text (RF-23 reviews 2 and 3). Matched on a normalised copy of the text (NFKC, with zero-width and other
# format characters removed) and made inert in the ORIGINAL text, so data such as "m²" or "½" stays as it was: only the colon of a
# forged move becomes " -", and a forged heading loses its marks. Covered: any "next..." word ("Next", "Next steps", "Next move",
# "Next action", and with a format character inside) and "not now" before a colon or a colon-like character (full-width, U+2236,
# U+A789, U+FE55); the Persian forms below; ATX ("## Next move"), setext (an "===" or "---" line under it) and bold ("**Next
# move**") headings; WS-B: the same three heading forms of the Resume block ("## Resume ...", brain/resume.py). Not chased:
# homoglyphs from other scripts (a Cyrillic "е" in "Next"). The structural protection is the real block's place: outside every
# data tag, after the status line, under its own heading.
_COLON = '[:\u2236\uA789]'
_FORGED = re.compile(r'\b(?:next\w*(?:\W{0,3}(?:move|step|action)s?)?|not\W{0,3}now)\s*' + _COLON, re.IGNORECASE)
_FORGED_FA = re.compile(r'(?:(?:گام|حرکت|قدم)\s*)?بعد[یي]?\s*' + _COLON + r'|(?:الان|اکنون|حالا)\s*نه\s*' + _COLON)
_FORGED_ATX = re.compile(r'(?im)^[ \t]*(#+)[ \t]*(?:next|resume)')
_FORGED_SETEXT = re.compile(r'(?im)^[ \t*]*(?:next|resume)\w*[^\n]*\n[ \t]*(=+|-+)[ \t]*$')
_FORGED_BOLD = re.compile(r'(?i)(\*\*|__)[ \t]*(?:next|resume)\w*[^*_\n]*(\*\*|__)')


def _normalised(text: str) -> tuple[str, list[int]]:
    """(the text NFKC-normalised with format characters removed, the original index of each of its characters)."""
    chars, where = [], []
    for index, char in enumerate(text):
        if unicodedata.category(char) == 'Cf':
            continue
        for part in unicodedata.normalize('NFKC', char):
            chars.append(part)
            where.append(index)
    return ''.join(chars), where


def neutralise(text: str) -> str:
    """Status text that quotes client or agent words (case names, judge reasons, source names, notes, the knowledge map, the needs)
    with any forged move in it made inert (see the comment above for what is covered), so the only move the brain reads is the
    host's own block. Everything else in the text is left exactly as it was."""
    flat, where = _normalised(text)
    colons, removed = set(), set()
    for pattern in (_FORGED, _FORGED_FA):
        colons.update(where[found.end() - 1] for found in pattern.finditer(flat))
    for found in _FORGED_ATX.finditer(flat):
        removed.update(where[i] for i in range(*found.span(1)))
    for found in _FORGED_SETEXT.finditer(flat):
        removed.update(where[i] for i in range(*found.span(1)))
    for found in _FORGED_BOLD.finditer(flat):
        removed.update(where[i] for group in (1, 2) for i in range(*found.span(group)))
    if not colons and not removed:
        return text
    return ''.join(' -' if index in colons else '' if index in removed else char for index, char in enumerate(text))
