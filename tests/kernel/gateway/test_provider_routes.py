"""phase 2 (docs/refactor/specs/model-route.md §2, §3 item 4, §7 tests 13, 16, 17): a direct model route is the anthropic wire
on the SDK's own client, chosen by the deploy row's `base_url` host alone (`kernel/gateway/provider_routes.py`, rule 8).

- The host rules: Bedrock Mantle (`bedrock-mantle.<region>.api.aws/anthropic`, the region read from the hostname) and Microsoft Foundry
  (`<resource>.services.ai.azure.com/anthropic`); a host that looks like either but is not that shape is refused, never sent to.
- The model-id rules: a Bedrock id starts with `anthropic.`; `global.` names no region and is always refused; an `eu.`-style profile is
  refused unless the account card allows it, and is then scope `geo`.
- Test 16: a Mantle and a Foundry call through `httpx.MockTransport` reach the route's host and path, with the route's key in the
  route's header, the mapped model id, one request (zero retries), no redirect followed; a hostile environment (proxies, AWS and
  Foundry variables, an Anthropic token) changes none of it.
- Test 17: a 429, a 403, a 500 and a Bedrock throttling body classify on a direct route as they do on the gateway's anthropic wire.

No live call: every response is built here.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx
import pytest
from pydantic_ai import ModelHTTPError
from pydantic_ai.messages import ModelRequest, UserPromptPart
from pydantic_ai.models import ModelRequestParameters

from agentogami.contracts import Secret
from agentogami.kernel.gateway import Fatal, ProviderModel, Transient, build_model, classify
from agentogami.kernel.gateway import build
from agentogami.kernel.gateway import provider_routes as routes
from agentogami.kernel.state import run_async

MANTLE = "https://bedrock-mantle.eu-central-1.api.aws/anthropic"
FOUNDRY = "https://acme-eu.services.ai.azure.com/anthropic"
GATEWAY = "https://anthropic.test/api/anthropic"
KEY = "route-key-0123456789abcdef"            # a literal fake, never a real credential
HOSTILE_KEY = "hostile-env-key-should-never-be-sent"
HOSTILE = {
    "HTTPS_PROXY": "http://proxy.hostile.example:3128", "HTTP_PROXY": "http://proxy.hostile.example:3128",
    "ALL_PROXY": "socks5://proxy.hostile.example:1080", "https_proxy": "http://proxy.hostile.example:3128",
    "AWS_REGION": "us-east-1", "AWS_DEFAULT_REGION": "us-west-2", "AWS_PROFILE": "hostile",
    "AWS_BEARER_TOKEN_BEDROCK": HOSTILE_KEY, "ANTHROPIC_AWS_API_KEY": HOSTILE_KEY, "ANTHROPIC_AUTH_TOKEN": HOSTILE_KEY,
    "ANTHROPIC_API_KEY": HOSTILE_KEY, "ANTHROPIC_BASE_URL": "https://hostile.example",
    "ANTHROPIC_BEDROCK_MANTLE_BASE_URL": "https://hostile.example/anthropic",
    "ANTHROPIC_FOUNDRY_API_KEY": HOSTILE_KEY, "ANTHROPIC_FOUNDRY_RESOURCE": "hostile",
    "ANTHROPIC_FOUNDRY_BASE_URL": "https://hostile.services.ai.azure.com/anthropic",
    "ANTHROPIC_CUSTOM_HEADERS": f"Authorization: Bearer {HOSTILE_KEY}\nx-hostile: 1",
}
MESSAGE = {"id": "msg_1", "type": "message", "role": "assistant", "model": "m", "content": [{"type": "text", "text": "ok"}],
           "stop_reason": "end_turn", "stop_sequence": None, "usage": {"input_tokens": 3, "output_tokens": 1}}


# --------------------------------------------------------------------------------------------
# The host rules and the model-id rules (test 13, the kernel's half)
# --------------------------------------------------------------------------------------------


def test_the_route_kind_and_region_come_from_the_base_url_host_alone() -> None:
    mantle = routes.direct_route(MANTLE)
    assert (mantle.kind, mantle.region, mantle.base_url) == ("bedrock", "eu-central-1", MANTLE)
    assert routes.direct_route(MANTLE + "/") == mantle
    foundry = routes.direct_route(FOUNDRY)
    assert (foundry.kind, foundry.region, foundry.base_url) == ("azure_foundry", None, FOUNDRY)
    assert routes.direct_route(routes.mantle_base_url("ca-central-1")).region == "ca-central-1"
    assert routes.foundry_base_url("acme-eu") == FOUNDRY
    for gateway in (GATEWAY, "http://gateway:9000/api/anthropic", "https://api.anthropic.com"):
        assert routes.direct_route(gateway) is None, "the gateway and the vendor are no direct route"


@pytest.mark.parametrize("url", [
    "http://bedrock-mantle.eu-central-1.api.aws/anthropic",          # in clear
    "https://bedrock-mantle.eu-central-1.api.aws/other",             # another path
    "https://bedrock-mantle.eu-central-1.api.aws:8443/anthropic",    # another port
    "https://bedrock-mantle.EU-1.api.aws/anthropic",                 # no region shape
    "https://bedrock-mantle.global.api.aws/anthropic",               # names no region
    "https://bedrock-runtime.eu-central-1.amazonaws.com",            # the legacy InvokeModel API, not Mantle
    "https://acme.services.ai.azure.com/openai/v1",                  # Foundry off its /anthropic path
    "https://a_b.services.ai.azure.com/anthropic",                   # no resource name shape
    "https://acme.openai.azure.com/anthropic",                       # legacy Azure OpenAI, not Foundry
    "https://bedrock-mantle.eu-central-1.api.aws./anthropic",        # a trailing dot: the same host, never a gateway row
    "https://acme.services.ai.azure.com./anthropic",
])
def test_a_host_that_looks_like_a_direct_route_but_is_not_its_shape_is_refused(url: str) -> None:
    with pytest.raises(routes.RouteRefused):
        routes.direct_route(url)


@pytest.mark.parametrize("region", ["eu-central-1", "ca-central-1", "us-gov-west-1", "ap-southeast-2"])
def test_a_bedrock_region_has_the_providers_shape(region: str) -> None:
    assert routes.bedrock_region(region) == region


@pytest.mark.parametrize("region", ["", "global", "eu", "EU-central-1", "eu-central", "eu-central-12", " eu-central-1"])
def test_a_bedrock_region_without_the_shape_is_refused(region: str) -> None:
    with pytest.raises(routes.RouteRefused):
        routes.bedrock_region(region)


@pytest.mark.parametrize("region", ["swedencentral", "germanywestcentral", "eastus2", "datazone:eu", "datazone:us"])
def test_an_azure_region_has_the_providers_shape(region: str) -> None:
    assert routes.azure_region(region) == region


@pytest.mark.parametrize("region", ["", "Sweden Central", "datazone:apac", "west-europe", "eu-central-1"])
def test_an_azure_region_without_the_shape_is_refused(region: str) -> None:
    with pytest.raises(routes.RouteRefused):
        routes.azure_region(region)


def test_a_bedrock_model_id_is_an_anthropic_one_in_one_region() -> None:
    assert routes.model_scope("bedrock", "anthropic.claude-sonnet-5-5") == "region"
    assert routes.model_scope("bedrock", "anthropic.claude-haiku-4-5-20251001-v1:0") == "region"
    assert routes.model_scope("azure_foundry", "claude-sonnet-5-5") == "stated"


@pytest.mark.parametrize("model_id", ["claude-sonnet-5-5", "claude-sonnet-4-6", "meta.llama3", "anthropic", ""])
def test_a_bedrock_model_id_without_the_anthropic_prefix_is_refused(model_id: str) -> None:
    with pytest.raises(routes.RouteRefused):
        routes.model_scope("bedrock", model_id)


def test_global_names_no_region_and_is_always_refused() -> None:
    for allowed in (False, True):
        with pytest.raises(routes.RouteRefused, match="names no region"):
            routes.model_scope("bedrock", "global.anthropic.claude-sonnet-5-5", geo_allowed=allowed)


@pytest.mark.parametrize("prefix", [p for p in routes.GEO_PREFIXES if p != "global."])
def test_a_geo_profile_is_refused_until_the_account_card_allows_it_and_is_then_scope_geo(prefix: str) -> None:
    with pytest.raises(routes.RouteRefused, match="geo"):
        routes.model_scope("bedrock", prefix + "anthropic.claude-sonnet-5-5")
    assert routes.model_scope("bedrock", prefix + "anthropic.claude-sonnet-5-5", geo_allowed=True) == "geo"
    with pytest.raises(routes.RouteRefused):
        routes.model_scope("azure_foundry", prefix + "claude-sonnet-5-5", geo_allowed=True)


def test_the_geo_prefix_table_is_deepagents_list() -> None:
    # OBSERVED: deepagents@4394bcd libs/deepagents/deepagents/_models.py:_BEDROCK_REGIONAL_PREFIXES (L31)
    assert routes.GEO_PREFIXES == ("apac.", "amer.", "au.", "eu.", "global.", "jp.", "sa.", "us.", "us-gov.")


# --------------------------------------------------------------------------------------------
# Test 16: the calls, through MockTransport, with a hostile environment
# --------------------------------------------------------------------------------------------


def _provider(base_url: str, model: str) -> ProviderModel:
    return ProviderModel(wire="anthropic", base_url=base_url, model_name=model, api_key=Secret(KEY), max_output_tokens=256)


def _request(provider: ProviderModel, reply: Any, *, http_client: httpx.AsyncClient | None = None) -> tuple[list[httpx.Request], Any]:
    """One model request through the model `build_model` made, on a transport that records what was sent and answers `reply`
    (a response, or a function of the request). Returns what was sent and the response or the error raised."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return reply(request) if callable(reply) else reply

    async def go() -> Any:
        governed = build_model("main", provider, budget=None, units=None, bound=lambda *a: None, cost=lambda *a: None,  # type: ignore[arg-type]
                               routed_transport=httpx.MockTransport(handler), http_client=http_client)
        try:
            return await governed.wrapped.request(
                [ModelRequest(parts=[UserPromptPart("hi")])], None, ModelRequestParameters())
        except Exception as error:  # the test reads it
            return error

    return seen, run_async(go())


