"""phase 2: the agent's MCP server (hosts/delivery_mcp.py; spec docs/refactor/specs/developer-platform-mcp.md decision 7).

On the real served host and Postgres, with a scripted model (no live call). The conformance tests drive the endpoint with the pinned
`fastmcp` Client AND the MCP SDK's own streamable HTTP client, both over an ASGI transport; the rest speak JSON-RPC by hand so the
bytes of a refusal can be compared. Attack-asserting: a foreign Origin, a cookie alone, a forged assertion and a foreign run all
REFUSE and start nothing; an injected exception leaks no text; a key never meets another key's conversation or run; the tool list is
exactly `{ask, get_run}` (no tool decides an approval).

Evidence for the Studio snippets: `tests/fixtures/mcp_tools_list.json` is the `tools/list` result as served (a snapshot the test compares)."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from pathlib import Path
from typing import Any

import httpx
import pytest
from delivery_harness import delivery_client, serving_delivery, widget_block, working
from sqlalchemy import text
from test_api import ALICE, ALICE_TOKEN, BOB, BOB_TOKEN, api_db, bearer, fetch, no_network, on_the_host, token_entry, token_variable  # noqa: F401
from wiring_harness import edit_yaml, settings_for

from agentogami.hosts import delivery_mcp
from agentogami.hosts.developer_gateway import MCP_WWW_AUTHENTICATE
from agentogami.hosts.wiring import DEVELOPER_GATEWAY_DIGEST_VAR
from agentogami.testing.census.models import Text

pytestmark = pytest.mark.postgres

SNAPSHOT = Path(__file__).resolve().parents[1] / "fixtures" / "mcp_tools_list.json"
H = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
LATEST, PREVIOUS = "2025-11-25", "2025-06-18"
FIXED = {code: f"{code}: {sentence}" for code, sentence in delivery_mcp.SENTENCES.items()}
GSECRET = "gateway-secret-for-ws-0123456789abcdef0123456789abcdef0123456789abcdef01"
DIGEST = hashlib.sha256(GSECRET.encode()).hexdigest()
KEY1, KEY2 = "0123456789ab", "ba9876543210"


def asserted(key_id: str = KEY1, secret: str = GSECRET) -> dict[str, str]:
    return {"X-Agentogami-Gateway": secret, "X-Agentogami-Key": key_id}


def served(api_db, tmp_path, monkeypatch=None, *, widget=False, digest: str | None = None, **client):
    if monkeypatch is not None:
        monkeypatch.delenv(DEVELOPER_GATEWAY_DIGEST_VAR, raising=False)
        if digest is not None:
            monkeypatch.setenv(DEVELOPER_GATEWAY_DIGEST_VAR, digest)
    root = delivery_client(tmp_path, widget=widget_block() if widget else False, **client)
    return root, settings_for(api_db, tmp_path, root)


def frames(response: httpx.Response) -> list[dict[str, Any]]:
    """The JSON-RPC messages of a server-sent stream (or of a plain JSON body)."""
    if response.headers.get("content-type", "").startswith("application/json"):
        body = response.json()
        return body if isinstance(body, list) else [body]
    out = []
    for block in response.text.replace("\r\n", "\n").split("\n\n"):
        data = "".join(line[5:].strip() for line in block.split("\n") if line.startswith("data:"))
        if data:
            out.append(json.loads(data))
    return out


def answer(response: httpx.Response) -> dict[str, Any]:
    """The one message that answers the request (it has an `id`); notifications ride before it."""
    return next(message for message in frames(response) if "id" in message)


async def rpc(api, method: str, params: dict | None = None, *, who: dict | None = None, version: str | None = LATEST, ident: int = 1,
              headers: dict | None = None, token: str | None = None) -> httpx.Response:
    body: dict[str, Any] = {"jsonrpc": "2.0", "id": ident, "method": method}
    if params is not None:
        body["params"] = params
    sent = {**H, **(ALICE if who is None else who), **({"mcp-protocol-version": version} if version else {}), **(headers or {})}
    return await api.client.post("/mcp", headers=sent, json=body)


async def call(api, name: str, arguments: dict | None = None, **options) -> dict[str, Any]:
    reply = await rpc(api, "tools/call", {"name": name, "arguments": arguments or {}}, **options)
    assert reply.status_code == 200, reply.text
    return answer(reply)


def result_of(message: dict[str, Any]) -> dict[str, Any]:
    assert "result" in message, message
    return message["result"]


def structured(message: dict[str, Any]) -> dict[str, Any]:
    result = result_of(message)
    assert result["isError"] is False, result
    return result["structuredContent"]


def error_code(message: dict[str, Any]) -> str:
    result = result_of(message)
    assert result["isError"] is True, result
    assert result["content"][0]["text"] == FIXED[result["_meta"]["code"]], "only the fixed sentence leaves"
    assert "structuredContent" not in result
    return result["_meta"]["code"]


async def runs(api, sql: str = "SELECT run_id, status, session_id, principal->>'subject_id' AS subject FROM runs ORDER BY created_at"):
    return await fetch(api.host, sql.replace(" FROM runs", " FROM runs WHERE client_id = :c", 1), c=api.kernel.host.settings.client_id)


# ---- conformance: the pinned fastmcp Client and the SDK's own client ------------------------------------------------------------


def asgi_factory(app):
    """The `httpx_client_factory` both clients take: their requests go to the app in this process, with their own headers."""
    def factory(headers=None, timeout=None, auth=None, **_ignored):
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://agentogami.test", headers=headers,
                                 timeout=timeout if timeout is not None else 30.0, auth=auth, follow_redirects=True)
    return factory


def test_the_pinned_fastmcp_client_speaks_to_it_end_to_end(api_db, tmp_path):
    from fastmcp import Client
    from fastmcp.client.transports import StreamableHttpTransport
    from mcp.shared.exceptions import McpError

    root, settings = served(api_db, tmp_path, mcp=True, agent_purpose="Answers questions about the bakery's orders.")

    async def scenario():
        async with serving_delivery(settings, root, replies=[Text("first answer"), Text("second answer")]) as api:
            async with working(api.kernel):
                transport = StreamableHttpTransport("http://agentogami.test/mcp", headers=ALICE, httpx_client_factory=asgi_factory(api.app))
                seen: dict[str, Any] = {}
                async with Client(transport) as client:
                    seen["init"] = client.initialize_result
                    seen["ping"] = await client.ping()
                    seen["tools"] = await client.list_tools()
                    seen["resources"] = await client.list_resources()
                    seen["card"] = await client.read_resource("agent://card")
                    first = await client.call_tool("ask", {"message": "what do you sell?"})
                    seen["first"] = first
                    seen["second"] = await client.call_tool("ask", {"message": "and tomorrow?", "conversation_id": first.structured_content["conversation_id"]})
                    seen["get"] = await client.call_tool("get_run", {"run_id": first.structured_content["run_id"]})
                    seen["bad"] = await client.call_tool("ask", {"message": ""}, raise_on_error=False)
                    seen["unknown"] = None
                    try:
                        await client.call_tool("approve", {"run_id": "x"})
                    except McpError as refused:
                        seen["unknown"] = str(refused)
                seen["runs"] = await runs(api)
                return seen

    seen = on_the_host(root, scenario())
    assert seen["init"].protocolVersion == LATEST and seen["init"].capabilities.tools and seen["init"].capabilities.resources
    assert seen["ping"] is True
    assert [tool.name for tool in seen["tools"]] == ["ask", "get_run"]
    assert [str(resource.uri) for resource in seen["resources"]] == ["agent://card"]
    card = json.loads(seen["card"][0].text)
    assert card["purpose"] == "Answers questions about the bakery's orders." and card["model"] == "assist-minimal"
    assert seen["first"].structured_content["status"] == "completed" and seen["first"].structured_content["answer"] == "first answer"
    assert seen["second"].structured_content["conversation_id"] == seen["first"].structured_content["conversation_id"]
    assert seen["get"].structured_content["answer"] == "first answer" and seen["get"].structured_content["conversation_id"] is None
    assert seen["bad"].is_error is True and "invalid_arguments" in seen["bad"].content[0].text
    assert seen["unknown"] is not None and "Unknown tool" in seen["unknown"]
    assert len({run["session_id"] for run in seen["runs"]}) == 1 and len(seen["runs"]) == 2, "one conversation_id is one session"


def test_the_sdks_streamable_http_client_speaks_to_it_end_to_end(api_db, tmp_path):
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    root, settings = served(api_db, tmp_path, mcp=True)

    async def scenario():
        async with serving_delivery(settings, root, replies=[Text("sdk answer")]) as api:
            async with working(api.kernel):
                seen: dict[str, Any] = {}
                async with streamablehttp_client("http://agentogami.test/mcp", headers=ALICE, httpx_client_factory=asgi_factory(api.app)) as (read, write, _):
                    async with ClientSession(read, write) as session:
                        seen["init"] = await session.initialize()
                        seen["tools"] = await session.list_tools()
                        seen["resources"] = await session.list_resources()
                        seen["card"] = await session.read_resource("agent://card")
                        seen["ask"] = await session.call_tool("ask", {"message": "hello"})
                        seen["bad"] = await session.call_tool("get_run", {"run_id": "../etc/passwd"})
                        seen["missing"] = await session.call_tool("get_run", {"run_id": "run_" + "0" * 32})
                        seen["ping"] = await session.send_ping()
                return seen

    seen = on_the_host(root, scenario())
    assert seen["init"].protocolVersion == LATEST and seen["init"].serverInfo.name == "assist-minimal"
    assert [tool.name for tool in seen["tools"].tools] == ["ask", "get_run"]
    assert seen["tools"].tools[0].outputSchema == delivery_mcp.RUN_ANSWER
    assert json.loads(seen["card"].contents[0].text)["name"] == "Assist minimal"
    assert seen["ask"].isError is False and seen["ask"].structuredContent["answer"] == "sdk answer"
    assert seen["bad"].isError is True and seen["bad"].content[0].text == FIXED["invalid_arguments"]
    assert seen["missing"].isError is True and seen["missing"].content[0].text == FIXED["run_not_found"]


def test_initialize_negotiates_both_protocol_versions_and_the_tool_list_is_the_snapshot(api_db, tmp_path):
    root, settings = served(api_db, tmp_path, mcp=True)
    init = {"capabilities": {}, "clientInfo": {"name": "conformance", "version": "1"}}

    async def scenario():
        async with serving_delivery(settings, root) as api:
            seen: dict[str, Any] = {}
            for version in (LATEST, PREVIOUS):
                seen[version] = await rpc(api, "initialize", {"protocolVersion": version, **init}, version=version)
            seen["unknown_version"] = await rpc(api, "initialize", {"protocolVersion": "2031-01-01", **init}, version=None)
            seen["bad_header"] = await rpc(api, "tools/list", version="2031-01-01")
            seen["list"] = await rpc(api, "tools/list")
            seen["ping"] = await rpc(api, "ping")
            seen["notification"] = await api.client.post("/mcp", headers={**H, **ALICE, "mcp-protocol-version": LATEST},
                                                         json={"jsonrpc": "2.0", "method": "notifications/initialized"})
            return seen

    seen = on_the_host(root, scenario())
    for version in (LATEST, PREVIOUS):
        reply = seen[version]
        assert reply.status_code == 200 and reply.headers["content-type"].startswith("text/event-stream")
        assert "mcp-session-id" not in reply.headers, "stateless: no session is made"
        body = result_of(answer(reply))
        assert body["protocolVersion"] == version
        assert body["serverInfo"]["name"] == "assist-minimal" and body["capabilities"]["tools"] == {"listChanged": False}
        assert body["capabilities"]["resources"] == {"subscribe": False, "listChanged": False} and "prompts" not in body["capabilities"]
        assert "ask" in body["instructions"] and "get_run" in body["instructions"]
    assert result_of(answer(seen["unknown_version"]))["protocolVersion"] == LATEST, "an unknown version is answered with the latest one"
    assert seen["bad_header"].status_code == 400, "a protocol header the SDK does not know is refused by the transport"
    assert result_of(answer(seen["ping"])) == {}
    assert seen["notification"].status_code == 202
    listed = result_of(answer(seen["list"]))
    assert [tool["name"] for tool in listed["tools"]] == ["ask", "get_run"], "exactly two tools: nothing decides an approval"
    assert listed == json.loads(SNAPSHOT.read_text(encoding="utf-8")), "the tools/list snapshot (tests/fixtures/mcp_tools_list.json)"
    ask, get_run = listed["tools"]
    # MCP handbook 7.9 and 15: `ask` runs the agent, which may reach the client's systems and the web (open world) and may write,
    # but a write waits for a person's approval on the server and this key cannot approve (not destructive); `get_run` only reads our store
    assert ask["title"] == "Ask the agent" and get_run["title"] == "Get a run"
    assert ask["annotations"] == {"title": "Ask the agent", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": False,
                                  "openWorldHint": True}
    assert get_run["annotations"] == {"title": "Get a run", "readOnlyHint": True, "idempotentHint": True, "openWorldHint": False}
    assert ask["outputSchema"] == get_run["outputSchema"] == delivery_mcp.RUN_ANSWER
    assert ask["inputSchema"]["required"] == ["message"] and ask["inputSchema"]["additionalProperties"] is False
    assert get_run["inputSchema"]["properties"]["wait_s"]["maximum"] == 60


def test_get_and_delete_are_405_and_the_endpoint_exists_only_with_mcp_true(api_db, tmp_path):
    root, settings = served(api_db, tmp_path, mcp=True)
    off_root, off_settings = served(api_db, tmp_path / "off")

    async def scenario():
        out: dict[str, Any] = {}
        async with serving_delivery(settings, root) as api:
            for method in ("GET", "DELETE", "PUT", "PATCH"):
                out[method] = await api.client.request(method, "/mcp", headers={**H, **ALICE})
            out["post_without_accept"] = await api.client.post("/mcp", headers={"Content-Type": "application/json", **ALICE}, json={})
        return out

    async def off():
        async with serving_delivery(off_settings, off_root) as api:
            return [await api.client.request(method, "/mcp", headers={**H, **ALICE}, json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
                    for method in ("POST", "GET")], getattr(api.app.state, "mcp", None)

    out = on_the_host(root, scenario())
    for method in ("GET", "DELETE", "PUT", "PATCH"):
        assert out[method].status_code == 405 and out[method].headers["allow"] == "POST", method
    assert out["post_without_accept"].status_code == 406
    (post, get), endpoint = on_the_host(off_root, off())
    assert post.status_code == 404 and get.status_code == 404 and endpoint is None, "mcp: false (the default) mounts nothing"


# ---- the answers -----------------------------------------------------------------------------------------------------------------


def test_ask_completed_waiting_working_refused_and_get_run(api_db, tmp_path, monkeypatch):
    root, settings = served(api_db, tmp_path, mcp=True)
    monkeypatch.setattr(delivery_mcp, "ASK_WAIT_S", 0.4)

    async def park(api, status):
        for _ in range(300):
            rows = await runs(api, "SELECT run_id, status FROM runs")
            fresh = [row for row in rows if row["status"] == "admitted"]
            if fresh:
                async with api.host.engine.begin() as connection:
                    await connection.execute(text("UPDATE runs SET status = :s WHERE run_id = :r"), {"s": status, "r": fresh[0]["run_id"]})
                return
            await asyncio.sleep(0.02)

    async def scenario():
        async with serving_delivery(settings, root, replies=[Text("the answer")]) as api:
            seen: dict[str, Any] = {}
            # no worker: the run waits past the call's wait -> working, then a worker finishes it and get_run reads it
            seen["working"] = await call(api, "ask", {"message": "slow one", "conversation_id": "c-slow"})
            run_id = structured(seen["working"])["run_id"]
            async with working(api.kernel):
                seen["collected"] = await call(api, "get_run", {"run_id": run_id, "wait_s": 5})
                seen["again"] = await call(api, "get_run", {"run_id": run_id})
            # a run that needs an approval is told so, not completed by the call
            parker = asyncio.create_task(park(api, "waiting_approval"))
            seen["waiting"] = await call(api, "ask", {"message": "refund my order"})
            await parker
            seen["waiting_read"] = await call(api, "get_run", {"run_id": structured(seen["waiting"])["run_id"]})
            seen["runs"] = await runs(api)
            return seen

    seen = on_the_host(root, scenario())
    working_view = structured(seen["working"])
    assert (working_view["status"], working_view["answer"], working_view["citations"]) == ("working", None, [])
    assert working_view["conversation_id"] == "c-slow" and working_view["run_id"].startswith("run_")
    collected = structured(seen["collected"])
    assert (collected["status"], collected["answer"], collected["run_id"]) == ("completed", "the answer", working_view["run_id"])
    assert collected["conversation_id"] is None and "refused" not in collected
    assert structured(seen["again"])["answer"] == "the answer"
    for key in ("waiting", "waiting_read"):
        view = structured(seen[key])
        assert (view["status"], view["answer"], view["citations"]) == ("waiting_approval", delivery_mcp_waiting(), [])
    assert [row["status"] for row in seen["runs"]] == ["completed", "waiting_approval"], "the call did not complete the run that waits"


def delivery_mcp_waiting() -> str:
    from agentogami.hosts.delivery_openai import WAITING_TEXT
    return WAITING_TEXT


def test_a_content_filter_refusal_is_an_answer_and_another_failure_is_agent_incomplete(api_db, tmp_path, monkeypatch):
    from test_delivery_content_filter import ASKED, ENGLISH, fail_the_run, filtered
    from test_delivery_content_filter import working as tolerant_worker

    root, settings = served(api_db, tmp_path, mcp=True)
    other_root, other_settings = served(api_db, tmp_path / "other", mcp=True)    # (a client of its own: its runs are not the first host's)

    async def scenario():
        async with serving_delivery(settings, root, replies=[filtered()]) as api:
            seen: dict[str, Any] = {}
            async with tolerant_worker(api.kernel):
                seen["refused"] = await call(api, "ask", {"message": ASKED})
            seen["read"] = await call(api, "get_run", {"run_id": structured(seen["refused"])["run_id"]})
        return seen

    async def other():
        async with serving_delivery(other_settings, other_root, replies=[]) as api:
            failing = asyncio.create_task(fail_the_run(api))
            reply = await call(api, "ask", {"message": "anything"})
            await failing
            return reply, await call(api, "get_run", {"run_id": reply["result"]["_meta"]["run_id"]})

    seen = on_the_host(root, scenario())
    refused = structured(seen["refused"])
    assert (refused["status"], refused["answer"], refused["refused"], refused["citations"]) == ("failed", ENGLISH, "content_filter", [])
    assert structured(seen["read"])["answer"] == ENGLISH and structured(seen["read"])["refused"] == "content_filter"
    reply, read = on_the_host(other_root, other())
    assert error_code(reply) == "agent_incomplete" and error_code(read) == "agent_incomplete"
    assert reply["result"]["_meta"]["run_id"].startswith("run_")
    assert "refused" not in json.dumps(reply)


def test_conversations_continue_per_conversation_id_and_are_isolated_between_keys_and_runs_between_keys(api_db, tmp_path):
    root, settings = served(api_db, tmp_path, mcp=True)

    async def scenario():
        async with serving_delivery(settings, root, replies=[Text("a1"), Text("a2"), Text("a3"), Text("b1"), Text("a4")]) as api:
            async with working(api.kernel):
                seen: dict[str, Any] = {}
                first = structured(await call(api, "ask", {"message": "hi", "conversation_id": "shared-name"}))
                structured(await call(api, "ask", {"message": "again", "conversation_id": "shared-name"}))
                structured(await call(api, "ask", {"message": "other thread", "conversation_id": "another"}))
                bob = structured(await call(api, "ask", {"message": "hi", "conversation_id": "shared-name"}, who=BOB))
                fresh = structured(await call(api, "ask", {"message": "no id"}))
                seen["fresh"] = fresh
                seen["rows"] = await runs(api)
                seen["bob_reads_alice"] = await call(api, "get_run", {"run_id": first["run_id"]}, who=BOB)
                seen["unknown"] = await call(api, "get_run", {"run_id": "run_" + "0" * 32}, who=BOB)
                seen["alice_reads"] = await call(api, "get_run", {"run_id": first["run_id"]})
                seen["bob_run"] = bob["run_id"]
                seen["alice_reads_bob"] = await call(api, "get_run", {"run_id": bob["run_id"]})
                return seen

    seen = on_the_host(root, scenario())
    by_subject = {}
    for row in seen["rows"]:
        by_subject.setdefault(row["subject"], []).append(row["session_id"])
    alice, bob = by_subject["u1"], by_subject["u2"]
    assert alice[0] == alice[1] and alice[0] != alice[2] and alice[0] != alice[3], "same id: one session; another id or none: another"
    assert all(session.startswith("mcp-") and len(session) == 36 for session in alice + bob)
    expected = "mcp-" + hashlib.sha256("\0".join(("t1", "u1", "shared-name")).encode()).hexdigest()[:32]
    assert alice[0] == expected, "mcp- + sha256(tenant, subject, conversation_id)[:32]"
    assert bob[0] != alice[0], "another key's same conversation_id is another session"
    assert len(seen["fresh"]["conversation_id"]) >= 16
    gone = seen["bob_reads_alice"]
    assert error_code(gone) == "run_not_found"
    # identical to an unknown id, byte for byte (the id is not echoed)
    assert json.dumps(gone["result"], sort_keys=True) == json.dumps(seen["unknown"]["result"], sort_keys=True)
    assert structured(seen["alice_reads"])["answer"] == "a1"
    assert error_code(seen["alice_reads_bob"]) == "run_not_found"


def test_an_unknown_tool_bad_arguments_and_an_unknown_resource_are_refused_with_fixed_words(api_db, tmp_path):
    root, settings = served(api_db, tmp_path, mcp=True)
    bad_asks = [{}, {"message": ""}, {"message": "   "}, {"message": 7}, {"message": "x" * 200_001}, {"message": "a\x00b"},
                {"message": "hi", "conversation_id": ""}, {"message": "hi", "conversation_id": "x" * 129}, {"message": "hi", "conversation_id": "a\nb"},
                {"message": "hi", "conversation_id": 5}, {"message": "hi", "extra": "field"}, {"message": "hi", "run_id": "x"}]
    bad_gets = [{}, {"run_id": ""}, {"run_id": "../etc/passwd"}, {"run_id": "a b"}, {"run_id": "r" * 129}, {"run_id": 5},
                {"run_id": "run_1", "wait_s": -1}, {"run_id": "run_1", "wait_s": 61}, {"run_id": "run_1", "wait_s": "5"},
                {"run_id": "run_1", "wait_s": 1.5}, {"run_id": "run_1", "wait_s": True}, {"run_id": "run_1", "other": 1}]

    async def scenario():
        async with serving_delivery(settings, root, replies=[]) as api:
            seen: dict[str, Any] = {"asks": [await call(api, "ask", args) for args in bad_asks],
                                    "gets": [await call(api, "get_run", args) for args in bad_gets]}
            seen["unknown"] = await call(api, "approve", {"run_id": "run_1"})
            seen["unknown_tool_args"] = await call(api, "ask ", {"message": "hi"})
            # R5: none of the knowledge tools (search, fetch, list, outline, mentions) is served here, with or without arguments
            from agentogami.capabilities.retrieval.structure import KNOWLEDGE_TOOL_NAMES
            seen["knowledge"] = [await call(api, name, args) for name in sorted(KNOWLEDGE_TOOL_NAMES)
                                 for args in ({}, {"query": "x", "phrase": "x", "source": "x", "passage_id": "x"})]
            seen["resource"] = answer(await rpc(api, "resources/read", {"uri": "agent://secrets"}))
            seen["file"] = answer(await rpc(api, "resources/read", {"uri": "file:///etc/passwd"}))
            seen["method"] = answer(await rpc(api, "prompts/list"))
            seen["rows"] = await runs(api)
            return seen

    seen = on_the_host(root, scenario())
    for message in seen["asks"] + seen["gets"]:
        assert error_code(message) == "invalid_arguments"
    assert seen["rows"] == [], "an invalid call starts nothing"
    for message in (seen["unknown"], seen["unknown_tool_args"], *seen["knowledge"]):
        assert message["error"] == {"code": -32602, "message": "Unknown tool"}
    for message in (seen["resource"], seen["file"]):
        assert message["error"] == {"code": -32002, "message": "Resource not found"}
    assert seen["method"]["error"]["code"] == -32601


def test_the_card_tells_what_the_agent_is_and_nothing_about_its_insides(api_db, tmp_path):
    root, settings = served(api_db, tmp_path, mcp=True, agent_purpose="Answers questions about the bakery's orders.")
    plain_root, plain_settings = served(api_db, tmp_path / "plain", mcp=True)

    api_instructions: list[str] = []

    async def card(settings, root):
        async with serving_delivery(settings, root) as api:
            listed = result_of(answer(await rpc(api, "resources/list")))
            read = result_of(answer(await rpc(api, "resources/read", {"uri": "agent://card"})))
            api_instructions.append(str(api.kernel.spec.instructions))
            return listed, read

    listed, read = on_the_host(root, card(settings, root))
    assert listed["resources"] == [{"uri": "agent://card", "name": "card", "title": "Agent card", "mimeType": "application/json",
                                    "description": listed["resources"][0]["description"]}]
    (content,) = read["contents"]
    assert content["uri"] == "agent://card" and content["mimeType"] == "application/json"
    body = json.loads(content["text"])
    assert list(body) == ["name", "model", "purpose", "tools", "approvals"]
    assert body["name"] == "Assist minimal" and body["model"] == "assist-minimal" and body["purpose"].startswith("Answers questions")
    assert body["approvals"].startswith("A step that changes something outside the conversation") and "cannot approve" in body["approvals"]
    assert body["tools"] == [] or all(isinstance(word, str) for word in body["tools"])
    text_blob = content["text"]
    spec = api_instructions[0]
    assert spec[:40] not in text_blob, "the agent's instructions are not on its card"
    for inner in ("instructions", "prompt", "token", "secret", "sk-"):
        assert inner not in text_blob.lower().replace("approvals", ""), inner
    _, plain = on_the_host(plain_root, card(plain_settings, plain_root))
    assert "purpose" not in json.loads(plain["contents"][0]["text"]), "no purpose line, no field"


# ---- progress and the waits -------------------------------------------------------------------------------------------------------


def test_progress_notifications_come_only_to_a_client_that_asks_and_the_run_goes_on_after_the_wait(api_db, tmp_path, monkeypatch):
    root, settings = served(api_db, tmp_path, mcp=True)
    monkeypatch.setattr(delivery_mcp, "ASK_WAIT_S", 0.7)
    monkeypatch.setattr(delivery_mcp, "PROGRESS_EVERY_S", 0.2)

    async def scenario():
        async with serving_delivery(settings, root, replies=[Text("late")]) as api:
            seen: dict[str, Any] = {}
            body = {"name": "ask", "arguments": {"message": "slow"}}
            seen["with"] = await rpc(api, "tools/call", {**body, "_meta": {"progressToken": "tok-1"}})
            seen["without"] = await rpc(api, "tools/call", body, ident=2)
            seen["get_with"] = await rpc(api, "tools/call", {"name": "get_run", "arguments": {"run_id": structured(answer(seen["with"]))["run_id"], "wait_s": 1},
                                                              "_meta": {"progressToken": 9}}, ident=3)
            async with working(api.kernel):
                await asyncio.sleep(0.6)
                seen["after"] = await call(api, "get_run", {"run_id": structured(answer(seen["with"]))["run_id"]})
            return seen

    seen = on_the_host(root, scenario())
    notes = [m for m in frames(seen["with"]) if m.get("method") == "notifications/progress"]
    assert len(notes) >= 2, "a progress notification every PROGRESS_EVERY_S while it waits"
    assert all(n["params"]["progressToken"] == "tok-1" for n in notes)
    assert [n["params"]["progress"] for n in notes] == sorted({n["params"]["progress"] for n in notes}), "progress only rises"
    assert structured(answer(seen["with"]))["status"] == "working"
    assert not [m for m in frames(seen["without"]) if m.get("method") == "notifications/progress"], "no token, no notification"
    assert [m for m in frames(seen["get_with"]) if m.get("method") == "notifications/progress"]
    assert structured(seen["after"])["answer"] == "late", "the call that stopped waiting did not cancel the run"


def test_an_ask_that_outlives_its_caller_does_not_cancel_the_run(api_db, tmp_path, monkeypatch):
    root, settings = served(api_db, tmp_path, mcp=True)
    monkeypatch.setattr(delivery_mcp, "ASK_WAIT_S", 30.0)

    async def scenario():
        async with serving_delivery(settings, root, replies=[Text("kept")]) as api:
            task = asyncio.create_task(rpc(api, "tools/call", {"name": "ask", "arguments": {"message": "leave early"}}))
            for _ in range(200):
                if await runs(api):
                    break
                await asyncio.sleep(0.02)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            async with working(api.kernel):
                for _ in range(200):
                    rows = await runs(api)
                    if rows and rows[0]["status"] == "completed":
                        break
                    await asyncio.sleep(0.02)
            return await runs(api)

    assert [row["status"] for row in on_the_host(root, scenario())] == ["completed"]


# ---- who may call ----------------------------------------------------------------------------------------------------------------


def test_every_wrong_credential_is_the_same_401_with_the_challenge_and_starts_nothing(api_db, tmp_path, monkeypatch):
    root, settings = served(api_db, tmp_path, monkeypatch, widget=True, digest=DIGEST, mcp=True)
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "ask", "arguments": {"message": "hi"}}}

    async def scenario():
        async with serving_delivery(settings, root, replies=[Text("x")]) as api:
            attempts = {
                "none": {}, "unknown": {"Authorization": "Bearer akt-not-a-token"}, "basic": {"Authorization": "Basic YTpi"},
                "lowercase": {"Authorization": "bearer " + ALICE_TOKEN}, "empty": {"Authorization": "Bearer "},
                "cookie_only": {"Cookie": "owner_session=abc; session=abc"},
                "forged_assertion": asserted(secret="wrong-secret"), "digest_as_secret": asserted(secret=DIGEST),
                "assertion_without_key": {"X-Agentogami-Gateway": GSECRET}, "assertion_beside_token": {**asserted(secret="wrong"), **ALICE},
            }
            out = {name: await api.client.post("/mcp", headers={**H, **who}, json=body) for name, who in attempts.items()}
            out["rows"] = await runs(api)
            return out

    out = on_the_host(root, scenario())
    rows = out.pop("rows")
    assert rows == [], "nothing started"
    first = out["none"]
    no_token = {"none", "cookie_only", "basic", "lowercase"}      # no `Authorization: Bearer` came at all (RFC 6750: no `error`); the others sent a credential that does not hold
    for name, reply in out.items():
        assert reply.status_code == 401, name
        expected = 'Bearer realm="agentogami"' if name in no_token else MCP_WWW_AUTHENTICATE
        assert reply.headers["www-authenticate"] == expected, name
        assert reply.content == first.content, name
    assert MCP_WWW_AUTHENTICATE == 'Bearer realm="agentogami", error="invalid_token"'
    assert first.json()["error"]["code"] == "invalid_api_key"


def test_a_page_of_another_host_cannot_call_it_even_with_a_good_key(api_db, tmp_path):
    root, settings = served(api_db, tmp_path, mcp=True)
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "ask", "arguments": {"message": "hi"}}}

    async def scenario():
        async with serving_delivery(settings, root, replies=[Text("ok")] * 3) as api:
            async with working(api.kernel):
                out = {}
                for origin in ("https://evil.example.net", "null", "http://agentogami.test.evil.net", "http://evil.test", "file://", "javascript:alert(1)",
                               "https://agentogami.test@evil.net", "http://agentogami.test/path"):
                    out[origin] = await api.client.post("/mcp", headers={**H, **ALICE, "Origin": origin}, json=body)
                out["same_host"] = await api.client.post("/mcp", headers={**H, **ALICE, "Origin": "http://agentogami.test"}, json=body)
                out["same_host_other_port"] = await api.client.post("/mcp", headers={**H, **ALICE, "Origin": "https://agentogami.test:8443"}, json=body)
                out["no_origin"] = await api.client.post("/mcp", headers={**H, **ALICE}, json=body)
                out["rows"] = await runs(api)
                return out

    out = on_the_host(root, scenario())
    rows = out.pop("rows")
    for name, reply in out.items():
        if name in ("same_host", "same_host_other_port", "no_origin"):
            assert reply.status_code == 200, name
        else:
            assert reply.status_code == 403 and reply.json()["error"]["code"] == "forbidden_origin", name
    assert len(rows) == 3, "only the three same-host calls started a run"


def test_an_internal_agent_answers_only_client_staff_over_mcp(api_db, tmp_path):
    root, settings = served(api_db, tmp_path, mcp=True, audience="internal")
    edit_yaml(root / "deploy" / "dev.yaml", lambda deploy: deploy["identity"]["tokens"].append(
        {**token_entry("staff", "t1", "staff1"), "client_staff": True}))
    staff_token = "akt-staff-1a2b3c4d5e6f708192a3b4c5d6e7f809"

    async def scenario():
        async with serving_delivery(settings, root, replies=[Text("staff answer")], extra_secrets={token_variable("staff"): staff_token}) as api:
            async with working(api.kernel):
                out = {}
                for name, who in (("plain", ALICE), ("staff", bearer(staff_token))):
                    out[name] = await rpc(api, "tools/call", {"name": "ask", "arguments": {"message": "hi"}}, who=who)
                    out[name + "_list"] = await rpc(api, "tools/list", who=who)
                out["rows"] = await runs(api)
                return out

    out = on_the_host(root, scenario())
    assert out["plain"].status_code == 403 and out["plain"].json()["error"]["code"] == "internal_agent"
    assert out["plain_list"].status_code == 403, "not even the tool list"
    assert structured(answer(out["staff"]))["answer"] == "staff answer" and out["staff_list"].status_code == 200
    assert [row["subject"] for row in out["rows"]] == ["staff1"], "the refused key started nothing"


def test_a_developer_key_through_the_gateway_assertion_is_its_own_principal_and_is_limited_per_key(api_db, tmp_path, monkeypatch):
    root, settings = served(api_db, tmp_path, monkeypatch, widget=True, digest=DIGEST, mcp=True, limits={"completions": 2})

    async def scenario():
        async with serving_delivery(settings, root, replies=[Text(f"a{i}") for i in range(6)]) as api:
            async with working(api.kernel):
                out: dict[str, Any] = {}
                out["one"] = [await call(api, "ask", {"message": f"q{i}", "conversation_id": "c"}, who=asserted(KEY1)) for i in range(3)]
                out["two"] = await call(api, "ask", {"message": "q", "conversation_id": "c"}, who=asserted(KEY2))
                out["list_not_limited"] = [await rpc(api, "tools/list", who=asserted(KEY1)) for _ in range(5)]
                out["get_not_limited"] = [await call(api, "get_run", {"run_id": "run_" + "0" * 32}, who=asserted(KEY1)) for _ in range(3)]
                out["rows"] = await runs(api)
                return out

    out = on_the_host(root, scenario())
    assert [m["result"]["isError"] for m in out["one"]] == [False, False, True]
    assert error_code(out["one"][2]) == "rate_limited" and out["one"][2]["result"]["_meta"]["retry_after_s"] >= 1
    assert structured(out["two"])["status"] == "completed", "another key has its own allowance (the proxy's one address is not the limit)"
    assert all(reply.status_code == 200 for reply in out["list_not_limited"])
    assert all(error_code(m) == "run_not_found" for m in out["get_not_limited"])
    assert [(row["subject"]) for row in out["rows"]] == [f"developer-key:{KEY1}"] * 2 + [f"developer-key:{KEY2}"]
    assert out["rows"][0]["session_id"] != out["rows"][2]["session_id"], "the same conversation_id from two keys is two sessions"


def test_the_assertion_reaches_mcp_by_post_only_and_a_key_has_no_tool_to_decide_an_approval(api_db, tmp_path, monkeypatch):
    root, settings = served(api_db, tmp_path, monkeypatch, widget=True, digest=DIGEST, mcp=True)

    async def scenario():
        async with serving_delivery(settings, root) as api:
            out = {}
            for method, path in (("GET", "/mcp"), ("DELETE", "/mcp"), ("POST", "/mcp/"), ("POST", "/mcp/x"), ("POST", "/api/approvals"), ("GET", "/api/approvals")):
                out[(method, path)] = (await api.client.request(method, path, headers={**H, **asserted()}, json={})).status_code
            out["tools"] = result_of(answer(await rpc(api, "tools/list", who=asserted())))["tools"]
            return out

    out = on_the_host(root, scenario())
    tools = out.pop("tools")
    assert [t["name"] for t in tools] == ["ask", "get_run"]
    assert out[("GET", "/mcp")] == 405 and out[("DELETE", "/mcp")] == 405
    for key in (("POST", "/mcp/"), ("POST", "/mcp/x"), ("POST", "/api/approvals"), ("GET", "/api/approvals")):
        assert out[key] in (401, 404, 405, 307), (key, out[key])
        assert out[key] != 200


# ---- nothing leaks ---------------------------------------------------------------------------------------------------------------


def test_an_injected_exception_is_internal_error_with_no_text_leaked_in_any_handler(api_db, tmp_path, caplog):
    root, settings = served(api_db, tmp_path, mcp=True)
    sentinel = "SENTINEL-db-password-hunter2 /srv/secret/path sk-live-abc"

    async def scenario():
        async with serving_delivery(settings, root, replies=[Text("x")]) as api:
            out: dict[str, Any] = {}
            real_start = api.kernel.runtime._start_authenticated
            real_result = api.kernel.runtime.result

            async def boom(*_a, **_k):
                raise RuntimeError(sentinel)

            api.kernel.runtime._start_authenticated = boom
            out["ask"] = await call(api, "ask", {"message": "hi"})
            api.kernel.runtime._start_authenticated = real_start
            api.kernel.runtime.result = boom
            out["get"] = await call(api, "get_run", {"run_id": "run_" + "1" * 32, "wait_s": 1})
            api.kernel.runtime.result = real_result
            return out

    with caplog.at_level(logging.ERROR):
        out = on_the_host(root, scenario())
    for key in ("ask", "get"):
        assert error_code(out[key]) == "internal_error"
        assert sentinel not in json.dumps(out[key]) and "RuntimeError" not in json.dumps(out[key])
    assert sentinel in caplog.text, "the text is in the server's log (with its traceback), nowhere else"


def test_an_exception_in_the_card_and_in_the_endpoint_itself_leaks_nothing_either(api_db, tmp_path, monkeypatch):
    root, settings = served(api_db, tmp_path, mcp=True)
    sentinel = "SENTINEL-card-boom"

    async def scenario():
        async with serving_delivery(settings, root) as api:
            out: dict[str, Any] = {}

            def boom(*_a, **_k):
                raise RuntimeError(sentinel)

            monkeypatch.setattr(delivery_mcp, "sorted", boom, raising=False)    # the card sorts its tool words: it fails in the middle
            out["card"] = answer(await rpc(api, "resources/read", {"uri": "agent://card"}))
            # the endpoint before its session manager runs: 503 with no text, never an exception
            fresh = delivery_mcp.McpEndpoint(api.kernel, await __import__("agentogami.hosts.auth", fromlist=["x"]).authenticator_for(api.kernel),
                                             api.app.state.delivery)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=fresh), base_url="http://agentogami.test") as client:
                out["not_running"] = await client.post("/", headers={**H, **ALICE}, json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
            return out

    out = on_the_host(root, scenario())
    assert out["card"]["error"] == {"code": -32603, "message": "Internal error"} and sentinel not in json.dumps(out["card"])
    assert out["not_running"].status_code == 503 and out["not_running"].json()["error"]["code"] == "unavailable"
    assert out["not_running"].headers["retry-after"] == "5"
    assert sentinel not in out["not_running"].text


def test_a_malformed_body_is_refused_by_the_transport_and_starts_nothing(api_db, tmp_path):
    root, settings = served(api_db, tmp_path, mcp=True)

    async def scenario():
        async with serving_delivery(settings, root, replies=[Text("x")]) as api:
            out = {}
            for name, content in {"not_json": b"{nope", "empty": b"", "array_of_junk": b"[1,2]", "no_method": b'{"jsonrpc":"2.0","id":1}',
                                  "wrong_version": b'{"jsonrpc":"1.0","id":1,"method":"ping"}'}.items():
                out[name] = await api.client.post("/mcp", headers={**H, **ALICE}, content=content)
            out["wrong_content_type"] = await api.client.post("/mcp", headers={"Accept": H["Accept"], "Content-Type": "text/plain", **ALICE}, content=b"{}")
            out["rows"] = await runs(api)
            return out

    out = on_the_host(root, scenario())
    assert out.pop("rows") == []
    for name, reply in out.items():
        assert 400 <= reply.status_code < 500, (name, reply.status_code, reply.text)
        assert "Traceback" not in reply.text


def test_the_endpoint_is_mounted_with_mcp_true_and_the_manager_is_closed_with_the_harness(api_db, tmp_path):
    root, settings = served(api_db, tmp_path, mcp=True)

    async def scenario():
        async with serving_delivery(settings, root) as api:
            endpoint = api.app.state.mcp
            assert isinstance(endpoint, delivery_mcp.McpEndpoint) and endpoint.running is True
            alive = await rpc(api, "ping")
        return endpoint, alive

    endpoint, alive = on_the_host(root, scenario())
    assert alive.status_code == 200
    assert endpoint.manager._task_group is None, "the loop exit stack closed the manager (serve does the same)"
    assert endpoint.running is False, "readiness is a flag `run()` sets and clears, not the SDK's error text"


def test_mcp_ask_again_joins_the_answer_being_written_and_another_message_is_busy(api_db, tmp_path, monkeypatch):
    """The same question on a busy conversation is the same request again (an MCP client's retry after its own timeout):
    it waits for that run instead of `conversation_busy`. Another message on that conversation stays `conversation_busy`.
    Another key never joins: it has its own conversation, whatever id it sends."""
    root, settings = served(api_db, tmp_path, mcp=True)
    monkeypatch.setattr(delivery_mcp, "ASK_WAIT_S", 0.3)

    async def scenario():
        async with serving_delivery(settings, root, replies=[Text("joined answer")]) as api:
            ask = {"message": "slow question", "conversation_id": "conv-1"}
            seen = {"first": await call(api, "ask", ask), "again": await call(api, "ask", ask),
                    "other": await call(api, "ask", {**ask, "message": "something else"}),
                    "bob": await call(api, "ask", ask, who=BOB)}
            seen["runs"] = await fetch(api.host, "SELECT run_id FROM runs WHERE client_id = :c", c=api.kernel.host.settings.client_id)
            return seen

    seen = on_the_host(root, scenario())
    first, again = structured(seen["first"]), structured(seen["again"])
    assert first["status"] == "working" and again["status"] == "working"
    assert again["run_id"] == first["run_id"], "the same question joined the run already being written"
    assert error_code(seen["other"]) == "conversation_busy", "another message still waits its turn"
    assert structured(seen["bob"])["run_id"] != first["run_id"], "another key's conversation is its own"
    assert len(seen["runs"]) == 2, "no run for the joined question"


def test_mcp_progress_notes_name_the_current_step_and_nothing_of_the_tool(api_db, tmp_path, monkeypatch):
    """A progress note says what the agent is doing in one fixed phrase from the tool frames (`activity_step`), never the
    tool's name, its arguments or its result. The step mapping is replaced here so the example agent's one tool reads as a
    passage: the notes must then say so, which proves they come from the live frames and not from a constant."""
    root, settings = served(api_db, tmp_path, mcp=True)
    monkeypatch.setattr(delivery_mcp, "ASK_WAIT_S", 6.0)
    monkeypatch.setattr(delivery_mcp, "PROGRESS_EVERY_S", 0.2)
    monkeypatch.setattr(delivery_mcp, "activity_step", lambda tool: "read" if tool == "text.word_count" else "work")
    secret = "SECRET-ARGUMENT-4411"

    async def scenario():
        from agentogami.testing.census.models import ToolCall
        replies = [ToolCall("text.word_count", {"text": secret}), Text("counted", chunk_chars=1, delay=0.2)]
        async with serving_delivery(settings, root, replies=replies) as api:
            async with working(api.kernel):
                return await rpc(api, "tools/call", {"name": "ask", "arguments": {"message": "count it"}, "_meta": {"progressToken": "t"}})

    reply = on_the_host(root, scenario())
    notes = [m["params"]["message"] for m in frames(reply) if m.get("method") == "notifications/progress"]
    assert "Reading a passage…" in notes, notes
    assert set(notes) <= {"Working…", "Reading a passage…"}, notes
    assert secret not in reply.text.split('"answer"')[0] and "word_count" not in " ".join(notes)
    assert structured(answer(reply))["answer"] == "counted"


def test_a_run_cut_short_at_a_limit_never_answers_with_the_models_working_note(api_db, tmp_path):
    """review: a run that hit a limit after the model wrote a note beside a tool call saved that note as its partial
    output. `/v1` (plain and streamed) and MCP answer the fixed `LIMIT_TEXT` instead; the note appears nowhere."""
    from agentogami.hosts.delivery_openai import LIMIT_TEXT
    root, settings = served(api_db, tmp_path, mcp=True)
    edit_yaml(root / "agent.yaml", lambda spec: spec["limits"]["per_run"].update(model_requests=1))
    note = "Let me search the documents first."

    async def scenario():
        from agentogami.testing.census.models import ToolCall
        replies = [ToolCall("text.word_count", {"text": "x"}, text=note)] * 3
        async with serving_delivery(settings, root, replies=replies) as api:
            async with working(api.kernel):
                chat = lambda user, **more: {"model": "m", "user": user, "messages": [{"role": "user", "content": "count"}], **more}  # noqa: E731
                return {"plain": await api.client.post("/v1/chat/completions", headers=ALICE, json=chat("a")),
                        "stream": await api.client.post("/v1/chat/completions", headers=ALICE, json=chat("b", stream=True)),
                        "mcp": await call(api, "ask", {"message": "count"})}

    seen = on_the_host(root, scenario())
    plain = seen["plain"].json()
    assert plain["x_agentogami"]["status"] == "limit_reached", plain
    assert plain["choices"][0] == {"index": 0, "message": {"role": "assistant", "content": LIMIT_TEXT}, "finish_reason": "length"}
    assert structured(seen["mcp"])["status"] == "limit_reached" and structured(seen["mcp"])["answer"] == LIMIT_TEXT
    for body in (seen["plain"].text, seen["stream"].text, json.dumps(seen["mcp"])):
        assert note not in body and "Let me" not in body
    assert LIMIT_TEXT in seen["stream"].text
