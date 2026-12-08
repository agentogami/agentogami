"""Item C2: a client-added MCP server whose key goes in a custom header, and the 401 hook a sign-in uses.

The key is resolved for every request as for a bearer key, goes in the one named header and nowhere else, and is hidden from
every diagnostic. A 401 tells the host (which may then force a refresh of a sign-in), and still fails the request.
"""
from __future__ import annotations

import asyncio

from agentogami.adapters import mcp as adapter
from agentogami.adapters.mcp.review import propose_pins
from agentogami.kernel.compose.mcp import McpBindingSpec
from tests.adapters.mcp_client_fixtures import KEY, Fake, Keys, serve


def _binding(url):
    return McpBindingSpec.model_validate({"url": url, "auth": {"secret": "mcp_c_key"}})


def _review(url, *, guard, keys=None):
    return asyncio.run(propose_pins(_binding(url), server_id="c", allow={}, secrets=keys or Keys(), guard=guard))


def test_a_key_in_a_custom_header_rides_in_that_header_alone():
    async def run():
        fake = Fake()
        fake.header, fake.prefix = "x-api-key", ""
        async with serve(fake) as (url, fake):
            result = await propose_pins(_binding(url), server_id="c", allow={}, secrets=Keys(),
                                        guard=adapter.McpGuard(allow_private_network=True, header="X-Api-Key"))
            return result, fake
    result, fake = asyncio.run(run())
    assert result["status"] == "reviewed" and fake.rejected == []
    assert fake.headers_seen and all(seen.get("x-api-key") == KEY and "authorization" not in seen for seen in fake.headers_seen)


def test_a_wrong_header_key_is_refused_and_never_shown_in_the_diagnostic():
    async def run():
        fake = Fake()
        fake.header, fake.prefix = "x-api-key", ""
        async with serve(fake) as (url, fake):
            return await propose_pins(_binding(url), server_id="c", allow={}, secrets=Keys("wrong-keyC-0009-value"),
                                      guard=adapter.McpGuard(allow_private_network=True, header="X-Api-Key"))
    result = asyncio.run(run())
    assert result["status"] == "unverified" and "wrong-keyC-0009-value" not in str(result)


def test_the_host_hears_of_a_401_with_the_value_that_was_sent_and_the_request_still_fails():
    heard = []

    async def unauthorized(secret):
        heard.append(secret.reveal())
    result = _review_with(unauthorized, "rejected-keyC-0003-value")
    assert result["status"] == "unverified"
    assert heard and set(heard) == {"rejected-keyC-0003-value"}
    assert "rejected-keyC-0003-value" not in str(result)


def test_a_hook_that_fails_does_not_hide_the_refusal_or_leak_its_error():
    async def broken(secret):
        raise RuntimeError("boom " + secret.reveal())
    result = _review_with(broken, "rejected-keyC-0004-value")
    assert result["status"] == "unverified" and "rejected-keyC-0004-value" not in str(result)


def _review_with(hook, value):
    async def run():
        async with serve() as (url, _):
            return await propose_pins(_binding(url), server_id="c", allow={}, secrets=Keys(value),
                                      guard=adapter.McpGuard(allow_private_network=True, on_unauthorized=hook))
    return asyncio.run(run())
