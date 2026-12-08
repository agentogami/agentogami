"""p12 became the brain's default on 2026-11-19. A design conversation that p11 began (its turns, its records) continues under p12
when the host restarts with the new default. Through the packaged brain, the real kernel, Studio's routes and real Postgres, with a
scripted model (no live call).

Written from the contract (clients/brain/README.md, "Prompt version and rollback"; tests/clients/brain/test_p11_workspace_at_p12.py
for the records alone):
* turn 1 runs at p11 for real (this test runs in a p11 process, `prompt_p11`: tests/test_brain_prompt_variants.py runs it); the
  host then restarts with p12 (the copy's agent.yaml written at p12 and the host's switch at p12, as every p12 host test sets it);
  turn 2 is the same conversation: its history replays, the conversation was never reset so no Resume block is sent and nothing is
  asked of the record stamp, the platform's facts block and the project tree appear, the p11 plan and the earlier notes are read
  whole by project_read, p12's own files are empty, and the first plan the brain writes at p12 lands;
* the first request of turn 2 carries the p12 core (not turn 1's), and the needs the p11 turn recorded are sent once.
"""
from __future__ import annotations

import json

import httpx
import pytest
from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secrets  # noqa: F401
from test_api import no_network  # noqa: F401
from test_brain_designer_tools_native import with_designer_tool
from test_brain_tail_resume import _layer7
from test_home_conversation import drive, person
from test_project_files_journey import _offer_at_p12, shown
from wiring_harness import settings_for

from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.brain import host_brain_deps
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.task_sandbox import configured_task_sandbox
from agentogami.hosts.wiring import open_kernel
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async

pytestmark = [pytest.mark.postgres, pytest.mark.prompt_p11]

NEEDS = "Answer tea shop customers about opening hours and prices.\nReply in Persian when unclear."
P11_PLAN = "Done: needs. Next: ask the reply language, then build once."
P12_PLAN = "done: the needs\nnow: ask the reply language\nnext: build once"
LOG = "## ADR 1: keep the first design simple\nThe client asked for a short answer.\n"
BRIEFING = "The client runs a tea shop."


def _names(body: str) -> set[str]:
    return {tool["name"] for tool in json.loads(body).get("tools", [])}


async def _serve(settings, client, products, script, turns, hold):
    """Serve the brain once (a host start) with `script`; send each turn and run it; keep the request bodies and the run rows."""
    model = CensusTransport("anthropic", script)
    deps = await host_brain_deps(settings, client, _secrets(), products=products)
    async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
        async with open_kernel(host, client, http_client=http, client_deps=deps, _task_sandbox=configured_task_sandbox()) as kernel:
            app = create_app(kernel, await authenticator_for(kernel), products=products)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as api:
                for text, key in turns:
                    started = await api.post(f"/api/sessions/brain:{hold['wid']}/runs", headers=_headers(),
                                             json={"input": text, "request_key": key})
                    assert started.status_code == 202, started.text
                    await drive(kernel)
                    hold.setdefault("run_ids", []).append(started.json()["run_id"])
    return [request.body.decode("utf-8") for request in model.requests]


