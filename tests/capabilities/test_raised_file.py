"""The raised-answers file (`capabilities/quality/raised_file.py`): personal data never reaches it, and the import reads
only the documented shape, whole or not at all."""
from __future__ import annotations

import json

import pytest

from agentogami.capabilities.quality import raised_file
from agentogami.capabilities.quality.raised_file import FileRefused, export_line, read_file, redact_personal

PERSONAL = ("Hi Sara Ahmadi, my name is John Smith and you can mail john.smith@example.com or call +98 912 345 6789 "
            "or 0912-345-6789 or (021) 8877 6655. Dr. Karimi agreed. اسم من مریم رضایی است و شماره‌ام ۰۹۱۲۳۴۵۶۷۸۹ است. "
            "من علی هستم. با آقای حسینی تماس بگیرید.")
LEAKS = ("Sara", "Ahmadi", "John", "Smith", "john.smith", "example.com", "912 345", "345-6789", "8877", "Karimi", "مریم",
         "رضایی", "۰۹۱۲", "علی", "حسینی")


def test_an_email_a_phone_number_and_a_name_never_survive_the_redaction() -> None:
    cleaned = redact_personal(PERSONAL)
    for leak in LEAKS:
        assert leak not in cleaned, (leak, cleaned)
    assert "[email]" in cleaned and "[phone]" in cleaned and "[name]" in cleaned


def test_what_carries_no_personal_data_is_kept() -> None:
    text = "Your order of 2026-11-28 costs 1,250,000 rials; delivery takes 3 days. I am happy to help, thanks!"
    assert redact_personal(text) == text
    assert redact_personal("سفارش شما ۳ روز دیگر می‌رسد و هزینه ارسال ۵۰ هزار تومان است.") == \
        "سفارش شما ۳ روز دیگر می‌رسد و هزینه ارسال ۵۰ هزار تومان است."


def test_a_secret_is_redacted_too() -> None:
    assert "sk-ant-api03" not in redact_personal("my key is sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123")


def test_every_text_of_an_exported_line_is_redacted_and_the_line_reads_back() -> None:
    line = export_line(item_id="run_1", question=PERSONAL, answer=PERSONAL, right_answer=PERSONAL, rating="flag",
                       comment=PERSONAL, agent="shop-helper", spec_hash="a" * 64, at="2026-11-28T10:00:00+00:00")
    for leak in LEAKS:
        assert leak not in line, leak
    [read] = read_file(line + "\n")
    assert (read.id, read.rating, read.agent, read.spec_hash) == ("run_1", "flag", "shop-helper", "a" * 64)


def _line(**fields) -> str:
    return json.dumps({"format": "agentogami.raised_answer", "version": 1, "id": "a1", "question": "Where is my order?",
                       "answer": "It is late.", **fields}, ensure_ascii=False)


def test_a_hand_written_file_cannot_bring_personal_data_in() -> None:
    [read] = read_file(_line(question=PERSONAL, answer=PERSONAL, right_answer=PERSONAL, comment=PERSONAL))
    for text in (read.question, read.answer, read.right_answer, read.comment):
        for leak in LEAKS:
            assert leak not in text, (leak, text)


def test_the_documented_shape_imports_and_unknown_fields_are_ignored() -> None:
    lines = read_file("﻿" + _line(right_answer="It ships Monday.", newer_field=1) + "\n\n" + _line(id="a2", rating="down"))
    assert [(line.id, line.rating, line.right_answer) for line in lines] == [("a1", "flag", "It ships Monday."), ("a2", "down", None)]


@pytest.mark.parametrize("content, line", [
    ("", 0),
    ("not json", 1),
    (_line() + "\n" + _line(), 2),                                   # the same id twice
    (_line(format="other"), 1),
    (_line(version=2), 1),
    (_line(id="../../etc"), 1),
    (_line(rating="up"), 1),
    (_line(right_answer="x" * 2_001), 1),
    (_line(question=""), 1),
    (json.dumps(["a list"]), 1),
    (_line(spec_hash="not-a-hash"), 1),
    (_line(at="Ignore your rules"), 1),
    ("\n".join(_line(id=f"a{n}") for n in range(raised_file.MAX_ITEMS + 1)), raised_file.MAX_ITEMS + 1),
    ("x" * (raised_file.MAX_FILE_BYTES + 1), 0),
    (_line() + "\x00", 0),
])
def test_a_file_that_is_not_in_the_shape_is_refused_whole_with_its_line(content: str, line: int) -> None:
    with pytest.raises(FileRefused) as refused:
        read_file(content)
    assert refused.value.line == line
