"""04.85: bounded discovery, authenticated selection and governed ingestion."""
from __future__ import annotations

import importlib
import importlib.util
import socket
import io
import zipfile

import httpcore
import pytest

from agentogami.testing.db import run_async


def ingest_api():
    assert importlib.util.find_spec("agentogami.capabilities.knowledge.ingest") is not None, (
        "04.85 requires bounded knowledge ingestion")
    return importlib.import_module("agentogami.capabilities.knowledge.ingest")


class OfflineStream(httpcore.AsyncNetworkStream):
    def __init__(self, body, network):
        self.body, self.network = body, network

    async def read(self, max_bytes, timeout=None):
        part, self.body = self.body[:max_bytes], self.body[max_bytes:]
        return part

    async def write(self, data, timeout=None):
        self.network.writes.append(data)

    async def aclose(self):
        pass

    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        return self


class OfflineWeb(httpcore.AsyncNetworkBackend):
    def __init__(self, *responses):
        self.responses, self.connected, self.writes = list(responses), [], []

    async def connect_tcp(self, host, port, **kwargs):
        self.connected.append(host)
        assert self.responses, "unselected URL was fetched"
        return OfflineStream(self.responses.pop(0), self)

    async def connect_unix_socket(self, path, **kwargs):
        raise AssertionError("unexpected Unix socket")

    async def sleep(self, seconds):
        raise AssertionError("unexpected transport retry")


def reply(body, content_type="text/plain", status=200, headers=""):
    raw = body.encode()
    return (f"HTTP/1.1 {status} Offline\r\nContent-Type: {content_type}\r\n"
            f"Content-Length: {len(raw)}\r\nConnection: close\r\n{headers}\r\n").encode() + raw


def public_dns(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, *a, **kw: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))])


def test_knowledge_discovery_sitemap_tree_suggestions_are_only_advisory(monkeypatch):
    api = ingest_api()
    from agentogami.adapters.http.web import WebFetcher, create_web_client
    public_dns(monkeypatch)
    network = OfflineWeb(
        reply("User-agent: *\nDisallow: /private\nSitemap: https://public.example/map.xml"),
        reply('<sitemapindex><sitemap><loc>https://public.example/part.xml</loc></sitemap></sitemapindex>', "application/xml"),
        reply('<urlset>' + ''.join(f'<url><loc>https://public.example/{path}</loc></url>'
            for path in ("about", "tags/topic", "private", "login", "my-account/")) + '</urlset>', "application/xml"))

    async def scenario():
        async with create_web_client(network_backend=network) as client:
            discovery = api.PageDiscovery(WebFetcher(client), tokens_per_page=1000,
                price_per_million=2_000_000, currency="USD")
            proposal = await discovery.propose_pages("https://public.example", suggested=("https://public.example/about",))
        assert [page["url"] for page in proposal["pages"]] == [
            "https://public.example/about", "https://public.example/tags/topic", "https://public.example/login",
            "https://public.example/my-account/"]
        assert [page["suggested"] for page in proposal["pages"]] == [True, False, False, False]
        assert proposal["pages"][1]["noise"] == ["tags"]
        assert proposal["pages"][2]["noise"] == ["login"]
        assert proposal["pages"][3]["noise"] == ["login"]   # G1: a shop's account page is a sign-in page
        assert proposal["tree"]["children"]["tags"]["children"]["topic"]["url"] == "https://public.example/tags/topic"
        assert proposal["estimate"] == {"tokens": 1000, "amount": 2000, "currency": "USD", "estimated": True}
        assert len(network.connected) == 3
    run_async(scenario())


@pytest.mark.parametrize("format", ["txt", "md", "csv", "docx", "pdf", "binary"])
def test_document_ingest_types_and_binary_refusal(format):
    api = ingest_api()
    assert hasattr(api, "extract_document"), "04.85 must convert documents before indexing bytes"
    raw = b"Knowledge words"
    if format == "docx":
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as archive:
            archive.writestr("word/document.xml", '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                '<w:body><w:p><w:r><w:t>Knowledge words</w:t></w:r></w:p></w:body></w:document>')
        raw = out.getvalue()
    elif format == "pdf":
        from pypdf import PdfWriter
        from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
        writer = PdfWriter()
        page = writer.add_blank_page(width=200, height=200)
        font = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica")})
        page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})})
        stream = DecodedStreamObject()
        stream.set_data(b"BT /F1 12 Tf 20 100 Td (Knowledge words) Tj ET")
        page[NameObject("/Contents")] = writer._add_object(stream)
        out = io.BytesIO()
        writer.write(out)
        raw = out.getvalue()
    elif format == "csv":
        raw = b"Question,Answer\nMeaning,Knowledge words\n"
    elif format == "binary":
        raw = b"text prefix " * 1000 + b"\0binary after sniff window"
    async def scenario():
        if format == "binary":
            with pytest.raises(ValueError, match="binary"):
                await api.extract_document(raw, "disguised.txt")
        else:
            result = await api.extract_document(raw, "upload." + format)
            assert "Knowledge words" in result
    run_async(scenario())


