"""A p14 design conversation through the
packaged brain (the real client folder with its committed p14 agent.yaml, the real host composition, a census transport as the model,
pgvector Postgres). Runs in a process started with AGENTOGAMI_BRAIN_PROMPT=p14 (tests/test_brain_prompt_variants.py).

- The request offers exactly the pack's fixed list (and the kernel's spilled-result readers), the same on every request.
- Attack: a tool the brain holds but p14 does not offer is refused by dispatch when called anyway, and the refusal is recorded.
- The per-turn tail carries the platform facts block and no Next move; the notes the brain writes on its workbench (PLAN.md
  quoted, any other file under work/notes/ named with its size) are in the next turn's project notes.
"""
import json

import httpx
import pytest
import yaml
from sqlalchemy import select

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secrets  # noqa: F401
from test_brain_p13_request import FULL, P13_SYSTEM_TOKENS, P13_TOOLS_TOKENS, _sizes
from wiring_harness import settings_for

from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.brain import host_brain_deps
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.task_sandbox import configured_task_sandbox
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.gateway.tool_names import wire_name
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async
from brain import tool_text

pytestmark = [pytest.mark.prompt_p14, pytest.mark.postgres]

OFFERED = set(tool_text.P14_TOOLS) | set(tool_text.P14_SPILL_READERS)
OUTPUT_TOOLS = {"final_result", "recommend_work"}   # the run's output tools (tests/hosts/test_brain_mode_tool_lists.py), not function tools


def _design_run(brain_api_db, brain_client, tmp_path, script_for, turns=("Design the weekly report helper",)):
    """Work runs of a design conversation, one per turn; `script_for(wid, client_id)` gives the model's replies. (request bodies,
    the runs' tool.denied events)."""
    deploy_path = brain_client / "deploy/dev.yaml"
    deploy = yaml.safe_load(deploy_path.read_text(encoding="utf-8"))
    deploy["identity"]["tokens"][0]["scopes"] = FULL
    deploy["identity"]["tokens"][0]["client_staff"] = True   # the workbench is client staff's
    deploy_path.write_text(yaml.safe_dump(deploy, sort_keys=False), encoding="utf-8")
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, "dev")
    products = ProductServices(tmp_path / "w")
    model = CensusTransport("anthropic", [])
    denied, scopes = [], []

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps,
                                   _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://p14.test") as api:
                    wid = (await api.post("/api/workspaces", headers=_headers(), json={})).json()["workspace_id"]
                    model._replies.extend(script_for(wid, kernel.host.settings.client_id))
                    session = f"brain:{wid}"
                    selected = await api.put(f"/api/workspaces/{wid}/sessions/{session}/mode", headers=_headers(),
                                             json={"selected_mode": "work"})
                    assert selected.status_code == 200, selected.text
                    for turn, text in enumerate(turns):
                        started = await api.post(f"/api/sessions/{session}/runs", headers=_headers(),
                                                 json={"input": text, "request_key": f"p14-{turn}"})
                        assert started.status_code == 202, started.text
                        [lease] = await kernel.runtime.claim(f"p14-{turn}", 1)
                        await kernel.runtime.execute(lease)
                        async with kernel.host.engine.connect() as conn:
                            scopes.append((await conn.execute(select(tables.runs.c.scope).where(
                                tables.runs.c.run_id == started.json()["run_id"]))).scalar_one())
                            denied.extend((await conn.execute(select(tables.outbox_events.c.payload).where(
                                tables.outbox_events.c.run_id == started.json()["run_id"],
                                tables.outbox_events.c.type == "tool.denied"))).scalars().all())
    run_async(scenario())
    _design_run.scopes = scopes
    return [json.loads(request.body) for request in model.requests], denied


def _tools(body):
    return {tool["name"] for tool in body.get("tools", [])} - OUTPUT_TOOLS


def _text(body):
    return json.dumps(body["messages"], ensure_ascii=False)


def test_a_p14_design_conversation_offers_exactly_the_lean_list_with_facts_and_no_next_move(brain_api_db, brain_client, tmp_path):
    bodies, _ = _design_run(brain_api_db, brain_client, tmp_path, lambda wid, client_id: [Text("ok")])
    [body] = bodies
    offered = {wire_name(name) for name in OFFERED}   # The request body holds the wire form of a dotted name
    assert _tools(body) == offered, (sorted(_tools(body) - offered), sorted(offered - _tools(body)))
    # Run_exam's five steps are dispatched children of its operation: in the run's scope, never in the list
    [scope] = _design_run.scopes
    assert set(tool_text.P14_EXAM_STEPS) <= set(scope["allowed_tools"]) and not {wire_name(name) for name in tool_text.P14_EXAM_STEPS} & _tools(body)
    assert set(scope["allowed_tools"]) == OFFERED | set(tool_text.P14_EXAM_STEPS), sorted(set(scope["allowed_tools"]) ^ OFFERED)
    system = "\n".join(block["text"] for block in body["system"]) if isinstance(body["system"], list) else body["system"]
    tools, text = _sizes(system, body["tools"])
    print(f"\nP14-DESIGN-REQUEST tools {len(body['tools'])} ({tools} tokens), system {text} tokens")
    assert tools * 3 < P13_TOOLS_TOKENS and text < P13_SYSTEM_TOKENS, (tools, text)
    tail = _text(body)
    assert "## Platform facts" in tail and "Committed build: none yet." in tail, tail[-3000:]
    assert "## Next move" not in tail and "Not now:" not in tail and "## Design phases" not in tail
    assert "No notes in work/notes/." in tail
    assert "Workbench task: " in tail and "run_in_sandbox" not in tail, "the workbench line names only tools p14 offers"


