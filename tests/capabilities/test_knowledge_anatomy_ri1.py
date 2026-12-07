"""RI-1a and RI-1 (Issue #80; docs/refactor/rag/RAG-IMPROVEMENT.md 3.1, 3.2, 8.6, 13): the deterministic reader's defects found on a
972-page code and on the client's pattern-path documents, each as a failure mode with its attack.

The fixtures are invented (English and Persian): no client document, and no line of a book, is committed. Every test names the
failure it closes; the attack in it (a fake contents page, a footnote, a table of numbers, a line of 200,000 characters) is what
the old reader got wrong or what a naive fix would get wrong.
"""
from __future__ import annotations

import time

from agentogami.capabilities.knowledge import anatomy as mod
from agentogami.capabilities.knowledge.anatomy import analyse_document, fold_line

TIME_LIMIT = 12.0

EN = ["The committee reviewed the proposal and found the evidence adequate for a limited trial.",
      "Several participants reported that the process was slower than they had expected.",
      "Costs were shared between the two departments over the full period of the study.",
      "A follow-up survey is planned for the next quarter to confirm these first impressions."]
FA = ["این بخش به بررسی روندهای کلی فناوری در سال های اخیر می پردازد.",
      "نتایج نشان می دهد که سرمایه گذاری در پژوهش رشد قابل توجهی داشته است.",
      "برای ارزیابی دقیق باید داده های بیشتری گردآوری و تحلیل شود.",
      "کشورهای پیشرو سیاست های خود را بر پایه همین شاخص ها تنظیم کرده اند."]


def prose(n, seed=0, pool=EN):
    """`n` unique sentences (each ends with a full stop, so none looks like a heading or a running line)."""
    return [f"{pool[(seed + k) % len(pool)][:-1]} ({seed}-{k})." for k in range(n)]


def wide(n, seed=0):
    """`n` Persian lines of 90 characters or more (a Persian line of the pool is shorter than the body-text line an unnumbered heading needs)."""
    return [f"{FA[(seed + k) % 4][:-1]} و {FA[(seed + k + 1) % 4][:-1]} ({seed}-{k})." for k in range(n)]


def run(pages, kind="pdf", **kw):
    r = analyse_document(pages, kind=kind, **kw)
    return r.anatomy, r.text


def titled(a, kinds=("body", "appendix")):
    return [s for s in a["sections"] if s["kind"] in kinds]