def test_a_conversation_begun_at_p11_continues_at_p12_after_a_restart(brain_api_db, brain_client, tmp_path, monkeypatch):
    from brain import tool_text
    from tests.hosts.test_brain_connection_services import on_the_host
    assert tool_text.PROMPT == "p11", "this test begins a conversation at p11: it runs in a p11 process"
    with_designer_tool(brain_client)
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    products = ProductServices(tmp_path / "continued-workspaces")
    hold = {"wid": products.create(person(settings.client_id))}
    store = products.store()
    store.write_file(hold["wid"], "decision-log.md", LOG, authority="brain")
    store.write_file(hold["wid"], "progress-briefing.md", BRIEFING, authority="brain")

    # ---- turn 1, at p11: the needs and a free-text plan, as the p11 brain wrote them
    first = [ToolCall("record_needs", {"statements": NEEDS}), ToolCall("update_project", {"section": "now", "text": P11_PLAN}),
             Text("Noted.")]
    bodies_p11 = on_the_host(brain_client, _serve(settings, load_client(brain_client, "dev"), products, first,
                                                  [("I run a tea shop. Please design the assistant.", "p11-turn-1")], hold))
    system_p11 = json.loads(bodies_p11[0])["system"]
    assert not {"project_list", "project_read", "try_draft"} & _names(bodies_p11[0]), "p11"
    assert "## Next move" not in bodies_p11[-1] and "## Project files" not in bodies_p11[-1]

    # ---- the host restarts with p12 as its default: the copy's agent.yaml at p12, the process's switch at p12
    _offer_at_p12(brain_client, monkeypatch)
    with_designer_tool(brain_client)
    second = [ToolCall("project_read", {"path": "PROJECT.md"}), ToolCall("project_read", {"path": "project/tried.md"}),
              ToolCall("project_read", {"path": "project/why-archive.md"}),
              ToolCall("update_project", {"section": "now", "text": P12_PLAN}), Text("Here is where we stand.")]
    bodies_p12 = on_the_host(brain_client, _serve(settings, load_client(brain_client, "dev"), products, second,
                                                  [("Go on, please.", "p12-turn-2")], hold))

    # the conversation was never reset: no Resume block, nothing asked of a record stamp
    assert all("## Resume after a reset" not in body for body in bodies_p12)
    assert len(bodies_p12) == 5
    # The platform's facts block on every request, and no scripted move
    assert all("## Platform facts" in body and "## Next move" not in body for body in bodies_p12), "the facts, on every request"
    # the p12 core, not turn 1's; the project tree is offered
    system_p12 = json.loads(bodies_p12[0])["system"]
    assert system_p12 != system_p11 and "How you work" in json.dumps(system_p12) and "How you work" not in json.dumps(system_p11)
    assert {"project_list", "project_read"} <= _names(bodies_p12[0])
    # turn 1's history (its p11 tool calls and results) replays: the first request of turn 2 holds the client's first message
    assert "I run a tea shop. Please design the assistant." in bodies_p12[0] and "Go on, please." in bodies_p12[0]
    # the needs the p11 turn recorded reach the p12 request once, as their own block
    text7 = _layer7(bodies_p12[0])
    needle = "Answer tea shop customers about opening hours and prices."
    block = text7[text7.index("<client-needs-"):text7.index("</client-needs-")]
    assert block.count(needle) == 1 and "## Platform facts" in text7
    records = text7[text7.index("## Workspace records"):]
    assert '"needs"' not in records[:records.index("</workspace-records-")], "the records' JSON does not repeat the needs"
    # (the purpose line of the platform's facts also quotes S1, as the designer recorded it: that is the platform's own line)

    results = [json.loads(text) for text in shown(bodies_p12[-1].encode(), "project_read")]
    assert len(results) == 3 and all(result.get("ok", True) is not False for result in results), results
    project, tried, archive = (result["content"] for result in results)
    # p12 shows a p11 plan with its "Next:" made inert ("Next -": a move is the host's alone) and an earlier note's heading escaped;
    # the words are all there, and the files on disk are untouched (checked below)
    assert P11_PLAN.replace("Next:", "Next -") in project, "nothing a p11 turn wrote is lost"
    assert LOG.splitlines()[0].lstrip("#").strip() in project and BRIEFING in project
    assert "Nothing tried and dropped yet" in tried or "_" in tried
    assert "Nothing replaced or removed yet" in archive
    # the first plan the brain writes at p12 landed, the p11 plan it replaced was the brain's own
    update = shown(bodies_p12[-1].encode(), "update_project")
    assert update and update[0].startswith("now and next replaced"), update
    from brain import project_record as pr
    assert pr.parse_notes(store.read_file(hold["wid"], pr.NOTES_PATH)).now == P12_PLAN
    assert store.read_file(hold["wid"], "decision-log.md") == LOG and store.read_file(hold["wid"], "progress-briefing.md") == BRIEFING


