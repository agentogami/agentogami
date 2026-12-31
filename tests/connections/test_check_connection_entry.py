"""The pure parts of scripts/check_connection_entry.py, offline: the digest it prints is the one discovery compares with, its
report fails an entry whose tools the server does not serve, and the sign-in's return is accepted only for its own state.
The script's live parts reach a vendor's server and are run by hand, never by the test suite. The digest is taken from a
real MCP server on loopback, listed by the SDK as the script lists it."""
from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from agentogami import connections

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = Path(__file__).resolve().parent / "example_bookings.yaml"


@pytest.fixture(scope="module")
def script():
    spec = importlib.util.spec_from_file_location("check_connection_entry", ROOT / "scripts" / "check_connection_entry.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _entry(digest=None):
    raw = yaml.safe_load(FIXTURE.read_text(encoding="utf-8"))
    if digest:
        raw["tools"]["reviewed_digest"] = digest
    return connections.Entry.model_validate(raw)


def _tool(name, description, schema, read_only=None):
    annotations = None if read_only is None else SimpleNamespace(readOnlyHint=read_only)
    return SimpleNamespace(name=name, description=description, inputSchema=schema, annotations=annotations)


TOOLS = [_tool("list_event_types", "Kinds.", {"type": "object", "properties": {}}),
         _tool("get_availability", "Slots.", {"type": "object", "properties": {"event_type": {"type": "string"}}}, True),
         _tool("create_booking", "Book.", {"type": "object", "properties": {"start": {"type": "string"}}})]


def test_the_printed_digest_is_the_one_discovery_compares_with(script):
    pins, hints = script.served(TOOLS)
    assert hints == {"list_event_types": False, "get_availability": True, "create_booking": False}
    digest = connections.reviewed_digest(pins, ["list_event_types", "get_availability"])
    lines, ok = script.report(_entry(), pins, hints, None)
    assert not ok and f"  reviewed_digest: {digest}" in lines
    lines, ok = script.report(_entry(digest), pins, hints, None)
    assert ok and any(line.startswith("OK: reviewed_digest matches") for line in lines)
    assert connections.reviewed_reads(_entry(digest), pins) == {"list_event_types", "get_availability"}


def test_the_script_and_discovery_hash_a_real_servers_listing_alike(script):
    """The SDK's listing (what the script sees) and the platform's listing (what discovery records) give the same pins."""
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client
    from agentogami.adapters import mcp as adapter
    from agentogami.adapters.mcp import review
    from agentogami.contracts import SecretRef
    from agentogami.kernel.compose.mcp import McpBindingSpec
    from tests.adapters.mcp_client_fixtures import KEY, Keys, serve

    async def run():
        async with serve() as (url, fake):
            async with streamablehttp_client(url, headers={"Authorization": f"Bearer {KEY}"}) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    listed = (await session.list_tools()).tools
            platform = await review.propose_pins(McpBindingSpec(url=url, auth=SecretRef(secret="mcp_c_key")), server_id="c",
                                                 allow={}, secrets=Keys(), guard=adapter.McpGuard(allow_private_network=True))
        return listed, platform
    listed, platform = asyncio.run(run())
    assert script.served(listed)[0] == platform["served"]


def test_an_entry_whose_tools_are_not_served_or_whose_probe_fails_does_not_pass(script):
    pins, hints = script.served(TOOLS[:2])
    lines, ok = script.report(_entry(), pins, hints, None)
    assert not ok and any("does not serve: create_booking" in line for line in lines)
    pins, hints = script.served(TOOLS)
    digest = connections.reviewed_digest(pins, ["list_event_types", "get_availability"])
    lines, ok = script.report(_entry(digest), pins, hints, "the server answered with an error")
    assert not ok and any(line.startswith("FAIL: the probe") for line in lines)


def test_the_sign_in_return_is_taken_only_for_its_own_state(script):
    assert script.callback_answer("GET /callback?code=abc&state=s1 HTTP/1.1", "s1") == ("abc", None)
    assert script.callback_answer("GET /callback?code=abc&state=s1&iss=https://id.example.com HTTP/1.1", "s1")[1] == (
        "https://id.example.com")
    for line in ("GET /callback?code=abc&state=other HTTP/1.1", "GET /callback?error=access_denied&state=s1 HTTP/1.1",
                 "GET /callback?state=s1 HTTP/1.1", "POST /callback?code=abc&state=s1 HTTP/1.1", ""):
        with pytest.raises(ValueError):
            script.callback_answer(line, "s1")


def test_a_key_entry_without_the_key_in_the_environment_stops_before_any_connection(script, tmp_path, monkeypatch, capsys):
    raw = yaml.safe_load(FIXTURE.read_text(encoding="utf-8"))
    raw.update(auth={"type": "key"}, steps=["Open Settings, then API keys.", "Create a key that can only read."])
    path = tmp_path / "example_bookings.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    monkeypatch.delenv(script.KEY_VARIABLE, raising=False)
    assert script.main([str(path)]) == 1
    assert script.KEY_VARIABLE in capsys.readouterr().out


def _without_digest(tmp_path, **changes):
    """A key entry as a contributor first writes it (docs/ADDING-A-CONNECTION.md, step 1): no reviewed_digest yet."""
    raw = yaml.safe_load(FIXTURE.read_text(encoding="utf-8"))
    raw.update(auth={"type": "key"}, steps=["Open Settings, then API keys."])
    raw.update(changes)
    raw["tools"] = {name: value for name, value in raw["tools"].items() if name != "reviewed_digest"}
    path = tmp_path / f"{raw['slug']}.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    return path


def test_the_first_check_of_an_entry_without_a_digest_prints_the_one_to_paste(script, tmp_path, monkeypatch, capsys):
    async def listed(entry, headers):
        return TOOLS, None
    monkeypatch.setattr(script, "_list_and_probe", listed)
    monkeypatch.setenv(script.KEY_VARIABLE, "k")
    path = _without_digest(tmp_path)
    digest = connections.reviewed_digest(script.served(TOOLS)[0], ["list_event_types", "get_availability"])
    assert script.main([str(path)]) == 1                 # a first check never passes: nobody has reviewed the tools yet
    said = capsys.readouterr().out
    assert f"  reviewed_digest: {digest}" in said and "NOT PASSED: see above." in said
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    raw["tools"]["reviewed_digest"] = digest             # step 4: paste it and run the check again
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    assert script.main([str(path)]) == 0
    assert "PASSED: paste this output" in capsys.readouterr().out


@pytest.mark.parametrize("changes, reason", [
    ({"reach": {"url": "http://mcp.bookings.example.com/mcp"}}, "is not an https address"),
    ({"note": "Use the token xoxb-1234567890-abcdefghijkl for the workspace."}, "secret-shaped value"),
    ({"probe": "create_booking"}, "the probe is one of the read tools"),
])
def test_a_missing_digest_excuses_no_other_problem_of_the_entry(script, tmp_path, monkeypatch, capsys, changes, reason):
    async def reached(entry, headers):
        raise AssertionError("the server was reached")
    monkeypatch.setattr(script, "_list_and_probe", reached)
    monkeypatch.setenv(script.KEY_VARIABLE, "k")
    assert script.main([str(_without_digest(tmp_path, **changes))]) == 1
    assert reason in capsys.readouterr().out


def test_a_digest_that_is_no_digest_is_still_refused_and_the_catalog_still_wants_one(script, tmp_path, capsys):
    path = _without_digest(tmp_path)
    with pytest.raises(ValueError, match="reviewed_digest"):
        connections.load_entry(path)                     # what ships still carries the reviewed digest
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    raw["tools"]["reviewed_digest"] = "to do"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    assert script.main([str(path)]) == 1
    assert "tools.reviewed_digest" in capsys.readouterr().out
