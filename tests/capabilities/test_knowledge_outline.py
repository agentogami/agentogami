"""05.59 (a) and (b): what the brain is told about a site before it reads it, and about the sources it has just read.

No model, no network. T05.59a: a 1,200-URL site becomes at most 40 lines with exact counts. T05.59b: the ingest result
carries an outline (titles, h1-h3 headings, sizes, grouped by section, a CSV's columns and row count) capped at about
4,000 characters, with the part that is left out counted and never dropped silently.
"""
from __future__ import annotations

import json
from collections import Counter
from urllib.parse import unquote, urlsplit

import pytest

from agentogami.testing.db import run_async
from tests.capabilities.test_knowledge_ingest import OfflineWeb, ingest_api, public_dns, reply
from tests.fixtures.knowledge_corpora import (MESSY_CSV, csv_rows, long_page_html, persian_passages, site_urls)


def outline_api():
    import importlib
    return importlib.import_module("agentogami.capabilities.knowledge.outline")


def pages_in(line):
    import re
    return int(re.search(r"([\d,]+) pages?\b", line).group(1).replace(",", ""))


def entries_of(urls, noise=None):
    return [{"url": url, "noise": (noise or {}).get(url, []), "suggested": False} for url in urls]


# -- T05.59a: the site overview ------------------------------------------------------------------------------------------------

def test_a_1200_url_site_becomes_at_most_40_lines_and_every_count_is_exact():
    urls = site_urls(1200)
    assert len(set(urls)) == 1200
    lines = outline_api().site_overview(entries_of(urls))
    assert 5 <= len(lines) <= 40, lines
    assert lines[0].startswith("Site: https://shop.example") and "1,200 pages" in lines[0]
    # The counts are exact, found independently of the code under test: one line per first-level section.
    first = Counter()
    for url in urls:
        parts = [piece for piece in urlsplit(url).path.split("/") if piece]
        first["/" if len(parts) <= 1 else "/" + parts[0] + "/*"] += 1
    shown = {}
    for line in lines[1:]:
        if line.startswith("  ") or line.startswith("…"):
            continue
        shown[line.split()[0]] = pages_in(line)
    assert shown == dict(first), (shown, first)
    assert sum(shown.values()) == 1200


def test_the_pick_card_groups_pages_exactly_like_the_overview_the_brain_read():
    """05.59 page choice: the card the client ticks on is grouped by the same rule as the overview the brain was told, so
    "/blog 700 pages" on the card is the "/blog/* 700 pages" line the brain read. Every section is on the card, including the
    ones the overview folds into its last line, and the counts add up to the number of pages."""
    urls = site_urls(1200)
    sections = outline_api().site_sections(entries_of(urls))
    lines = outline_api().site_overview(entries_of(urls))
    shown = {line.split()[0]: pages_in(line) for line in lines[1:] if not line.startswith(("  ", "…"))}
    by_key = {("/" if section["route"] == "/" else section["route"] + "/*"): section["total"] for section in sections}
    assert {key: by_key[key] for key in shown} == shown, (shown, by_key)
    assert sum(by_key.values()) == 1200 and sum(len(section["pages"]) for section in sections) == 1200
    assert sections[0]["route"] == "/" or sections[0]["total"] >= sections[-1]["total"], "biggest first, like the overview"
    assert [page["url"] for section in sections for page in section["pages"] if section["route"] == "/blog"] == [
        url for url in urls if len([p for p in urlsplit(url).path.split("/") if p]) > 1 and urlsplit(url).path.split("/")[1] == "blog"]


def test_a_card_title_writes_known_acronyms_as_whole_words_in_latin_titles_only():
    slugs = {"ai-applications-in-business": "AI applications in business", "ai-agents": "AI agents", "what-is-mcp": "What is MCP",
             "llms-and-rag": "LLMs and RAG", "saas-pricing": "SaaS pricing", "gpt-5-guide": "GPT 5 guide", "faq": "FAQ",
             "api-ui-ux-seo-crm-pdf": "API UI UX SEO CRM PDF", "llm-memory": "LLM memory",
             "air-quality-main-rapid": "Air quality main rapid",          # only whole words: air, main and rapid are not acronyms
             "دما-ai-api": "دما ai api"}                                   # a title that does not start in Latin script is left alone
    pages = [{"url": f"https://x.example/s/{slug}", "noise": [], "suggested": False} for slug in slugs]
    [section] = outline_api().site_sections(pages)
    assert {page["url"].rsplit("/", 1)[1]: page["title"] for page in section["pages"]} == {
        slug: title for slug, title in slugs.items()}


