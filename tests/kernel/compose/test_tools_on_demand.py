"""A skill's tools are offered only once the conversation opened that skill.

A skill's front matter may name its family and the tools it holds back (`family:`, `tools:`). Compose filters the offered
tools per step (a `FilteredToolset` around each toolset, our filter; never PydanticAI's `defer_loading`, G8): such a tool is
absent until an `invoke_skill` of that skill is in the conversation's history, and present from the next step. The opened set is
read from the stored history (the originals, never the compacted wire copy), so it holds across compaction and in later turns.
The hold is on the request only (`context/tools.py:ToolExposure`); the run's toolsets stay whole, so a call to a held tool
still reaches dispatch, which refuses it, naming the skill that opens it, counts the denial (`tool.denied`) and runs nothing. A
run that is offered no invoke_skill (Home) holds nothing back: it could never open the family.
"""

import json

import pytest
from pydantic_ai import RunContext
from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart, ToolReturnPart
from pydantic_ai.usage import RunUsage

from agentogami.capabilities.skills.loader import discover_skills, tool_gates
from agentogami.kernel.compose.on_demand import offered, opened_skills
from agentogami.testing.census import Denied, Minted
from agentogami.testing.census.models import Text, ToolCall
from agentogami.testing.red_board import reference_kernel
from test_skills import requests

GUIDE = "GUIDE_BODY: look orders up only after reading this."


def _client(tmp_path):
    """A copy of the reference client, with its lookup_order tool, and one skill that holds that tool back."""
    import shutil
    from dataclasses import replace
    from agentogami.contracts import AgentSpec
    from agentogami.hosts.client import load_client
    from agentogami.kernel.compose.skill_pins import skill_tree_pin
    from agentogami.testing.reference.harness import CLIENT_ROOT
    root = tmp_path / "client"
    shutil.copytree(CLIENT_ROOT, root, ignore=shutil.ignore_patterns("__pycache__"))
    folder = root / "orders"
    folder.mkdir()
    (folder / "SKILL.md").write_text("---\nname: orders\ndescription: Use when an order is asked about\nfamily: order lookups\n"
                                     "tools: lookup_order\n---\n" + GUIDE, encoding="utf-8")
    client = load_client(root, "dev")
    raw = client.spec.model_dump(mode="json")
    raw["skills"] = [{"path": "orders", "hash": skill_tree_pin(folder), "listed": True}]
    return replace(client, spec=AgentSpec.model_validate(raw))


def _tools(body):
    return {tool["name"] for tool in body.get("tools", [])}


def _stored(kernel, run_id):
    from pydantic_ai.messages import ModelMessagesTypeAdapter
    from sqlalchemy import select
    from agentogami.kernel.state import tables

    async def history(engine):
        async with engine.connect() as connection:
            return list((await connection.execute(select(tables.messages.c.payload).where(
                tables.messages.c.run_id == run_id).order_by(tables.messages.c.idx))).scalars())
    return ModelMessagesTypeAdapter.validate_python(kernel._on_store(history))


@pytest.mark.postgres
def test_a_skills_tools_are_absent_until_it_is_opened_and_present_from_the_next_step(pg_schema, tmp_path):
    kernel = reference_kernel(pg_schema, client=_client(tmp_path))
    result = kernel.run("Where is o-1?", script=[("invoke_skill", {"name": "orders"}), ("lookup_order", {"order_id": "o-1"})])
    bodies = requests(kernel, result.run_id)
    assert len(bodies) == 3
    assert "lookup_order" not in _tools(bodies[0]) and "invoke_skill" in _tools(bodies[0])
    assert "lookup_order" in _tools(bodies[1]) and "lookup_order" in _tools(bodies[2])
    assert kernel.effects() == 1, "the opened tool ran through dispatch"
    opened = json.dumps(bodies[1]["messages"])
    assert "GUIDE_BODY" in opened and "lookup_order" in opened, "the skill's text says which tools it offers"


def _denied_events(kernel, run_id):
    from sqlalchemy import select
    from agentogami.kernel.state import tables

    async def read(engine):
        async with engine.connect() as connection:
            return list((await connection.execute(select(tables.outbox_events.c.payload).where(
                tables.outbox_events.c.run_id == run_id, tables.outbox_events.c.type == "tool.denied"))).scalars())
    return kernel._on_store(read)


