"""A web page's chunks start with their heading path, and a CSV's chunks hold whole records under their column names.

pilot_client's client lost a whole section ("error -201"): a heading with no text under it gave no chunk that named it. Here the page's
h1-h3 (already parsed for the outline) become the path on each chunk's first line, `title › h1 › h2 › h3`, the way a structured
document's chunks carry `title › section path` (R4). Chunk size and overlap are chunk_document's, unchanged.
"""
from __future__ import annotations

import csv
import io

import pytest

from agentogami.capabilities.knowledge.ingest import (CHUNK_BYTES, _SelectedPageText, chunk_csv, chunk_document, chunk_page)


def parsed(html):
    page = _SelectedPageText()
    page.feed(html)
    page.close()
    return page.lines(), page.heading_lines()


FILLER = "".join(f"<p>Paragraph {n} about paying by card, with enough words in it to fill the chunk budget quickly.</p>"
                 for n in range(30))
HELP = ("<html><head><title>Help</title></head><body><h1>Payments</h1>" + FILLER
        + "<h2>Error codes</h2><h3>Error 201</h3><table><tr><td>Code 201</td><td>The card was declined by the bank.</td></tr></table>"
        + "<h2>Refunds</h2><p>Refunds take five days.</p></body></html>")


def body(chunk):
    return chunk.split("\n\n", 1)[1]


def test_heading_lines_name_the_line_each_heading_starts_and_leave_the_text_unchanged():
    text, marks = parsed("<title>T</title><h1>One</h1><p>a</p><h2>Two</h2><h3>Three</h3><p>b</p><h4>Four</h4><p>c</p>")
    assert text == "T One\na\nTwo\nThree\nb\nFour\nc"      # exactly today's text (the content hash is over it)
    assert marks == [(0, 1, "One"), (2, 2, "Two"), (3, 3, "Three")]   # h1-h3, as the outline takes them


def test_a_heading_inside_a_layout_row_is_still_placed_on_its_line():
    text, marks = parsed("<table><tr><td><h1>About us</h1><p>We sell bread.</p><h2>Hours</h2><p>8-18</p></td></tr></table>")
    assert text == "About us\nWe sell bread.\nHours\n8-18"
    assert marks == [(0, 1, "About us"), (2, 2, "Hours")]


def test_every_chunk_starts_with_its_heading_path_and_a_text_less_heading_is_named_by_the_chunk_under_it():
    text, marks = parsed(HELP)
    chunks = chunk_page("Help", text, marks)
    [code] = [chunk for chunk in chunks if "The card was declined" in chunk]
    assert code.split("\n")[0] == "Help › Payments › Error codes › Error 201"
    assert "Error codes" in body(code), "the heading with no text under it is not dropped"
    refunds = [chunk for chunk in chunks if "Refunds take five days" in chunk]
    assert [chunk.split("\n")[0] for chunk in refunds] == ["Help › Payments › Refunds"], "a sibling heading takes its place"
    payments = [chunk for chunk in chunks if "Paragraph" in body(chunk)]
    assert len(payments) >= 2 and all(chunk.split("\n")[0] == "Help › Payments" for chunk in payments)
    assert [chunk.split("\n")[1] for chunk in chunks] == [f"Chunk {n} of {len(chunks)}" for n in range(1, len(chunks) + 1)]
    for chunk in chunks:
        assert len(body(chunk).encode()) <= CHUNK_BYTES
    kept = {line for chunk in chunks for line in body(chunk).split("\n")}
    assert set(text.split("\n")) <= kept, "no line of the page is lost"
    assert not any("Paragraph" in body(chunk) and "Refunds take" in body(chunk) for chunk in chunks), "no chunk crosses a heading"


def test_a_page_ending_in_a_heading_keeps_that_heading_in_a_chunk():
    text, marks = parsed("<title>T</title><h1>Intro</h1><p>Words.</p><h2>Contact</h2>")
    chunks = chunk_page("T", text, marks)
    assert [chunk.split("\n")[0] for chunk in chunks] == ["T › Intro", "T › Intro › Contact"]
    assert body(chunks[-1]) == "Contact"


def test_text_before_the_first_heading_has_the_title_alone():
    text, marks = parsed("<title>T</title><p>Menu words</p><h2>Plans</h2><p>Basic</p>")
    chunks = chunk_page("T", text, marks)
    assert [chunk.split("\n")[0] for chunk in chunks] == ["T", "T › Plans"]


def test_a_page_without_headings_is_left_to_chunk_document():
    text, marks = parsed("<title>T</title><p>Only a paragraph.</p>")
    assert marks == [] and chunk_page("T", text, marks) is None


def test_the_path_line_is_one_capped_line_and_persian_is_normalised():
    chunks = chunk_page("راهنما", "سرفصل\nمتن زیر آن", [(0, 1, "سرفصل " * 100)])
    assert len(chunks[0].split("\n")[0]) <= 300
    chunks = chunk_page("راهنما", "خطاي ۲۰۱\nمتن زیر آن", [(0, 2, "خطاي ۲۰۱")])     # Arabic yeh, as a page may spell it
    assert chunks[0].split("\n")[0] == "راهنما › خطای ۲۰۱"


QA = [("How do I reset my password?", "Open Settings.\nChoose Security.\nPress Reset and follow the e-mail we send you. " * 10),
      ("Can I pay by card?", "Yes.\nVisa and Mastercard are accepted at the counter and online, for every plan we sell. " * 10),
      ("Where is the shop?", "Tehran.\nValiasr Street, number 12, on the second floor, next to the bank and the pharmacy. " * 10),
      ("When are you open?", "Every day.\nFrom nine in the morning to five in the afternoon, except on public holidays. " * 10),
      ("Do you deliver?", "Yes.\nInside the city in two days; to other cities in five days, with a tracking code. " * 10)]


def squashed(chunk):
    """A chunk's words, white space, commas and quotes aside: a record reads the same written on one line or several."""
    return " ".join(chunk.replace(",", " ").replace('"', " ").split())


def qa_csv():
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(["question", "answer"])
    writer.writerows(QA)
    return out.getvalue()


def test_a_csv_keeps_each_question_with_its_whole_answer_under_its_column_names():
    text = qa_csv()
    old = chunk_document("faq.csv", text)
    assert not all(any(squashed(f"{q} {a}") in squashed(chunk) for chunk in old) for q, a in QA), \
        "the fixture must be one the line chunker cuts inside an answer"
    chunks = chunk_csv("faq.csv", text)
    assert len(chunks) >= 2
    for question, answer in QA:
        assert any(squashed(f"{question} {answer}") in squashed(chunk) for chunk in chunks), question
    for chunk in chunks:
        assert chunk.split("\n")[0] == "faq.csv › question, answer"
        assert len(body(chunk).encode()) <= CHUNK_BYTES


@pytest.mark.parametrize("text", ["only one line", 'a,b\n"c,d', 'a,b\nc,"d', ""])
def test_a_csv_the_reader_cannot_split_into_records_is_left_to_chunk_document(text):
    assert chunk_csv("x.csv", text) is None