def test_a_card_page_has_a_readable_title_a_decoded_path_and_nothing_that_can_be_html():
    pages = [{"url": "https://x.example/blog/how-to-bake-cake", "noise": [], "suggested": True},
             {"url": "https://x.example/fa/%D8%AF%D9%85%D8%A7-%D8%AF%D8%B1-%D9%87%D9%88%D8%B4", "noise": ["tags"], "suggested": False},
             {"url": "https://x.example/blog/<img src=x onerror=alert(1)>", "noise": [], "suggested": False},
             {"url": "https://x.example/", "noise": [], "suggested": False}]
    sections = {s["route"]: s for s in outline_api().site_sections(pages)}
    cake = sections["/blog"]["pages"][0]
    assert cake == {"url": "https://x.example/blog/how-to-bake-cake", "title": "How to bake cake", "path": "/blog/how-to-bake-cake",
                    "noise": [], "suggested": True}
    persian = sections["/fa"]["pages"][0]
    assert persian["title"] == "دما در هوش" and persian["path"] == "/fa/دما-در-هوش" and persian["noise"] == ["tags"]
    # a Latin title starts with a capital; Persian (no case) and a title that starts with a symbol are left as they are
    assert sections["/blog"]["pages"][1]["title"].startswith("<img") and persian["title"][0] == "د"
    assert sections["/"]["pages"][0]["title"] == "" and sections["/"]["pages"][0]["path"] == "/"
    assert sections["/blog"]["suggested"] == 1 and sections["/fa"]["suggested"] == 0


def test_the_overview_gives_example_titles_from_the_addresses_including_persian_slugs():
    lines = outline_api().site_overview(entries_of(site_urls(1200)))
    blog = next(line for line in lines if line.lstrip().startswith("/blog/*"))
    assert "how to bake cake" in blog                       # a readable title, not the raw slug
    persian = next(line for line in lines if line.lstrip().startswith("/fa/*"))
    assert "پرداخت و ارسال" in persian, persian               # the percent-encoded slug is read back as Persian
    assert "%D" not in persian and "\n" not in persian


def test_the_second_level_is_shown_under_its_section_while_there_is_room():
    lines = outline_api().site_overview(entries_of(site_urls(1200)))
    section = next(n for n, line in enumerate(lines) if line.startswith("/blog/*"))
    assert lines[section + 1].startswith("  /blog/20") and lines[section + 1].split()[0].endswith("/*")


def test_more_sections_than_lines_are_counted_in_one_last_line_never_dropped():
    urls = [f"https://wide.example/s{n:03d}/{k}/page" for n in range(120) for k in range(1 + n % 3)]
    lines = outline_api().site_overview(entries_of(urls))
    assert len(lines) <= 40
    rest = lines[-1]
    assert rest.startswith("…") and "more sections" in rest
    listed = sum(pages_in(line) for line in lines[1:-1] if not line.startswith("  "))
    hidden = int(rest.split("(")[1].split()[0].replace(",", ""))
    assert len(urls) == 240 and listed + hidden == 240


def test_the_overview_counts_what_is_probably_not_worth_reading_and_a_cut_list_says_so():
    urls = site_urls(60)
    noise = {urls[11]: ["tags"], urls[12]: ["tags"], urls[13]: ["login"]}
    lines = outline_api().site_overview(entries_of(urls, noise), truncated=True)
    assert "limit" in lines[0].lower()
    assert any("2 tags" in line and "1 login" in line for line in lines), lines
    assert outline_api().site_overview([]) == []


def test_propose_pages_returns_the_overview_first_so_a_cut_preview_still_shows_it(monkeypatch):
    api = ingest_api()
    from agentogami.adapters.http.web import WebFetcher, create_web_client
    public_dns(monkeypatch)
    urls = site_urls(1200, host="https://public.example")
    network = OfflineWeb(reply("User-agent: *\nAllow: /"),
        reply("<urlset>" + "".join(f"<url><loc>{url}</loc></url>" for url in urls) + "</urlset>", "application/xml"))

    async def scenario():
        async with create_web_client(network_backend=network) as client:
            discovery = api.PageDiscovery(WebFetcher(client), tokens_per_page=1000, price_per_million=2_000_000, currency="USD")
            return await discovery.propose_pages("https://public.example")
    plan = run_async(scenario())
    assert next(iter(plan)) == "overview" and 5 <= len(plan["overview"]) <= 40
    assert len(plan["pages"]) == 1200 and "1,200 pages" in plan["overview"][0]
    # what the brain's tool returns: the overview sits at the very start of the JSON text
    assert json.dumps(plan, ensure_ascii=False).startswith('{"overview": ["Site: https://public.example')


# -- T05.59b: the ingest outline -----------------------------------------------------------------------------------------------

