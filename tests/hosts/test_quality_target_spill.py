"""P22: a case run of an evaluation target spills a big tool result through its workspace's custody.

Live (a-acme, e614e296): every target run whose search_knowledge result passed the spill limit ended
`failed` with GuardViolation (single calls too, not only parallel ones). The evaluation target kernel is
opened as a test world, which keeps no product layer, yet its case runs carry the workspace origin, so the
owned write port of the spill had no workspace store: "owned write workspace custody is unavailable". The
intent stayed pending with no bytes (17 of 17 evaluation spills in the live database).
"""
import httpx
import pytest

from clients.brain.test_asgi_brain import brain_api_db, brain_client  # noqa: F401  (fixtures)
from test_api import no_network  # noqa: F401
from test_brain_mounting_union import _serve
from test_quality_starter import _fixture, _published
from agentogami.kernel.dispatch.write_intents import new_intent
from agentogami.kernel.events.registry import WorkspaceAttribution
from agentogami.kernel.policy import scope_of
from agentogami.testing.census.models import CensusTransport, Text
from agentogami.testing.db import run_async


@pytest.mark.postgres
def test_an_evaluation_targets_spill_writes_its_bytes_in_the_workspace_custody(brain_api_db, brain_client, tmp_path):
    settings, client, products, wid, shared, source = _fixture(brain_api_db, tmp_path, brain_client)
    target_model = CensusTransport('anthropic', [Text('Ready')])
    data = b'a spilled tool result of a case run ' * 400

    async def scenario():
        async with _serve(settings, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            from agentogami.hosts.quality_starter import QualityCaseStarter
            async with httpx.AsyncClient(transport=target_model) as http:
                starter = QualityCaseStarter(kernel, job, products=products)
                async with starter.open(http_client=http) as case:
                    writes = case.target.spill.writes
                    scope = scope_of(case.principal)
                    workspace = WorkspaceAttribution(client_id=scope.client_id, tenant_id=scope.tenant_id,
                        workspace_id=wid, subject_id=case.principal.subject_id, kind='user')
                    intent = new_intent(await writes.plan(scope, data))
                    ref = await writes.write(scope, workspace, intent, data)   # GuardViolation before the fix
                    assert ref == intent.ref
                    assert (kernel.host.artifacts.root / ref.name).read_bytes() == data
    run_async(scenario())
