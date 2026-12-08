"""The world run's recheck (`TestWorldHost._authorize`, "test world target authority narrowed")
refuses a turn whose person no longer holds what the run was admitted with, before any model request; and the memory scopes a world
gives stay only while the world's authority still gives them.

Before this file no test failed when the recheck never refused (the review's mutant D). The run is admitted on the real delivered
host; then the owner's record as the WORLD reads it changes (a scope removed, the roles moved off the spec's roles, or the world's
memory scopes gone) and the next turn lease is executed.
"""
from uuid import uuid4

import httpx
import pytest

from test_api import ALICE, api_db, no_network, on_the_host, token_values  # noqa: F401
from test_quality_test_world import owned_world_resources  # noqa: F401  (fixture)
from test_sealed_credentials import credential_root
from wiring_harness import edit_yaml, key_secrets, settings_for

from agentogami.contracts import GuardViolation, SpecRef
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.api import create_app
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.compose.load import spec_hash
from agentogami.kernel.policy.authority import CurrentIdentity
from agentogami.testing.census.models import CensusTransport, Text

pytestmark = pytest.mark.postgres
MEMORY = frozenset({'memory.read', 'memory.write'})


class _Changed:
    """The owner's record as the world reads it after admission: `change(found) -> CurrentIdentity`."""

    def __init__(self, inner, change):
        self._inner, self._change = inner, change

    def __getattr__(self, name):
        return getattr(self._inner, name)

    async def current(self, client_id, tenant_id, subject_id):
        found = await self._inner.current(client_id, tenant_id, subject_id)
        return found if found is None or subject_id != 'u1' else self._change(found)


def _scope_removed(found):
    return CurrentIdentity(found.principal.model_copy(update={'scopes': found.principal.scopes - {'credentials.write'}}),
                           found.roles, client_staff=found.client_staff)


def _memory_gone(found):
    return CurrentIdentity(found.principal.model_copy(update={'scopes': found.principal.scopes - MEMORY}), found.roles,
                           client_staff=found.client_staff)


def _roles_moved(found):
    return CurrentIdentity(found.principal.model_copy(update={'scopes': found.principal.scopes - MEMORY}),
                           frozenset({'stranger'}), client_staff=found.client_staff)


@pytest.mark.parametrize('change', ['none', 'scope-removed', 'roles-moved', 'memory-gone'])
def test_the_world_recheck_refuses_a_turn_whose_person_no_longer_holds_what_it_was_admitted_with(
        api_db, tmp_path, owned_world_resources, change):
    """`none` is the control: the same later turn reattaches its world. `scope-removed`: a scope of the grant is gone.
    `roles-moved`: the person no longer holds a role the spec defines (and so neither the memory scopes). `memory-gone`:
    roles and grant unchanged, but the person's current record no longer holds the memory scopes the run was admitted with: the
    recheck keeps a person scope only while the current record holds it (`person_scopes(current) & current`), never from the run."""
    from agentogami.capabilities.quality.models import QualityScope
    from agentogami.capabilities.quality.store import QualityHostStore
    from agentogami.hosts.test_world import TestWorldHost
    root = credential_root(tmp_path)
    memory = change != 'scope-removed'

    def spec(raw):
        raw.update(tools={'modules': []})
        raw['policy'] = {**(raw.get('policy') or {}), 'roles': {'client': ['text.read', 'credentials.write']}}
        if memory:   # the owner holds the spec's own role, so the world gives them the memory scopes
            raw['capabilities'] = {**(raw.get('capabilities') or {}), 'memory': {}}
    edit_yaml(root / 'agent.yaml', spec)

    def staff(raw):
        raw['identity']['tokens'][0]['client_staff'] = True
        raw['identity']['tokens'][0]['roles'] = ['client']
    edit_yaml(root / 'deploy/dev.yaml', staff)
    settings = settings_for(api_db, tmp_path, root)
    client_files = load_client(root, 'dev')
    ref = SpecRef(client_id=settings.client_id, name=client_files.spec.name,
        version=client_files.spec.version, spec_hash=spec_hash(client_files.spec))
    scope = QualityScope(client_id=settings.client_id, tenant_id='t1', workspace_id=uuid4().hex, subject_id='u1')
    model = CensusTransport('anthropic', [Text('Finished the first turn')])

    async def case():
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=key_secrets(**token_values())) as host:
            async def authorize(conn, selected):
                current = await world.authority.current(scope.client_id, scope.tenant_id, scope.subject_id)
                if selected != scope or current is None or not current.client_staff:
                    raise GuardViolation('test world owner authority unavailable')
            store = QualityHostStore(host.engine, authorize=authorize)
            world = TestWorldHost(store, scope=scope, target_ref=ref)
            async with open_kernel(host, client_files, http_client=http, _test_world=world) as kernel:
                # admitted as a self-test case is: the principal the world's authority answers
                person = (await world.authority.current(scope.client_id, 't1', 'u1')).principal
                assert (MEMORY <= person.scopes) is memory, person.scopes
                await kernel.runtime.start(person, 'world-recheck', 'Run the synthetic case', 'turn-1')
                [first] = await kernel.runtime._claim_for_worker('world-recheck', 1)
                record = await world.prepare_demo(first)
                await kernel.runtime.execute(first)
                assert len(model.requests) == 1
                await kernel.runtime.start(person, 'world-recheck', 'And the next turn', 'turn-2')
                [later] = await kernel.runtime._claim_for_worker('world-recheck', 1)
                changes = {'scope-removed': _scope_removed, 'roles-moved': _roles_moved, 'memory-gone': _memory_gone}
                if change in changes:
                    world.authority = _Changed(world.authority, changes[change])
                if change == 'none':
                    assert (await world.continue_world(later, record)).world_id == record.world_id
                else:
                    with pytest.raises(GuardViolation, match='test world target authority narrowed'):
                        await world.continue_world(later, record)
                assert len(model.requests) == 1, 'the later turn sent no model request'
    on_the_host(root, case())
