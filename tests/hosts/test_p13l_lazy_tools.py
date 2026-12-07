"""Brain prompt p13l ("p13 with lazy tools"), the trial arm beside the default p13, on the packaged brain through the host.

A design conversation's first request offers p13l's core set and nothing else; invoking a family's skill offers that family's tools
from the next request on, and they stay in the conversation's later turns; a held tool called before its skill is refused in words
that name the skill, and the refusal is recorded (`tool.denied`); Home, which is offered no invoke_skill, holds nothing back.

The brain binds its prompt at import, so these tests run only in a process started with AGENTOGAMI_BRAIN_PROMPT=p13l (marker
`prompt_p13l`, deselected elsewhere by tests/conftest.py); tests/clients/brain/test_prompt_p13l.py runs this module in such a process.
Packaged brain, real kernel and Postgres, a scripted model (no live call)."""
from __future__ import annotations

import json

import pytest
from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers  # noqa: F401
from test_api import no_network  # noqa: F401
from test_home_conversation import drive, home_api, person
from sqlalchemy import select

from agentogami.kernel.gateway.tool_names import wire_name
from agentogami.kernel.state import tables
from agentogami.testing.census.models import Text, ToolCall
from agentogami.testing.db import run_async

pytestmark = [pytest.mark.prompt_p13l, pytest.mark.postgres]
# the staff owner's scopes of clients/brain/deploy/prod.yaml, as tests/hosts/design_tools_probe.py gives them
SCOPES = ("tools.read workspace.propose workspace.build tasks.read tasks.write tools.execute workspace.notes credentials.write "
          "workspace.evaluate connectors.write").split()
NAMED_QUERIES = {"try_named_query", "propose_named_query", "introspect_database", "test_connection"}


def _wire(names) -> set[str]:
    """What the provider is sent for these tool names (`brain.build_agent` goes out as `brain_build_agent`)."""
    return {wire_name(name) for name in names}


def _tools(request) -> set[str]:
    return {tool["name"] for tool in json.loads(request.body).get("tools", [])} - {"final_result"}


async def _turn(api, kernel, wid, text, key):
    started = await api.post(f"/api/sessions/brain:{wid}/runs", headers=_headers(), json={"input": text, "request_key": key})
    assert started.status_code == 202, started.text
    await drive(kernel)
    return started.json()["run_id"]


def test_a_design_conversation_starts_with_the_core_set_and_an_opened_family_stays(brain_api_db, brain_client, tmp_path):
    from brain import kernel as brain_kernel, tool_text
    assert tool_text.PROMPT == "p13l"
    script = [ToolCall("invoke_skill", {"name": "named-queries"}), Text("Opened."), Text("Still here.")]

    async def scenario():
        async with home_api(brain_api_db, brain_client, tmp_path, script, scopes=SCOPES) as (api, kernel, products, model, s):
            wid = products.create(person(s.client_id))
            await _turn(api, kernel, wid, "I run a bakery. Its agent reads orders from our database.", "p13l-1")
            await _turn(api, kernel, wid, "And the opening hours?", "p13l-2")
            return [_tools(request) for request in model.requests], model.requests[0].body.decode("utf-8")
    (first, after_open, later_turn), body = run_async(scenario())
    # P13l's tail carries the facts block and no scripted move, as p13's
    assert "## Platform facts" in body and "## Next move" not in body and "Not now:" not in body, body[-2000:]
    assert first == _wire(brain_kernel.P13L_CORE), sorted(first ^ _wire(brain_kernel.P13L_CORE))
    assert after_open == first | _wire(NAMED_QUERIES), sorted(after_open ^ (first | _wire(NAMED_QUERIES)))
    assert later_turn == after_open, "an opened family stays offered in the conversation's later turns"


def test_a_held_tool_called_before_its_skill_is_refused_naming_the_skill_and_recorded(brain_api_db, brain_client, tmp_path):
    """The attack: the model calls a tool of a family it has not opened."""
    script = [ToolCall("try_named_query", {"sql": "SELECT 1"}), Text("I will open its skill.")]

    async def scenario():
        async with home_api(brain_api_db, brain_client, tmp_path, script, scopes=SCOPES) as (api, kernel, products, model, s):
            wid = products.create(person(s.client_id))
            run_id = await _turn(api, kernel, wid, "Check a query on our database.", "p13l-attack")
            async with kernel.host.engine.connect() as conn:
                denied = list((await conn.execute(select(tables.outbox_events.c.payload).where(
                    tables.outbox_events.c.run_id == run_id, tables.outbox_events.c.type == "tool.denied"))).scalars())
            return denied, [json.loads(request.body) for request in model.requests]
    denied, bodies = run_async(scenario())
    assert [event["tool"] for event in denied] == ["try_named_query"], denied
    assert '"named-queries"' in denied[0]["reason"] and "invoke_skill" in denied[0]["reason"], denied
    answered = [block for message in bodies[1]["messages"] for block in (message["content"] if isinstance(message["content"], list)
                else []) if block.get("type") == "tool_result"]
    assert len(answered) == 1 and "named-queries" in json.dumps(answered[0]), "the model reads which skill opens the tool"
    assert all("try_named_query" not in {tool["name"] for tool in body.get("tools", [])} for body in bodies)


def test_home_is_offered_no_invoke_skill_so_it_holds_nothing_back(brain_api_db, brain_client, tmp_path):
    """Home could never open a family, so the research reads it needs stay offered there."""
    async def scenario():
        async with home_api(brain_api_db, brain_client, tmp_path, [Text("You have no agents yet.")]) as (api, kernel, _, model, s):
            started = await api.post("/api/home/runs", headers=_headers(), json={"input": "what can you build?",
                                                                                  "request_key": "p13l-home"})
            assert started.status_code == 202, started.text
            await drive(kernel)
            return _tools(model.requests[0])
    offered = run_async(scenario())
    assert "invoke_skill" not in offered and {"research_search", "research_read", "research_what_is_built"} <= offered, offered