def sources(n, section="docs", chars=2000, headings=("Intro", "Setup")):
    return [(f"https://x.example/{section}/page-{k}", f"Page {k}", "w" * chars, list(headings)) for k in range(n)]


def test_the_outline_names_title_size_and_headings_of_each_source_grouped_by_section():
    api = outline_api()
    entries = [("https://cafe.example/menu/hot", "Hot drinks", "x" * 1234, ["Hot drinks", "Espresso", "Tea"]),
               ("https://cafe.example/menu/cold", "Cold drinks", "y" * 99, ["Cold drinks"]),
               ("https://cafe.example/about", "About us", "z" * 40, []),
               ("policy.md", "policy.md", "# Returns\nOpening.\n\n## Refund window\n30 days.\n### Exceptions\nNone.\n#### too deep\n", ())]
    outline = api.ingest_outline(entries)
    text = "\n".join(outline["lines"])
    assert outline["sources"] == 4 and outline["characters"] == 1234 + 99 + 40 + len(entries[3][2])
    assert "/menu (2 sources, 1,333 characters)" in text
    assert "Hot drinks | 1,234 characters | Hot drinks; Espresso; Tea" in text
    assert "documents (1 source" in text and "Returns; Refund window; Exceptions" in text and "too deep" not in text
    assert "not_listed" not in outline
    # a page with no headings shows how it opens instead, so the brain is not blind to it
    assert "opens: z" in text


def test_a_csv_gives_its_columns_and_row_count():
    outline = outline_api().ingest_outline([("prices.csv", "prices.csv", MESSY_CSV, ()), ("big.csv", "big.csv", csv_rows(1204), ())])
    text = "\n".join(outline["lines"])
    assert "CSV, 6 rows, 7 columns: sku, name, price, stock, cost_price, supplier, notes" in text
    assert "CSV, 1,204 rows, 7 columns" in text
    broken = outline_api().ingest_outline([("odd.csv", "odd.csv", 'a,b\n"unclosed,field\n' + "x" * 200_000, ())])
    assert "CSV" in "\n".join(broken["lines"])          # a table that cannot be read as one is still named, never an error


def test_the_outline_is_capped_and_the_rest_is_counted_never_cut_silently():
    api = outline_api()
    entries = sources(120, "docs") + sources(60, "blog", chars=500) + sources(30, "faq", chars=100)
    outline = api.ingest_outline(entries)
    assert sum(len(line) + 1 for line in outline["lines"]) <= api.OUTLINE_CAP == 4000
    assert outline["sources"] == 210 and outline["characters"] == 120 * 2000 + 60 * 500 + 30 * 100
    left = outline["not_listed"]
    shown = sum(1 for line in outline["lines"] if line.startswith("  "))
    assert shown + left["sources"] == 210 and left["sources"] > 100
    assert left["characters"] > 0 and outline["lines"][-1].startswith("… ") and f"{left['sources']} more sources" in outline["lines"][-1]
    # every section keeps a sample, so the brain still sees the whole shape of what it read
    for section in ("/docs", "/blog", "/faq"):
        assert any(line.startswith(section) for line in outline["lines"]), section
    detail = {line.split("(")[0] for line in outline["lines"] if line.startswith("/")}
    assert detail == {"/docs ", "/blog ", "/faq "}


def test_an_outline_of_one_huge_source_with_hundreds_of_headings_stays_inside_the_cap():
    api = outline_api()
    huge = [("u" * 500, "t" * 500, "w" * 9000, ["h" * 300] * 400)] * 30
    outline = api.ingest_outline(huge)
    assert sum(len(line) + 1 for line in outline["lines"]) <= api.OUTLINE_CAP
    assert len(json.dumps(outline)) < 9_000


def test_persian_titles_and_headings_are_kept_as_text_and_sized_in_characters():
    text = "".join(persian_passages(20_000))
    outline = outline_api().ingest_outline([("https://shop.example.com/fa/پرداخت", "پرداخت و ارسال", text, ["روش پرداخت", "ارسال سفارش"])])
    joined = "\n".join(outline["lines"])
    assert "پرداخت و ارسال" in joined and "روش پرداخت; ارسال سفارش" in joined and f"{len(text):,} characters" in joined
    assert "\\u" not in json.dumps(outline, ensure_ascii=False)


def test_the_page_longer_than_the_embedding_window_is_outlined_whole_with_its_headings():
    from agentogami.capabilities.knowledge.ingest import _SelectedPageText, chunk_document
    html = long_page_html(chunks=100)
    parsed = _SelectedPageText()
    parsed.feed(html)
    text = " ".join(parsed.text)
    assert len(chunk_document("Shipping", text)) >= 100          # P64: far more than one embedding request can carry
    outline = outline_api().ingest_outline([("https://shop.example/policy", " ".join(parsed.titles), text, parsed.headings)])
    joined = "\n".join(outline["lines"])
    assert f"{len(text):,} characters" in joined and "Section 1" in joined and "Detail 1" in joined