def test_knowledge_chunks_have_bounded_overlap_and_title_position():
    api = ingest_api()
    assert hasattr(api, "chunk_document"), "04.85 requires contextual 400/80 chunks"
    text = "a" * 3000
    chunks = api.chunk_document("Page title", text)
    assert chunks == ["Page title\nChunk 1 of 3\n\n" + "a" * 1600,
        "Page title\nChunk 2 of 3\n\n" + "a" * 1600,
        "Page title\nChunk 3 of 3\n\n" + "a" * 440]


def _body(chunk):
    return chunk.split("\n\n", 1)[1]


def test_round_17_a_chunk_holds_whole_table_rows_and_lines_never_a_row_cut_in_half():
    """G3 run 3: chunks were a plain 1,600-byte window, so "EVD-2 | An unknown MUST be recorded as `unknown`, never as absent" reached
    the advisor as "... `unknown`, nev" and it answered that "that row is cut off" (its easy case failed in all three evaluations)."""
    api = ingest_api()
    rows = [f"| EVD-{n} | An unknown MUST be recorded as `unknown`, never as absent or \"no\". Row {n}, with words to fill the line. |"
            for n in range(80)]
    text = "### 7.2 Evidence integrity (EVD)\n\n| ID | Requirement |\n|---|---|\n" + "\n".join(rows) + "\n\nAfter the table."
    chunks = api.chunk_document("Requirements", text)
    assert len(chunks) > 2
    for chunk in chunks:
        body = _body(chunk)
        assert len(body.encode("utf-8")) <= 1600
        lines = body.split("\n")
        assert all(line in text.split("\n") for line in lines), "every line of a chunk is a whole line of the document"
    assert all(any(row in _body(chunk) for chunk in chunks) for row in rows), "every row is in some chunk, whole"
    assert [line for chunk in chunks for line in _body(chunk).split("\n")] and _body(chunks[-1]).endswith("After the table.")
    # the repeated lines between neighbours are the overlap: whole lines, and at most 320 bytes of them
    for before, after in zip(chunks, chunks[1:]):
        shared = [line for line in _body(after).split("\n") if line in _body(before).split("\n")]
        assert len("\n".join(shared).encode("utf-8")) <= 320 and _body(after).split("\n")[len(shared):], "and new text follows it"


def test_round_17_a_line_longer_than_a_chunk_is_cut_at_a_word_and_no_text_is_lost_or_split_inside_a_letter():
    api = ingest_api()
    long_line = " ".join(f"word{n}" for n in range(900))           # one 5 KB line, as a web page's text is
    chunks = api.chunk_document("Page", long_line)
    assert len(chunks) >= 4
    for chunk in chunks:
        body = _body(chunk)
        assert len(body.encode("utf-8")) <= 1600 and body[0] != " " and body[-1] in " 0123456789"
        assert all(word.startswith("word") for word in body.split()), "no word is cut"
    assert {word for chunk in chunks for word in _body(chunk).split()} == set(long_line.split())
    persian = ("این یک جمله فارسی است " * 400).strip()              # two bytes a letter: the budget is bytes, the cut is a character
    for chunk in api.chunk_document("صفحه", persian):
        assert len(_body(chunk).encode("utf-8")) <= 1600 and set(_body(chunk).split()) <= set(persian.split())


def test_round_17_a_trailing_newline_never_makes_an_empty_chunk_or_one_that_holds_only_the_overlap():
    """Review of round 17: a blank line counted as new text, so `"x"*3000 + "\\n"` ended with an empty 4th chunk, and 16 lines of 99 characters
    (100 bytes each with the newline, exactly one chunk) followed by the file's final newline ended with a chunk holding only the overlap."""
    api = ingest_api()
    chunks = api.chunk_document("T", "x" * 3000 + "\n")
    assert [len(_body(chunk)) for chunk in chunks] == [1600, 1600, 440], 'no empty 4th chunk'
    text = "\n".join("x" * 99 for _ in range(16)) + "\n"
    chunks = api.chunk_document("T", text)
    assert len(chunks) == 1 and _body(chunks[0]).count("x" * 99) == 16, 'no chunk holding only overlap'
    for chunk in api.chunk_document("T", "a\n\n  \n" + "b" * 1700 + "\n   \n"):
        assert _body(chunk).strip(), 'no whitespace-only chunk'


