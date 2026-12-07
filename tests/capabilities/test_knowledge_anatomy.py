"""R3 (STUDY-2026-11 4.2-4.4, 9, 12; agentic-rag spec AR.4): document anatomy, offline and pure.

The tests state the contract of `agentogami/capabilities/knowledge/anatomy.py`: where a document's structure comes from, in which
order, what is removed from its text (only running lines and an accepted contents page's leader lines, every one recorded), that
a section is a span of the cleaned text, and that hostile text is bounded and never raises. Fixtures are synthetic: the owner's
documents are never committed.
"""
from __future__ import annotations

import json
import re
import time
import unicodedata

import pytest

from agentogami.capabilities.knowledge import anatomy as mod
from agentogami.capabilities.knowledge.anatomy import (
    MAX_ANATOMY_BYTES, analyse_document, document_anatomy, fold_line)

TIME_LIMIT = 12.0   # seconds a hostile input may take on a slow machine (the module's own budgets give a few seconds)

PROSE_FA = [
    "این بخش به بررسی روندهای کلی فناوری در سال های اخیر می پردازد.",
    "نتایج نشان می دهد که سرمایه گذاری در پژوهش رشد قابل توجهی داشته است.",
    "برای ارزیابی دقیق باید داده های بیشتری گردآوری و تحلیل شود.",
    "کشورهای پیشرو سیاست های خود را بر پایه همین شاخص ها تنظیم کرده اند.",
    "در ادامه نمونه های موردی از چند کشور مقایسه می شود.",
    "همچنین محدودیت های اجرایی و مالی طرح مورد بحث قرار می گیرد.",
]
PROSE_EN = [
    "The committee reviewed the proposal and found the evidence adequate for a limited trial.",
    "Several participants reported that the process was slower than they had expected.",
    "Costs were shared between the two departments over the full period of the study.",
    "A follow-up survey is planned for the next quarter to confirm these first impressions.",
]


def prose(n, seed=0, pool=PROSE_FA):
    """`n` sentences, each unique to (seed, k) so that prose never looks like a running header; they end with a full stop."""
    tag = "نمونه" if pool is PROSE_FA else "case"
    return [f"{pool[(seed + k) % len(pool)][:-1]} ({tag} {seed}-{k})." for k in range(n)]


def structured(a):
    """The sections that come from the document's own structure (not the opening, not a window)."""
    return [s for s in a["sections"] if s["kind"] not in ("front", "window")]


def run(pages, kind="pdf", **kw):
    result = analyse_document(pages, kind=kind, **kw)
    return result.anatomy, result.text


def starts_with_line(text, section, line):
    return text[section["start"]:section["start"] + len(line)] == line


def check_cover(a, text):
    """Sections are a contiguous, ordered, non-overlapping cover of the cleaned text."""
    assert a["chars"] == len(text)
    sections = a["sections"]
    if not text:
        return
    assert sections, "a document with text has at least one section"
    assert sections[0]["start"] == 0
    for first, second in zip(sections, sections[1:]):
        assert first["end"] == second["start"]
    assert sections[-1]["end"] == len(text)
    assert "".join(text[s["start"]:s["end"]] for s in sections) == text
    for s in sections:
        assert s["start"] < s["end"]
        assert 1 <= s["page_from"] <= s["page_to"] <= max(1, a["pages"])
    assert len({s["id"] for s in sections}) == len(sections)


def non_empty(text):
    return [line for line in text.split("\n") if line.strip()]


def check_only_recorded_lines_removed(pages, a, text, *, leaders_ok=False):
    """The cleaned text is the joined pages minus exactly the recorded running lines (and an accepted contents page's leaders)."""
    joined = non_empty("\n".join(pages))
    kept = non_empty(text)
    recorded = set(a["removed_lines"])
    j, missing = 0, []
    for line in joined:
        if j < len(kept) and line == kept[j]:
            j += 1
        else:
            missing.append(line)
    assert j == len(kept), "the cleaned text must be a subsequence of the joined pages"
    for line in missing:
        if fold_line(line) in recorded:
            continue
        assert leaders_ok and "..." in line, f"removed but not recorded: {line!r}"
    assert len(missing) >= len([m for m in missing if fold_line(m) in recorded])


