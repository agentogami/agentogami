"""Build list item 5, verify before you add, through brain.build_agent's real preparation (dispatch's prepare_write on the
kernel build destination, the test Postgres).

A build whose draft holds a named query with no passing try of its current version is refused before any operation, approval
card or build exists, with the stable reason `untried_before_build`, naming each untried query and the tool to try it with. The
brain then makes exactly the tries the refusal names (the real host side of try_named_query, the database stood in as in
tests/hosts/test_brain_trials.py) and the same build call passes: the card shows each part as tried. An edit of the SQL after
the try is refused again."""
import asyncio
import hashlib
import json
import re

import pytest
from sqlalchemy import func, select

from test_api import ALICE, api_client, api_db, no_network, on_the_host, serving  # noqa: F401
from test_brain_trials import GOOD, _trials
from wiring_harness import settings_for
from agentogami.adapters.sql import SqlBinding, SqlDestination
from agentogami.contracts import RunIdentity, Scope, SecretRef
from agentogami.hosts import trial_receipts as tr
from agentogami.hosts.brain_named_queries import named_query_of
from agentogami.hosts.buildspec_destination import _KernelBuildDestination
from agentogami.hosts.kept_queries import stage_kept_query
from agentogami.hosts.product import ProductServices
from agentogami.kernel.dispatch.prepare import prepare_write
from agentogami.kernel.dispatch.tool_context import ClientToolContext
from agentogami.kernel.state import tables
from brain.build import build_agent
from brain.ext.workspace import PreparationRefused

pytestmark = [pytest.mark.postgres, pytest.mark.usefixtures("studio_on_a_non_brain_client")]

TOTALS = {**GOOD, 'name': 'order_totals', 'sql': 'SELECT tenant_id, total FROM orders WHERE total > %(floor)s'}
BIG = {**GOOD, 'name': 'big_orders'}


def test_an_untried_query_refuses_the_build_and_exactly_the_named_tries_make_it_pass(api_db, tmp_path_factory, monkeypatch):
    tmp_path = tmp_path_factory.mktemp('vb')
    root = api_client(tmp_path)
    (root / 'src').mkdir()

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            started = await api.client.post('/api/sessions/verify-owner/runs', headers=ALICE,
                                            json={'input': 'design', 'request_key': 'verify-owner'})
            async with api.host.units(Scope.system(api.kernel.spec_ref.client_id)) as uow:
                run = await uow.runs.get(started.json()['run_id'])
            products = ProductServices(root / 'workspaces')
            wid = products.create(run.principal)
            store = products.owned(run.principal, wid)

            def stage(args, version=1):
                binding = SqlBinding(run.client_id, run.tenant_id, run.principal.subject_id,
                                     SecretRef(secret=args['credential']), '3', SqlDestination('db.client.test', 5432, 'shop', 'shop'))
                return stage_kept_query(products, run.principal, wid, root, binding, named_query_of(args, dedicated=True),
                                        version=version)

            def propose(*tools):
                content = json.dumps({'v': 1, 'toggles': {}, 'system_prompt': 'Read the approved orders.',
                                      'registered_tools': [{'name': name, 'version': version} for name, version in tools]})
                store.write_file(wid, 'design/proposed-spec.json', content, authority='brain')
                return 'sha256:' + hashlib.sha256(content.encode()).hexdigest()

            destination = _KernelBuildDestination(products, api.kernel._spec_routes, run.principal, wid, client=api.kernel.client)

            async def build(spec_hash, key):
                identity = RunIdentity(principal=run.principal, acting_as=None, session_id=run.session_id, run_id=run.run_id,
                                       root_run_id=run.root_run_id, parent_run_id=None, segment_id=key,
                                       generation=run.generation, policy_revision=run.policy_revision)
                return await prepare_write(identity, build_agent.spec, tool_call_id=key,
                                           args={'workspace_id': wid, 'spec_hash': spec_hash},
                                           context=ClientToolContext(destination))

            async def build_ops():
                async with api.host.engine.connect() as conn:
                    return (await conn.execute(select(func.count()).select_from(tables.operations).where(
                        tables.operations.c.tool == 'brain.build_agent'))).scalar_one()

            trials, _ = _trials(monkeypatch)
            trials.record_receipt = lambda **receipt: tr.append_receipt(store, wid, run_id=run.run_id, **receipt)

            stage(TOTALS)
            stage(BIG)
            spec_hash = propose(('order_totals', 1), ('big_orders', 1))
            # a tried line in the brain's notes and a try of OTHER sql: neither is a try of these queries
            store.write_file(wid, 'notes/tries.md', 'tried: order_totals and big_orders; result: passed', authority='brain')
            await trials.named_query({**TOTALS, 'sql': TOTALS['sql'] + ' ORDER BY total', 'examples': {'floor': 1}})
            before = store.status(wid)
            with pytest.raises(PreparationRefused) as refused:
                await build(spec_hash, 'untried')
            reason = refused.value.model_reason
            assert reason.startswith('brain.build_agent was refused (untried_before_build)'), reason
            named = re.findall(r'named query (\w+): (try_named_query)', reason)
            assert sorted(named) == [('big_orders', 'try_named_query'), ('order_totals', 'try_named_query')], reason
            assert 'Nothing was built and no approval was asked' in reason
            assert await build_ops() == 0 and store.status(wid) == before, 'no operation, no card, no build: no side effect'

            # the brain makes exactly the tries the refusal names, once each, with the arguments it proposed
            for name, _ in named:
                answer = await trials.named_query({**{'order_totals': TOTALS, 'big_orders': BIG}[name], 'examples': {'floor': 1}})
                assert answer['rows_read'] is True, answer
            prepared = await build(spec_hash, 'tried')
            preconditions = prepared.model_dump(mode='json')['preconditions']
            card = json.loads(await asyncio.to_thread(destination.describe, build_agent.spec.input_model.model_validate(
                {'workspace_id': wid, 'spec_hash': spec_hash}), preconditions))['card']
            assert card['checks'] == {'items': [
                {'kind': 'named_query', 'name': 'order_totals', 'state': 'tried', 'fact': {'rows': 1}},
                {'kind': 'named_query', 'name': 'big_orders', 'state': 'tried', 'fact': {'rows': 1}}]}, card['checks']

            # an edit of the SQL after the try: a new version of the query, refused until it is tried
            stage({**BIG, 'sql': BIG['sql'] + ' AND id > 0'}, version=2)
            with pytest.raises(PreparationRefused) as again:
                await build(propose(('order_totals', 1), ('big_orders', 2)), 'edited')
            assert re.findall(r'named query (\w+): try_named_query', again.value.model_reason) == ['big_orders']
    on_the_host(root, scenario())