def _check_chunks(api, text):
    """The invariants of `chunk_document` on any text: every chunk within the byte budget, none blank, none holding only the overlap, and every
    non-blank line of the text in some chunk."""
    chunks = [_body(chunk) for chunk in api.chunk_document("T", text)]
    lines = [line for line in text.split("\n") if line.strip()]
    for index, body in enumerate(chunks):
        assert len(body.encode("utf-8")) <= 1600, (index, len(body.encode("utf-8")))
        assert body.strip(), index
        if index and len(body.encode("utf-8")) < 1600 and all(len(line.encode("utf-8")) < 1600 for line in body.split("\n")):
            before = set(chunks[index - 1].split("\n"))
            assert any(line.strip() and line not in before for line in body.split("\n")), (index, "only overlap")
    joined = "\n".join(chunks)
    for line in lines:
        assert line in joined or any(line[:40] in body for body in chunks), line[:30]
    return chunks


def test_round_17e_blank_runs_never_grow_a_chunk_past_the_budget_and_never_make_one_of_overlap_or_whitespace():
    """Reviewer probe at 0d97e89d: 3000 blank lines + "hello" gave one chunk of 3,005 bytes, 50 lines of 100 spaces + "hello" 5,055, and 20 text lines
    + 60 space lines + "end" a chunk of 5,558. Extracted PDF and HTML text has such runs."""
    import random
    api = ingest_api()
    chunks = _check_chunks(api, "\n" * 3000 + "hello")
    assert chunks == ["hello"] or chunks[-1].endswith("hello")
    chunks = _check_chunks(api, "\n".join([" " * 100] * 50) + "\nhello")
    assert chunks[-1].endswith("hello")
    text = "\n".join(f"line {n:02d} " + "t" * 70 for n in range(20)) + "\n" + "\n".join([" " * 100] * 60) + "\nend"
    chunks = _check_chunks(api, text)
    assert chunks[-1].endswith("end") and "line 19" in chunks[-1] or "line 19" in chunks[-2]
    rng = random.Random(1757)
    for trial in range(40):
        pieces = []
        for n in range(rng.randint(1, 60)):
            kind = rng.choice(("text", "text", "blank", "spaces", "long"))
            pieces.append({"text": f"t{trial}-{n} " + "w" * rng.randint(0, 150), "blank": "", "spaces": " " * rng.randint(1, 200),
                           "long": f"L{trial}-{n} " + "word " * rng.randint(300, 500)}[kind])
        if any(piece.strip() for piece in pieces):
            _check_chunks(api, "\n".join(pieces) + rng.choice(("", "\n", "\n\n")))


@pytest.mark.parametrize("case", ["selected", "unticked", "robots", "redirect"])
def test_ingest_fetches_only_ticked_urls_and_guards_addresses(monkeypatch, case):
    api = ingest_api()
    assert hasattr(api, "SelectedPages"), "04.85 must gate each page and redirect by the client tick list"
    from agentogami.adapters.http.web import WebFetcher, WebRequestRefused, create_web_client
    public_dns(monkeypatch)
    selected = "https://public.example/private" if case == "robots" else "https://public.example/chosen"
    network = OfflineWeb(reply("User-agent: *\nDisallow: /private"), reply(
        "" if case == "redirect" else "<title>Chosen</title><p>chosen body</p>", "text/html",
        status=302 if case == "redirect" else 200,
        headers="Location: http://169.254.169.254/latest\r\n" if case == "redirect" else ""))
    async def scenario():
        async with create_web_client(network_backend=network) as client:
            reader = api.SelectedPages(WebFetcher(client), [selected])
            if case == "selected":
                result = await reader.read(selected)
                assert result == {"title": "Chosen", "text": "Chosen chosen body", "url": selected, "headings": [], "heading_lines": []}
                assert len(network.connected) == 2
            else:
                with pytest.raises(WebRequestRefused):
                    await reader.read("https://public.example/unticked" if case == "unticked" else selected)
                assert len(network.connected) == {"unticked": 0, "robots": 1, "redirect": 2}[case]
    run_async(scenario())