@pytest.fixture
def hostile(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in HOSTILE.items():
        monkeypatch.setenv(name, value)


@pytest.mark.parametrize("hostile_env", [False, True])
def test_a_mantle_call_goes_to_the_routes_host_with_its_bearer_key_and_model_id(request: pytest.FixtureRequest, hostile_env: bool) -> None:
    if hostile_env:
        request.getfixturevalue("hostile")
    seen, answer = _request(_provider(MANTLE, "anthropic.claude-sonnet-5-5"), httpx.Response(200, json=MESSAGE))
    assert not isinstance(answer, Exception), answer
    [sent] = seen
    assert (sent.url.scheme, sent.url.host, sent.url.path) == ("https", "bedrock-mantle.eu-central-1.api.aws", "/anthropic/v1/messages")
    assert sent.headers["authorization"] == f"Bearer {KEY}"
    assert "x-api-key" not in sent.headers and "api-key" not in sent.headers
    assert json.loads(sent.content)["model"] == "anthropic.claude-sonnet-5-5"
    assert HOSTILE_KEY not in str(sent.headers) and "hostile" not in str(sent.url) and "x-hostile" not in sent.headers


@pytest.mark.parametrize("hostile_env", [False, True])
def test_a_foundry_call_goes_to_the_routes_host_with_its_key_header_and_model_id(request: pytest.FixtureRequest, hostile_env: bool) -> None:
    if hostile_env:
        request.getfixturevalue("hostile")
    seen, answer = _request(_provider(FOUNDRY, "claude-sonnet-5-5"), httpx.Response(200, json=MESSAGE))
    assert not isinstance(answer, Exception), answer
    [sent] = seen
    assert (sent.url.scheme, sent.url.host, sent.url.path) == ("https", "acme-eu.services.ai.azure.com", "/anthropic/v1/messages")
    assert sent.headers["x-api-key"] == KEY
    assert "authorization" not in sent.headers, "no bearer token from the environment rides along"
    assert json.loads(sent.content)["model"] == "claude-sonnet-5-5"
    assert HOSTILE_KEY not in str(sent.headers) and "hostile" not in str(sent.url) and "x-hostile" not in sent.headers


@pytest.mark.parametrize("base_url, model", [(MANTLE, "anthropic.claude-sonnet-5-5"), (FOUNDRY, "claude-sonnet-5-5")])
def test_a_routed_call_is_sent_once_and_a_redirect_is_not_followed(hostile: None, base_url: str, model: str) -> None:
    seen, answer = _request(_provider(base_url, model), httpx.Response(500, json={"type": "error", "error": {"type": "api_error", "message": "x"}}))
    assert len(seen) == 1 and isinstance(answer, ModelHTTPError), "zero retries: the gateway owns every retry"
    moved = httpx.Response(307, headers={"location": "https://elsewhere.example/anthropic/v1/messages"})
    seen, answer = _request(_provider(base_url, model), moved)
    assert [request.url.host for request in seen] == [httpx.URL(base_url).host], "the redirect was not followed"
    assert isinstance(answer, Exception)


def test_each_routed_model_has_its_own_client_without_env_or_redirects_and_never_the_shared_one() -> None:
    shared = httpx.AsyncClient(follow_redirects=True)
    governed = build_model("main", _provider(MANTLE, "anthropic.claude-sonnet-5-5"), budget=None, units=None,  # type: ignore[arg-type]
                           bound=lambda *a: None, cost=lambda *a: None, http_client=shared)
    other = build_model("main", _provider(MANTLE, "anthropic.claude-sonnet-5-5"), budget=None, units=None,  # type: ignore[arg-type]
                        bound=lambda *a: None, cost=lambda *a: None, http_client=shared)
    own = governed.wrapped.client._client
    assert own is not shared and own is not other.wrapped.client._client
    assert own.trust_env is False and own.follow_redirects is False
    assert governed.wrapped.client.max_retries == 0
    gateway = build_model("main", _provider(GATEWAY, "claude-sonnet-4-6"), budget=None, units=None,  # type: ignore[arg-type]
                          bound=lambda *a: None, cost=lambda *a: None, http_client=shared)
    assert gateway.wrapped.client._client is shared, "the gateway keeps the host's one client"


def test_a_direct_route_takes_the_anthropic_wire_only_and_a_refused_model_id_never_builds() -> None:
    with pytest.raises(routes.RouteRefused):
        build_model("main", ProviderModel(wire="openai", base_url=MANTLE, model_name="anthropic.claude-sonnet-5-5", api_key=Secret(KEY),  # type: ignore[arg-type]
                                          max_output_tokens=1), budget=None, units=None, bound=lambda *a: None, cost=lambda *a: None)
    for model in ("claude-sonnet-4-6", "global.anthropic.claude-sonnet-5-5"):
        with pytest.raises(routes.RouteRefused):
            build_model("main", _provider(MANTLE, model), budget=None, units=None, bound=lambda *a: None, cost=lambda *a: None)  # type: ignore[arg-type]


# --------------------------------------------------------------------------------------------
# Test 17: the errors classify as on the gateway's anthropic wire
# --------------------------------------------------------------------------------------------

ERRORS = {
    "429": (httpx.Response(429, json={"type": "error", "error": {"type": "rate_limit_error", "message": "slow down"}}),
            Transient, "rate_limit"),
    "403": (httpx.Response(403, json={"type": "error", "error": {"type": "permission_error", "message": "no access"}}),
            Fatal, "auth"),
    "500": (httpx.Response(500, json={"type": "error", "error": {"type": "api_error", "message": "internal"}}),
            Transient, "server"),
    "throttling body": (httpx.Response(400, json={"message": "ThrottlingException: Rate exceeded"}),
                        Transient, "rate_limit"),
}


@pytest.mark.parametrize("case", ERRORS)
def test_a_routed_error_classifies_as_on_the_anthropic_wire(case: str) -> None:
    response, kind_class, kind = ERRORS[case]
    verdicts = []
    for base_url, model in ((GATEWAY, "claude-sonnet-4-6"), (MANTLE, "anthropic.claude-sonnet-5-5"), (FOUNDRY, "claude-sonnet-5-5")):
        shared = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: response)) if base_url == GATEWAY else None
        _seen, error = _request(_provider(base_url, model), response, http_client=shared)
        verdict = classify(error, model)
        verdicts.append((type(verdict), getattr(verdict, "kind", None), getattr(verdict, "status", None)))
    assert verdicts[0] == (kind_class, kind, response.status_code)
    assert verdicts[1] == verdicts[0] and verdicts[2] == verdicts[0]


