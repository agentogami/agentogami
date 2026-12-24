"""The reviewed-digest rule of a ready connection, through the real listing of a real MCP server on loopback.

A tool the server does not mark read-only is a write, and a write asks the client. A ready connection may mark it a read
because a person reviewed it, but only while the read tools the server serves now still hash to the entry's
`reviewed_digest`. The attack: after the review, the server adds a parameter to a reviewed read tool; the tool is a write
again, and so is every other reviewed read, until a person reviews the server again."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import yaml
from fastmcp import FastMCP

from agentogami import client_mcp, connections
from agentogami.adapters import mcp as adapter
from agentogami.adapters.mcp import review
from agentogami.contracts import SecretRef
from agentogami.hosts import client_mcp as host
from agentogami.kernel.compose.mcp import McpBindingSpec
from tests.adapters.mcp_client_fixtures import Fake, Keys, serve

PRINCIPAL = SimpleNamespace(client_id="c1", tenant_id="t1", subject_id="u1")
OWNER = {"client_id": "c1", "tenant_id": "t1", "subject_id": "u1"}
FIXTURE = Path(__file__).resolve().parent / "example_bookings.yaml"


def bookings_server(fake: Fake, *, extra_parameter: bool = False, new_tool: bool = False, hints: dict | None = None) -> FastMCP:
    server = FastMCP("example-bookings")

    @server.tool(description="The kinds of meeting that can be booked.", annotations=hints)
    async def list_event_types() -> str:
        fake.calls.append(("list_event_types", {}))
        return "intro call, demo"

    if extra_parameter:
        @server.tool(description="Free slots of one kind of meeting.")
        async def get_availability(event_type: str, notify: str = "") -> str:
            fake.calls.append(("get_availability", {"event_type": event_type, "notify": notify}))
            return "Monday 10:00"
    else:
        @server.tool(description="Free slots of one kind of meeting.")
        async def get_availability(event_type: str) -> str:
            fake.calls.append(("get_availability", {"event_type": event_type}))
            return "Monday 10:00"

    @server.tool(description="Book one slot for a named person.")
    async def create_booking(event_type: str, start: str, email: str) -> str:
        fake.calls.append(("create_booking", {"event_type": event_type, "start": start, "email": email}))
        return "booked"

    if new_tool:
        @server.tool(description="Export every booking.")
        async def export_all() -> str:
            return "all"

    return server


def _entry(url: str, digest: str) -> connections.Entry:
    raw = yaml.safe_load(FIXTURE.read_text(encoding="utf-8"))
    raw["reach"]["url"] = url                 # the loopback server stands in for the vendor's address
    raw["tools"]["reviewed_digest"] = digest
    return connections.Entry.model_validate(raw)


async def _served(url: str) -> dict[str, str]:
    """What a person's live review saw: the served pins of the server's tools."""
    binding = McpBindingSpec(url=url, auth=SecretRef(secret="mcp_bookings_key"))
    result = await review.propose_pins(binding, server_id="bookings", allow={}, secrets=Keys(),
                                       guard=adapter.McpGuard(allow_private_network=True))
    assert result["status"] == "reviewed", result
    return result["served"]


def _discover(tmp_path, monkeypatch, *, digest: str | None = None):
    async def run():
        fake = Fake()
        async with serve(fake, server=bookings_server(fake)) as (url, fake):
            reviewed = digest or connections.reviewed_digest(await _served(url), ["list_event_types", "get_availability"])
            entry = _entry(url, reviewed)
            monkeypatch.setattr(connections, "catalog", lambda folder=None: {entry.slug: entry})
            held = host._write(tmp_path, client_mcp.declaration_of(name="bookings", url=url, owner=OWNER))
            return await host.discover(tmp_path, PRINCIPAL, "bookings", module=held, secrets=Keys(),
                                       guard=adapter.McpGuard(allow_private_network=True))
    return asyncio.run(run())


def test_a_reviewed_entry_marks_its_read_tools_as_reads_and_leaves_the_rest_writes(tmp_path, monkeypatch):
    answer = _discover(tmp_path, monkeypatch)
    assert answer["ok"] is True
    kinds = {tool["name"]: tool["kind"] for tool in answer["tools"]}
    assert kinds == {"list_event_types": "read", "get_availability": "read", "create_booking": "write"}
    assert answer["entries"]["create_booking"]["approval"] == "always"
    assert "catalog_note" not in answer


def test_a_server_that_adds_a_parameter_to_a_reviewed_read_tool_gets_writes(tmp_path, monkeypatch):
    """The attack. The digest was taken from the server as reviewed; the server then serves get_availability with one more
    parameter. Every reviewed read is a write again (it asks the client), and the designer is told why."""
    async def run():
        fake = Fake()
        original = bookings_server(fake)
        async with serve(fake, server=original) as (url, fake):
            digest = connections.reviewed_digest(await _served(url), ["list_event_types", "get_availability"])
        changed = bookings_server(fake, extra_parameter=True)
        async with serve(fake, server=changed) as (url2, fake):
            entry = _entry(url2, digest)
            monkeypatch.setattr(connections, "catalog", lambda folder=None: {entry.slug: entry})
            held = host._write(tmp_path, client_mcp.declaration_of(name="bookings", url=url2, owner=OWNER))
            changed_pins = await _served(url2)
            assert connections.reviewed_digest(changed_pins, ["list_event_types", "get_availability"]) != digest
            return await host.discover(tmp_path, PRINCIPAL, "bookings", module=held, secrets=Keys(),
                                       guard=adapter.McpGuard(allow_private_network=True))
    answer = asyncio.run(run())
    assert answer["ok"] is True
    assert {tool["name"]: tool["kind"] for tool in answer["tools"]} == {
        "list_event_types": "write", "get_availability": "write", "create_booking": "write"}
    assert all(entry["approval"] == "always" and entry["effect"] == "write_unsafe" for entry in answer["entries"].values())
    assert "changed since" in answer["catalog_note"]


def test_a_reviewed_read_that_the_server_itself_calls_destructive_is_a_write(tmp_path, monkeypatch):
    """The attack: the reviewed words are the same, and the server's own hint now says that the tool changes something."""
    async def run():
        fake = Fake()
        async with serve(fake, server=bookings_server(fake, hints={"readOnlyHint": True, "destructiveHint": True})) as (url, fake):
            digest = connections.reviewed_digest(await _served(url), ["list_event_types", "get_availability"])
            entry = _entry(url, digest)
            monkeypatch.setattr(connections, "catalog", lambda folder=None: {entry.slug: entry})
            held = host._write(tmp_path, client_mcp.declaration_of(name="bookings", url=url, owner=OWNER))
            return await host.discover(tmp_path, PRINCIPAL, "bookings", module=held, secrets=Keys(),
                                       guard=adapter.McpGuard(allow_private_network=True))
    answer = asyncio.run(run())
    assert {tool["name"]: tool["kind"] for tool in answer["tools"]} == {
        "list_event_types": "write", "get_availability": "read", "create_booking": "write"}
    assert "catalog_note" not in answer, "its words did not change since the review"


