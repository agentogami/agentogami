"""A chosen page that gives no text without JavaScript is read once by the WaterCrawl scrape the
deployment already has for web_fetch, under the plain reader's guards, and the pages so read are counted on the reading.

Offline: one `httpx.MockTransport` plays the public site and WaterCrawl (the seam of tests/capabilities/test_web_fallback.py); DNS
is the test resolver of tests/adapters/test_web_fetch.py. The WaterCrawl key is a synthetic value from a fake resolver.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "adapters"))
from test_web_fetch import resolver  # noqa: E402
from test_web_tools import Secrets  # noqa: E402

from agentogami.adapters.http.web import WebFetcher, WebRequestRefused
from agentogami.capabilities.knowledge.ingest import (MAX_RENDERED_PAGES, PageSkipped, RendererUnavailable, SelectedPages,
                                                    skip_reason)
from agentogami.contracts import SecretErrorKind, SecretUnavailable
from agentogami.hosts.knowledge_wiring import WaterCrawlPages

KEY = "synthetic-watercrawl-key"
UUID = "9b494ef0-a619-4df4-9782-98c8db4a46e5"
CHOSEN = "https://public.example/pricing"
JS_ONLY = b"<html><head><title>Pricing</title><script src='/app.js'></script></head><body><div id='root'></div></body></html>"


def sse(*events):
    return ("".join("data: " + json.dumps(event) + "\n\n" for event in events)).encode()


def scraped(markdown="# Pricing\nThe basic plan costs 10 dollars a month.", title="Pricing", url=None):
    data = {"result": {"markdown": markdown, "metadata": {"title": title}}}
    if url is not None:
        data["url"] = url
    return sse({"type": "state", "data": {"status": "running"}}, {"type": "result", "data": data},
               {"type": "state", "data": {"status": "finished"}})


class Web:
    """The public site and WaterCrawl. `pages` maps a path to (status, content type, body, extra headers)."""

    def __init__(self, pages=None, scrape=None, delay_s=0.0):
        self.pages = pages or {}
        self.scrape = scrape if scrape is not None else (200, scraped())
        self.delay_s = delay_s
        self.requests = []

    async def __call__(self, request):
        self.requests.append(request)
        if request.url.host == "provider.example":
            assert request.headers["x-api-key"] == KEY
            if request.method == "POST" and request.url.path == "/api/v1/core/crawl-requests/":
                return httpx.Response(201, json={"uuid": UUID})
            if request.method == "GET" and request.url.path == f"/api/v1/core/crawl-requests/{UUID}/status/":
                if self.delay_s:
                    await asyncio.sleep(self.delay_s)
                status, body = self.scrape
                return httpx.Response(status, content=body, headers={"content-type": "text/event-stream"})
            raise AssertionError(f"unexpected WaterCrawl call {request.method} {request.url}")
        if request.url.path == "/robots.txt":
            return httpx.Response(200, content=b"User-agent: *\nDisallow: /private", headers={"content-type": "text/plain"})
        status, content_type, body, headers = self.pages.get(request.url.path, (200, "text/html", JS_ONLY, {}))
        return httpx.Response(status, content=body, headers={"content-type": content_type, **headers})

    def scrapes(self):
        """The page addresses handed to WaterCrawl, one per crawl request."""
        return [json.loads(request.content)["url"] for request in self.requests
                if request.url.host == "provider.example" and request.method == "POST"]


class NoKey(Secrets):
    async def resolve(self, ref):
        if ref.secret == "WATERCRAWL_API_KEY":
            raise SecretUnavailable(ref.secret, SecretErrorKind.NOT_CONFIGURED)
        return await super().resolve(ref)


def reader_for(web, urls=(CHOSEN,), secrets=None, timeout_s=5.0):
    client = httpx.AsyncClient(transport=httpx.MockTransport(web))
    scraper = WaterCrawlPages(client, secret=(secrets or Secrets(origin="https://provider.example", credential=KEY)).resolve,
                              env="test", timeout_s=timeout_s)
    return SelectedPages(WebFetcher(client), list(urls), scraper=scraper)


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def public_dns(monkeypatch):
    resolver(monkeypatch, [["93.184.216.34"]] * 64)


def test_a_chosen_page_built_by_javascript_is_read_once_by_the_rendering_service_and_marked():
    web = Web()
    reader = reader_for(web)
    page = run(reader.read(CHOSEN))
    assert page == {"title": "Pricing", "text": "# Pricing\nThe basic plan costs 10 dollars a month.", "url": CHOSEN,
                    "headings": [], "heading_lines": [], "rendered": True}
    assert web.scrapes() == [CHOSEN], "the chosen address, once: one crawl request and one status read"
    assert [r.method for r in web.requests if r.url.host == "provider.example"] == ["POST", "GET"]
    assert reader.rendered == 1, "one paid page, counted on the reading"


def test_a_page_our_reader_can_read_is_never_sent_to_the_paid_service():
    web = Web(pages={"/pricing": (200, "text/html", b"<title>Pricing</title><p>Basic plan, 10 dollars.</p><script></script>", {})})
    reader = reader_for(web)
    assert run(reader.read(CHOSEN))["text"] == "Pricing Basic plan, 10 dollars."
    assert web.scrapes() == [] and reader.rendered == 0


def test_without_a_watercrawl_key_the_page_keeps_its_needs_a_browser_reason_and_nothing_is_sent():
    web = Web()
    reader = reader_for(web, secrets=NoKey(origin="https://provider.example"))
    with pytest.raises(RendererUnavailable) as caught:
        run(reader.read(CHOSEN))
    assert skip_reason(caught.value) == "renderer-unavailable"
    assert web.scrapes() == [] and reader.rendered == 0, "nothing sent, nothing paid, nothing counted"


@pytest.mark.parametrize("answer", [(500, b"oops"), (200, sse({"type": "state", "data": {"status": "finished"}})),
                                    (200, scraped(markdown="   "))], ids=["service-error", "no-page", "empty-page"])
def test_a_scrape_that_gives_no_text_keeps_the_honest_reason_and_still_counts_as_a_paid_call(answer):
    web = Web(scrape=answer)
    reader = reader_for(web)
    with pytest.raises(RendererUnavailable) as caught:
        run(reader.read(CHOSEN))
    assert skip_reason(caught.value) == "renderer-unavailable"
    assert web.scrapes() == [CHOSEN] and reader.rendered == 1, "the request was sent: it may have been paid"


def test_a_scrape_that_takes_longer_than_the_web_timeout_is_cut_and_the_page_keeps_its_reason():
    web = Web(delay_s=2.0)
    reader = reader_for(web, timeout_s=0.2)

    async def timed():
        started = asyncio.get_running_loop().time()
        with pytest.raises(RendererUnavailable):
            await reader.read(CHOSEN)
        return asyncio.get_running_loop().time() - started
    assert run(timed()) < 1.5, "cut at the per-page limit, not at the service's pace"


# -- the attacks: rendering must not be a way round the plain reader's rules ---------------------------------------------------

def test_a_chosen_address_that_resolves_to_a_private_network_is_never_handed_to_the_service(monkeypatch):
    resolver(monkeypatch, [["10.0.0.7"]])
    web = Web()
    with pytest.raises(WebRequestRefused, match="not public"):
        run(reader_for(web).read(CHOSEN))
    assert web.requests == [], "nothing left the process: not to the site, not to the scraper"


@pytest.mark.parametrize("location", ["http://169.254.169.254/latest/meta-data", "http://127.0.0.1/admin",
                                      "https://public.example/unticked", "https://public.example/private"],
                         ids=["link-local", "loopback", "unticked-page", "robots-refused"])
def test_a_redirect_the_plain_reader_refuses_is_not_rendered_either(location):
    web = Web(pages={"/pricing": (302, "text/html", b"", {"location": location})})
    with pytest.raises(WebRequestRefused):
        run(reader_for(web, urls=(CHOSEN, "https://public.example/private")).read(CHOSEN))
    assert web.scrapes() == [], "the scraper is reached only after our own guarded read of the chosen page succeeded"


def test_an_address_the_client_did_not_choose_is_refused_before_anything_is_fetched():
    web = Web()
    with pytest.raises(WebRequestRefused, match="not selected"):
        run(reader_for(web).read("https://public.example/linked-from-pricing"))
    assert web.requests == []


@pytest.mark.parametrize("served", ["https://public.example/linked-from-pricing", "http://10.0.0.7/admin"],
                         ids=["a-link-in-the-page", "a-private-address"])
def test_text_the_service_read_from_another_page_than_the_chosen_one_is_refused_not_stored(served):
    web = Web(scrape=(200, scraped(markdown="Text of a page nobody chose.", url=served)))
    reader = reader_for(web)
    with pytest.raises(WebRequestRefused) as caught:
        run(reader.read(CHOSEN))
    assert "nobody chose" not in str(caught.value)
    assert reader.rendered == 1


def test_the_service_reporting_the_chosen_page_itself_is_accepted():
    web = Web(scrape=(200, scraped(url=CHOSEN)))
    assert run(reader_for(web).read(CHOSEN))["rendered"] is True


def test_rendered_text_over_the_reader_bound_is_refused():
    # 600,000 Persian letters: under the provider's 1,000,000-character inspection bound, over the reader's 1 MiB of text
    web = Web(scrape=(200, scraped(markdown="ش" * 600_000)))
    with pytest.raises(WebRequestRefused, match="text bounds"):
        run(reader_for(web).read(CHOSEN))
    # a longer answer already stops at the provider's inspection bound (and, in production, at the web client's 1 MiB)
    with pytest.raises(RendererUnavailable):
        run(reader_for(Web(scrape=(200, scraped(markdown="x" * (1024 * 1024 + 1))))).read(CHOSEN))


def test_a_reading_renders_at_most_its_cap_and_the_next_page_says_why_and_costs_nothing():
    urls = [f"https://public.example/p{n}" for n in range(MAX_RENDERED_PAGES + 2)]
    web = Web()
    reader = reader_for(web, urls=urls)

    async def all_pages():
        out = []
        for url in urls:
            try:
                out.append(await reader.read(url))
            except PageSkipped as skipped:
                out.append(skipped.reason)
        return out
    results = run(all_pages())
    assert [r for r in results if isinstance(r, dict)] and all(r["rendered"] for r in results[:MAX_RENDERED_PAGES])
    assert results[MAX_RENDERED_PAGES:] == ["render-limit", "render-limit"]
    assert len(web.scrapes()) == MAX_RENDERED_PAGES and reader.rendered == MAX_RENDERED_PAGES


@pytest.mark.parametrize("web", [None, {"timeout_s": 12.0, "api_key": {"secret": "OTHER_WATERCRAWL_KEY"}}],
                         ids=["no-web-slice", "deploy-web-slice"])
def test_the_host_binds_the_scrape_with_the_deploy_files_web_key_reference_and_timeout(web):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "kernel" / "compose"))
    from compose_harness import DEV_YAML
    from agentogami.hosts.knowledge_wiring import page_scraper
    from agentogami.kernel.compose import DeploySpec, load_deploy
    raw = load_deploy(DEV_YAML).model_dump(mode="python")
    raw["capabilities"] = {} if web is None else {"web": web}
    scraper = page_scraper(object(), DeploySpec.model_validate(raw), secret=Secrets().resolve)
    assert scraper._env == raw["environment"]
    assert scraper._timeout_s == (30.0 if web is None else 12.0)
    assert scraper._api_key.secret == ("WATERCRAWL_API_KEY" if web is None else "OTHER_WATERCRAWL_KEY")
    assert scraper._base_url.secret == "WATERCRAWL_BASE_URL"