@pytest.mark.postgres
def test_a_call_to_a_tool_not_offered_in_its_step_is_refused_naming_its_skill_runs_nothing_and_is_recorded(pg_schema, tmp_path):
    """The attack: the model calls the held-back tool before it opened the skill. dispatch refuses it in words that name
    the skill to open, no token is minted, nothing runs, and the denial is counted and recorded as `tool.denied`."""
    kernel = reference_kernel(pg_schema, client=_client(tmp_path))
    result = kernel.run("Where is o-1?", script=[("lookup_order", {"order_id": "o-1"})])
    assert kernel.effects() == 0, "the held-back tool's body never ran"
    assert [m.tool_name for m in kernel.census.of(Minted) if m.tool_name == "lookup_order"] == [], "no dispatch token"
    [denied] = [event for event in kernel.census.of(Denied) if event.tool_name == "lookup_order"]
    said = json.loads(denied.reason)["error"]
    assert "invoke_skill" in said and '"orders"' in said, said
    answers = [part for message in _stored(kernel, result.run_id) for part in message.parts
               if isinstance(part, ToolReturnPart) and part.tool_name == "lookup_order"]
    assert [part.content for part in answers] == [denied.reason], "the model reads the refusal as the call's result"
    [event] = [row for row in _denied_events(kernel, result.run_id) if row["tool"] == "lookup_order"]
    assert event["reason"] and "orders" in event["reason"], event
    bodies = requests(kernel, result.run_id)
    assert all("lookup_order" not in _tools(body) for body in bodies)


@pytest.mark.postgres
def test_d749_an_unknown_tool_name_lists_no_held_tool_until_its_skill_is_open(pg_schema, tmp_path):
    """The p14 run's call 14 on a profile with held families: the reply to a name that does not exist lists the tools the request
    offered, so a held tool is not named before its skill is opened (the stored history and the bytes sent say the same)."""
    kernel = reference_kernel(pg_schema, client=_client(tmp_path))
    result = kernel.run("Where is o-1?", script=[("no_such_tool", {})])
    bodies = requests(kernel, result.run_id)
    retries = [part for message in _stored(kernel, result.run_id) for part in message.parts
               if getattr(part, "part_kind", "") == "retry-prompt" and part.tool_name == "no_such_tool"]
    [retry] = retries
    assert retry.content.startswith("Unknown tool name: 'no_such_tool'. Available tools: ") and "'invoke_skill'" in retry.content
    assert "lookup_order" not in retry.content, retry.content
    assert "lookup_order" not in json.dumps(bodies[1]["messages"])


@pytest.mark.postgres
def test_the_toolsets_stay_whole_when_a_skill_holds_a_tool_back(pg_schema, tmp_path):
    """the cause of a per-step `FilteredToolset` around every toolset hid the function toolsets from the test
    harnesses that observe a tool's body (`agentogami/testing/research_native.py:_observe` takes `type(toolset) is
    FunctionToolset`), so their census found no callable invocation. The hold is now the request's alone."""
    from unittest.mock import patch
    from pydantic_ai.toolsets import FunctionToolset
    from agentogami.testing.reference import harness as module   # its step seam calls the engine's build_engine by this name
    seen = []
    original = module.build_engine

    def build(*, toolsets=(), **kwargs):
        seen.append([type(toolset) for toolset in toolsets])
        return original(toolsets=toolsets, **kwargs)
    with patch.object(module, "build_engine", build):
        kernel = reference_kernel(pg_schema, client=_client(tmp_path))
        kernel.run("Where is o-1?", script=[("invoke_skill", {"name": "orders"}), ("lookup_order", {"order_id": "o-1"})])
    assert seen and all(FunctionToolset in kinds for kinds in seen), seen
    assert kernel.effects() == 1


@pytest.mark.postgres
def test_an_opened_skill_stays_open_in_a_later_turn_of_the_same_conversation(pg_schema, tmp_path):
    """A later turn (or a restarted worker) reads the conversation's history from the store: the family stays opened."""
    kernel = reference_kernel(pg_schema, client=_client(tmp_path))
    session = "session-on-demand"
    first = kernel.run_transport([ToolCall("invoke_skill", {"name": "orders"}), Text("Opened.")], input="Open it",
                                 session_id=session)
    second = kernel.run_transport([ToolCall("lookup_order", {"order_id": "o-1"}), Text("Found.")], input="Where is o-1?",
                                  session_id=session)
    assert first.output == "Opened." and second.output == "Found."
    assert "lookup_order" in _tools(requests(kernel, second.run_id)[0]), "offered from the later turn's first request"
    assert kernel.effects() == 1
    other = kernel.run_transport([Text("Nothing opened here.")], input="New conversation")
    assert "lookup_order" not in _tools(requests(kernel, other.run_id)[0]), "another conversation starts with it held back"