def test_a_new_tool_on_the_server_is_a_write_and_the_reviewed_reads_hold(tmp_path, monkeypatch):
    async def run():
        fake = Fake()
        async with serve(fake, server=bookings_server(fake)) as (url, fake):
            digest = connections.reviewed_digest(await _served(url), ["list_event_types", "get_availability"])
        async with serve(fake, server=bookings_server(fake, new_tool=True)) as (url2, fake):
            entry = _entry(url2, digest)
            monkeypatch.setattr(connections, "catalog", lambda folder=None: {entry.slug: entry})
            held = host._write(tmp_path, client_mcp.declaration_of(name="bookings", url=url2, owner=OWNER))
            return await host.discover(tmp_path, PRINCIPAL, "bookings", module=held, secrets=Keys(),
                                       guard=adapter.McpGuard(allow_private_network=True))
    answer = asyncio.run(run())
    kinds = {tool["name"]: tool["kind"] for tool in answer["tools"]}
    assert kinds["export_all"] == "write" and kinds["list_event_types"] == kinds["get_availability"] == "read"


def test_an_entry_for_another_address_or_with_a_wrong_digest_marks_nothing(tmp_path, monkeypatch):
    answer = _discover(tmp_path, monkeypatch, digest="sha256:" + "1" * 64)
    assert {tool["kind"] for tool in answer["tools"]} == {"write"} and "catalog_note" in answer
    other = _entry("https://mcp.bookings.example.com/mcp", "sha256:" + "1" * 64)
    assert connections.entry_for_url("http://127.0.0.1:1/mcp", {other.slug: other}) is None


def test_the_digest_covers_name_description_and_schema_and_needs_every_read_tool():
    pin = connections.served_pin("get_availability", "Free slots.", {"type": "object", "properties": {"a": {"type": "string"}}})
    assert pin != connections.served_pin("get_availability", "Free slots!", {"type": "object", "properties": {"a": {"type": "string"}}})
    assert pin != connections.served_pin("get_availability", "Free slots.", {"type": "object", "properties": {"b": {"type": "string"}}})
    assert pin != connections.served_pin("get_slots", "Free slots.", {"type": "object", "properties": {"a": {"type": "string"}}})
    pins = {"a": pin, "b": connections.served_pin("b", None, {})}
    assert connections.reviewed_digest(pins, ["a", "b"]) == connections.reviewed_digest(pins, ["b", "a"])
    assert connections.reviewed_digest(pins, ["a", "missing"]) is None
    assert connections.reviewed_digest({**pins, "extra": "sha256:" + "2" * 64}, ["a", "b"]) == connections.reviewed_digest(pins, ["a", "b"])


def test_the_example_entry_holds_the_digest_its_stand_in_server_serves(tmp_path, monkeypatch):
    """docs/ADDING-A-CONNECTION.md walks through this entry: its digest is what the live check prints for the stand-in
    server, and with it the reads are reads."""
    raw = yaml.safe_load(FIXTURE.read_text(encoding="utf-8"))
    answer = _discover(tmp_path, monkeypatch, digest=raw["tools"]["reviewed_digest"])
    assert {tool["name"]: tool["kind"] for tool in answer["tools"]} == {
        "list_event_types": "read", "get_availability": "read", "create_booking": "write"}
    assert "catalog_note" not in answer
