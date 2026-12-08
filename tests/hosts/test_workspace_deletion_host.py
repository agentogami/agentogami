"""S10: the workspace deletion on the REAL host composition (`open_kernel` + `create_app`), no stand-ins.

The coordinator is built from the kernel's own ports and its port proof passes on the real composition; the owner's DELETE
answers 200 only once the workspace is `erased`; afterwards the workspace and its runs answer 404 on every route,
another subject never sees any of it, and the request key of an erased run is never re-admitted."""
import asyncio
from contextlib import asynccontextmanager

import httpx
import pytest
from test_api import (  # noqa: F401
    ALICE, BOB, OPS, Api, api_client, api_db, authenticator_for, bootstrap, create_app, key_secrets, load_client,
    no_network, on_the_host, open_kernel, token_values,
)
from wiring_harness import settings_for

from agentogami.hosts.product import ProductServices
from agentogami.hosts.workspace_retirement import WorkspaceRetirement
from agentogami.testing.census.models import CensusTransport

pytestmark = pytest.mark.postgres

NOTICE = ("erased from agentogami; copies already exported or sent, and backups, are not. "
          "Usage records (amounts only, no content) are kept for billing.")


@asynccontextmanager
async def serving(settings, root, *, model):
    """`test_api.serving`, with the ONE `ProductServices` the production `_run` shares between the kernel and the app."""
    products = ProductServices(root / "workspaces")
    async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=key_secrets(**token_values())) as host:
        async with open_kernel(host, load_client(root, "dev"), http_client=http, products=products) as kernel:
            app = create_app(kernel, await authenticator_for(kernel), products=products)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://agentogami.test") as client:
                yield Api(client, kernel, host)


async def settled(client, run_id, who):
    for _ in range(100):
        answer = await client.get(f"/api/runs/{run_id}", headers=who)
        if answer.status_code == 200 and answer.json().get("status") in {"completed", "failed", "cancelled", "stopped", "refused"}:
            return answer.json()["status"]
        await asyncio.sleep(0.1)
    raise AssertionError("the run did not finish")


def test_the_owner_deletes_a_workspace_on_the_real_host_and_everything_of_it_answers_404(api_db, tmp_path):
    root = api_client(tmp_path)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root, model=CensusTransport("anthropic", [])) as api:
            client = api.client
            assert api.kernel._retirement_ports.staging_root is None and api.kernel._retirement_ports.sandbox_writes == ()
            wid = (await client.post("/api/workspaces", headers=ALICE, json={})).json()["workspace_id"]
            other = (await client.post("/api/workspaces", headers=ALICE, json={})).json()["workspace_id"]
            session, body = f"brain:{wid}", {"input": "erase me", "request_key": "delete-key"}
            started = await client.post(f"/api/sessions/{session}/runs", headers=ALICE, json=body)
            assert started.status_code == 202, started.text
            run_id = started.json()["run_id"]
            await client.post(f"/api/runs/{run_id}/cancel", headers=ALICE)  # the empty model transport never answers
            await settled(client, run_id, ALICE)

            preview = await client.get(f"/api/workspaces/{wid}/deletion", headers=ALICE)
            assert preview.status_code == 200 and preview.json()["can_delete"] is True, preview.text
            assert preview.json()["state"] == "active" and preview.json()["notice"] == NOTICE
            assert preview.json()["erase"]["runtime"]["members"] >= 1
            assert (await client.get(f"/api/runs/{run_id}", headers=ALICE)).status_code == 200, "a preview erases nothing"

            for who in (BOB, OPS):  # another subject, and the operator, cannot delete or preview the owner's workspace
                assert (await client.delete(f"/api/workspaces/{wid}", headers=who)).status_code in (403, 404)
                assert (await client.get(f"/api/workspaces/{wid}/deletion", headers=who)).status_code in (403, 404)
            assert (await client.delete(f"/api/workspaces/{wid}")).status_code == 401

            deleted = await client.delete(f"/api/workspaces/{wid}", headers=ALICE)
            assert deleted.status_code == 200, deleted.text
            assert deleted.json()["state"] == "erased" and deleted.json()["notice"] == NOTICE
            assert (await client.delete(f"/api/workspaces/{wid}", headers=ALICE)).json() == deleted.json()

            # The erased run, its session, its request key and its workspace answer 404; another workspace is unharmed.
            assert (await client.get(f"/api/runs/{run_id}", headers=ALICE)).status_code == 404
            assert (await client.get(f"/api/runs/{run_id}/events", headers=ALICE)).status_code == 404
            assert (await client.post(f"/api/sessions/{session}/runs", headers=ALICE, json=body)).status_code == 404
            fresh = await client.post(f"/api/sessions/{session}/runs", headers=ALICE,
                json={"input": "again", "request_key": "another-key"})
            assert fresh.status_code == 404, "a deleted workspace admits no new run"
            assert (await client.get(f"/api/workspaces/{wid}/agent/runs/{run_id}", headers=ALICE)).status_code == 404
            assert (await client.get(f"/api/workspaces/{other}/deletion", headers=ALICE)).json()["state"] == "active"
    on_the_host(root, scenario())


def test_the_real_composition_builds_the_coordinator_and_proves_its_write_ports(api_db, tmp_path):
    root = api_client(tmp_path)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root, model=CensusTransport("anthropic", [])) as api:
            app = create_app(api.kernel, await authenticator_for(api.kernel), products=api.kernel._products)
            service = app.state.workspace_retirement
            assert isinstance(service, WorkspaceRetirement)
            service._prove(None)  # raises RetirementRefused if any mounted write path is not the owned port
            assert len(service.attachment_writes) == 1 and service.attachment_writes[0] is not None
    on_the_host(root, scenario())


def test_a_sandboxed_composition_proves_the_sandbox_route_port_and_the_adapters_staging_root(api_db, tmp_path):
    from agentogami.hosts.exec_erasure import DockerExecProbe
    from agentogami.hosts.task_sandbox import TaskSandboxHost
    from agentogami.contracts import ExecLimits
    root = api_client(tmp_path)
    staging = tmp_path / "staging"
    staging.mkdir()
    digest = "sha256:" + "a" * 64
    sandbox = TaskSandboxHost(image_digest=digest, image="python@" + digest, staging_root=staging,
        limits=ExecLimits(cpus=1.0, memory_bytes=64 * 1024 * 1024, max_processes=24, wall_time_s=20.0, output_bytes=4096),
        scratch_quota_bytes=5 * 1024 * 1024, manifest_limit_bytes=65536, sandbox_python="python")

    async def scenario():
        products = ProductServices(root / "workspaces")
        async with httpx.AsyncClient(transport=CensusTransport("anthropic", [])) as http, \
                bootstrap(settings_for(api_db, tmp_path, root), secrets=key_secrets(**token_values())) as host:
            async with open_kernel(host, load_client(root, "dev"), http_client=http, products=products,
                                   _task_sandbox=sandbox) as kernel:
                ports = kernel._retirement_ports
                assert ports.staging_root == staging and ports.sandbox_writes == (kernel.spill.writes,)
                app = create_app(kernel, await authenticator_for(kernel), products=products)
                service = app.state.workspace_retirement
                assert type(service.probe) is DockerExecProbe and service.sandbox_writes == (kernel.spill.writes,)
                service._prove(None)
    on_the_host(root, scenario())
