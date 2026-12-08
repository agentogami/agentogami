"""04.59 host opt-in is inert at assembly and bound separately per SpecRef."""
from dataclasses import replace
import httpx
import pytest

from test_api import api_db
from wiring_harness import settings_for
from agentogami.contracts import AgentSpec, Cost, ExecLimits, SpecRejected
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.task_sandbox import TaskSandboxHost
from agentogami.hosts.wiring import open_kernel
from agentogami.testing.brain_build import fixture_client
from agentogami.testing.census.models import CensusTransport
from agentogami.testing.conformance.composition import PlaceholderSecrets
from agentogami.testing.db import run_async


@pytest.mark.postgres
def test_task_sandbox_open_kernel_is_opt_in_and_keeps_each_spec_authority(api_db, tmp_path, monkeypatch):
    import subprocess
    def forbidden_process(*args, **kwargs):
        raise AssertionError('assembly must not allocate or start a sandbox')
    monkeypatch.setattr(subprocess, 'Popen', forbidden_process)
    client = fixture_client()
    raw = client.spec.model_dump(mode='json')
    raw.update(audience='internal', capabilities={'tasks': {'idempotency_window_s': 600.0,
        'max_active_tasks_per_principal': 2, 'max_task_runs_per_deployment': 3}, 'exec': {'timeout_s': 20.0}})
    client = replace(client, spec=AgentSpec.model_validate(raw), deploy=client.deploy.model_copy(update={
        'budget': client.deploy.budget.model_copy(update={'principal_day': Cost(amount=50_000_000, currency='USD')})}))
    settings = settings_for(api_db, tmp_path, client.root)
    digest = 'sha256:'+'a'*64
    sandbox = TaskSandboxHost(image_digest=digest, image='python@'+digest, staging_root=tmp_path,
        limits=ExecLimits(cpus=1.0, memory_bytes=64*1024*1024, max_processes=24,
            wall_time_s=20.0, output_bytes=4096), scratch_quota_bytes=5*1024*1024,
        manifest_limit_bytes=65536, sandbox_python='python')
    async def go():
        census = CensusTransport('anthropic', [])
        async with httpx.AsyncClient(transport=census) as http, bootstrap(
                settings, secrets=PlaceholderSecrets()) as host:
            with pytest.raises(SpecRejected):
                async with open_kernel(host, client, http_client=http):
                    pytest.fail('unconfigured execution cannot assemble')
            async with open_kernel(host, client, http_client=http, _task_sandbox=sandbox) as kernel:
                first = await kernel.composer.assemble(kernel.spec_ref)
                first_kernel = kernel.composer._entry(first.engine).kernel
                first_scope = first_kernel.execution.backend.execution_scope
                second_spec = AgentSpec.model_validate({**raw, 'name': raw['name']+'-second'})
                second_ref = await kernel.runtime.register(second_spec)
                second = await kernel.composer.assemble(second_ref)
                second_kernel = kernel.composer._entry(second.engine).kernel
                assert first_scope is not second_kernel.execution.backend.execution_scope
                assert first_scope.registry is first_kernel.registry
                assert second_kernel.execution.backend.execution_scope.registry is second_kernel.registry
                assert first_scope.image_digest == digest
                # S4c: the sandbox route holds the host's owned write port (the one the spill and the
                # task artifact guard use), so every sandbox/package/scaffold output blob is owned.
                from agentogami.hosts.task_artifacts import OwnedArtifactWrites
                route = first_kernel.execution.backend
                assert type(route.writes) is OwnedArtifactWrites and route.writes._artifacts is host.artifacts
                assert kernel.recovery._execution_recovery is not None
                assert census.requests == []
    run_async(go())
