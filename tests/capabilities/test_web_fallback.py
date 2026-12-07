"""W8 (B1-05, B2-16): web_fetch is our own guarded fetch first and WaterCrawl scraping when ours
fails or finds no readable text; web_search goes through WaterCrawl with a per-run cap.

Offline: an `httpx.MockTransport` plays both the public site and WaterCrawl; DNS is the test resolver of
`tests/adapters/test_web_fetch.py`. No key is read from anywhere: the secret resolver here is a fake that knows one
synthetic value. Reference: hermes-agent@0a374d16 tools/web_tools.py:web_extract_tool (a scraping provider behind the
fetch), reference-app backend/app/tools/browse_url.py:_scrape_url_robust (the WaterCrawl crawl-request wire).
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

from agentogami.capabilities.web.adapter import WEB_SEARCHES_PER_RUN, WebBackend
from agentogami.contracts import Secret, SecretErrorKind, SecretRef, SecretUnavailable

KEY = "synthetic-watercrawl-key"
UUID = "9b494ef0-a619-4df4-9782-98c8db4a46e5"
JS_ONLY = b"<html><head><title>App</title><script>window.x=1</script></head><body><div id='root'></div></body></html>"


def sse(*events):
    return ("".join("data: " + json.dumps(event) + "\n\n" for event in events)).encode()


def finished_scrape(markdown="# Orders API\nGET /v1/orders returns the list.", title="Orders API"):
    return sse({"type": "state", "data": {"status": "running"}},
               {"type": "result", "data": {"result": {"markdown": markdown, "metadata": {"title": title}}}},
               {"type": "state", "data": {"status": "finished"}})


class Site:
    """The public site and WaterCrawl behind one transport. `page` is what the site answers; `scrape` what WaterCrawl does."""

    def __init__(self, page=(200, "text/html", b"<html><title>Docs</title><body>Hello docs</body></html>"), scrape=None,
                 search_status=201):
        self.page, self.scrape = page, scrape if scrape is not None else (200, finished_scrape())
        self.search_status = search_status
        self.requests = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host == "provider.example":
            assert request.headers["x-api-key"] == KEY
            if request.headers.get("accept") != "application/json":
                # The live service (2026-10-27) answers a status read that asks for text/event-stream with this 406;
                # watercrawl-py 0.9.2 sends Accept: application/json on every call and still gets the event stream.
                return httpx.Response(406, json={"code": 406, "errors": None,
                                                 "message": "Could not satisfy the request Accept header."})
            if request.method == "POST" and request.url.path == "/api/v1/core/crawl-requests/":
                body = json.loads(request.content)
                assert body["url"] and body["options"]["page_options"] == {"only_main_content": True}
                return httpx.Response(201, json={"uuid": UUID})
            if request.method == "GET" and request.url.path == f"/api/v1/core/crawl-requests/{UUID}/status/":
                status, body = self.scrape
                return httpx.Response(status, content=body, headers={"content-type": "text/event-stream"})
            if request.method == "POST" and request.url.path == "/api/v1/core/search/":
                return httpx.Response(self.search_status, json={"uuid": UUID})
            if request.method == "GET" and request.url.path == f"/api/v1/core/search/{UUID}/status/":
                return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse(
                    {"type": "state", "data": {"status": "finished", "result": [
                        {"url": "https://public.example/a", "title": "A", "description": "a page"}]}}))
            raise AssertionError(f"unexpected WaterCrawl call {request.method} {request.url}")
        status, content_type, body = self.page
        return httpx.Response(status, content=body, headers={"content-type": content_type})

    def hosts(self):
        return [request.url.host for request in self.requests]


def backend_for(site, secrets=None, **kwargs):
    secrets = secrets or Secrets(origin="https://provider.example", credential=KEY)
    backend = WebBackend(secret=secrets.resolve, env="test", api_key=SecretRef(secret="WATERCRAWL_API_KEY"),
                         base_url=SecretRef(secret="WATERCRAWL_BASE_URL"), timeout_s=5.0, max_redirects=5, **kwargs)
    backend._client = httpx.AsyncClient(transport=httpx.MockTransport(site))
    return backend


@pytest.fixture(autouse=True)
def public_dns(monkeypatch):
    resolver(monkeypatch, [["93.184.216.34"]] * 8)


def run(coro):
    return asyncio.run(coro)


def test_our_own_fetch_is_used_when_it_reads_the_page_and_watercrawl_is_never_called():
    site = Site()
    page = run(backend_for(site).fetch("https://public.example/docs"))
    assert page["content"] == "Docs Hello docs" and page["title"] == "Docs" and "via" not in page
    assert "provider.example" not in site.hosts()


@pytest.mark.parametrize("answer", [(500, "text/html", b"oops"), (403, "text/html", b"no"),
                                    (200, "application/pdf", b"%PDF"), (200, "text/html", JS_ONLY)],
                         ids=["server-error", "forbidden", "unsupported-type", "no-readable-text"])
def test_watercrawl_scrapes_the_page_when_our_fetch_fails_or_finds_no_text(answer):
    site = Site(page=answer)
    page = run(backend_for(site).fetch("https://public.example/docs"))
    assert page == {"url": "https://public.example/docs", "title": "Orders API",
                    "content": "# Orders API\nGET /v1/orders returns the list.", "via": "watercrawl"}
    assert site.hosts().count("provider.example") == 2, "one crawl request, one status read, no replayed POST"


@pytest.mark.parametrize("status", [404, 410])
def test_a_missing_page_is_the_answer_and_is_not_scraped_for_money(status):
    from agentogami.adapters.http.web import WebPageMissing, WebRequestRefused
    site = Site(page=(status, "text/html", b"gone"))
    with pytest.raises(WebPageMissing, match=f"HTTP {status}") as caught:
        run(backend_for(site).fetch("https://public.example/docs"))
    assert isinstance(caught.value, WebRequestRefused)
    assert "provider.example" not in site.hosts(), "a page that is not there is not worth a paid scrape"


@pytest.mark.parametrize("url", ["http://127.0.0.1/admin", "http://169.254.169.254/latest/meta-data", "http://localhost/x",
                                 "https://user:pass@public.example/x", "https://public.example/x?api_key=abc123",
                                 "file:///etc/passwd"])
def test_an_unsafe_address_is_refused_and_never_handed_to_watercrawl(url):
    from agentogami.adapters.http.web import WebRequestRefused
    site = Site(page=(500, "text/html", b"oops"))
    with pytest.raises(WebRequestRefused):
        run(backend_for(site).fetch(url))
    assert site.requests == [], "nothing left the process, to the site or to the scraper"


def test_a_host_that_resolves_to_a_private_address_is_not_handed_to_watercrawl(monkeypatch):
    from agentogami.adapters.http.web import WebRequestRefused
    resolver(monkeypatch, [["10.0.0.7"]])
    site = Site()
    with pytest.raises(WebRequestRefused, match="not public"):
        run(backend_for(site).fetch("https://internal.example/x"))
    assert site.requests == []


def test_without_a_watercrawl_key_a_failed_fetch_keeps_its_own_refusal():
    from agentogami.adapters.http.web import WebRequestRefused

    class NoKey(Secrets):
        async def resolve(self, ref):
            if ref.secret == "WATERCRAWL_API_KEY":
                raise SecretUnavailable(ref.secret, SecretErrorKind.NOT_CONFIGURED)
            return await super().resolve(ref)
    site = Site(page=(500, "text/html", b"oops"))
    with pytest.raises(WebRequestRefused, match="Web request failed") as caught:
        run(backend_for(site, NoKey(origin="https://provider.example")).fetch("https://public.example/docs"))
    assert "scrap" not in str(caught.value).lower(), "our own error, with no word about a scraper"
    assert "provider.example" not in site.hosts(), "no request is sent without a key"


def test_a_scrape_that_returns_nothing_keeps_the_fetch_refusal_and_a_js_page_returns_what_we_read():
    from agentogami.adapters.http.web import WebRequestRefused
    empty = sse({"type": "state", "data": {"status": "finished"}})
    with pytest.raises(WebRequestRefused, match="Web request failed"):
        run(backend_for(Site(page=(500, "text/html", b"oops"), scrape=(200, empty))).fetch("https://public.example/docs"))
    page = run(backend_for(Site(page=(200, "text/html", JS_ONLY), scrape=(200, empty))).fetch("https://public.example/docs"))
    assert page["title"] == "App" and "via" not in page, "our own title-only read is still an answer"


def test_a_scrape_that_echoes_the_key_is_refused_not_returned():
    from agentogami.adapters.http.web import WebRequestRefused
    leaking = finished_scrape(markdown=f"token is {KEY} here")
    with pytest.raises(WebRequestRefused, match="Web request failed"):
        run(backend_for(Site(page=(500, "text/html", b"oops"), scrape=(200, leaking))).fetch("https://public.example/docs"))


def test_a_search_goes_through_watercrawl_and_each_run_has_its_own_cap():
    site = Site()
    backend = backend_for(site)
    first = run(backend.search("orders api", 5, run="run-a"))
    assert first == {"success": True, "data": {"web": [{"url": "https://public.example/a", "title": "A",
                                                        "description": "a page", "position": 1}]}}
    for _ in range(WEB_SEARCHES_PER_RUN - 1):
        assert run(backend.search("orders api", 5, run="run-a"))["success"] is True
    refused = run(backend.search("one more", 5, run="run-a"))
    assert refused["success"] is False and str(WEB_SEARCHES_PER_RUN) in refused["error"] and "web_fetch" in refused["error"]
    assert site.hosts().count("provider.example") == 2 * WEB_SEARCHES_PER_RUN, "the refused search sent nothing"
    assert run(backend.search("another run", 5, run="run-b"))["success"] is True


def test_every_watercrawl_call_asks_for_json_as_the_service_requires():
    """Live check on Stack 1, 2026-10-27: WaterCrawl answered every status read 406 ("Could not satisfy the request Accept
    header") because we asked for text/event-stream, so web_search never worked and the scrape fallback never read a page.
    The service sends the event stream to Accept: application/json, which is what watercrawl-py 0.9.2 sends."""
    site = Site(page=(500, "text/html", b"oops"))
    backend = backend_for(site)
    assert run(backend.search("orders api", 5))["success"] is True
    assert run(backend.fetch("https://public.example/docs"))["via"] == "watercrawl"
    calls = [(request.method, request.url.path, request.headers["accept"]) for request in site.requests
             if request.url.host == "provider.example"]
    assert [call[:2] for call in calls] == [("POST", "/api/v1/core/search/"), ("GET", f"/api/v1/core/search/{UUID}/status/"),
        ("POST", "/api/v1/core/crawl-requests/"), ("GET", f"/api/v1/core/crawl-requests/{UUID}/status/")]
    assert {call[2] for call in calls} == {"application/json"}


def test_a_search_without_a_key_says_it_is_not_set_up_and_is_not_counted():
    class NoKey(Secrets):
        async def resolve(self, ref):
            if ref.secret == "WATERCRAWL_API_KEY":
                raise SecretUnavailable(ref.secret, SecretErrorKind.NOT_CONFIGURED)
            return await super().resolve(ref)
    site = Site()
    backend = backend_for(site, NoKey(origin="https://provider.example"))
    answers = [run(backend.search("q", 5, run="run-c")) for _ in range(WEB_SEARCHES_PER_RUN + 3)]
    assert all(answer["success"] is False for answer in answers)
    assert {answer["error"] for answer in answers} == {
        "Web search is not set up for this deployment, so it cannot be used. Read a page you know with web_fetch, or answer "
        "without searching."}, "one plain sentence, never the cap's and never a failure that invites a retry"
    assert site.requests == []
    assert all("limit" not in answer["error"] and "failed" not in answer["error"] for answer in answers)


def test_the_search_cap_is_ten_and_a_failed_search_still_counts():
    assert WEB_SEARCHES_PER_RUN == 10
    backend = backend_for(Site(search_status=500))
    answers = [run(backend.search("q", 5, run="run-c"))["error"] for _ in range(WEB_SEARCHES_PER_RUN + 1)]
    assert set(answers[:-1]) == {"Web search request failed"}, "the service answered 500 ten times: each was a paid attempt"
    assert "limit" in answers[-1]


def test_search_without_a_run_is_not_capped():
    backend = backend_for(Site())
    assert all(run(backend.search("q", 5))["success"] for _ in range(WEB_SEARCHES_PER_RUN + 2))
