"""Which pages of a PDF need OCR, in which
language Tesseract reads them, and whether its text replaces the page's text layer. Pure, no I/O but the packaged word list.

- **Quality** (`fa_quality`): the share of a text's Persian words (two letters or more) that are in Tesseract's own Persian word list,
  13,892 words unpacked from `tessdata_best/fas.traineddata` (Apache-2.0; `agentogami/data/fas-words.txt`, FA_WORDS_SHA256; re-derived
  in the OCR image by tests/hosts/test_knowledge_ocr_docker.py). A ZWNJ word counts when it, its joined form, or all its parts are
  listed. Correct text scores 0.94 to 0.99; the broken text layer of the owner's Paper_39 0.45 to 0.55. Only Persian words count, so
  an English page is never judged by it.
- **Gate** (`needs_ocr`): a page whose text layer has under SCANNED_CHARS characters (a scan), or whose quality is below GATE_QUALITY
  with at least GATE_MIN_WORDS Persian words.
- **Language** (`ocr_language`): from the text layer's letters, so one Tesseract pass is enough: Latin share at least LATIN_FIRST ->
  `eng+fas`; at least LATIN_MIXED -> `fas+eng`; below -> `fas` (with `fas+eng` Tesseract turns some Persian words into Latin noise,
  "و" -> "9"). A page with no letters to judge by (a scan) is read `fas+eng`.
- **Keep the better text** (`keep_ocr`): OCR's text replaces the layer only when its quality is at least KEEP_MARGIN higher; on a
  scanned page (layer under SCANNED_CHARS characters) whenever it has SCANNED_CHARS characters or more.

The thresholds are NET-NEW, chosen on 10 pages of each of the client's 6 PDFs (REPORT.md section 5, `out/sample-quality.json`) and
listed in docs/REFERENCE-PARAMETERS.md "Knowledge OCR".

Benchmark: OCR gating -> hermes-agent@0a374d167 tools/read_extract.py:_pdf_coverage_note / _ocr_scanned_pdf (a page under 20
characters is "probably scanned"; only a WHOLLY scanned PDF is sent to a hosted OCR, and only when a Firecrawl key is set; a failure
keeps going with a NEEDS OCR warning) -> the 20-character test is the one our converter's coverage note already ports; the "OCR
off unless configured" and "a failure keeps the text and says so" precautions are kept (hosts/knowledge_ocr.py) -> ours is local
(no document leaves the server), per page, and adds the Persian word-list quality, the language choice and the keep rule, which no
reference has (deepagents@4394bcd, opencode@aec0b9a, pi@a13d35a and codex@a956835 run no OCR; checked by search, read only).
"""
from __future__ import annotations

import re
import unicodedata
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

FA_WORDS_SHA256 = "7f077d08ce781ac226d6f4912c2d181a4955f48608af8d0be482b999d40131ab"
_FA_WORDS = Path(__file__).resolve().parents[2] / "data" / "fas-words.txt"

SCANNED_CHARS = 20      # NET-NEW (REPORT.md 5; the converter's own "probably scanned" test, attachment_conversion._pdf_coverage_note)
GATE_QUALITY = 0.85     # NET-NEW (REPORT.md 5): below it, with GATE_MIN_WORDS Persian words, a page is read again from its image
GATE_MIN_WORDS = 30     # NET-NEW (REPORT.md 5)
KEEP_MARGIN = 0.05      # NET-NEW (REPORT.md 5): OCR's quality must beat the layer's by this much (BM p169: 0.85 layer, 0.56 OCR)
LATIN_FIRST = 0.5       # NET-NEW (REPORT.md 5, scripts/choose_lang.py): at least this Latin share -> eng+fas
LATIN_MIXED = 0.1       # NET-NEW (REPORT.md 5, scripts/choose_lang.py): at least this Latin share -> fas+eng, below -> fas
LANGUAGES = ("fas", "fas+eng", "eng+fas")
# NET-NEW (BUILD-2026-11 "OCR of weak PDF pages"): a gated page whose first reading is not kept is read once more in this language,
# the report's own first pass, because a broken layer can hide the page's English (Paper_39 p30: 0 Latin letters in the layer;
# `fas` 0.497, `fas+eng` 0.90). The worker does it (hosts/knowledge_ocr.py); DECISION-NEEDED there.
FALLBACK_LANGUAGE = "fas+eng"