def strings_of(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield from strings_of(k)
            yield from strings_of(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from strings_of(v)


# -- fixtures --------------------------------------------------------------------------------------------------------------

HEADS = [  # (printed page, heading line exactly as the body has it, expected level)
    (1, "مقدمه", 1),
    (2, "1-1- تعریف فناوری های نوظهور", 2),
    (3, "1-2- مرور ادبیات پژوهش", 2),
    (4, "1-3- ابعاد و ویژگی های فناوری", 2),
    (5, "1-4- جمع بندی بخش نخست", 2),
    (6, "2-1- چارچوب نظری پژوهش", 2),
    (7, "2-2- روش گردآوری داده ها", 2),
    (8, "2-3- تحلیل یافته ها", 2),
    (9, "2-4- بحث درباره نتایج", 2),
    (10, "جمع بندی", 1),
]
TABLE = (4, "جدول 1-1: مقایسه فناوری های کلیدی")
FIGURE = (8, "شکل 2-1: مدل مفهومی پژوهش")


def leader(title, printed, dash=False):
    return f"{title} {'.' * 70} {printed}{' -' if dash else ''}"


def persian_report(*, gap_page=False):
    """Cover, a two-page contents (a prose line between its entries; a gap page when asked), then a body."""
    entries = [leader(t, p, dash=(k % 2 == 1)) for k, (p, t, _) in enumerate(HEADS)]
    entries.insert(3, leader(TABLE[1], TABLE[0]))
    entries.insert(7, leader(FIGURE[1], FIGURE[0], dash=True))
    note = "این فهرست بر اساس آخرین ویرایش گزارش تهیه شده است."
    first = ["فهرست مطالب"] + entries[:4] + [note] + entries[4:6]
    second = entries[6:]
    toc = [first, [note + " صفحه میانی"], second] if gap_page else [first, second]
    offset = len(toc) + 1
    body = []
    for printed in range(1, 12):
        lines = []
        for p, title, _ in HEADS:
            if p == printed:
                lines.append(title)
        if printed == TABLE[0]:
            lines += [TABLE[1]]
        if printed == FIGURE[0]:
            lines += [FIGURE[1]]
        body.append("\n".join(lines + prose(5, seed=printed)))
    cover = "\n".join(["گزارش فناوری های نوظهور", "واحد پژوهش"])
    pages = [cover] + ["\n".join(p) for p in toc] + body
    return pages, offset, note


# -- evidence order: the printed contents page ---------------------------------------------------------------------------------

def test_a_persian_contents_page_gives_offset_sections_tables_and_figures():
    pages, offset, note = persian_report()
    a, text = run(pages)
    assert a["method"] == "toc"
    assert a["toc_pages"] == [2, 3]
    assert a["toc_offset"] == offset
    named = structured(a)
    assert [s["title"] for s in named] == [h for _, h, _ in HEADS]
    for section, (printed, line, level) in zip(named, HEADS):
        assert starts_with_line(text, section, line), line
        assert section["page_from"] == printed + offset
        assert section["level"] == level
    assert [s["number"] for s in named] == ["", "1-1", "1-2", "1-3", "1-4", "2-1", "2-2", "2-3", "2-4", ""]
    assert a["sections"][0]["kind"] == "front"        # the cover and the contents page open the text
    table = a["tables"][0]
    assert (table["label"], table["page"]) == ("جدول 1-1", TABLE[0] + offset)
    assert table["section"] == named[3]["id"]
    figure = a["figures"][0]
    assert (figure["label"], figure["page"]) == ("شکل 2-1", FIGURE[0] + offset)
    check_cover(a, text)


def test_leader_lines_are_removed_and_a_prose_line_inside_the_contents_stays():
    pages, _, note = persian_report()
    a, text = run(pages)
    assert "......" not in text
    assert text.count(note) == 1
    assert a["toc_removed"] == 12
    check_only_recorded_lines_removed(pages, a, text, leaders_ok=True)


def test_a_prose_only_gap_page_inside_the_contents_run_keeps_its_text():
    pages, offset, note = persian_report(gap_page=True)
    a, text = run(pages)
    assert a["method"] == "toc" and a["toc_pages"] == [2, 4] and a["toc_offset"] == offset
    assert pages[2] in text                           # the whole gap page survives, byte for byte
    assert "......" not in text
    check_cover(a, text)


def price_list():
    """A numeric table with dot leaders that looks like a contents page and is not one."""
    pages = []
    for p in range(3):
        pages.append("\n".join(leader(f"Widget model {chr(65 + p)}{k} wholesale", 6 * p + k + 1) for k in range(6)))
    pages += ["\n".join(prose(6, seed=p, pool=PROSE_EN)) for p in range(5)]
    pages[5] += "\nWidget model A0 wholesale"
    pages[6] += "\nWidget model A1 wholesale"      # two of 18 entries are found, at one offset: below the 30% the study sets
    return pages


def test_a_rejected_contents_page_keeps_every_line():
    pages = price_list()
    a, text = run(pages)
    assert a["method"] != "toc"
    assert a["toc_pages"] == [] and a["toc_removed"] == 0
    assert text == "\n".join(pages)
    assert a["removed_lines"] == []
    check_cover(a, text)


# -- evidence order: bookmarks, declared headings ---------------------------------------------------------------------------

def english_pdf():
    return [
        "\n".join(["Annual Review", "Introduction"] + prose(4, 0, PROSE_EN)),
        "\n".join(["2. Methods"] + prose(4, 1, PROSE_EN)),
        "\n".join(["2.1 Data collection"] + prose(4, 2, PROSE_EN)),
        "\n".join(["Results"] + prose(4, 3, PROSE_EN)),
        "\n".join(prose(5, 0, PROSE_EN)),
        "\n".join(["References"] + prose(4, 1, PROSE_EN)),
    ]


BOOKMARKS = [("Introduction", 1, 1), ("2 methods", 1, 2), ("2.1 Data Collection", 2, 3), ("Results", 1, 4),
             ("Ghost chapter", 1, 5), ("References", 1, 6)]


def test_bookmarks_win_and_one_whose_title_is_not_on_its_page_starts_at_the_page():
    pages = english_pdf()
    a, text = run(pages, bookmarks=BOOKMARKS)
    assert a["method"] == "bookmarks"
    named = structured(a)
    assert [s["title"] for s in named] == [t for t, _, _ in BOOKMARKS]
    assert [s["level"] for s in named] == [1, 1, 2, 1, 1, 1]
    by_title = {s["title"]: s for s in named}
    assert starts_with_line(text, by_title["Introduction"], "Introduction")     # matched to its line, after the cover line
    assert starts_with_line(text, by_title["2 methods"], "2. Methods")          # folded the same way as lines
    assert by_title["Ghost chapter"]["start"] == a["page_starts"][4]
    assert by_title["Ghost chapter"]["page_from"] == 5
    assert a["sections"][0]["kind"] == "front" and text.startswith("Annual Review")
    check_cover(a, text)


def test_bookmarks_beat_the_printed_contents_and_headings_in_the_text():
    pages, _, _ = persian_report()
    a, _ = run(pages, bookmarks=[("مقدمه", 1, 5)])
    assert a["method"] == "bookmarks"


def test_a_bookmark_outside_the_document_or_out_of_order_is_clamped_or_dropped_never_an_error():
    pages = english_pdf()
    a, text = run(pages, bookmarks=[("Late", 1, 99), ("Early", 1, 1), ("Junk", "x", None), 5, ()])
    assert a["method"] in {"bookmarks", "patterns", "none"}
    check_cover(a, text)


def test_markdown_headings_skip_fenced_code_and_set_levels():
    md = "\n".join(["# Title", "intro line", "## Section A", "text", "```python", "# a comment, not a heading", "```",
                    "### Sub", "more text", "## Section B", "end"])
    a, text = run([md], kind="md")
    assert a["method"] == "headings"
    assert [(s["title"], s["level"]) for s in a["sections"]] == [("Title", 1), ("Section A", 2), ("Sub", 3), ("Section B", 2)]
    assert [s["path"] for s in a["sections"]][2] == "Title › Section A › Sub"
    assert starts_with_line(text, a["sections"][1], "## Section A")
    check_cover(a, text)


def test_unstyled_docx_and_plain_text_fall_back_to_patterns():
    body = "\n".join(["Executive summary", *prose(3, 0, PROSE_EN), "1. Background", *prose(3, 1, PROSE_EN),
                      "2. Scope", *prose(3, 2, PROSE_EN), "3. Findings", *prose(3, 3, PROSE_EN), "References", "x"])
    for kind in ("docx", "txt"):
        a, text = run([body], kind=kind)
        assert a["method"] == "patterns", kind
        assert [s["title"] for s in structured(a)] == [
            "Executive summary", "1. Background", "2. Scope", "3. Findings", "References"]
        check_cover(a, text)


def test_docx_heading_styles_are_located_in_order_and_a_missing_one_is_dropped():
    body = "\n".join(["Overview", *prose(3, 0, PROSE_EN), "Details", *prose(3, 1, PROSE_EN)])
    a, text = run([body], kind="docx", headings=[(1, "Overview"), (2, "Details"), (1, "Not in the text")])
    assert a["method"] == "headings"
    assert [(s["title"], s["level"]) for s in a["sections"]] == [("Overview", 1), ("Details", 2)]
    check_cover(a, text)


# -- patterns ------------------------------------------------------------------------------------------------------------------

def numbered_paper():
    rows = [f"{n} {name}" for n, name in enumerate(
        ["احمد کریمی", "رضا احمدی", "مریم صادقی", "علی رضایی", "سارا محمدی", "نیما فرهادی", "پریسا نوری", "امیر سلطانی"], 1)]
    return [
        "\n".join(["عنوان مقاله پژوهشی در حوزه فناوری", "چکیده", *prose(3, 0)]),
        "\n".join(["1 . مقدمه", *prose(3, 1), "2. پیشینه پژوهش", *prose(3, 2)]),
        "\n".join(["فهرست شرکت کنندگان در طرح", *rows, *prose(2, 3)]),
        "\n".join(["3. روش گردآوری داده ها", *prose(3, 4), "4. یافته های پژوهش", *prose(3, 5)]),
        "\n".join(["منابع", *prose(2, 0)]),
    ], rows


def test_a_numbered_persian_paper_gets_its_headings_and_a_table_of_numbered_rows_gets_none():
    pages, rows = numbered_paper()
    a, text = run(pages)
    assert a["method"] == "patterns"
    titles = [s["title"] for s in a["sections"]]
    assert [s["number"] for s in a["sections"] if s["number"]] == ["1", "2", "3", "4"]
    assert any(t.endswith("مقدمه") for t in titles) and any(t.endswith("پیشینه پژوهش") for t in titles)
    assert "چکیده" in titles and "منابع" in titles
    for row in rows:
        assert not any(row.split(" ", 1)[1] in t for t in titles), row
    check_cover(a, text)


def test_a_numbered_row_with_its_own_numbers_is_never_a_heading_and_a_short_run_is_not_a_run():
    pages = ["\n".join(["Data sheet", "1 Alpha 120 340", "2 Beta 220 410", *prose(2, 0, PROSE_EN)]),
             "\n".join(["7 Gamma ray notes", *prose(2, 1, PROSE_EN)]),
             "\n".join(["1 Scope of the work", *prose(2, 2, PROSE_EN), "2 Terms of delivery", *prose(2, 3, PROSE_EN)])]
    a, _ = run(pages)
    assert structured(a) == []


def test_doi_like_lines_are_not_headings():
    lines = ["10.1007/s11192-020-03456-1", "doi: 10.1016/j.techfore.2019.119", "10.1016/j.ijinfomgt.2019 Review of costs",
             "2021/5 Annual numbers", "https://doi.org/10.1000/xyz123", "3.14 percent of respondents agreed"]
    pages = ["\n".join(["References", *lines, *prose(2, 0, PROSE_EN)])]
    a, _ = run(pages * 1, kind="txt")
    titles = [s["title"] for s in a["sections"]]
    assert titles == ["References"] and a["method"] == "patterns"


def test_sentences_and_prose_that_start_like_headings_are_not_headings():
    lines = ["Section 3 of the contract states that the supplier must give notice in writing.",
             "1.5 percent of the budget is spent on tools", "Chapter 4 describes the method used.", "Introduction to the problem."]
    a, _ = run(["\n".join([*lines, *prose(2, 0, PROSE_EN)])], kind="txt")
    assert structured(a) == []


def test_chapter_words_in_both_languages_are_strong_headings():
    pages = ["\n".join(["فصل اول", *prose(2, 0), "بخش دوم: روش", *prose(2, 1), "Chapter 3", *prose(2, 0, PROSE_EN), "Part II",
                        *prose(2, 1, PROSE_EN), "Abstract", "x"])]
    a, _ = run(pages, kind="txt")
    assert [s["title"] for s in a["sections"]] == ["فصل اول", "بخش دوم: روش", "Chapter 3", "Part II", "Abstract"]


def test_a_cluster_of_heading_like_lines_on_one_page_is_a_list_not_headings():
    lines = [f"2.{k} Item name {chr(97 + k)}" for k in range(1, 9)]
    a, _ = run(["\n".join([*lines, *prose(2, 0, PROSE_EN)])], kind="txt")
    assert structured(a) == []


# -- page windows ------------------------------------------------------------------------------------------------------------

def long_pdf(pages=400):
    out = []
    for i in range(pages):
        lines = [f"Lorem {(i * 7919) % 1000} ipsum dolor sit amet consectetur", *prose(6, i, PROSE_EN)]
        if i == 0:
            lines.insert(0, "Introduction")
        if i == pages - 2:
            lines.insert(0, "References")
        out.append("\n".join(lines))
    return out


def test_a_400_page_document_with_two_headings_is_split_into_eight_page_windows():
    pages = long_pdf(400)
    a, text = run(pages)
    assert a["method"] == "patterns"
    assert a["pages"] == 400
    assert all(s["page_to"] - s["page_from"] + 1 <= 8 for s in a["sections"])
    assert len(a["sections"]) >= 50
    assert a["sections"][0]["title"].startswith("Introduction")
    assert any(s["title"].startswith("References") for s in a["sections"])
    check_cover(a, text)


def test_a_document_without_structure_becomes_page_windows_and_a_small_one_a_single_section():
    pages = ["\n".join(prose(8, p, PROSE_EN)) for p in range(20)]
    a, text = run(pages)
    assert a["method"] == "none"
    assert [(s["page_from"], s["page_to"]) for s in a["sections"]] == [(1, 8), (9, 16), (17, 20)]
    assert {s["kind"] for s in a["sections"]} == {"window"}
    check_cover(a, text)
    small, small_text = run(["\n".join(prose(5, 0, PROSE_EN))], kind="txt")
    assert small["method"] == "none" and len(small["sections"]) == 1 and small["sections"][0]["kind"] == "window"
    check_cover(small, small_text)


def test_a_huge_one_page_section_is_split_by_size_at_line_starts():
    text = "\n".join(f"line number {k} of a very long plain text document" for k in range(6000))
    a, out = run([text], kind="txt")
    assert len(a["sections"]) >= 2
    assert all(s["end"] - s["start"] <= mod.MAX_SECTION_CHARS + 200 for s in a["sections"])
    assert all(out[s["start"] - 1] == "\n" for s in a["sections"][1:])
    check_cover(a, out)


# -- running lines -----------------------------------------------------------------------------------------------------------

def report_with_headers(n=10):
    pages = []
    for i in range(n):
        pages.append("\n".join([
            "Confidential Annual Report 2024", f"Quarterly Review Section {i + 5}", "", *prose(1, i, PROSE_EN),
            f"Invoice line item {i + 1} of the order",         # the number tracks the page, but it is body text
            "Total price: 120", "Warranty period: 24 months", *prose(2, i + 50, PROSE_EN),
            "Prepared for the board of directors", f"ص {i + 1}", "Footer for review purposes only"]))
    return pages


def test_running_headers_go_and_data_lines_repeated_in_the_body_stay():
    pages = report_with_headers()
    a, text = run(pages)
    assert "Confidential Annual Report 2024" not in text
    assert "Quarterly Review Section" not in text
    assert text.count("Total price: 120") == 10
    assert text.count("Warranty period: 24 months") == 10
    assert text.count("Invoice line item") == 10          # a page-tracking number, but not in the first or last three lines
    assert sorted(a["removed_lines"]) == sorted({
        "Confidential Annual Report 2024", "Footer for review purposes only", "Prepared for the board of directors",
        *{f"Quarterly Review Section {i + 5}" for i in range(10)}})
    check_only_recorded_lines_removed(pages, a, text)
    check_cover(a, text)


def test_a_line_that_differs_by_a_number_that_is_not_the_page_is_kept():
    pages = ["\n".join([f"Reference number {(i * 37) % 11}x lookup table", *prose(4, i, PROSE_EN)]) for i in range(10)]
    a, text = run(pages)
    assert text == "\n".join(pages) and a["removed_lines"] == []


def test_running_lines_are_compared_whole_never_by_a_prefix():
    stem = "Shared opening words of a long running title " * 8          # 360 characters
    variants = [stem + tail for tail in ("alpha ending", "bravo ending", "charlie ending")]
    pages = ["\n".join([variants[i % 3], *prose(4, i, PROSE_EN)]) for i in range(9)]
    a, text = run(pages)
    assert text == "\n".join(pages), "three distinct lines, one third of the pages each, are not one running line"
    over = [("Overlong header repeated " * 20) + str(i % 2) for i in range(9)]            # over the line cap: never compared
    pages2 = ["\n".join([over[i], *prose(4, i, PROSE_EN)]) for i in range(9)]
    a2, text2 = run(pages2)
    assert text2 == "\n".join(pages2)


def test_the_removal_set_is_complete_within_its_cap_and_recorded():
    pages = []
    for i in range(12):
        pages.append("\n".join([f"Annual report of the company, page {i + 1}", *prose(8, i, PROSE_EN)]))   # long enough to have a zone
    a, text = run(pages)
    assert len(a["removed_lines"]) == 12
    assert len(set(a["removed_lines"])) == 12
    assert not any("Annual report of the company" in line for line in non_empty(text))
    check_only_recorded_lines_removed(pages, a, text)


# -- signals, terms and the rest of the shape -------------------------------------------------------------------------------

def test_the_shape_signals_terms_and_opening():
    pages = ["\n".join(["x"] * 3), "", "\n".join([*prose(6, 0), "تنها یک واژه کلیدی: فناوری فناوری فناوری"]), "a\x00b ﷽",
             "\n".join(prose(6, 2, PROSE_EN))]
    a, text = run(pages)
    assert a["version"] == 1 and a["pages"] == 5
    assert set(a) >= {"method", "pages", "chars", "languages", "signals", "page_starts", "sections", "tables", "figures",
                      "appendices", "toc_pages", "removed_lines", "terms", "opening"}
    assert set(a["signals"]) == {"empty_pages", "nul_share", "presentation_forms", "short_line_share"}
    assert a["signals"]["empty_pages"] == 1
    assert a["signals"]["nul_share"] > 0 and a["signals"]["short_line_share"] > 0
    assert a["languages"]["fa"] > 0.3 and a["languages"]["en"] > 0.1
    assert len(a["terms"]) <= 12 and "فناوری" in a["terms"]
    assert isinstance(a["opening"], str) and len(a["opening"]) <= 300
    assert len(a["page_starts"]) == 5 and a["page_starts"][0] == 0
    assert all(text[p - 1] == "\n" for p in a["page_starts"][1:])
    assert "reads_well" not in a["signals"] and "quality" not in a["signals"]


def test_labels_become_tables_figures_and_appendices_with_page_and_section_and_prose_does_not():
    pages = ["\n".join(["Introduction", *prose(2, 0, PROSE_EN), "Table 3 shows that the totals are higher.",
                        "Table of results and totals", "Table 1: Results by region", *prose(1, 1, PROSE_EN)]),
             "\n".join(["Results", "Figure 4. Throughput over time", "جدول 2-1: نتایج", *prose(2, 2, PROSE_EN),
                        "Appendix B: Raw data", *prose(1, 3, PROSE_EN), "نمودار 7"])]
    a, text = run(pages)
    assert [(t["label"], t["page"]) for t in a["tables"]] == [("Table 1", 1), ("جدول 2-1", 2)]
    assert [(f["label"], f["page"]) for f in a["figures"]] == [("Figure 4", 2), ("نمودار 7", 2)]
    assert [(x["label"], x["page"]) for x in a["appendices"]][0][1] == 2
    sections = {s["id"]: s for s in a["sections"]}
    assert sections[a["tables"][0]["section"]]["title"] == "Introduction"
    assert sections[a["figures"][0]["section"]]["title"] == "Results"


def test_the_work_is_deterministic():
    pages, _, _ = persian_report()
    one, text1 = run(pages)
    two, text2 = run(list(pages))
    assert json.dumps(one, sort_keys=True) == json.dumps(two, sort_keys=True) and text1 == text2


def test_every_anatomy_is_json_serialisable_and_under_its_byte_cap():
    for pages in (persian_report()[0], english_pdf(), long_pdf(120), price_list()):
        a, _ = run(pages)
        raw = json.dumps(a, ensure_ascii=False).encode()
        assert len(raw) <= MAX_ANATOMY_BYTES
        assert json.loads(raw) == a


# -- bounds and safety: hostile input -----------------------------------------------------------------------------------------

def timed(pages, **kw):
    start = time.perf_counter()
    a, text = run(pages, **kw)
    elapsed = time.perf_counter() - start
    assert elapsed < TIME_LIMIT, f"took {elapsed:.1f}s"
    assert len(json.dumps(a, ensure_ascii=False).encode()) <= MAX_ANATOMY_BYTES
    check_cover(a, text)
    return a, text


def test_a_100000_character_line_is_bounded_and_nothing_is_lost():
    pages = ["\n".join(["x" * 100_000, *prose(3, 0)]), "\n".join(["١٢٣ " * 30_000, "Introduction", *prose(2, 1, PROSE_EN)])]
    a, text = timed(pages)
    assert text == "\n".join(pages)


def test_ten_thousand_heading_like_lines_are_bounded_lists_not_ten_thousand_sections():
    for pattern in ("{k}.1 Heading number {k}", "Chapter {k}", "{k}. Item", "{k}.{k} Topic about things"):
        lines = [pattern.format(k=k) for k in range(1, 10_001)]
        a, text = timed(["\n".join(lines)], kind="txt")
        assert len(a["sections"]) <= mod.MAX_SECTIONS
        assert text == "\n".join(lines)


def test_two_thousand_contents_entries_pointing_at_a_60000_line_page_finish_in_bounded_time():
    entries = [leader(f"Entry title number {k} about nothing", 5) for k in range(2000)]
    toc = ["\n".join(entries[i:i + 100]) for i in range(0, 2000, 100)]
    for filler in ("filler line {k} of a long page", "Entry title numbr {k} about nothing", "Entry title number {k} about nothing"):
        big = "\n".join(filler.format(k=k) for k in range(60_000))
        a, text = timed(["cover page text here"] + toc + ["page"] * 3 + [big])
        assert len(a["sections"]) <= mod.MAX_SECTIONS


def test_thousands_of_bookmarks_and_headings_pointing_at_a_60000_line_page_are_bounded():
    big = "\n".join(f"filler line {k} of a long page" for k in range(60_000))
    pages = ["cover", big, "last"]
    marks = [(f"Missing title number {k}", 1 + k % 3, 2) for k in range(5000)]
    a, text = timed(pages, bookmarks=marks)
    assert a["method"] == "bookmarks" and len(a["sections"]) <= mod.MAX_SECTIONS
    named = [(1 + k % 3, f"filler line {k * 11} of a long page") for k in range(5000)]
    a, text = timed(pages, kind="docx", headings=named)
    assert len(a["sections"]) <= mod.MAX_SECTIONS


def test_control_and_bidi_characters_never_reach_a_title():
    pages = [("Intro\x00\x1b[31m‮⁦ part\nChapter 1\x00\x07 name\n" + "\n".join(prose(2, 0, PROSE_EN))),
             "\n".join(["Chapter 2‮ evil⁩", *prose(2, 1, PROSE_EN)])]
    a, text = timed(pages, bookmarks=[("Intro\x00\x1b[31m‮⁦ part", 1, 1), ("\x00\x01", 1, 2)])
    for s in strings_of(a):
        assert not re.search(r"[\x00-\x1f\x7f-\x9f‪-‮⁦-⁩﻿]", s), repr(s)
    a2, _ = timed(pages, kind="txt")
    for s in strings_of(a2):
        assert not re.search(r"[\x00-\x1f\x7f-\x9f‪-‮⁦-⁩﻿]", s), repr(s)


def test_regex_shaped_text_cannot_make_the_scan_slow():
    hostile = ["(a+)+$", "((((((((((((((((((((((((((a", ".*.*.*.*.*x", "1-" * 190 + "x", "1." * 190, "جدول " + "1-" * 190,
               " . " * 130, "." * 390 + " 5", "Chapter " + "I" * 390, "1 " + "-" * 390, "\\" * 399, "a" * 399 + " ...... 7"]
    pages = ["\n".join(hostile * 40) for _ in range(30)]
    timed(pages)
    timed([p.replace("\n", "\n ") for p in pages[:3]], kind="txt")


def test_a_thousand_pages_run_in_roughly_linear_time():
    pages = []
    for i in range(1000):
        lines = [f"Lorem {(i * 7919) % 1000} ipsum dolor sit amet", *prose(40, i, PROSE_EN)]
        if i % 10 == 0:
            lines.insert(0, f"Chapter {i // 10 + 1}")
        pages.append("\n".join(lines))
    a, _ = timed(pages)
    assert a["method"] == "patterns" and len(a["sections"]) >= 100


# -- never raises ---------------------------------------------------------------------------------------------------------

def test_an_internal_failure_degrades_to_no_structure_with_page_windows_and_all_the_text(monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("planted")
    monkeypatch.setattr(mod, "_scan", boom, raising=False)
    monkeypatch.setattr(mod, "_analyse", boom)
    pages = ["\n".join(prose(5, p, PROSE_EN)) for p in range(20)]
    a, text = run(pages)
    assert a["method"] == "none"
    assert text == "\n".join(pages)
    assert [s["kind"] for s in a["sections"]] == ["window"] * 3
    check_cover(a, text)


def test_odd_inputs_never_raise():
    for pages in ([], [""], [None, 5, "x"], "just a string", ["\n\n\n"], [" " * 50]):
        for kind in ("pdf", "docx", "md", "txt", "csv", "page", "weird", None):
            for bookmarks, headings in (((), ()), ([("a", 1, 1)], [(1, "a")]), (None, None), ([5, "x", ("t",)], [7, ("a",)])):
                result = analyse_document(pages, kind=kind, bookmarks=bookmarks, headings=headings)
                assert isinstance(result.anatomy, dict) and isinstance(result.text, str)
    a, text = run([])
    assert a["pages"] == 0 and text == "" and a["sections"] == []


def test_document_anatomy_is_the_dict_alone():
    pages, _, _ = persian_report()
    assert document_anatomy(pages, kind="pdf") == run(pages)[0]


def test_text_form_is_untouched_by_folding_helpers():
    assert fold_line("  ۱۲۳   ab‌c ") == "123 abc"
    assert fold_line(unicodedata.normalize("NFD", "é")) == "é"


# -- review fixes (R3, 2026-11-07): the ratchet; each of these failed before its fix ------------------------------------------

def _words(rng, count=3):
    return " ".join("".join(rng.choices("abcdefghijklmnopqrstuvwxyz", k=8)) for _ in range(count))


def contents_document(entries, placed, *, per_page=30):
    """A cover, a contents run of `entries` (title, printed page) leader lines, and a body in which only the titles in `placed`
    appear as lines. Returns (pages, titles)."""
    toc = ["\n".join(leader(t, p) for t, p in entries[i:i + per_page]) for i in range(0, len(entries), per_page)]
    last = max(p for _, p in entries)
    body = []
    for printed in range(1, last + 1):
        lines = [t for t, p in entries if p == printed and t in placed]
        body.append("\n".join(lines + prose(4, seed=printed, pool=PROSE_EN)))
    return ["Cover of the report"] + toc + body


def test_a_contents_entry_that_is_not_listed_or_placed_keeps_its_text():
    import random
    rng = random.Random(7)
    titles = [_words(rng) for _ in range(300)]
    entries = [(t, 1 + k // 10) for k, t in enumerate(titles)]
    placed = {t for k, t in enumerate(titles) if k % 5 in (0, 1)}               # 40% are in the body
    pages = contents_document(entries, placed)
    a, text = run(pages)
    assert a["method"] == "toc" and a["toc_entries"] == 300
    listed = set(a["toc_unplaced"])
    assert len(a["toc_unplaced"]) == mod.MAX_UNPLACED
    for title in titles:
        assert title in text or title in listed, f"the text of {title!r} was deleted and recorded nowhere"
    leaders_left = [line for line in text.split("\n") if "......" in line]
    assert len(leaders_left) == 300 - len(placed) - mod.MAX_UNPLACED
    assert a["toc_removed"] == len(placed) + mod.MAX_UNPLACED == 300 - len(leaders_left)
    check_cover(a, text)


def test_table_entries_past_the_list_cap_stay_in_the_text():
    entries = [(f"{'qwxzvkj'[k % 7]}{'bnmplk'[k // 7]} unique heading {k} " + "mnbvcxz"[k % 7] * 6, 1 + k // 5) for k in range(20)]
    tables = [(f"Table {k}: measurements of case {k}", 5 + k % 3) for k in range(1, 321)]
    placed = {t for t, _ in entries}
    pages = contents_document(entries + tables, placed)
    a, text = run(pages)
    assert a["method"] == "toc" and len(a["tables"]) == mod.MAX_LABELS
    kept = {t["label"] for t in a["tables"]}
    for k in range(1, 321):
        assert f"Table {k}" in kept or f"Table {k}: measurements of case {k}" in text, f"entry {k} deleted and recorded nowhere"
    assert a["toc_removed"] == 20 + mod.MAX_LABELS
    check_cover(a, text)


def test_docx_headings_after_the_five_thousandth_paragraph_are_found():
    import random
    rng = random.Random(3)
    lines, headings = [], []
    for k in range(12_000):
        if k % 1000 == 0:
            title = f"Heading {k // 1000 + 1} {_words(rng, 2)}"
            headings.append((1, title))
            lines.append(title)
        else:
            lines.append(f"paragraph {k} of the long document")
    a, text = timed(["\n".join(lines)], kind="docx", headings=headings)
    assert a["method"] == "headings"
    assert [s["title"] for s in a["sections"] if s["kind"] == "body"] == [h for _, h in headings]
    for section, (_, title) in zip(a["sections"], headings):
        assert starts_with_line(text, section, title)


def test_bookmarks_into_a_page_of_more_than_five_thousand_lines_are_found():
    lines = [f"filler line {k} of a long page" for k in range(8000)]
    lines[7000] = "Late chapter on safety"
    a, text = run(["cover", "\n".join(lines)], bookmarks=[("Late chapter on safety", 1, 2)])
    named = [s for s in a["sections"] if s["kind"] == "body"]
    assert len(named) == 1 and starts_with_line(text, named[0], "Late chapter on safety")


def catalogue(pages=10, lines=5):
    out = []
    for i in range(pages):
        out.append("\n".join([f"Product {i} datasheet number {i * 3 + 1}", "Warranty period: 24 months included",
                              "Shipping within 5 working days of the order", "Colour options: grey, blue and green",
                              *prose(max(0, lines - 4), i, PROSE_EN)][:lines]))
    return out


def test_repeated_data_lines_on_short_pages_stay():
    pages = catalogue(10, 5)
    assert all(len([x for x in p.split("\n") if x.strip()]) <= 2 * mod.RUNNING_ZONE for p in pages)
    a, text = run(pages)
    assert text == "\n".join(pages), "a page of six lines or fewer is all header or footer zone: nothing there can be told apart"
    assert a["removed_lines"] == []


def test_a_slide_deck_keeps_its_repeated_lines_and_a_long_page_deck_loses_only_the_footer():
    slides = ["\n".join([f"Slide {i} title about topic {i}", *prose(2, i, PROSE_EN), "Next steps: review the plan with the team",
                         *prose(1, i + 9, PROSE_EN), "Acme Corp internal, do not distribute"]) for i in range(12)]
    a, text = run(slides)
    assert text == "\n".join(slides), "six lines a slide: the footer cannot be told from a bullet"
    long_slides = ["\n".join([f"Slide {i} title about topic {i}", *prose(3, i, PROSE_EN), "Next steps: review the plan with the team",
                              *prose(3, i + 9, PROSE_EN), "Acme Corp internal, do not distribute"]) for i in range(12)]
    a, text = run(long_slides)
    assert "Acme Corp internal" not in text and text.count("Next steps: review the plan with the team") == 12
    assert a["removed_lines"] == ["Acme Corp internal, do not distribute"]


def test_a_line_must_sit_at_the_same_end_of_the_pages_where_it_repeats():
    """4 pages hold the line at the head and 4 at the foot of 12: on neither end is it on more than 40% of the pages."""
    pages = []
    for i in range(12):
        body = prose(8, i, PROSE_EN)
        line = "Quarterly figures are subject to audit"
        pages.append("\n".join([line, *body] if i < 4 else [*body, line] if i < 8 else body))
    a, text = run(pages)
    assert text == "\n".join(pages) and a["removed_lines"] == []


def test_the_nul_share_of_the_pages_reader_wins_over_the_count_in_the_pages_it_hands_over():
    pages = ["\n".join(prose(4, p, PROSE_EN)) for p in range(3)]
    assert run(pages)[0]["signals"]["nul_share"] == 0.0
    a, _ = run(pages, nul_share=0.16)
    assert a["signals"]["nul_share"] == 0.16
    for bad in (-1, 2, "x", float("nan"), True):
        assert run(pages, nul_share=bad)[0]["signals"]["nul_share"] == 0.0
    assert analyse_document(pages, kind="pdf", nul_share=0.5).anatomy["signals"]["nul_share"] == 0.5
    assert document_anatomy(pages, kind="pdf", nul_share=0.25)["signals"]["nul_share"] == 0.25
    degraded = analyse_document(["x" * (mod.MAX_CHARS + 1)], kind="pdf", nul_share=0.1).anatomy
    assert degraded["degraded"] == "too large" and degraded["signals"]["nul_share"] == 0.1


def test_no_parameter_of_the_anatomy_or_the_page_reader_claims_to_be_observed():
    """CLAUDE.md rule 3 (review fix): OBSERVED is a value shipping in a surveyed reference repo at a pinned SHA. Our prototype's values,
    tuned on the owner's reports, are PROPOSED; none of these two sections cites a reference value, so none is OBSERVED."""
    from pathlib import Path
    text = (Path(__file__).resolve().parents[2] / "docs" / "REFERENCE-PARAMETERS.md").read_text(encoding="utf-8")
    for heading in ("## Knowledge page reader (R2;", "## Document anatomy (R3;"):
        section = text.split(heading, 1)[1].split("\n## ", 1)[0]
        rows = [line for line in section.splitlines() if line.startswith("| ") and not line.startswith(("| Parameter", "|---"))]
        assert rows
        for row in rows:
            assert not re.search(r"\*\*OBSERVED\*\*|\bOBSERVED\b \(", row), row[:80]
            assert re.search(r"PROPOSED|NET-NEW|reused, not new", row), f"no status label: {row[:80]}"