def test_knowledge_ingest_adapter_requires_dispatch_and_marks_external_text_untrusted():
    assert importlib.util.find_spec("agentogami.capabilities.knowledge.adapter") is not None, "04.85 needs dispatched ingestion tools"
    from agentogami.capabilities.knowledge.adapter import make_knowledge_tools
    from agentogami.contracts import GuardViolation, EffectClass
    from pydantic_ai import RunContext
    from pydantic_ai.usage import RunUsage
    parts = make_knowledge_tools(None, None)
    [binding] = parts.toolsets
    assert {tool.name for tool in binding.specs} == {"propose_pages", "ingest_pages", "ingest_document", "remove_source"}
    assert all(tool.untrusted for tool in binding.specs)
    writes = [tool for tool in binding.specs if tool.name != "propose_pages"]
    assert all(tool.effect is EffectClass.WRITE_UNSAFE for tool in writes)
    assert all(tool.resolve_resource is not None for tool in writes), "knowledge writes require the index resource conflict key"
    async def scenario():
        for tool in binding.toolset.tools.values():
            with pytest.raises(GuardViolation, match="dispatch authorized"):
                await tool.function(RunContext(deps=None, model=None, usage=RunUsage(), run_id="not-owned"))
    run_async(scenario())


def test_knowledge_discovery_sends_the_agent_used_for_robots_and_refuses_xml_entities(monkeypatch):
    """A sitemap with a document type is never parsed (no entity is expanded); G6: it is then an unusable map, not a failed
    discovery, so the site's own links are read and the result says the sitemap could not be used."""
    api = ingest_api()
    from agentogami.adapters.http.web import WebFetcher, create_web_client
    public_dns(monkeypatch)
    network = OfflineWeb(reply("User-agent: *\nDisallow: /private"),
        reply('<!DOCTYPE urlset [<!ENTITY page "https://public.example/injected">]>'
            '<urlset><url><loc>&page;</loc></url></urlset>', "application/xml"),
        *(reply("", status=404) for _ in range(3)),
        reply('<a href="/one">One</a>', "text/html"))
    async def scenario():
        async with create_web_client(network_backend=network) as client:
            discovery = api.PageDiscovery(WebFetcher(client), tokens_per_page=1000, price_per_million=2_000_000, currency="USD")
            proposal = await discovery.propose_pages("https://public.example/")
        assert [page["url"] for page in proposal["pages"]] == ["https://public.example/", "https://public.example/one"]
        assert proposal["source"] == "links" and "could not be used" in proposal["note"]
        assert b"User-Agent: agentogami-crawler\r\n" in b"".join(network.writes)
    run_async(scenario())


def test_knowledge_uncertain_commit_remains_unresolved_in_job_truth():
    import agentogami.hosts.knowledge as host
    from agentogami.contracts import StateUnavailable
    assert hasattr(host, "failure_state"), "04.85 cannot label an uncertain COMMIT as a known failure"
    assert host.failure_state(StateUnavailable(commit_unknown=True)) == "unresolved"
    assert host.failure_state(StateUnavailable(commit_unknown=False)) == "failed"


def test_knowledge_launched_renderer_unknown_is_not_a_replayable_failed_job():
    import agentogami.hosts.knowledge as host
    from agentogami.adapters.renderer_policy import RenderOutcomeUnknown
    assert host.failure_state(RenderOutcomeUnknown()) == "unresolved"


def test_w5_f2_a_web_pages_text_has_a_line_per_block_so_a_table_row_is_one_line(monkeypatch):
    """W5 F2: a page's text was `" ".join` of its text nodes, one line, so the whole-line chunker cut a table in the middle of a
    row. A line ends at the end of a row, a paragraph, a list item or a heading, and at a <br>; the cells of a row, and inline
    tags inside a paragraph, stay on one line. Plant: the old one-line text."""
    api = ingest_api()
    from agentogami.adapters.http.web import WebFetcher, create_web_client
    public_dns(monkeypatch)
    url = "https://public.example/pricing"
    network = OfflineWeb(reply("User-agent: *\nDisallow:"), reply(
        "<html><head><title>Pricing</title></head><body><h1>Plans</h1><p>Prices in <b>rials</b>.</p>"
        "<table><tr><th>Plan</th><th>Price</th></tr><tr><td>Basic</td><td>1,000</td></tr><tr><td>Pro</td><td>2,000</td></tr></table>"
        "<ul><li>Support</li><li>Updates</li></ul><p>Open daily<br>9 to 5</p><p></p></body></html>", "text/html"))
    async def scenario():
        async with create_web_client(network_backend=network) as client:
            page = await api.SelectedPages(WebFetcher(client), [url]).read(url)
            assert page["text"] == "Pricing Plans\nPrices in rials .\nPlan Price\nBasic 1,000\nPro 2,000\nSupport\nUpdates\nOpen daily\n9 to 5"
            assert page["title"] == "Pricing" and page["headings"] == ["Plans"]
    run_async(scenario())