def word(n):
    """A title word for `n` that has no digit in it (a heading whose last word is a number is not a heading)."""
    return "".join(chr(97 + (n // 26 ** k) % 26) for k in range(3))


def numbers(a):
    return [s["number"] for s in a["sections"] if s["number"]]


# -- RI-1a: numbering groups of up to 4 digits ("12-560") -------------------------------------------------------------------------

def rule_pages(count=6, per_page=3):
    """A code: Section numbers 1..count, each with `per_page` rules numbered like 12-560."""
    pages = []
    for n in range(1, count + 1):
        lines = []
        for r in range(per_page):
            lines += [f"{n}-{100 * (r + 1) + n} Rule title {word(n)} {word(r)}", *prose(2, n + r)]
        pages.append("\n".join(lines))
    return pages


def test_rule_numbers_with_a_group_of_up_to_four_digits_are_headings():
    a, text = run(rule_pages(), kind="txt")
    assert a["method"] == "patterns"
    got = numbers(a)
    assert "1-101" in got and "6-306" in got and len(got) == 18
    assert all(s["level"] == 2 for s in titled(a))
    assert fold_line("12-560 Title text") and mod._number_of("12-560 Title text") == "12-560"
    assert mod._number_of("2024-2025 report") == ""                  # a year first is not a number


def test_a_year_or_a_date_range_before_a_title_is_not_a_numbered_heading():
    lines = ["1403-1404 گزارش سالانه", "2024-2025 Annual report", "1402-12-05 صورتجلسه"]
    a, _ = run(["\n".join(["References", *lines, *prose(2)])], kind="txt")
    assert [s["title"] for s in a["sections"]] == ["References"]


# -- RI-1a: the book's own contents page -----------------------------------------------------------------------------------------

def book(contents, glossary=None, body_pages=18, heading_pages=(5, 8, 11, 14, 17, 20)):
    """Pages: 1 cover, 2-3 glossary (optional), 4 (gap), 5.. contents; then a body whose headings sit on `heading_pages`."""
    pages = ["Cover page of the book"]
    if glossary:
        pages.append(glossary)
        pages.append("\n".join(prose(5, 1)))
        pages.append("\n".join(prose(5, 2)))
    pages.append(contents)
    pages.append("\n".join(prose(5, 3)))
    first_body = len(pages) + 1
    for k in range(body_pages):
        pages.append("\n".join(prose(6, k)))
    return pages, first_body


def test_the_contents_that_spans_the_body_is_chosen_not_the_first_list_that_passes():
    heads = [f"Chapter {n} Heading words {n}" for n in range(1, 7)]
    terms = [f"Glossary entry {word(k)}" for k in range(1, 9)]
    glossary = "\n".join(f"{t} ........ {1 + k // 4}" for k, t in enumerate(terms))
    contents = "\n".join(f"{h} ........ {n}" for n, h in zip((1, 4, 7, 10, 13, 16), heads))
    pages, first_body = book(contents, glossary=glossary)
    # the glossary's entries are lines of the first body pages (it passes 30%, and it comes first); the chapters are spread over the body
    for k, t in enumerate(terms):
        pages[first_body - 1 + k // 4] += f"\n{t}\n" + "\n".join(prose(2, k))
    for n, h in zip((1, 4, 7, 10, 13, 16), heads):
        pages[first_body - 1 + n - 1] += f"\n{h}\n" + "\n".join(prose(2, 40 + n))
    a, text = run(pages)
    assert a["method"] == "toc" and a["toc_pages"] == [first_body - 2, first_body - 2]     # the contents page, not the glossary's
    titles = [s["title"] for s in a["sections"]]
    assert all(h in titles for h in heads)
    assert not any(t.startswith("Glossary entry") for t in titles)
    # the glossary alone (no contents) is still read: nothing to choose between, so the old rule applies
    alone, _ = run(pages[:first_body - 3] + pages[first_body - 2:])
    assert alone["method"] == "toc" and alone["toc_pages"][0] == 2


def test_a_contents_without_dot_leaders_is_read_when_it_is_placed_in_the_body():
    heads = [f"Chapter {n} Heading words {n}" for n in range(1, 7)]
    contents = "\n".join(["Contents", *(f"{h} {n}" for n, h in zip((1, 4, 7, 10, 13, 16), heads)),
                          *(f"Section {k} of the work {20 + k}" for k in range(8))])
    pages, first_body = book(contents)
    for n, h in zip((1, 4, 7, 10, 13, 16), heads):
        pages[first_body - 1 + n - 1] += f"\n{h}\n" + "\n".join(prose(2, 40 + n))
    a, text = run(pages)
    assert a["method"] == "toc"
    assert a["toc_removed"] == 0                                         # no leader: nothing of the contents page leaves the text
    assert all(h in text for h in heads) and "Chapter 1 Heading words 1 1" in text
    assert [s["title"] for s in a["sections"] if s["title"] in heads] == heads


def test_a_table_of_numbers_that_looks_like_a_contents_page_is_not_one():
    # attack: 14 lines that each end in a number, on a page of the body, whose "titles" are nowhere in the document
    table = "\n".join(f"Product line {k} totals {1000 + 17 * k}" for k in range(14))
    pages = ["Cover", table, *["\n".join(prose(6, k)) for k in range(10)]]
    a, text = run(pages)
    assert a["method"] != "toc"
    assert "Product line 3 totals 1051" in text                           # nothing was removed
    # attack 2: the numbers fall, so it is a ranking and not page numbers
    ranking = "\n".join(f"Team {k} points {500 - 11 * k}" for k in range(14))
    a2, text2 = run(["Cover", ranking, *["\n".join(prose(6, k)) for k in range(10)]])
    assert a2["method"] != "toc" and "Team 3 points 467" in text2


def test_contents_entries_that_carry_a_chapter_word_put_the_others_one_level_down():
    heads = [f"Section {n} Title words {word(n)}" for n in range(1, 5)]
    rows = []
    for n, h in enumerate(heads):
        rows += [f"{h} {1 + 4 * n}", *(f"Plain rule heading {word(n)} {word(k)} {3 + 4 * n + k}" for k in range(3))]
    pages, first_body = book("\n".join(["Contents", *rows]), body_pages=18)
    for n, h in enumerate(heads):
        pages[first_body - 1 + 4 * n] += f"\n{h}\n" + "\n".join(prose(1, n))
        for k in range(3):
            pages[first_body - 1 + 4 * n + 1 + k] += f"\nPlain rule heading {word(n)} {word(k)}\n" + "\n".join(prose(1, k))
    a, text = run(pages)
    assert a["method"] == "toc"
    levels = {s["title"]: s["level"] for s in a["sections"]}
    assert all(levels[h] == 1 for h in heads)
    plain = [lv for t, lv in levels.items() if t.startswith("Plain rule heading")]
    assert len(plain) == 12 and set(plain) == {2}


def test_a_contents_that_prints_the_title_alone_finds_the_body_line_that_carries_the_number():
    heads = [f"Section {n} Title words {word(n)}" for n in range(1, 7)]
    short = ["Scope", "Units", "Terms", "Scale", "Basis", "Range", "Limit", "Class", "Types", "Level", "Stage", "Phase"]   # too short to match
    rows = []                                                                          # by similarity against "11-5000 Scope"
    for n, h in enumerate(heads):
        rows += [f"{h} {1 + 3 * n}", f"{short[2 * n]} {2 + 3 * n}", f"{short[2 * n + 1]} {2 + 3 * n}"]
    pages, first_body = book("\n".join(["Contents", *rows]), body_pages=24)
    for n, h in enumerate(heads):
        pages[first_body - 1 + 3 * n] += f"\n{h}\n" + "\n".join(prose(1, n))
        for j in range(2):
            pages[first_body - 1 + 3 * n + 1] += f"\n{n + 11}-{5000 + 2 * n + j} {short[2 * n + j]}\n" + "\n".join(prose(1, n + j))
    a, text = run(pages)
    got = [s["title"] for s in a["sections"]]
    assert a["method"] == "toc"
    assert all(f"{n + 11}-{5000 + 2 * n + j} {short[2 * n + j]}" in got for n in range(6) for j in range(2))
    assert a["toc_unplaced"] == []


# -- RI-1a: a running header split over several lines ----------------------------------------------------------------------------

def header_pages(n_pages=40, chapters=5, per_chapter=None):
    pages = []
    for p in range(n_pages):
        chapter = p * chapters // n_pages
        lines = ["CSA", f"Code 1 Chapter title {chapter}", f"Part of the code {chapter % 2}", *prose(10, p)]
        pages.append("\n".join(lines))
    return pages


def test_a_header_over_several_lines_with_a_closed_set_of_values_is_removed_and_recorded():
    pages = header_pages()
    a, text = run(pages, kind="pdf")
    # the first page of each value keeps its line: a chapter title that is also the running header is its heading there
    assert text.count("CSA") == 1 and text.count("Code 1 Chapter title 3") == 1 and text.count("Part of the code 1") == 1
    recorded = set(a["removed_lines"])
    assert {"CSA", "Code 1 Chapter title 0", "Part of the code 1"} <= recorded
    assert all(f"({p}-{k})" in text for p in range(40) for k in range(10))   # every body line is still there


def test_a_closed_vocabulary_line_in_the_middle_of_a_page_is_data_and_stays():
    pages = []
    for p in range(40):
        pages.append("\n".join([*prose(3, p), f"Status: {'Active' if p % 2 else 'Closed'} for the record", *prose(8, p + 1)]))
    a, text = run(pages, kind="pdf")
    assert text.count("Status:") == 40 and a["removed_lines"] == []


def test_too_many_values_or_too_few_repeats_is_not_a_running_header():
    # 70 distinct first lines, each repeated 6 times: a closed set of 70 is a vocabulary of titles, not one header
    wide = [f"Section name {word(p // 6)}\n" + "\n".join(prose(10, p)) for p in range(420)]
    a, text = run(wide, kind="pdf")
    assert text.count("Section name aaa") == 6 and text.count("Section name faa") == 6 and a["removed_lines"] == []
    # each value on 3 pages only
    few = [f"Memo number {word(p // 3)}\n" + "\n".join(prose(10, p)) for p in range(60)]
    a2, text2 = run(few, kind="pdf")
    assert "Memo number haa" in text2 and a2["removed_lines"] == []


# -- RI-1a: the walls ------------------------------------------------------------------------------------------------------------

def test_more_rules_than_one_family_holds_do_not_use_up_the_candidates_of_the_headings_after_them():
    rules = "\n".join(f"{1 + n // 900}-{100 + n % 900} Rule title {word(n)}\n" + "\n".join(prose(6, n)) for n in range(3300))
    tail = "\n".join(["Appendix A", *prose(2), "Appendix B", *prose(2)])
    a, text = run(["\n".join([rules, tail])], kind="txt")
    titles = [s["title"] for s in a["sections"]]
    assert "Appendix A" in titles and "Appendix B" in titles              # one cap for all candidates stopped at the 3,000th rule
    assert sum(1 for n in numbers(a) if "-" in n) > 1300


def test_when_sections_must_be_merged_what_is_left_is_spread_over_the_document():
    pages = ["\n".join(f"7-{n % 900 + 100} Rule title {word(n)}\n" + "\n".join(prose(6, n)) for n in range(p * 100, p * 100 + 100)) for p in range(24)]
    a, text = run(pages)
    assert len(a["sections"]) <= mod.MAX_SECTIONS
    longest = max(s["end"] - s["start"] for s in a["sections"])
    assert longest < 0.03 * len(text)                                    # the old rule merged the LAST sections: one section of a quarter
    assert a["sections"][-1]["end"] == len(text) and a["sections"][0]["start"] == 0


def test_when_sections_must_be_merged_the_eight_page_parts_of_a_long_section_are_merged_last():
    long_part = ["\n".join(["1.1.1 Long part of the code", *prose(5, 0)])] + ["\n".join(prose(6, k + 1)) for k in range(39)]
    rules = ["\n".join(x for n in range(p * 90, p * 90 + 90) for x in (f"2-{n % 900 + 100} Rule title {word(n)}", *prose(6, n)))
             for p in range(20)]
    a, text = run(long_part + rules)
    assert len(a["sections"]) <= mod.MAX_SECTIONS
    parts = [s for s in a["sections"] if s["title"].startswith("1.1.1 Long part")]
    assert len(parts) == 5 and max(s["page_to"] - s["page_from"] + 1 for s in parts) <= 9      # the 40 pages are still five parts of eight


def test_a_numbered_footer_on_each_of_a_thousand_pages_is_removed_whole():
    pages = ["\n".join([*prose(7, p), f"Page footer text {p + 1}"]) for p in range(1100)]
    a, text = run(pages, kind="pdf")
    assert "Page footer text" not in text and len(a["removed_lines"]) >= 1100      # the old cap of 1,000 recorded lines kept all of them


# -- RI-1: bidi, punctuation, footnotes, word runs, URLs, legal words -----------------------------------------------------------------

def persian_paper(children):
    """Chapters 1..5 of a Persian paper; chapter 4's children are `children` (lines), as the extraction wrote them."""
    return [
        "\n".join(["عنوان مقاله پژوهشی در حوزه فناوری", "چکیده", *prose(3, 0, FA)]),
        "\n".join(["1 . مقدمه", *prose(3, 1, FA), "2. پیشینه پژوهش", *prose(3, 2, FA)]),
        "\n".join(["3. روش گردآوری داده ها", *prose(3, 4, FA)]),
        "\n".join(["4. یافته های پژوهش", *prose(2, 5, FA), *[x for c in children for x in (c, *prose(2, hash(c) % 3, FA))]]),
        "\n".join(["5. نتیجه گیری", *prose(2, 6, FA)]),
        "\n".join(["منابع", *prose(2, 0, FA)]),
    ]


def test_sub_headings_that_the_bidi_extraction_wrote_as_kn_are_read_as_n_dot_k():
    kids = ["14. روش نمونه گیری", "24. ابزار سنجش", "34. تحلیل داده ها"]            # 4.1 4.2 4.3 as an RTL extraction writes them
    a, text = run(persian_paper(kids), kind="pdf")
    got = numbers(a)
    assert {"4.1", "4.2", "4.3"} <= set(got) and got.count("4") == 1
    assert [s["level"] for s in a["sections"] if s["number"] in ("4.1", "4.2", "4.3")] == [2, 2, 2]


def test_numbers_that_merely_end_in_the_chapter_digit_are_not_sub_headings():
    # attack: a table of rows under chapter 4 whose numbers end in 4 but do not run 1, 2, 3 ...; and one lone item
    rows = ["14. احمد کریمی", "14. رضا احمدی", "74. مریم صادقی"]
    a, _ = run(persian_paper(rows), kind="pdf")
    assert not any("." in n for n in numbers(a))
    a2, _ = run(persian_paper(["24. یک مورد تنها"]), kind="pdf")
    assert not any("." in n for n in numbers(a2))


def test_punctuation_between_a_number_and_its_title_includes_tatweel_dashes_and_bars():
    for mark in ("ـ", "—", "|", ":", ")", "-"):
        heads = [f"{k} {mark} {t}" for k, t in enumerate(["مقدمه", "روش پژوهش", "یافته ها", "بحث نهایی"], 1)]
        pages = []
        for k, h in enumerate(heads):
            pages += ["\n".join([h, *prose(3, k, FA)]), "\n".join(prose(4, k + 5, FA)), "\n".join(prose(4, k + 9, FA))]
        a, _ = run(pages, kind="pdf")
        assert numbers(a) == ["1", "2", "3", "4"], mark
    heads = [f"{d} ـ {t}" for d, t in zip("۱۲۳۴", ["مقدمه", "روش پژوهش", "یافته ها", "بحث نهایی"])]       # Persian digits
    a, _ = run(["\n".join(x for k, h in enumerate(heads) for x in (h, *prose(3, k, FA)))], kind="txt")
    assert numbers(a) == ["1", "2", "3", "4"]


def test_footnote_markers_in_a_tight_cluster_do_not_outvote_the_chapter_numbers_on_the_pages():
    foot = "\n".join(f"{k} Reference text for the note {word(k)}" for k in range(1, 6))
    chapters = ["1 Introduction", "2 Method", "3 Results", "4 Discussion", "5 Conclusion"]
    pages = ["\n".join([*prose(4, 0), foot])]                               # page 1 has the notes: the longest run, 1..5, at once
    for k, c in enumerate(chapters):
        pages += ["\n".join([c, *prose(4, k)]), "\n".join(prose(4, k + 9)), "\n".join(prose(4, k + 5))]
    a, _ = run(pages, kind="pdf")
    assert [s["title"] for s in titled(a)] == chapters


def test_a_chain_of_chapter_numbers_is_one_style_not_a_list_that_a_chapter_run_continues():
    items = [f"{k}. Item of the list {word(k)}" for k in (1, 2, 3)]
    chapters = [f"{k}- Chapter {word(k)}" for k in (4, 5, 6)]
    pages = []
    for k, line in enumerate(items + chapters):
        pages += ["\n".join([*prose(2, k), line, *prose(2, k + 3)]), "\n".join(prose(3, k + 7)), "\n".join(prose(3, k + 11))]
    a, _ = run(pages, kind="pdf")
    assert numbers(a) == ["1", "2", "3"]                 # the dot-numbered run alone; the old greedy run went on to 4, 5, 6


def test_a_chain_with_most_of_its_numbers_missing_is_not_the_documents_numbering():
    def doc(values):
        pages = []
        for k, v in enumerate(values):
            pages += ["\n".join([*prose(2, k), f"{v} Heading {word(v)}", *prose(2, k + 3)]), "\n".join(prose(3, k + 7)), "\n".join(prose(3, k + 11))]
        return pages
    whole, _ = run(doc([1, 2, 3, 4, 5]), kind="pdf")
    assert numbers(whole) == ["1", "2", "3", "4", "5"]
    holes, _ = run(doc([1, 3, 5, 8]), kind="pdf")                        # 4 of the 8 numbers up to 8: rows of a table, not chapters
    assert numbers(holes) == []


def test_a_persian_documents_chapters_are_not_set_in_latin():
    pages = []
    for k, c in enumerate(["1 Introduction", "2 Method", "3 Results", "4 Discussion"]):
        pages += ["\n".join([*wide(3, k), c, *wide(3, k + 3)]), "\n".join(wide(4, k + 7)), "\n".join(wide(4, k + 11))]
    a, _ = run(pages, kind="pdf")
    assert numbers(a) == []                              # lines of Latin text inside a Persian paper (a reference list, a table)
    english, _ = run(["\n".join(x for k, c in enumerate(["1 Introduction", "2 Method", "3 Results", "4 Discussion"])
                                for x in (*prose(8, k), c))], kind="txt")
    assert len(numbers(english)) == 4


def test_a_page_of_numbered_rows_far_apart_is_a_table_not_a_run_of_chapters():
    # attack: nine rows numbered 1..9 on one page, each followed by lines of text, are the longest run; three chapters are the real ones
    rows = "\n".join(x for k in range(1, 10) for x in (f"{k} Row label {word(k)}", *prose(4, k)))
    pages = [rows]
    for k in range(1, 4):
        pages += ["\n".join([f"{k} Chapter {word(k)}", *prose(3, k)]), "\n".join(prose(3, k + 4)), "\n".join(prose(3, k + 8))]
    a, _ = run(pages, kind="pdf")
    assert [s["title"] for s in titled(a)] == [f"{k} Chapter {word(k)}" for k in range(1, 4)]


def test_a_number_that_follows_the_page_at_the_top_of_pages_is_a_page_number_not_a_chapter():
    # a header "N <title>" on every page, N = the page, each with other words so that no repeated line can be removed
    pages = [f"{p + 1} Annual report {word(p)} {word(p + 1)}\n" + "\n".join(prose(6, p)) for p in range(16)]
    a, _ = run(pages, kind="pdf")
    assert numbers(a) == []


def test_chapters_numbered_one_way_win_over_a_list_numbered_another_way():
    items = "\n".join(f"{k}. List item of the working group number {word(k)}" for k in range(1, 8))
    pages = [items]
    for k in range(1, 5):
        pages += [f"{k}- Chapter heading {word(k)}\n" + "\n".join(prose(3, k)), "\n".join(prose(3, k + 4)), "\n".join(prose(3, k + 8))]
    a, _ = run(pages, kind="pdf")
    assert [s["number"] for s in titled(a)] == ["1", "2", "3", "4"]


def fragments(text, extra_break=True):
    """One run per line, as a reader that places each text run writes it: " " between runs, two spaces at a visual line's end."""
    lines = []
    for visual in text.split("\n"):
        words = visual.split()
        for k, w in enumerate(words):
            lines.append(w)
            lines.append(" " if k < len(words) - 1 else "  ")
    return "\n".join(lines)


def test_a_page_written_one_word_per_line_is_rejoined_for_headings_and_labels():
    body = [*prose(3, 0), "3.2 Data collection methods", *prose(3, 1), "Table 4 Participants by group", *prose(3, 2)]
    page = fragments("\n".join(body)) + "\n" + "\n".join(["\n \n"] * 25)
    a, text = run([page, "Cover\n" + "\n".join(prose(4)), "\n".join(prose(4))], kind="pdf")
    assert text.count("Data") == 1 and "3.2" in text and "Participants" in text    # nothing of the page was removed
    assert "3.2" in numbers(a)
    assert any(t["label"] == "Table 4" for t in a["tables"])
    sec = next(s for s in a["sections"] if s["number"] == "3.2")
    assert text[sec["start"]:sec["start"] + 3] == "3.2"                          # the section starts at the first run of the heading


def test_a_table_page_of_short_cells_is_not_rejoined_and_keeps_its_caption_label():
    # attack: short multi-word cells with blank lines look like fragments; joining them would lose the caption (a regression on a real PDF)
    cells = []
    for k in range(30):
        cells += [f"cell {k} a", " "]
    page = "\n".join(["Table 7 Results by group", " ", *cells])
    a, text = run([page, "\n".join(prose(5)), "\n".join(prose(5))], kind="pdf")
    assert any(t["label"] == "Table 7" for t in a["tables"])
    assert mod._fragmented(page.split("\n")) is False


def test_an_unnumbered_heading_is_a_short_line_between_a_paragraph_and_body_text():
    pages = ["\n".join([*prose(2), "Results of the first study", *prose(3, 1), "Discussion of the findings", *prose(3, 2),
                        "Limits of the work", *prose(3, 3)])]
    a, _ = run(pages, kind="txt")
    assert [s["title"] for s in titled(a)] == ["Results of the first study", "Discussion of the findings", "Limits of the work"]


def test_a_short_last_line_of_a_paragraph_that_runs_over_the_page_break_is_not_a_heading():
    # attack (a document of two pages): the second page opens with the paragraph's last words (no sentence end before it), then a long line
    pages = ["\n".join([*wide(5, 0), "و شرکت کنندگان باقی مانده در طرح"]),
             "\n".join(["به آزمون بازگشتند", *wide(4, 1), "روش مطالعه دوم", *wide(3, 2), "یافته های مطالعه دوم", *wide(3, 3),
                         "محدودیت های مطالعه دوم", *wide(3, 4)])]
    a, text = run(pages, kind="pdf")
    titles = [s["title"] for s in a["sections"]]
    assert "به آزمون بازگشتند" not in titles and "روش مطالعه دوم" in titles and len(titled(a)) == 3


def test_unnumbered_headings_are_read_only_on_a_fragmented_page_or_in_a_document_of_two_pages_or_fewer():
    # attack: on an ordinary page of a long PDF a short line between two sentences is most often the last line of a paragraph or a cell
    def doc(n_pages, heads, fragment=False):
        pages = ["\n".join(prose(5, k)) for k in range(n_pages)]
        for k in heads:
            body = [*prose(2, k), f"Heading of part {word(k)}", *prose(3, k + 1)]
            pages[k] = fragments("\n".join(body)) + "\n" + "\n".join(["\n \n"] * 25) if fragment else "\n".join(body)
        return pages

    def found(a):
        return [s for s in a["sections"] if s["title"].startswith("Heading of part")]
    ordinary, _ = run(doc(20, (3, 9, 15)), kind="pdf")
    assert found(ordinary) == []
    fragmented, _ = run(doc(20, (3, 9, 15), fragment=True), kind="pdf")
    assert len(found(fragmented)) == 3
    two = ["\n".join(prose(5, 0)), "\n".join(x for k in range(3) for x in (*prose(2, k), f"Heading of part {word(k)}", *prose(3, k)))]
    short, _ = run(two, kind="pdf")
    assert len(found(short)) == 3                                           # a document of two pages is read as a page is


def test_a_real_chapter_title_that_is_also_the_running_header_keeps_its_heading_and_the_contents_still_work():
    # attack (review C1): every page of a chapter starts with the chapter title; the title on the chapter's first page is its heading
    titles = [f"Chapter {n} Heading words {word(n)}" for n in range(1, 11)]
    contents = "\n".join(["Contents", *(f"{t} ........ {1 + 5 * k}" for k, t in enumerate(titles))])
    pages = ["Cover page of the book", contents]
    for k, t in enumerate(titles):
        pages += ["\n".join([t, *prose(8, k + 20 * j)]) for j in range(5)]
    a, text = run(pages)
    assert a["method"] == "toc"
    assert [s["title"] for s in a["sections"] if s["title"] in titles] == titles
    assert all(text.count(t) == 1 for t in titles)                          # the heading stays, the repeats on the other pages go


def test_a_line_on_a_few_scattered_pages_and_a_table_header_without_an_anchor_are_text_not_a_running_header():
    # attack (review I2): two notices on 4 scattered pages each of 12 (together over 40%), and a table's column heads on 30 consecutive pages of 60
    notices = {0: "Warning: check the seal", 3: "Warning: check the seal", 6: "Warning: check the seal", 9: "Warning: check the seal",
               1: "Notice: keep it dry", 4: "Notice: keep it dry", 7: "Notice: keep it dry", 10: "Notice: keep it dry"}
    scattered = [notices.get(k, f"Part {word(k)} of the memo") + "\n" + "\n".join(prose(10, k)) for k in range(12)]
    a, text = run(scattered, kind="pdf")
    assert text.count("Warning: check the seal") == 4 and text.count("Notice: keep it dry") == 4 and a["removed_lines"] == []
    table = [("Name Qty\n" if 10 <= k < 40 else f"Notes {word(k)}\n") + "\n".join(prose(10, k)) for k in range(60)]
    b, text2 = run(table, kind="pdf")
    assert text2.count("Name Qty") == 30 and b["removed_lines"] == []
    # a constant line at the edge anchors a short header block: the block is removed
    anchored = ["CSA\n" + ("Name Qty\n" if 10 <= k < 40 else f"Notes {word(k)}\n") + "\n".join(prose(10, k)) for k in range(60)]
    c, text3 = run(anchored, kind="pdf")
    assert text3.count("CSA") == 1 and "Name Qty" in c["removed_lines"] and text3.count("Name Qty") == 1


def test_short_lines_with_digits_or_captions_or_urls_are_not_unnumbered_headings():
    odd = ["Version 2 of the plan", "Table of the groups", "see www.example.org for more", "Figure of the ratio"]
    pages = ["\n".join(x for o in odd for x in (*prose(2), o)) + "\n" + "\n".join(prose(2))]
    a, _ = run(pages, kind="txt")
    assert titled(a) == []


def test_numbered_lines_that_are_urls_are_not_headings():
    refs = [f"{k}. Available at https://example.org/paper/{k}" for k in range(1, 6)] + [f"{k} Retrieved from www.example.com/page/{k}"
                                                                                    for k in range(1, 5)]
    pages = []
    for k, r in enumerate(refs):
        pages += ["\n".join([*prose(3, k), r, *prose(3, k + 2)]), "\n".join(prose(3, k + 5)), "\n".join(prose(3, k + 9))]
    a, _ = run(pages, kind="pdf")
    assert numbers(a) == []


def test_a_contents_list_without_leaders_in_a_one_page_document_is_not_read_for_headings():
    # "Chapter k ..." lines are strong headings wherever they are, also in a list that prints page numbers after them
    contents = "\n".join(f"Chapter {k} Heading words {word(k)} {10 + 2 * k}" for k in range(1, 11))
    body = "\n".join(x for k in range(1, 4) for x in (f"Chapter {k} Heading words {word(k)}", *prose(3, k)))
    a, text = run([contents + "\n" + body], kind="docx")
    titles = [s["title"] for s in a["sections"]]
    assert titles.count("Chapter 1 Heading words baa") == 1 and not any(t.endswith(" 12") for t in titles)
    assert "Chapter 1 Heading words baa 12" in text                        # the list is still in the text


def test_a_falling_run_of_trailing_numbers_is_not_a_contents_list_and_a_short_one_is_not_either():
    rising = [(k, f"Entry {word(k)} {10 + k}") for k in range(8)]
    assert mod._trailing_lines(rising) == set(range(8))
    assert mod._trailing_lines(rising[:7]) == set()
    assert mod._trailing_lines([(k, f"Entry {word(k)} {90 - 7 * k}") for k in range(8)]) == set()
    pages = ["\n".join(f"Team {word(k)} points {500 - 11 * k}" for k in range(14)).split("\n")]
    assert mod._toc_pages(pages, [set()], mod._Work()) == []


# -- hostile input ---------------------------------------------------------------------------------------------------------------

def test_hostile_lines_stay_bounded_and_never_raise():
    huge = ["1." * 100_000, "1-" * 100_000 + "x", "1 " * 100_000, ("مقدمه " * 30_000) + "1-2", "." * 200_000, "ماده 1 " + "ا" * 200_000]
    pages = ["\n".join([h, *prose(2)]) for h in huge]
    start = time.perf_counter()
    for kind in ("pdf", "txt"):
        a, text = run(pages * 3, kind=kind)
        assert a["pages"] >= 1 and a["chars"] == len(text)
    assert time.perf_counter() - start < TIME_LIMIT
    start = time.perf_counter()
    spaced = "a" + " " * 150_000 + "1.2"
    a, _ = run(["\n".join([spaced, *prose(2)])], kind="txt")
    assert time.perf_counter() - start < TIME_LIMIT


def test_a_page_of_a_hundred_thousand_one_character_lines_is_fast_and_whole():
    page = "\n".join(["a", " "] * 60_000)
    start = time.perf_counter()
    a, text = run([page, "\n".join(prose(5)), "\n".join(prose(5))], kind="pdf")
    assert time.perf_counter() - start < TIME_LIMIT and a["chars"] == len(text) and text.count("a") >= 60_000


# -- what does not change --------------------------------------------------------------------------------------------------------

def test_the_anatomy_keeps_its_version_and_keys_and_a_declared_structure_is_read_as_before():
    assert mod.VERSION == 1
    a, text = run(["Opening line of the text", "\n".join(prose(3))], kind="pdf", bookmarks=[("Part one", 1, 1), ("Part two", 1, 2)])
    assert a["method"] == "bookmarks"
    assert set(a) == {"version", "method", "pages", "chars", "languages", "signals", "page_starts", "sections", "tables", "figures",
                      "appendices", "toc_pages", "toc_offset", "toc_entries", "toc_removed", "toc_unplaced", "removed_lines", "terms",
                      "opening"}
    b, _ = run(["# One\n" + "\n".join(prose(2)) + "\n## Two\n" + "\n".join(prose(2))], kind="md")
    assert [s["title"] for s in b["sections"]] == ["One", "Two"] and b["method"] == "headings"
