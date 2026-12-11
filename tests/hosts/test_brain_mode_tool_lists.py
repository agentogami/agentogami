"""W8 (B2 render): the tool list each request of the packaged brain carries, per mode, as the model receives it.

The in-repo form of the review's render probe (B2): the repository's packaged-brain harness (the real client folder, the real host
composition, a census transport as the model, pgvector Postgres) starts one run in the design session in Work, one in Chat and
one Home run, with the live golden stack's token scopes, and reads the `tools` array of each request.

- Home lists only the Home reads, the hand-off card (`offer_actions`) and the research reads (8 function tools); before W8 it
  listed 26, 18 of them refused. A design conversation (Work or Chat) lists no `offer_actions`.
- Chat lists no tool of the `tasks` or `exec` capability (the 14 task and file tools, the three execute tools and `propose_skill`
  were all listed and refused in Chat); it offers `recommend_work`, and the web tools.
- Work lists them, and no `recommend_work` (it asks for what Work already holds).
- Each list is sorted by name, output tools last, and Chat's function tools are a subset of Work's.
"""
import json

import httpx
import pytest
import yaml

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secrets  # noqa: F401
from wiring_harness import settings_for

from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.brain import host_brain_deps
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.task_sandbox import configured_task_sandbox
from agentogami.hosts.wiring import open_kernel
from agentogami.testing.census.models import CensusTransport, Text
from agentogami.testing.db import run_async

# tests_e2e/e2e_a/make_stack.py (the live golden stack's token scopes)
FULL = ["tools.read", "tools.execute", "workspace.propose", "workspace.build", "workspace.notes", "workspace.evaluate",
        "tasks.read", "tasks.write", "credentials.write", "memory.read", "memory.write", "woocommerce.read", "woocommerce.write"]
OUTPUT_TOOLS = ("final_result", "recommend_work")
HOME = {"list_my_agents", "offer_actions", "read_agent_quality", "read_inbox_summary", "research_compare", "research_read",
        "research_search", "research_what_is_built"}
TASK_AND_EXEC = {"attach_task", "create_task", "list_tasks", "read_task", "revise_task", "set_auto_resume", "set_task_state",
                 "todo_write", "ws_edit", "ws_glob", "ws_grep", "ws_list", "ws_read", "ws_write",
                 "run_code", "run_in_sandbox", "test_scaffold", "propose_skill"}


@pytest.mark.postgres
def test_each_mode_of_the_packaged_brain_lists_the_tools_it_can_use(brain_api_db, brain_client, tmp_path):
    deploy_path = brain_client / "deploy/dev.yaml"
    deploy = yaml.safe_load(deploy_path.read_text(encoding="utf-8"))
    deploy["identity"]["tokens"][0]["scopes"] = FULL
    deploy["identity"]["tokens"][0]["client_staff"] = True   # staff: the lists below include the staff-only tools (try_draft)
    deploy_path.write_text(yaml.safe_dump(deploy, sort_keys=False), encoding="utf-8")
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, "dev")
    products = ProductServices(tmp_path / "w")
    model = CensusTransport("anthropic", [Text("ok"), Text("ok"), Text("ok")])
    labels = []

    async def run(api, kernel, path, body, label):
        started = await api.post(path, headers=_headers(), json=body)
        assert started.status_code == 202, (label, started.text)
        [lease] = await kernel.runtime.claim("lists-" + label, 1)
        await kernel.runtime.execute(lease)
        labels.append(label)

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps,
                                   _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://lists.test") as api:
                    wid = (await api.post("/api/workspaces", headers=_headers(), json={})).json()["workspace_id"]
                    session = f"brain:{wid}"
                    for mode in ("work", "chat"):
                        selected = await api.put(f"/api/workspaces/{wid}/sessions/{session}/mode", headers=_headers(),
                                                 json={"selected_mode": mode})
                        assert selected.status_code == 200, selected.text
                        await run(api, kernel, f"/api/sessions/{session}/runs",
                                  {"input": f"Design the order helper ({mode})", "request_key": f"lists-{mode}"}, mode)
                    await run(api, kernel, "/api/home/runs", {"input": "What agents do I have?", "request_key": "lists-home"}, "home")
    run_async(scenario())
    assert labels == ["work", "chat", "home"]
    listed = {label: [tool["name"] for tool in json.loads(request.body).get("tools", [])]
              for label, request in zip(labels, model.requests)}

    for label, names in listed.items():
        functions = [name for name in names if name not in OUTPUT_TOOLS]
        assert functions == sorted(functions), f"{label}: one order on every request"
        assert names[len(functions):] == [name for name in names if name in OUTPUT_TOOLS], f"{label}: output tools come last"
        assert len(names) == len(set(names)), f"{label}: a tool is listed once"

    from brain import tool_text
    # At p13 a design conversation is offered neither todo_write nor run_agent_test nor Home's two reads
    p13 = tool_text.PROMPT == "p13"
    held = set()   # no family waits behind a playbook
    gone = {"todo_write", "run_agent_test"} if p13 else set()
    home = set(listed["home"])
    assert home == (HOME - held) | set(OUTPUT_TOOLS), sorted(home ^ ((HOME - held) | set(OUTPUT_TOOLS)))
    chat, work = set(listed["chat"]), set(listed["work"])
    assert not chat & TASK_AND_EXEC, sorted(chat & TASK_AND_EXEC)
    assert TASK_AND_EXEC - held - gone <= work, sorted(TASK_AND_EXEC - held - gone - work)
    assert not (held | gone | ({"list_my_agents", "read_inbox_summary"} if p13 else set())) & (chat | work)
    assert "offer_actions" in home and not {"offer_actions"} & (chat | work), "the hand-off card is Home's alone"
    assert "recommend_work" in chat and "recommend_work" not in work and "recommend_work" in home
    assert {"web_fetch", "web_search"} <= chat and {"web_fetch", "web_search"} <= work
    assert chat - set(OUTPUT_TOOLS) <= work, sorted(chat - work)
    assert len(work) < 90 and len(chat) < len(work) and len(home) < len(chat)
    # WS-A and RF-18b: the project tree's two reads and try_draft are offered at p12 only (brain/kernel.py), the default since
    # 2026-11-19; a p11 process (the rollback) offers none of them
    p12_only = {"project_list", "project_read", "try_draft"}
    if tool_text.PROMPT in tool_text.P12_SURFACE:
        assert not p12_only & home, "Home has no workspace to read"
        assert {"project_list", "project_read"} <= chat and {"project_list", "project_read"} <= work
        assert "try_draft" in work and "try_draft" in chat, \
            "as measured: both design modes offer it to a client staff principal with the scopes (wiring.STAFF_ONLY_TOOLS)"
    else:
        assert not p12_only & (home | chat | work), "p12 only"