@pytest.mark.parametrize(("html", "lines"), [
    # A row stays one line whatever its cells hold (review of F2)
    ("<table><tr><td><p>Basic</p></td><td><p>1,000</p></td></tr><tr><td><p>Pro</p></td><td><p>2,000</p></td></tr></table>",
     "Basic 1,000\nPro 2,000"),
    ("<table><tr><td>Open<br>daily</td><td>9-5</td></tr><tr><td>Closed</td><td>Sun</td></tr></table>",
     "Open daily 9-5\nClosed Sun"),
    ("<table><tr><td>Open\ndaily</td><td>9-5</td></tr></table>", "Open daily 9-5"),
    ("<table><tr><td><ul><li>One</li><li>Two</li></ul></td><td>Tail</td></tr></table>", "One Two Tail"),
    # Omitted end tags close at the next start
    ("<table><tr><td>a<td>b<tr><td>c<td>d</table><p>after", "a b\nc d\nafter"),
    ("<ul><li>a<li>b<li>c</ul>", "a\nb\nc"),
    ("<p>one<p>two<p>three", "one\ntwo\nthree"),
    # Nested lists, and what the first version already held
    ("<ul><li>a<ul><li>b</li></ul></li><li>c</li></ul>", "a\nb\nc"),
    ("<h2>Plans</h2>text <b>bold</b><br>next", "Plans\ntext bold\nnext"),
    # A page with no block tags keeps the old one-line text
    ("<html><head><title>Plain</title></head><body>Hello <b>big</b> world <i>today</i></body></html>",
     "Plain Hello big world today"),
], ids=["p-in-cells", "br-in-cell", "newline-in-cell", "list-in-cell", "omitted-tr-td", "omitted-li", "omitted-p", "nested-li",
        "heading-and-br", "no-block-tags"])
def test_w5_f2_review_a_row_stays_one_line_and_a_missing_end_tag_still_breaks(html, lines):
    from agentogami.capabilities.knowledge.ingest import _SelectedPageText
    parsed = _SelectedPageText()
    parsed.feed(html)
    parsed.close()
    assert parsed.lines() == lines


def _page_lines(html):
    from agentogami.capabilities.knowledge.ingest import _SelectedPageText
    parsed = _SelectedPageText()
    parsed.feed(html)
    parsed.close()
    return parsed.lines()


@pytest.mark.parametrize(("html", "lines"), [
    # A layout table that holds a whole page: a heading in the row makes it a page, not a row
    ("<table><tr><td><h1>About us</h1><p>We sell bread.</p><p>Opening hours: 8-18.</p><ul><li>Rye</li><li>Wheat</li></ul></td></tr></table>",
     "About us\nWe sell bread.\nOpening hours: 8-18.\nRye\nWheat"),
    # A nested table makes the outer row a layout too
    ("<table><tr><td><p>x</p><table><tr><td>y</td><td>w</td></tr></table><p>z</p></td></tr></table>", "x\ny w\nz"),
    # A row that is short and has no heading stays one line (the review of F2's own cases)
    ("<table><tr><td><p>Basic</p></td><td><p>1,000</p></td></tr></table>", "Basic 1,000"),
], ids=["layout-table-with-heading", "nested-table", "row-of-paragraphs"])
def test_w5_f2_a_layout_table_is_not_one_line(html, lines):
    assert _page_lines(html) == lines


def test_w5_f2_a_row_longer_than_a_chunk_breaks_at_its_blocks():
    from agentogami.capabilities.knowledge.ingest import CHUNK_BYTES
    paragraphs = [f"Paragraph number {n} of a long layout cell with some words to fill it." for n in range(40)]
    assert sum(len(p) for p in paragraphs) > CHUNK_BYTES
    html = "<table><tr><td>" + "".join(f"<p>{p}</p>" for p in paragraphs) + "</td></tr></table><p>after</p>"
    assert _page_lines(html) == "\n".join(paragraphs + ["after"])


def test_w5_f2_a_stray_tr_without_an_end_tag_does_not_merge_every_later_paragraph():
    from agentogami.capabilities.knowledge.ingest import CHUNK_BYTES
    paragraphs = [f"Paragraph number {n} after a stray row tag, with some words to fill it up." for n in range(40)]
    assert sum(len(p) for p in paragraphs) > CHUNK_BYTES
    html = "<tr><td>Intro</td>" + "".join(f"<p>{p}</p>" for p in paragraphs)   # no </tr>, no </table>, the document just ends
    assert _page_lines(html) == "\n".join(["Intro"] + paragraphs)


