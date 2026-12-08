"""W: web tools in every door. A search is a paid call, so on our platform it is priced in the agent's own ledger
(`ToolSpec.cost`, from the host's `AGENTOGAMI_WEB_SEARCH_COST_MICRO`), and a WaterCrawl scrape fallback of `web_fetch` shares the
per-run cap, because dispatch settles a paid read at its fixed price and cannot settle a fetch at "0 unless it scraped".

Offline: the fakes of `test_web_fallback.py` (an `httpx.MockTransport` plays the public site and WaterCrawl).
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "adapters"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_web_fallback import KEY, Site, backend_for, public_dns, run  # noqa: E402,F401
from test_web_tools import Secrets  # noqa: E402

from agentogami.capabilities.web.adapter import WEB_SEARCHES_PER_RUN
from agentogami.capabilities.web.descriptor import WebConfig, WebDescriptor
from agentogami.contracts import SecretErrorKind, SecretUnavailable, ToolCost
from agentogami.kernel.compose.capabilities import CapabilityBuildContext

PRICE_VARIABLE = "AGENTOGAMI_WEB_SEARCH_COST_MICRO"


def specs_of(tmp_path):
    context = CapabilityBuildContext(config=WebConfig(), binding={}, env="test", models={},
                                     secrets=Secrets(origin="https://provider.example"), root=tmp_path)
    [binding] = WebDescriptor().build(context).toolsets
    return {spec.name: spec for spec in binding.specs}


def test_a_search_is_priced_from_the_hosts_environment_and_a_fetch_never_is(monkeypatch, tmp_path):
    monkeypatch.setenv(PRICE_VARIABLE, "10000")
    specs = specs_of(tmp_path)
    assert specs["web_search"].cost == ToolCost(per_call=10_000)
    assert specs["web_fetch"].cost is None, "reading a page is free; only the scrape fallback is paid, and it shares the run cap"


@pytest.mark.parametrize("value", [None, "", "  "])
def test_without_a_price_in_the_environment_a_search_is_not_metered(monkeypatch, tmp_path, value):
    """An export, a developer's machine and every test: the client pays WaterCrawl directly, so nothing is counted."""
    monkeypatch.delenv(PRICE_VARIABLE, raising=False)
    if value is not None:
        monkeypatch.setenv(PRICE_VARIABLE, value)
    assert {spec.cost for spec in specs_of(tmp_path).values()} == {None}


@pytest.mark.parametrize("value", ["-1", "abc", "1.5", "1e3", "0x10"])
def test_a_price_that_is_not_a_whole_number_of_micro_units_refuses_the_build(monkeypatch, tmp_path, value):
    """A mistyped price must never become a free search: the capability refuses to build and names the variable."""
    monkeypatch.setenv(PRICE_VARIABLE, value)
    with pytest.raises(ValueError, match=PRICE_VARIABLE):
        specs_of(tmp_path)


def test_the_model_cannot_set_the_price_through_the_capability_config():
    from pydantic import ValidationError
    for config in ({"search_cost": 0}, {"cost": {"per_call": 0}}, {"search_cost_micro": 0}):
        with pytest.raises(ValidationError):
            WebConfig.model_validate(config)


def test_a_scrape_fallback_counts_against_the_runs_cap_and_a_spent_cap_sends_nothing():
    from agentogami.adapters.http.web import WebRequestRefused
    site = Site(page=(500, "text/html", b"oops"))
    backend = backend_for(site, max_searches=2)
    assert run(backend.search("q", 5, run="r1"))["success"] is True            # 1 of 2
    page = run(backend.fetch("https://public.example/docs", run="r1"))          # the scrape: 2 of 2
    assert page["via"] == "watercrawl"
    sent = site.hosts().count("provider.example")
    with pytest.raises(WebRequestRefused, match="Web request failed"):         # the cap is spent: our own refusal stands
        run(backend.fetch("https://public.example/docs", run="r1"))
    refused = run(backend.search("q", 5, run="r1"))
    assert refused["success"] is False and "limit" in refused["error"]
    assert site.hosts().count("provider.example") == sent, "nothing was sent to the paid service after the cap"
    assert run(backend.fetch("https://public.example/docs", run="r2"))["via"] == "watercrawl", "another run has its own cap"


def test_a_page_that_our_own_fetch_reads_never_uses_the_cap():
    site = Site()
    backend = backend_for(site, max_searches=1)
    for _ in range(3):
        assert run(backend.fetch("https://public.example/docs", run="r1"))["content"] == "Docs Hello docs"
    assert run(backend.search("q", 5, run="r1"))["success"] is True
    assert "provider.example" in site.hosts()


def test_a_title_only_page_with_the_cap_spent_returns_what_we_read_without_a_scrape():
    from test_web_fallback import JS_ONLY
    site = Site(page=(200, "text/html", JS_ONLY))
    backend = backend_for(site, max_searches=1)
    assert run(backend.search("q", 5, run="r1"))["success"] is True
    before = site.hosts().count("provider.example")
    page = run(backend.fetch("https://public.example/app", run="r1"))
    assert page["title"] == "App" and "via" not in page
    assert site.hosts().count("provider.example") == before


def test_a_scrape_without_a_key_is_not_counted():
    class NoKey(Secrets):
        async def resolve(self, ref):
            if ref.secret == "WATERCRAWL_API_KEY":
                raise SecretUnavailable(ref.secret, SecretErrorKind.NOT_CONFIGURED)
            return await super().resolve(ref)
    from agentogami.adapters.http.web import WebRequestRefused
    site = Site(page=(500, "text/html", b"oops"))
    backend = backend_for(site, NoKey(origin="https://provider.example"), max_searches=1)
    for _ in range(WEB_SEARCHES_PER_RUN):
        with pytest.raises(WebRequestRefused):
            run(backend.fetch("https://public.example/docs", run="r1"))
    assert backend._searches.get("r1", 0) == 0
    assert site.hosts().count("provider.example") == 0


def test_a_sub_agents_searches_count_toward_the_parents_root_run_cap(tmp_path):
    """A helper is assembled on its own, so it has its own backend; both are built by the one catalog descriptor and the
    count is the descriptor's, keyed by the root run's id (which a child shares with its parent)."""
    site = Site()
    descriptor = WebDescriptor(client_factory=lambda **_: None)
    secrets = Secrets(origin="https://provider.example", credential=KEY)

    def backend():
        context = CapabilityBuildContext(config=WebConfig(), binding={"timeout_s": 5.0}, env="test", models={},
                                         secrets=secrets, root=tmp_path)
        [toolset] = descriptor.build(context).toolsets
        import httpx
        toolset.toolset._backend._client = httpx.AsyncClient(transport=httpx.MockTransport(site))
        toolset.toolset._backend._max_searches = 3
        return toolset.toolset._backend
    parent, child = backend(), backend()
    assert parent is not child
    assert run(parent.search("q", 5, run="root-1"))["success"] and run(child.search("q", 5, run="root-1"))["success"]
    assert run(parent.search("q", 5, run="root-1"))["success"]
    refused = run(child.search("q", 5, run="root-1"))
    assert refused["success"] is False and "limit" in refused["error"]
    assert run(child.search("q", 5, run="root-2"))["success"], "another root run has its own count"