# --------------------------------------------------------------------------------------------
# Review of bc09e177: the key never reaches the SDK's debug log; no embedder on a direct route
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("base_url, model", [(MANTLE, "anthropic.claude-sonnet-5-5"), (FOUNDRY, "claude-sonnet-5-5")])
def test_the_route_key_never_reaches_the_sdks_debug_log(caplog: pytest.LogCaptureFixture, base_url: str, model: str) -> None:
    """Rule 4: the SDK logs "Request options: %s" at DEBUG (`_base_client._build_request`, `ANTHROPIC_LOG=debug`); Foundry's own
    `_prepare_options` copied the key into those options. The key rides in the client's auth headers only."""
    caplog.set_level(logging.DEBUG)
    seen, answer = _request(_provider(base_url, model), httpx.Response(200, json=MESSAGE))
    assert not isinstance(answer, Exception), answer
    assert "Request options" in caplog.text, "the debug log was on"
    assert KEY not in caplog.text
    [sent] = seen
    if base_url == FOUNDRY:
        assert sent.headers["x-api-key"] == KEY and sent.headers["api-key"] == KEY
    else:
        assert sent.headers["authorization"] == f"Bearer {KEY}"


def test_an_embedder_is_never_built_on_a_direct_route() -> None:
    """Spec section 9 Q3: Mantle and Foundry serve no embeddings; a direct row as the embedding role is refused, never sent to."""
    from agentogami.kernel.gateway import build_embedder
    from agentogami.kernel.gateway.pricing import Prices
    prices = Prices(currency="USD", input=1, output=1, cache_read=1, cache_write=1)
    for base_url in (MANTLE, FOUNDRY):
        with pytest.raises(routes.RouteRefused):
            build_embedder(ProviderModel(wire="openai", base_url=base_url, model_name="m", api_key=Secret(KEY), max_output_tokens=1),
                           budget=None, units=None, prices=prices)  # type: ignore[arg-type]


def test_a_given_routed_client_is_used_for_every_routed_model_and_a_shared_one_never() -> None:
    """Review item 7: one routed client per host (`hosts/wiring.py` builds it and closes it with the shared one), so a run's
    assembly makes no client of its own that nobody closes; a client that reads the environment or follows redirects is refused."""
    routed = build.routed_http_client()
    made = [build_model("main", _provider(MANTLE, "anthropic.claude-sonnet-5-5"), budget=None, units=None,  # type: ignore[arg-type]
                        bound=lambda *a: None, cost=lambda *a: None, routed_client=routed) for _ in range(2)]
    assert all(model.wrapped.client._client is routed for model in made)
    for wrong in (httpx.AsyncClient(), httpx.AsyncClient(trust_env=False, follow_redirects=True)):
        with pytest.raises(ValueError):
            build_model("main", _provider(MANTLE, "anthropic.claude-sonnet-5-5"), budget=None, units=None,  # type: ignore[arg-type]
                        bound=lambda *a: None, cost=lambda *a: None, routed_client=wrong)