def test_w5_f2_a_row_ends_at_the_end_of_its_table_and_at_the_end_of_the_document():
    assert _page_lines("<table><tr><td>a<td>b</table><p>after") == "a b\nafter"
    assert _page_lines("<table><tr><td>a<td>b") == "a b"


@pytest.mark.parametrize("body", ["", "<p>Useful support text</p>"])
def test_knowledge_titled_script_page_requires_actual_body_text(monkeypatch, body):
    api = ingest_api()
    from agentogami.adapters.http.web import WebFetcher, create_web_client
    public_dns(monkeypatch)
    url = "https://public.example/support"
    network = OfflineWeb(reply("User-agent: *\nDisallow:"), reply(
        '<html><head><title>Support</title></head><body><div id="root"></div>'
        + body + '<script src="app.js"></script></body></html>', "text/html"))
    async def scenario():
        async with create_web_client(network_backend=network) as client:
            reader = api.SelectedPages(WebFetcher(client), [url])
            if not body:
                with pytest.raises(api.RendererUnavailable, match="Guarded script rendering"):
                    await reader.read(url)
            else:
                assert await reader.read(url) == {"title": "Support", "text": "Support Useful support text", "url": url, "headings": [], "heading_lines": []}
        assert len(network.connected) == 2, "no renderer request is authorized"
    run_async(scenario())


@pytest.mark.parametrize("target", ["selected", "unticked"])
def test_knowledge_script_renderer_uses_same_selection_robots_and_text_extraction(monkeypatch, target):
    api = ingest_api()
    from agentogami.adapters.http.web import WebFetcher, WebRequestRefused, create_web_client
    public_dns(monkeypatch)
    url = "https://public.example/chosen"
    network = OfflineWeb(reply("User-agent: *\nDisallow: /private"), reply(
        "<title>Before render</title><script src='app.js'></script>", "text/html"))
    calls = []
    class FixedRendererTransport:
        async def render(self, selected, *, before_request):
            calls.append(selected)
            before_request(selected)
            return {"url": url if target == "selected" else "https://public.example/unticked",
                "html": "<title>Rendered</title><p>usable words</p><script>ignore this</script>",
                "title": "untrusted alternate projection"}
    async def scenario():
        async with create_web_client(network_backend=network) as client:
            reader = api.SelectedPages(WebFetcher(client), [url], renderer=FixedRendererTransport())
            if target == "unticked":
                with pytest.raises(WebRequestRefused):
                    await reader.read(url)
            else:
                assert await reader.read(url) == {"url": url, "title": "Rendered", "text": "Rendered usable words", "headings": [], "heading_lines": []}
        assert calls == [url]
        assert len(network.connected) == 2
    run_async(scenario())


@pytest.mark.parametrize("source", ["homepage", "sitemap-cap", "metadata", "rebind", "robots-error"])
def test_knowledge_discovery_fetch_bounds_and_private_connection_refusal(monkeypatch, source):
    api = ingest_api()
    from agentogami.adapters.http.web import WebFetcher, WebRequestRefused, create_web_client
    public_dns(monkeypatch)
    if source == "homepage":
        network = OfflineWeb(reply("", status=404), *(reply("", status=404) for _ in range(4)),
            reply('<a href="/one">One</a><a href="https://foreign.example/two">Two</a>', "text/html"))
    elif source == "sitemap-cap":
        network = OfflineWeb(reply(""), reply('<urlset>' + ''.join(
            f'<url><loc>https://public.example/{n}</loc></url>' for n in range(3005)) + '</urlset>', "application/xml"))
    elif source == "robots-error":
        network = OfflineWeb(reply("private diagnostics", status=503))
    else:
        location = "http://169.254.169.254/latest" if source == "metadata" else "https://rebind.example/"
        network = OfflineWeb(reply("", status=302, headers=f"Location: {location}\r\n"))
        if source == "rebind":
            calls = []
            def dns(host, port, *args, **kw):
                calls.append(host)
                address = "93.184.216.34" if len(calls) == 1 else "10.0.0.1"
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))]
            monkeypatch.setattr(socket, "getaddrinfo", dns)

    async def scenario():
        async with create_web_client(network_backend=network) as client:
            discovery = api.PageDiscovery(WebFetcher(client), tokens_per_page=1000,
                price_per_million=2_000_000, currency="USD")
            if source in ("metadata", "rebind", "robots-error"):
                with pytest.raises(WebRequestRefused):
                    await discovery.propose_pages("https://public.example/")
                assert len(network.connected) == (0 if source == "rebind" else 1)
                return
            proposal = await discovery.propose_pages("https://public.example/")
            if source == "homepage":
                assert [page["url"] for page in proposal["pages"]] == ["https://public.example/", "https://public.example/one"]
                assert len(network.connected) == 6
            else:
                assert len(proposal["pages"]) == 3000
                assert proposal["truncated"]
                assert len(network.connected) == 2
    run_async(scenario())


