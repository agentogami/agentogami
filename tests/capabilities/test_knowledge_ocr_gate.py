"""The OCR gate, the language choice and the keep-the-better rule (capabilities/knowledge/ocr_gate.py), at their exact
thresholds (REFERENCE-PARAMETERS "Knowledge OCR"; the OCR evaluation's REPORT.md, section 5). Pure, offline."""
from __future__ import annotations

import hashlib
import re

import pytest

from agentogami.capabilities.knowledge import ocr_gate as gate
from agentogami.capabilities.knowledge.ocr_gate import (FA_WORDS_SHA256, GatedPage, clean_ocr_text, fa_quality, fa_words, gate_pages,
    keep_ocr, needs_ocr, ocr_language)
from agentogami.capabilities.retrieval.render_structure import ocr_notes, page_ranges
from agentogami.capabilities.knowledge.structured_read import ocr_card

WORDS = sorted(word for word in fa_words() if re.fullmatch("[\u0622-\u06cc]{3,6}", word) and fa_quality(word) == (1.0, 1))
GOOD = WORDS[:500]
BAD = list(dict.fromkeys(word for word in ("".join("ثژظغضذص"[(n // 7 ** k) % 7] for k in range(4)) for n in range(2401))
                         if word not in fa_words()))[:300]


def page(good, bad):
    """`good` listed words and `bad` unlisted ones, interleaved, in lines of ten."""
    words = [GOOD[n] for n in range(good)] + [BAD[n % len(BAD)] for n in range(bad)]
    return "\n".join(" ".join(words[start:start + 10]) for start in range(0, len(words), 10))


def test_the_word_list_is_tesseracts_own_and_pinned():
    data = gate._FA_WORDS.read_bytes()
    assert hashlib.sha256(data).hexdigest() == FA_WORDS_SHA256 and len(fa_words()) == 13_892
    assert len(BAD) >= 20 and not set(BAD) & fa_words()


def test_the_quality_counts_persian_words_only_and_reads_zwnj_and_arabic_letters_as_the_report_did():
    assert fa_quality("") == (0.0, 0) and fa_quality("The annual report, 2024.") == (0.0, 0)
    assert fa_quality("کتاب و " + BAD[0]) == (0.5, 2), "a one-letter word does not count"
    assert fa_quality("كتاب")[0] == 1.0, "Arabic kaf reads as the Persian letter"
    assert fa_quality("کِتاب")[0] == 1.0, "vowel marks are dropped"
    assert fa_quality("کتاب\u200cها")[0] == 1.0 and fa_quality("\u200cکتاب\u200c")[0] == 1.0, "a ZWNJ word counts by its parts"
    assert fa_quality("کتاب\0کتاب") == (1.0, 2), "pypdf's U+0000 word space is a space"


@pytest.mark.parametrize("good, bad, gated", [
    (25, 5, True),      # 30 words at 0.833: below 0.85
    (34, 6, False),     # 40 words at exactly 0.85: not below
    (33, 6, True),      # 39 words at 0.846
    (0, 29, False),     # 29 words: fewer than 30, however bad
    (0, 30, True),      # 30 bad words
])
def test_the_gate_thresholds(good, bad, gated):
    assert needs_ocr(page(good, bad)) is gated


def test_a_scanned_page_is_gated_and_twenty_characters_are_not_a_scan():
    assert needs_ocr("") and needs_ocr("   \n  ") and needs_ocr("x" * 19) and needs_ocr("  Page 12 of 40  ")
    assert not needs_ocr("Twenty characters!!!") and len("Twenty characters!!!") == 20


def test_a_pure_english_page_is_never_ocrd_by_mistake_even_with_a_few_broken_persian_words():
    english = " ".join(f"The quarterly figure for item {n} is stated plainly here." for n in range(80))
    assert not needs_ocr(english)
    assert not needs_ocr(english + "\n" + page(0, 29)), "29 broken Persian words on an English page: under 30, skipped"
    assert needs_ocr(english + "\n" + page(0, 30))


def test_a_mixed_page_is_judged_on_its_persian_words():
    english = " ".join("Table 3 shows the export volume by sector" for _ in range(3))
    assert not needs_ocr(english + "\n" + page(60, 0))
    mixed = english + "\n" + page(20, 20)
    assert needs_ocr(mixed) and ocr_language(mixed) == "fas+eng"


def letters(latin, persian):
    return "a" * latin + " " + "ب" * persian


@pytest.mark.parametrize("latin, persian, lang", [
    (50, 49, "eng+fas"),    # 50 / 100: at least half -> English first
    (49, 50, "fas+eng"),    # 49 / 100
    (10, 89, "fas+eng"),    # 10 / 100: at least a tenth -> mixed
    (9, 90, "fas"),         # 9 / 100: Persian alone, no Latin noise
    (0, 400, "fas"),
    (400, 0, "eng+fas"),
])
def test_the_language_is_chosen_from_the_layers_letters(latin, persian, lang):
    assert ocr_language(letters(latin, persian)) == lang


def test_a_page_with_no_letters_to_judge_by_is_read_fas_plus_eng():
    assert ocr_language("") == "fas+eng" and ocr_language("12 3") == "fas+eng"
    assert ocr_language("۱۲۳۴ ۵۶۷۸ ۹۰ ۱۲۳۴ ۵۶۷۸ ۹۰ ۱۲") == "fas+eng", "digits are not letters"


def test_ocr_text_replaces_the_layer_only_when_it_is_at_least_0_05_better():
    layer = page(10, 10)                                         # 0.50
    assert keep_ocr(layer, page(11, 9))                          # 0.55: exactly 0.05 better
    assert not keep_ocr(layer, page(109, 91))                    # 0.545
    assert not keep_ocr(page(85, 15), page(56, 44)), "BM p169: the layer at 0.85 beats OCR at 0.56"
    assert not keep_ocr(layer, layer)


def test_on_a_scanned_page_any_real_ocr_text_is_kept_and_nothing_is_not():
    assert keep_ocr("", "An English scanned page reads like this.")
    assert keep_ocr("  ", page(5, 5))
    assert not keep_ocr("", "  \f") and not keep_ocr("", "short")


def test_the_gate_lists_scans_first_then_the_worst_pages_with_their_language():
    pages = [page(60, 0), page(10, 30), "", page(5, 35), "English text that is long enough to count.", page(10, 30)]
    found = gate_pages(pages)
    assert [g.page for g in found] == [3, 4, 2, 6]
    assert found[0] == GatedPage(3, "fas+eng", 0.0, 0) and found[1].lang == "fas" and found[1].quality == 0.125
    assert gate_pages([page(60, 0), "English text that is long enough to count."]) == []


def test_tesseracts_page_text_loses_its_form_feed_and_bidi_marks_and_keeps_zwnj():
    raw = "\u200fکتاب\u200cها\u200e (2024)  \r\n\r\n\r\n\r\nخط دوم\f"
    assert clean_ocr_text(raw) == "کتاب\u200cها (2024)\n\nخط دوم"


def test_the_card_names_the_ocr_pages_and_the_jobs_state_in_fixed_sentences():
    assert page_ranges([1, 2, 3, 5, 7, 8]) == "1-3, 5, 7-8"
    assert ocr_card("done", [3, 1, 2, "x", 0, True]) == {"state": "done", "pages": [1, 2, 3]}
    assert ocr_card("something", None) == {"state": None, "pages": []}
    assert ocr_notes({"state": "done", "pages": [1, 2, 3, 9]})[0].startswith("OCR used on pages 1-3, 9:")
    assert ocr_notes({"state": "pending", "pages": []})[0].startswith("Improving text:")
    assert "did not work" in ocr_notes({"state": "failed", "pages": []})[0]
    assert ocr_notes({"state": "skipped", "pages": []}) == [] and ocr_notes(None) == []


def test_only_a_pdf_whose_original_is_known_is_gated_at_ingest():
    from agentogami.contracts import BlobRef
    from agentogami.hosts.knowledge import StructureInput, _chunk_and_analyse
    broken = page(0, 60)
    blob = BlobRef(name="a" * 64, sha256="a" * 64, size=10)
    assert [g.page for g in _chunk_and_analyse("p.pdf", broken, StructureInput("pdf", (broken,), blob=blob)).ocr_pages] == [1]
    assert _chunk_and_analyse("p.pdf", broken, StructureInput("pdf", (broken,))).ocr_pages == ()
    assert _chunk_and_analyse("d.docx", broken, StructureInput("docx", (broken,), blob=blob)).ocr_pages == ()
    assert _chunk_and_analyse("n.md", broken, StructureInput("md", (broken,), blob=blob)).ocr_pages == ()
    assert _chunk_and_analyse("c.csv", broken).ocr_pages == ()