def _opened_history(name="orders", content=GUIDE, call_id="c1"):
    return [ModelResponse(parts=[ToolCallPart("invoke_skill", {"name": name}, call_id)]),
            ModelRequest(parts=[ToolReturnPart("invoke_skill", content, call_id)])]


def test_only_a_completed_load_opens_a_skill():
    assert opened_skills(_opened_history()) == {"orders"}
    assert opened_skills(_opened_history()[:1]) == frozenset(), "a call with no result yet opens nothing"
    skipped = _opened_history(content=json.dumps({"error": "Tool execution cancelled — invoke_skill was skipped"}))
    assert opened_skills(skipped) == frozenset(), "a skipped call opens nothing"
    gates = {"lookup_order": frozenset({"orders"})}
    assert offered(gates, frozenset(), "invoke_skill") and offered(gates, frozenset(), "other_tool")
    assert not offered(gates, frozenset(), "lookup_order") and offered(gates, frozenset({"orders"}), "lookup_order")


def test_a_run_that_cannot_open_a_skill_holds_nothing_back():
    """The closed tools of a step, and the refusal of one; a run offered no invoke_skill (the brain's Home) holds nothing
    back, since it could never open the family, and neither does a delegated child run, whose work its parent chose and which has
    no conversation of its own in which a family was opened (the brain's research child calls research reads first)."""
    from agentogami.kernel.compose.on_demand import HeldTools
    held = HeldTools({"lookup_order": frozenset({"orders"}), "find_order": frozenset({"orders", "search"})})
    allowed = frozenset({"invoke_skill", "lookup_order", "find_order"})
    assert held.closed([], allowed) == {"lookup_order", "find_order"}
    assert held.closed(_opened_history(), allowed) == frozenset()
    assert held.closed([], allowed - {"invoke_skill"}) == frozenset(), "no invoke_skill: nothing is held"
    assert held.closed([], allowed, child=True) == frozenset(), "a delegated child run holds nothing back"
    assert held.refusal("lookup_order", [], allowed, child=True) is None
    assert held.refusal("other_tool", [], allowed) is None and held.refusal("lookup_order", _opened_history(), allowed) is None
    assert held.refusal("lookup_order", [], allowed - {"invoke_skill"}) is None
    text = held.refusal("find_order", [], allowed)
    assert '"orders"' in text and '"search"' in text and "invoke_skill" in text, text


def _skill(front: str) -> bytes:
    return ("---\nname: demo\ndescription: Use when testing\n" + front + "---\nBody.\n").encode()


def test_the_front_matter_names_the_family_and_the_tools_it_holds_back():
    [skill] = discover_skills(((_skill("family: lookups\ntools: lookup_order, find_order\n"), True),))
    assert (skill.family, skill.tools) == ("lookups", ("lookup_order", "find_order"))
    assert tool_gates((skill,)) == {"lookup_order": frozenset({"demo"}), "find_order": frozenset({"demo"})}
    [plain] = discover_skills(((_skill(""), True),))
    assert (plain.family, plain.tools) == ("", ()) and tool_gates((plain,)) == {}
    for bad in ("tools: invoke_skill\n", "tools: skill_view\n", "tools: lookup order\n", "tools: lookup_order, lookup_order\n"):
        with pytest.raises(ValueError):
            discover_skills(((_skill(bad), True),))


def test_the_catalog_names_each_families_tools_and_their_playbook_and_is_unchanged_without_one():
    """The never-stuck half: a tool the model lacks is named, with its family, on the always-visible line of the skill that
    offers it. An agent whose skills hold nothing back keeps its catalog byte for byte."""
    from agentogami.capabilities.skills.loader import render_catalog
    held, plain = discover_skills(((_skill("family: lookups\ntools: lookup_order, find_order\n"), True),)), \
        discover_skills(((_skill(""), True),))
    text = render_catalog(held)
    assert '<name>demo</name>' in text and '<opens family="lookups">lookup_order, find_order</opens>' in text
    assert "offered from the step after you open it" in text
    before = render_catalog(plain)
    assert "<opens" not in before and "offered from the step after" not in before
    assert before.endswith("Only proceed without loading a skill if genuinely none are relevant to the task.")