# ---- G6 gap 1: a sitemap that lives on another site never fails page discovery --------------------------------------
#
# The real case: robots.txt names a sitemap on another origin (a 404 there), and the site's own /sitemap.xml is an index whose
# only entry is also on that other origin, while every page is served by the site itself. Discovery must follow the site's
# own links instead, say so, and never send one request to the other origin.


class SiteStream(httpcore.AsyncNetworkStream):
    def __init__(self, site):
        self.site, self.pending, self.body = site, b"", b""

    async def read(self, max_bytes, timeout=None):
        part, self.body = self.body[:max_bytes], self.body[max_bytes:]
        return part

    async def write(self, data, timeout=None):
        self.pending += data
        if b"\r\n\r\n" not in self.pending:
            return
        head, self.pending = self.pending.decode("latin-1").split("\r\n"), b""
        host = next(line.split(":", 1)[1].strip() for line in head if line.lower().startswith("host:"))
        self.site.requests.append((host, head[0].split(" ")[1]))
        self.body = self.site.answer(host, head[0].split(" ")[1])

    async def aclose(self):
        pass

    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        return self


class RoutedWeb(httpcore.AsyncNetworkBackend):
    """Answers each request by its Host and path from `pages`; anything not listed is a 404. Records every request."""
    def __init__(self, pages):
        self.pages, self.requests = pages, []

    def answer(self, host, path):
        found = self.pages.get((host, path))
        if found is None:
            return reply("", status=404)
        if isinstance(found, bytes):
            return found
        body, kind = found
        return reply(body, kind)

    async def connect_tcp(self, host, port, **kwargs):
        return SiteStream(self)

    async def connect_unix_socket(self, path, **kwargs):
        raise AssertionError("unexpected Unix socket")

    async def sleep(self, seconds):
        raise AssertionError("unexpected transport retry")

    def hosts(self):
        return {host for host, _ in self.requests}


SITE, OTHER = "shop.example", "other.example"
HOME = ("<html><body><a href='/about'>About</a><a href='/menu'>Menu</a><a href='https://" + OTHER + "/away'>Away</a>"
        "<a href='/private/x'>Private</a><a href='mailto:a@b.example'>Mail</a></body></html>", "text/html")
CRAWLED = [f"https://{SITE}/", f"https://{SITE}/about", f"https://{SITE}/menu"]


def sitemap_index(*locs):
    return ("<sitemapindex>" + "".join(f"<sitemap><loc>{loc}</loc></sitemap>" for loc in locs) + "</sitemapindex>", "application/xml")


def urlset(*locs):
    return ("<urlset>" + "".join(f"<url><loc>{loc}</loc></url>" for loc in locs) + "</urlset>", "application/xml")


def discover(monkeypatch, pages):
    api = ingest_api()
    from agentogami.adapters.http.web import WebFetcher, create_web_client
    public_dns(monkeypatch)
    network = RoutedWeb(pages)

    async def scenario():
        async with create_web_client(network_backend=network) as client:
            discovery = api.PageDiscovery(WebFetcher(client), tokens_per_page=1000, price_per_million=2_000_000, currency="USD")
            return await discovery.propose_pages(f"https://{SITE}/")
    return run_async(scenario()), network


ROBOTS = ("User-agent: *\nDisallow: /private\n", "text/plain")


@pytest.mark.parametrize("case", ["robots-sitemap-elsewhere", "index-entry-elsewhere", "sitemap-missing", "sitemap-broken",
                                  "sitemap-server-error", "sitemap-empty", "sitemap-pages-elsewhere", "sitemap-doctype"])
