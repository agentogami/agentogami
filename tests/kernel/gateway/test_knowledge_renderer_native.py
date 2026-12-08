"""04.85/D192: actual renderer -> dispatched governed embedding -> PG truth.

The synthetic origin is on an owned internal Docker network. The initial HTML
transport and both model wires are offline fakes; Chromium and its broker are real.
"""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from types import ModuleType
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select

from test_knowledge_ingest_budget import ClientAuthority, gateway_db, host_api
from gateway_harness import FAKE_KEY
from agentogami.contracts import TenantScope
from agentogami.capabilities.knowledge.store import KnowledgeStore, chunk_rows
from agentogami.kernel.state import SqlUnitOfWorkFactory


def docker(*args, check=True):
    return subprocess.run(["docker", *args], stdin=subprocess.DEVNULL, capture_output=True,
        text=True, timeout=30, check=check).stdout.strip()


@pytest.mark.docker
@pytest.mark.postgres
@pytest.mark.parametrize("mode", ["rendered", "unticked", "private"])
def test_knowledge_native_renderer_connects_to_governed_embedding_and_durable_job(gateway_db, monkeypatch, mode):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "runtime"))
    from execute_harness import Call, Rig, Turn, spec, FixedRootScope
    from runtime_harness import RuntimeDb, CORE_RELEASE
    from compose_harness import DictSecrets, EXAMPLE, fixed_ceiling
    from test_embedding_role import embedding_composition
    from agentogami.contracts import AgentSpec, RunStatus
    from agentogami.hosts.worker import Worker
    from agentogami.hosts.requirements import act_requirements
    from agentogami.adapters.renderer import DockerRenderer
    from agentogami.adapters.renderer_egress import RendererEgress
    from agentogami.capabilities.knowledge.descriptor import KnowledgeDescriptor
    from agentogami.kernel.budget import Budget
    from agentogami.kernel.compose import Composer, DeploySpec
    from agentogami.kernel.dispatch.pending_actions import PendingActions
    from agentogami.kernel.policy.revisions import current_revision
    from agentogami.kernel.runtime import Runtime
    from agentogami.kernel.state import tables
    from pydantic_ai.messages import ToolReturnPart

    image = os.environ["AGENTOGAMI_TEST_RENDERER_IMAGE"]
    broker = os.environ["AGENTOGAMI_TEST_RENDERER_BROKER_IMAGE"]
    identity = "agentogami-renderer-composed-" + uuid4().hex
    network, server = identity, identity + "-origin"
    url = "http://11.45.87.3:8080/chosen"
    html = b"<title>Chosen</title><div id='root'></div><script src='http://11.45.87.3:8081/app.js'></script>"
    script = {"rendered": "document.getElementById('root').textContent='Rendered native knowledge'",
        "unticked": "location.href='/unticked'",
        "private": "fetch('http://169.254.169.254/private').catch(()=>{})"}[mode]
    # Docker refuses an overlapping subnet; never remove or reuse another network.
    docker("network", "create", "--internal", "--subnet", "11.45.87.0/24", network)
    try:
        origin = ("import asyncio\n"
            "async def serve(r,w):\n"
            " try:\n"
            "  request=await r.readuntil(b'\\r\\n\\r\\n');path=request.split(b' ')[1];print(path.decode(),flush=True)\n"
            f"  body={script.encode()!r} if path==b'/app.js' else {html!r}\n"
            "  typ='application/javascript' if path==b'/app.js' else 'text/html'\n"
            "  w.write(('HTTP/1.1 200 OK\\r\\nContent-Type: '+typ+'\\r\\nContent-Length: '+str(len(body))+'\\r\\nConnection: close\\r\\n\\r\\n').encode()+body);await w.drain()\n"
            " finally:w.close()\n"
            "async def main():\n"
            " await asyncio.start_server(serve,'0.0.0.0',8080);await asyncio.start_server(serve,'0.0.0.0',8081);print('ready',flush=True);await asyncio.Event().wait()\n"
            "asyncio.run(main())")
        docker("run", "--detach", "--pull", "never", "--name", server, "--network", network,
            "--ip", "11.45.87.3", "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--user", "65534:65534", "--entrypoint", "python3", image, "-B", "-u", "-c", origin)
        end = time.monotonic() + 10
        while "ready" not in docker("logs", server):
            assert time.monotonic() < end
        raw = spec(tools=(), profile="act").model_dump(mode="json")
        _, deploy = embedding_composition()
        raw["capabilities"] = {"knowledge": {}}
        raw["audience"] = "internal"  # Only internal agents ingest
        raw["models"]["embedding"] = {"model": "embedding-test:embed-test", "max_output_tokens": 1}
        selected, jobs, sent, read = {}, [], [], []
        state = {}
        async def initial(request):
            return Turn(calls=(Call("ingest_pages", dict(selected), id="native-render-ingest"),))
        async def replay(request):
            # Same claimed job: no browser, initial fetch, provider or publication repeats.
            state["before_replay"] = (list(read), len(sent), docker("logs", server))
            return Turn(calls=(Call("ingest_pages", dict(selected), id="native-render-replay"),))
        async def noop(request):
            assert state["before_replay"] == (read, len(sent), docker("logs", server))
            selection = await state["service"].select_pages(rig.principal(), state["run"], state["run"], [url])
            jobs.append(selection)
            return Turn(calls=(Call("ingest_pages", {**selected, "selection": selection}, id="native-render-unchanged"),))
        turns = [initial, replay, noop, Turn(text="Knowledge indexed")] if mode == "rendered" else [initial]
        rig = Rig(RuntimeDb(gateway_db.schema), turns, tools=(), scopes=frozenset(),
            allowed_tools=frozenset({"ingest_pages"}), agent=AgentSpec.model_validate(raw), deploy=DeploySpec.model_validate(deploy))

        class InitialHtml:
            async def fetch_raw(self, target, *, before_request=None):
                if before_request:
                    before_request(target)
                read.append(target)
                return dict(url=target, status=200, body=b"User-agent: *\n" if target.endswith("robots.txt") else html,
                    content_type="text/plain" if target.endswith("robots.txt") else "text/html")

        async def scenario(engine):
            units, store = SqlUnitOfWorkFactory(engine), KnowledgeStore(engine)
            runtime = None
            async def fence(uow, value):
                return await runtime.fence(uow, value)
            authority = ClientAuthority(rig.principal())
            service = host_api().KnowledgeIngestion(store, units=units, fetcher=InitialHtml(), fence=fence,
                authority=authority, currency="USD", _renderer_factory=DockerRenderer(image=image,
                    egress=RendererEgress(image=broker, network=network)))
            state["service"] = service
            module = ModuleType("knowledge_renderer_native_catalog")
            module.descriptor = KnowledgeDescriptor(service=service, discovery=None)
            monkeypatch.setitem(sys.modules, module.__name__, module)
            budget = Budget(emit=rig.emit, fence=fence, clock=rig.clock)
            async def answer(request):
                if not request.url.path.endswith("/embeddings"):
                    return await rig.census.handle_async_request(request)
                attempt = request.headers["x-agentogami-attempt-id"]
                payload = json.loads(request.content)
                assert payload["input"] == ["Chosen\nChunk 1 of 1\n\nChosen Rendered native knowledge"]
                job = await store.job(jobs[0], scope=TenantScope(client_id=rig.client_id, tenant_id="t1"),
                    owner_subject_id="u1", run_id=state["run"])
                assert attempt in job["attempt_ids"], "job checkpoints governed attempt before provider transport"
                sent.append(attempt)
                return httpx.Response(200, json={"object": "list", "model": "embed-test", "data": [
                    {"object": "embedding", "index": 0, "embedding": [0.1] * 768}],
                    "usage": {"prompt_tokens": 7, "total_tokens": 7}})
            async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
                made = Composer(client_id=rig.client_id, deploy=rig.deploy, units=units, budget=budget,
                    secrets=DictSecrets({"assist-minimal/dev/anthropic": FAKE_KEY, "embedding/test-key": FAKE_KEY}),
                    ceiling=fixed_ceiling(rig.allowed_tools), http_client=client, fence=fence, clock=rig.clock,
                    authority=authority, catalog={"knowledge": module.__name__ + ":descriptor"}, client_root=EXAMPLE,
                    act_requirements=act_requirements())
                reference = await made.register(rig.agent)
                await made.assemble(reference)
                async def root(uow, principal, now, *, mode="work"):
                    scope, _ = await FixedRootScope(rig.allowed_tools, rig.limits, rig.deadline)(uow, principal, now, mode=mode)
                    revision = await current_revision(uow)
                    return scope, revision.revision if revision is not None else 0
                runtime = Runtime(units=units, spec_ref=reference, core_release=CORE_RELEASE, root_scope=root,
                    reject_pending=rig.rejector, currency="USD", emit=rig.emit, clock=rig.clock, assembler=made,
                    budget=budget, deltas=rig.deltas, agent_check=made.check, polling_tools=made.polling_tools,
                    run_end=made.end_run, approval_binding=made.approval_binding,
                    _close_refused=PendingActions().close_refused, _render_attachments=made._render_attachments)
                run_id = await runtime.start(rig.principal(), rig.session_id, "Index selected help", "render-request", mode="work")
                state["run"] = run_id
                scope = TenantScope(client_id=rig.client_id, tenant_id="t1")
                await store.create_index(run_id, scope=scope, model_id="embed-test", dimensions=768)
                selection = await service.select_pages(rig.principal(), run_id, run_id, [url])
                jobs.append(selection)
                selected.update(index=run_id, selection=selection, urls=[url])
                worker = Worker(runtime, claim_limit=1, claim_every_s=.02, renew_every_s=.05, drain_s=0)
                worker.start()
                try:
                    async def ended():
                        while True:
                            result = await runtime.result(run_id, rig.principal())
                            if result.status.value in {"completed", "failed", "limit_reached", "cancelled", "needs_reconciliation"} and not worker.running:
                                return result
                            await asyncio.sleep(.02)
                    result = await asyncio.wait_for(ended(), 45)
                finally:
                    await worker.stop()
                job = await store.job(selection, scope=scope, owner_subject_id="u1", run_id=run_id)
                async with engine.connect() as conn:
                    chunks = (await conn.execute(select(chunk_rows).where(chunk_rows.c.index_name == run_id))).mappings().all()
                    attempts = (await conn.execute(select(tables.reservations).where(tables.reservations.c.run_id == run_id,
                        tables.reservations.c.role == "embedding"))).mappings().all()
                    operations = (await conn.execute(select(tables.operations).where(tables.operations.c.run_id == run_id))).mappings().all()
                logs = await asyncio.to_thread(docker, "logs", server)
                assert "/chosen" in logs and "/app.js" in logs, "prove browser reached selected page and attack/resource script"
                assert "/unticked" not in logs and "/private" not in logs
                assert all(row["tool"] == "ingest_pages" and row["effect"] == "write_unsafe" for row in operations)
                if mode == "rendered":
                    assert result.status is RunStatus.COMPLETED and result.output == "Knowledge indexed"
                    assert (job["state"], job["pages_read"], job["chunks"], job["tokens"], job["cost"]["amount"]) == ("complete", 1, 1, 7, 14)
                    assert len(chunks) == len(attempts) == len(sent) == 1
                    assert chunks[0]["text"] == "Chosen\nChunk 1 of 1\n\nChosen Rendered native knowledge"
                    assert job["attempt_ids"] == sent == [attempts[0]["attempt_id"]]
                    assert attempts[0]["status"] == "settled" and attempts[0]["actual"] == 14
                    unchanged = await store.job(jobs[1], scope=scope, owner_subject_id="u1", run_id=run_id)
                    assert unchanged["pages_skipped"] == [{"source": url, "reason": "unchanged"}]
                    assert unchanged["cost"]["amount"] == 0 and unchanged["attempt_ids"] == []
                    assert len(operations) == 3 and all(row["status"] == "succeeded" for row in operations)
                else:
                    assert result.status is RunStatus.NEEDS_RECONCILIATION
                    assert job["state"] == "unresolved" and job["chunks"] == 0
                    assert chunks == attempts == sent == []
                return run_id, selection
        run_id, selection = gateway_db.run(scenario)
        if mode == "rendered":
            returns = [part for message in rig.stored(run_id) for part in message.parts if isinstance(part, ToolReturnPart)]
            presented = [part for part in returns if part.tool_name == "ingest_pages"]
            assert len(presented) == 3
            assert '<untrusted_tool_result source="ingest_pages">' in str(json.loads(rig.census.requests[-1].body))
            assert selection in str(presented[0].content) and '"chunks": 1' in str(presented[0].content)
            assert all("attempt_ids" not in str(part.content) and "selection" not in str(part.content) for part in presented)
    finally:
        docker("rm", "--force", server, check=False)
        docker("network", "rm", network, check=False)