def test_the_outline_never_raises_on_odd_input():
    api = outline_api()
    assert api.ingest_outline([]) == {"sources": 0, "characters": 0, "lines": []}
    odd = api.ingest_outline([("", "", "", None), ("a\x00b\nc", "t\x00\n\n", "x", [None, 5, "ok"])])
    assert odd["sources"] == 2 and all("\x00" not in line and "\n" not in line for line in odd["lines"])


# -- the opening of a document with no headings: the first substantive text, not a cover line -----------------------------------

PERSIAN_COVER = ("ریاست جمهوری\nمعاونت علمی و فناوری\n۱۴۰۲\n"
                 "این گزارش وضعیت فناوری های نوظهور و تاثیر آن ها بر انتخاب های استراتژیک کشور را بررسی می کند\n"
                 "و سه سناریوی آینده را با هم مقایسه می کند.\n")


def opening_of(text, name="report.pdf"):
    outline = outline_api().ingest_outline([(name, name, text, ())])
    [line] = [line for line in outline["lines"] if line.startswith("  ")]
    return line.split("| opens: ", 1)[1]


def test_a_persian_document_with_a_short_cover_opens_with_its_real_body():
    opening = opening_of(PERSIAN_COVER)
    assert opening.startswith("این گزارش وضعیت فناوری") and "سه سناریوی آینده" in opening
    assert "ریاست جمهوری" not in opening and "۱۴۰۲" not in opening       # the cover lines are skipped
    assert "\n" not in opening and len(opening) <= outline_api().OUTLINE_OPENING_CHARS == 300


def test_an_english_document_opens_with_its_first_substantive_lines_joined():
    text = "ACME\nv2\n\nAnnual report\n\nThis report explains how the company grew its revenue in 2024.\nIt also covers   the plan for 2025.\n"
    assert opening_of(text, "report.txt") == "This report explains how the company grew its revenue in 2024. It also covers the plan for 2025."


def test_the_opening_reads_persian_presentation_forms_and_arabic_letters_as_plain_persian():
    forms = "ﻓﻨﺎوري ﻧﺎﻧﻮ در ايران بـراساس تحليل"
    opening = opening_of("خانه\n" + forms)
    assert opening == "فناوری نانو در ایران براساس تحلیل"


def test_a_document_with_only_short_lines_opens_as_before_and_a_coverage_warning_is_not_the_topic():
    assert opening_of("Cover\nv2\n3\n", "a.txt") == "Cover"
    assert opening_of("x" * 400 + "\n", "b.txt") == "x" * 299 + "…"           # one long line is the preview, cut at 300
    warned = "[EXTRACTION COVERAGE WARNING: 3 of 9 pages have little or no readable text. Pages 1-3 are probably scanned.]\nShort\nThe real first paragraph of the document is here."
    assert opening_of(warned) == "The real first paragraph of the document is here."


def test_a_document_with_headings_is_unchanged_by_the_opening_rule():
    text = "Cover\n\n# Returns\nA long first paragraph that is certainly more than twenty-five characters.\n## Refund window\n30 days."
    outline = outline_api().ingest_outline([("policy.md", "policy.md", text, ())])
    line = next(line for line in outline["lines"] if line.startswith("  "))
    assert line.endswith("| Returns; Refund window") and "opens:" not in line


def test_twelve_long_documents_still_fit_the_cap_and_the_rest_is_counted():
    api = outline_api()
    body = "\n".join(f"Line {n} of a document whose paragraphs are long enough to be the topic of this document." for n in range(30))
    entries = [(f"doc-{k}.pdf", f"doc-{k}.pdf", body, ()) for k in range(12)]
    outline = api.ingest_outline(entries)
    assert sum(len(line) + 1 for line in outline["lines"]) <= api.OUTLINE_CAP == 4000
    shown = [line for line in outline["lines"] if line.startswith("  ")]
    assert len(shown) + outline.get("not_listed", {}).get("sources", 0) == 12
    assert all("| opens: Line 0 of a document" in line and len(line) < 460 for line in shown)
    assert len(shown) >= 8                                   # 8 documents of about 330 characters fit
    hostile = [("h.pdf", "h.pdf", ("a\n" * 5000) + "z" * 300_000, ())]
    assert "opens: a" in "\n".join(api.ingest_outline(hostile)["lines"])      # a long run of short lines falls back to the first