def test_the_p14_facts_block_states_the_autopilot_window_the_wake_reads(brain_api_db, brain_client, tmp_path, monkeypatch):
    """The autopilot's wake tells the brain to fix "if the status line says the
    autopilot window is open", so the p14 facts block states the window too, as every other pack's does. The committed build's
    window is read by `hosts/autopilot.committed_window` (its own tests); here it is the stored read's sentence for an open window.
    On the old code the line is missing at p14."""
    from agentogami.hosts import autopilot, brain as brain_host
    line = autopilot.window_text(autopilot.Window(open=True, used=0, allowed=3, reason=None))

    async def window(kernel, products, principal, wid):
        return line
    monkeypatch.setattr(brain_host, "_autopilot", window)
    bodies, _ = _design_run(brain_api_db, brain_client, tmp_path, lambda wid, client_id: [Text("ok")])
    [body] = bodies
    tail = _text(body)
    assert "## Platform facts" in tail and line in tail, tail[-3000:]


def test_the_p14_facts_block_states_the_raised_answers_the_feedback_wake_points_to(brain_api_db, brain_client, tmp_path,
                                                                                    monkeypatch):
    """The platform's turn on a live agent's new raised answers is the same text at p13 and p14 and says the facts block
    states how many raised answers wait; at p14 it does (p13: tests/hosts/test_improve_on_feedback.py reads it in the wake's own
    request)."""
    from agentogami.hosts import brain as brain_host

    async def raised(kernel, principal, wid):
        return 2
    monkeypatch.setattr(brain_host, "_raised_waiting", raised)
    bodies, _ = _design_run(brain_api_db, brain_client, tmp_path, lambda wid, client_id: [Text("ok")])
    [body] = bodies
    assert "Answers the client raised with the right answer, waiting to go into the agent: 2." in _text(body)


def test_at_p14_a_held_tool_that_is_not_offered_is_refused_and_the_refusal_recorded(brain_api_db, brain_client, tmp_path):
    """Attack: the model calls update_project, a write the brain holds (p13's notes tool) but p14 does not offer, with valid
    arguments; dispatch refuses it with the fixed reason, nothing is written, and the refusal is a tool.denied event of the run."""
    script = [ToolCall("update_project", {"section": "now", "text": "now: build it"}), Text("done")]
    bodies, denied = _design_run(brain_api_db, brain_client, tmp_path, lambda wid, client_id: script)
    assert "update_project" not in _tools(bodies[-1])
    returned = [part for message in bodies[-1]["messages"] for part in (message["content"] if isinstance(message["content"], list)
                else []) if part.get("type") == "tool_result"]
    assert any("This tool is not available in this run." in json.dumps(part) for part in returned), returned
    assert [event["tool"] for event in denied] == ["update_project"], denied
    assert "now: build it" not in _text(bodies[-1]).split("tool_result", 1)[-1], "the notes were not written"


def test_the_notes_file_the_brain_writes_is_in_the_next_turns_project_notes(brain_api_db, brain_client, tmp_path):
    from agentogami.capabilities.tasks.workbench import workbench_task_id

    def script(wid, client_id):
        task = workbench_task_id(client_id, "t1", "u1", wid)
        return [ToolCall("ws_write", {"task": task, "path": "work/notes/PLAN.md",
                                      "content": "plan: run the export through try_agent\ndecided: pin the reporting rules"}),
                ToolCall("ws_write", {"task": task, "path": "work/notes/BUSINESS.md", "content": "a bakery with three shops"}),
                Text("ok"), Text("ok")]
    bodies, denied = _design_run(brain_api_db, brain_client, tmp_path, script, turns=("Design the report helper", "Go on"))
    assert not denied and len(bodies) == 4
    assert "No notes in work/notes/." in _text(bodies[0])
    later = _text(bodies[3])   # the next turn: the notes block is stated once a turn (hosts/brain_sections.py)
    assert "| plan: run the export through try_agent" in later and "| decided: pin the reporting rules" in later, later[-3000:]
    notes = later[later.index("Your notes in work/notes/"):]   # the tail's notes view, after the history that holds the writes
    assert "BUSINESS.md: 1 line, not quoted here." in notes and "a bakery" not in notes, notes[:1500]
    assert "INTENT.md" not in notes and "PROGRESS.md" not in notes, "no line for a file that was not written"
