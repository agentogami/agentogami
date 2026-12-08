"""Finding and using a plugin never changes the front of the designer's request.

A p14 design conversation through the packaged brain (the real client folder, host composition and dispatch; a census transport as
the model). The designer lists the plugin library, opens one card, writes a folder that attaches that plugin and loads it. Every
request of the run carries the same tool list and the same system text, byte for byte; the library's listing and the card reach the
model only as tool results appended to the conversation. Runs in a process started with AGENTOGAMI_BRAIN_PROMPT=p14
(tests/test_brain_prompt_variants.py).
"""
import json

import pytest

from clients.brain.test_asgi_brain import brain_api_db, brain_client  # noqa: F401  (fixtures)
from test_brain_p14_request import _design_run
from agentogami.testing.census.models import Text, ToolCall

pytestmark = [pytest.mark.prompt_p14, pytest.mark.postgres]


def _results(body):
    return [part for message in body["messages"] if isinstance(message["content"], list) for part in message["content"]
            if part.get("type") == "tool_result"]


def test_finding_a_plugin_and_loading_a_folder_that_attaches_it_leave_the_tools_and_system_byte_identical(
        brain_api_db, brain_client, tmp_path):
    from agentogami.capabilities.tasks.workbench import workbench_task_id

    def script(wid, client_id):
        task = workbench_task_id(client_id, "t1", "u1", wid)
        return [ToolCall("find_plugins", {}),
                ToolCall("find_plugins", {"query": "handoff"}),
                ToolCall("record_needs", {"statements": "Answer the bakery's customers and hand a complaint to staff"}),
                ToolCall("ws_write", {"task": task, "path": "work/agent/agent.yaml",
                                      "content": "name: Bakery helper\ncapabilities: [handoff]\n"}),
                ToolCall("ws_write", {"task": task, "path": "work/agent/instructions.md",
                                      "content": "Answer customers; hand a complaint to staff.\n"}),
                ToolCall("load_agent", {}),
                Text("done")]
    bodies, denied = _design_run(brain_api_db, brain_client, tmp_path, script)
    assert not denied and len(bodies) == 7, (denied, len(bodies))
    first_tools, first_system = json.dumps(bodies[0]["tools"]), json.dumps(bodies[0]["system"])
    for number, body in enumerate(bodies[1:], 1):
        assert json.dumps(body["tools"]) == first_tools, f"request {number}: the tool list changed"
        assert json.dumps(body["system"]) == first_system, f"request {number}: the system text changed"
    returned = [json.dumps(part, ensure_ascii=False) for part in _results(bodies[-1])]
    assert "handoff (module): " in returned[0] and "find_plugins with a name returns its card" in returned[0], returned[0][:800]
    assert "hands a chat to staff" in returned[1] and "capabilities: [handoff]" in returned[1], returned[1][:800]
    loaded = returned[5]
    assert '\\"ok\\": true' in loaded or '"ok": true' in loaded, loaded[:1500]
    assert "find_plugins" in {tool["name"] for tool in bodies[0]["tools"]}