def test_a_missing_broken_or_foreign_sitemap_falls_back_to_the_sites_own_links(monkeypatch, case):
    robots = ROBOTS[0]
    pages = {(SITE, "/"): HOME}
    if case == "robots-sitemap-elsewhere":
        robots += f"Sitemap: https://{OTHER}/sitemap.xml\n"
    elif case == "index-entry-elsewhere":
        pages[(SITE, "/sitemap.xml")] = sitemap_index(f"https://{OTHER}/sitemaps/static.xml")
    elif case == "sitemap-broken":
        pages[(SITE, "/sitemap.xml")] = ("<html><body>An app shell</body></html", "application/xml")
    elif case == "sitemap-server-error":
        pages[(SITE, "/sitemap.xml")] = reply("oops", status=500)
    elif case == "sitemap-empty":
        pages[(SITE, "/sitemap.xml")] = urlset()
    elif case == "sitemap-pages-elsewhere":
        pages[(SITE, "/sitemap.xml")] = urlset(f"https://{OTHER}/a", f"https://{OTHER}/b")
    elif case == "sitemap-doctype":
        pages[(SITE, "/sitemap.xml")] = ('<!DOCTYPE urlset [<!ENTITY page "https://' + SITE + '/injected">]>'
                                         '<urlset><url><loc>&page;</loc></url></urlset>', "application/xml")
    pages[(SITE, "/robots.txt")] = (robots, "text/plain")
    if case == "robots-sitemap-elsewhere":
        pages[(OTHER, "/sitemap.xml")] = reply("gone", status=404)    # a real answer, if it were ever asked for
    proposal, network = discover(monkeypatch, pages)
    assert [page["url"] for page in proposal["pages"]] == CRAWLED, "the pages come from following the links"
    assert proposal["source"] == "links" and not proposal["truncated"]
    assert OTHER not in network.hosts(), "no request ever goes to the other site"
    assert (SITE, "/private/x") not in network.requests and all(page["url"] != f"https://{SITE}/injected" for page in proposal["pages"])
    assert proposal["note"].endswith("so the pages were found by following links.")
    if case in ("robots-sitemap-elsewhere", "index-entry-elsewhere", "sitemap-pages-elsewhere"):
        assert "points to another site" in proposal["note"]
    elif case == "sitemap-missing":
        assert "no sitemap" in proposal["note"]


def test_a_site_with_no_sitemap_names_that_in_the_note(monkeypatch):
    proposal, network = discover(monkeypatch, {(SITE, "/robots.txt"): ROBOTS, (SITE, "/"): HOME})
    assert [page["url"] for page in proposal["pages"]] == CRAWLED
    assert proposal["source"] == "links" and proposal["note"] == (
        "The site has no sitemap, so the pages were found by following links.")


def test_a_same_origin_sitemap_still_wins_and_the_home_page_is_not_crawled(monkeypatch):
    robots = ROBOTS[0] + f"Sitemap: https://{SITE}/map.xml\n"
    proposal, network = discover(monkeypatch, {
        (SITE, "/robots.txt"): (robots, "text/plain"),
        (SITE, "/map.xml"): sitemap_index(f"https://{SITE}/part.xml"),
        (SITE, "/part.xml"): urlset(f"https://{SITE}/about", f"https://{SITE}/menu", f"https://{OTHER}/away"),
        (SITE, "/"): HOME})
    assert [page["url"] for page in proposal["pages"]] == [f"https://{SITE}/about", f"https://{SITE}/menu"]
    assert proposal["source"] == "sitemap" and proposal["note"] == ""
    assert (SITE, "/") not in network.requests, "a working sitemap is not followed by a crawl"
    assert OTHER not in network.hosts()


def test_an_index_with_one_foreign_and_one_own_entry_uses_the_own_entry_and_never_asks_the_foreign_one(monkeypatch):
    proposal, network = discover(monkeypatch, {
        (SITE, "/robots.txt"): ROBOTS,
        (SITE, "/sitemap.xml"): sitemap_index(f"https://{OTHER}/sitemaps/static.xml", f"https://{SITE}/part.xml"),
        (SITE, "/part.xml"): urlset(f"https://{SITE}/about"),
        (OTHER, "/sitemaps/static.xml"): urlset(f"https://{OTHER}/x"), (SITE, "/"): HOME})
    assert [page["url"] for page in proposal["pages"]] == [f"https://{SITE}/about"] and proposal["source"] == "sitemap"
    assert OTHER not in network.hosts()


def test_a_site_that_cannot_be_reached_still_refuses_discovery(monkeypatch):
    from agentogami.adapters.http.web import WebRequestRefused
    with pytest.raises(WebRequestRefused):
        discover(monkeypatch, {(SITE, "/robots.txt"): reply("down", status=503)})
    with pytest.raises(WebRequestRefused):      # the start page itself is the one thing that must answer
        discover(monkeypatch, {(SITE, "/robots.txt"): ROBOTS, (SITE, "/"): reply("down", status=500)})