_FA_TOKEN = re.compile("[ء-ۓ\u200c]+")
_MARKS = re.compile("[\u064b-\u0670]")
_LATIN = re.compile("[A-Za-z]")
_ARABIC_SCRIPT = re.compile("[؀-ۿ]")
# Tesseract writes a form feed after the page and bidi marks around runs of the other direction (REPORT.md 3); ZWNJ is kept.
_OCR_NOISE = re.compile("[\f\u200e\u200f\u202a-\u202e\u2066-\u2069\ufeff]")


@lru_cache(maxsize=1)
def fa_words() -> frozenset[str]:
    return frozenset(_FA_WORDS.read_text(encoding="utf-8").split())


def fa_quality(text: str) -> tuple[float, int]:
    """(quality, Persian words): the share of the text's Persian words found in the word list, and how many there were. No words
    gives (0.0, 0). Ported from the evaluation's scripts/metrics.py:fa_quality (ours, 2026-11-08), unchanged but for rounding."""
    words = fa_words()
    text = unicodedata.normalize("NFKC", text.replace("\0", " "))
    text = text.replace("ي", "ی").replace("ى", "ی").replace("ك", "ک").replace("ـ", "")
    text = _MARKS.sub("", text)
    tokens = [token.strip("\u200c") for token in _FA_TOKEN.findall(text)]
    tokens = [token for token in tokens if len(token.replace("\u200c", "")) >= 2]
    found = sum(1 for token in tokens if token in words or token.replace("\u200c", "") in words
                or all(part in words for part in token.split("\u200c") if part))
    return (found / len(tokens) if tokens else 0.0), len(tokens)


def scanned(text: str) -> bool:
    return len(text.strip()) < SCANNED_CHARS


def needs_ocr(text: str) -> bool:
    """The gate for one page's text layer."""
    if scanned(text):
        return True
    quality, count = fa_quality(text)
    return count >= GATE_MIN_WORDS and quality < GATE_QUALITY


def ocr_language(text: str) -> str:
    """Tesseract's language for a page, from its text layer's letters (Latin against Arabic-script)."""
    latin = len(_LATIN.findall(text))
    persian = sum(1 for char in _ARABIC_SCRIPT.findall(text) if char.isalpha())   # letters only: digits are not counted
    if scanned(text) or latin + persian == 0:
        return "fas+eng"
    share = latin / (latin + persian + 1)
    return "eng+fas" if share >= LATIN_FIRST else "fas+eng" if share >= LATIN_MIXED else "fas"


def clean_ocr_text(text: str) -> str:
    """Tesseract's page text as the knowledge text: no form feed, no bidi marks, no trailing spaces, no runs of blank lines."""
    lines = [line.rstrip() for line in _OCR_NOISE.sub("", text.replace("\r\n", "\n").replace("\r", "\n")).split("\n")]
    out, blank = [], 0
    for line in lines:
        blank = blank + 1 if not line else 0
        if blank <= 1:
            out.append(line)
    return "\n".join(out).strip()


def keep_ocr(layer: str, ocr: str) -> bool:
    """True when OCR's text should replace the page's text layer."""
    if scanned(layer):
        return not scanned(ocr)
    before, after = fa_quality(layer)[0], fa_quality(ocr)[0]
    return round(after - before, 6) >= KEEP_MARGIN


class GatedPage(NamedTuple):
    page: int           # 1-based
    lang: str
    quality: float      # the layer's, rounded to 3 places
    words: int


def gate_pages(pages) -> list[GatedPage]:
    """The pages of a document (its text layers, in order) that need OCR, worst first (a scan, then the lowest quality; ties by page)."""
    found = []
    for number, text in enumerate(pages, 1):
        if needs_ocr(text):
            quality, count = fa_quality(text)
            found.append(GatedPage(number, ocr_language(text), round(0.0 if scanned(text) else quality, 3), count))
    return sorted(found, key=lambda gated: (gated.quality, gated.page))