def test_a_build_card_waiting_when_the_host_restarts_at_p12_resumes_under_the_spec_it_was_asked_under(brain_api_db, brain_client,
                                                                                                     tmp_path, monkeypatch):
    """A p11 turn stopped at the build approval card; the host restarts with p12 as the default (new brain spec, new hash). The
    startup sweep must not supersede the approval; deciding it resumes that run, which stays pinned to its own p11 spec
    (`run.spec_hash`, `resolve_run_spec`): its model requests carry the p11 core, not p12's. Only the NEXT turn of the conversation,
    a new run, is p12's. (So a run caught open by the restart finishes as p11 plus the host's p12 lines: the drain step in
    clients/brain/README.md avoids even that.)"""
    import hashlib
    import yaml
    from sqlalchemy import select
    from agentogami.contracts import Scope
    from agentogami.kernel.state import tables
    from tests.hosts.test_brain_connection_services import on_the_host
    from brain import tool_text
    assert tool_text.PROMPT == "p11"
    deploy_path = brain_client / "deploy/dev.yaml"
    deploy = yaml.safe_load(deploy_path.read_text(encoding="utf-8"))
    deploy["identity"]["tokens"][0]["scopes"].extend(["workspace.build", "workspace.propose", "workspace.notes"])
    deploy_path.write_text(yaml.safe_dump(deploy, sort_keys=False), encoding="utf-8")
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    products = ProductServices(tmp_path / "card-workspaces")
    wid = products.create(person(settings.client_id))
    content = json.dumps({"v": 1, "toggles": {}, "system_prompt": "Designed tea shop agent.", "dials": {"max_cost_usd": 0.5},
                          "registered_tools": []})
    products.store().write_file(wid, "design/proposed-spec.json", content, authority="brain")
    args = {"workspace_id": wid, "spec_hash": "sha256:" + hashlib.sha256(content.encode()).hexdigest()}
    state = {}

    async def pending(host):
        async with host.units(Scope(client_id=settings.client_id, tenant_id="t1")) as uow:
            return {row["approval_id"]: dict(row) for row in (await uow.session.execute(
                select(tables.approvals).where(tables.approvals.c.client_id == settings.client_id,
                                               tables.approvals.c.status == "pending"))).mappings()}

    async def serve(model, body):
        client = load_client(brain_client, "dev")
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps, _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as api:
                    await body(api, kernel, host)

    async def start(api, kernel, text, key):
        started = await api.post(f"/api/sessions/brain:{wid}/runs", headers=_headers(), json={"input": text, "request_key": key})
        assert started.status_code == 202, started.text
        [lease] = await kernel.runtime._claim_for_worker("card-worker", 1)
        await kernel.runtime.execute(lease)
        return started.json()["run_id"]

    model_p11 = CensusTransport("anthropic", [ToolCall("brain.build_agent", args)])

    async def phase_p11(api, kernel, host):
        state["run"] = await start(api, kernel, "Build it", "card-1")
        state["pending"] = await pending(host)
        state["hash_p11"] = kernel.spec_ref.spec_hash
        assert len(state["pending"]) == 1
    on_the_host(brain_client, serve(model_p11, phase_p11))
    system_p11 = json.loads(model_p11.requests[0].body)["system"]

    _offer_at_p12(brain_client, monkeypatch)   # the restart: the copy's agent.yaml at p12 and the host's switch at p12
    model_p12 = CensusTransport("anthropic", [Text("Built."), Text("A new turn, at p12.")])

    async def phase_p12(api, kernel, host):
        assert kernel.spec_ref.spec_hash != state["hash_p11"], "the brain's spec changed with the default"
        assert await pending(host) == state["pending"], "the startup sweep did not supersede the card the p11 run waits on"
        [approval] = [row for row in (await api.get("/api/approvals", headers=_headers())).json()]
        decided = await api.post(f"/api/approvals/{approval['approval_id']}", headers=_headers(),
                                 json={"decision": "approve", "revision": approval["revision"]})
        assert decided.status_code == 200, decided.text
        [lease] = await kernel.runtime._claim_for_worker("card-resume", 1)
        assert lease.run_id == state["run"]
        await kernel.runtime.execute(lease)
        row = (await api.get(f"/api/runs/{state['run']}", headers=_headers())).json()
        assert row["status"] == "completed", row
        async with host.units(lease.scope) as uow:
            assert (await uow.runs.get(state["run"])).spec_hash == state["hash_p11"], "a resumed run keeps the spec it began under"
        state["resumed"] = len(model_p12.requests)
        state["new_run"] = await start(api, kernel, "And now?", "card-2")
        async with host.units(lease.scope) as uow:
            assert (await uow.runs.get(state["new_run"])).spec_hash == kernel.spec_ref.spec_hash != state["hash_p11"]
    on_the_host(brain_client, serve(model_p12, phase_p12))
    # (the build itself is not the subject: this fixture compiles no manifest, so the tool answers "approved build manifest changed";
    # the card, its approval and the resumed run are)
    resumed_system = json.loads(model_p12.requests[0].body)["system"]
    new_system = json.loads(model_p12.requests[state["resumed"]].body)["system"]
    assert resumed_system == system_p11, "the run that was open at the restart finishes with the p11 core it began with"
    assert new_system != system_p11 and "How you work" in json.dumps(new_system), "the next turn is p12's"
