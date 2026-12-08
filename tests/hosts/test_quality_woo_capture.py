"""04.96 / genuine WooCommerce READ capture at trusted successful completion.

Mirrors the authentic SQL capture: a successful governed Woo READ of a
quality-enabled spec retains one private sample; failed, denied, partial,
probe and non-quality paths retain nothing. No live network call: every shop
reply is an offline httpx.MockTransport answer.
"""
from contextlib import asynccontextmanager
import asyncio
from dataclasses import replace
import json

import httpx
import pytest
from sqlalchemy import select, update

from test_api import ALICE, BOB, api_db, no_network, on_the_host
from test_quality_kept_sources import kept_result, kept_turn
from test_sealed_credentials import credential_root
from test_woocommerce_host import configured_woo, probe_reply
from wiring_harness import edit_yaml
from agentogami.capabilities.quality import tables as quality
from agentogami.contracts import GuardViolation
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall

SPEC_VERSION = 'a' * 64  # a workspace-built spec's version is its 64-hex source hash
PRODUCTS = [{'id': 7, 'name': 'Green tea', 'price': '4.50', 'stock_status': 'instock',
             'permalink': 'https://shop.example.com/tea', 'images': []},
            {'id': 8, 'name': 'Black tea', 'price': '5.00', 'stock_status': 'outofstock',
             'permalink': 'https://shop.example.com/black', 'images': []}]


class Shop:
    """The only network the tests have: a mutable offline shop."""
    def __init__(self):
        self.requests, self.mode = [], 'ok'

    def __call__(self, request):
        if request.url.path.endswith('system_status'):
            return probe_reply()
        self.requests.append(request)
        if self.mode == 'ok':
            if request.url.path.endswith('/customers'):
                return httpx.Response(200, json=[{'id': 3, 'first_name': 'Ann', 'last_name': 'Lee',
                    'date_created': '2026-01-01', 'orders_count': 2, 'total_spent': '40.00'}])
            return httpx.Response(200, json=PRODUCTS)
        if self.mode == 'error':
            return httpx.Response(500, json={'message': 'down'})
        if self.mode == 'malformed':
            return httpx.Response(200, json={'unexpected': 'object'})
        if self.mode == 'half':  # one valid card and one that is not a record: a partial answer
            return httpx.Response(200, json=[PRODUCTS[0], 'garbage'])
        if self.mode == 'lost':
            raise httpx.ReadError('lost synthetic response', request=request)
        if self.mode == 'unauthorized':
            return httpx.Response(401, json={'message': 'no'})
        raise AssertionError(self.mode)


@asynccontextmanager
async def woo_rig(db, tmp, root, *, quality_enabled=True, version=SPEC_VERSION, staff=False):
    edit_yaml(root / 'deploy/dev.yaml', lambda raw: [token['scopes'].extend(
        ['tools.read', 'workspace.propose']) for token in raw['identity']['tokens'] if token['user'] in {'u1', 'u2'}])
    shop = Shop()
    async with configured_woo(db, tmp, root, shop) as (woo, service, owner, kernel_host):
        if staff:  # list_customers belongs to a non-customer-facing host only
            woo = type(woo)(service, owner, woo._probe, customer_facing=False)
        products = ProductServices(tmp / 'workspaces')
        wid = products.create(owner)

        def spec(raw):
            raw.update(profile='act', audience='internal', version=version,
                capabilities={'woocommerce': {'idempotency_window_s': 60.0},
                              **({'quality': {'idempotency_window_s': 300.0}} if quality_enabled else {})})
            raw.setdefault('policy', {}).setdefault('approvals', {})['update_order_status'] = {
                'reviewers': {'role': 'supervisor', 'not_requester': True}}
            if quality_enabled:   # The quality capability's tools that ask need a reviewer rule (internal audience)
                raw['policy']['approvals'].update({name: {'reviewers': {'role': 'supervisor'}} for name in (
                    'approve_quality_set', 'approve_quality_fixture', 'transition_quality_case', 'publish_quality_change', 'eval_run', 'run_agent_test')})
        edit_yaml(root / 'agent.yaml', spec)

        @asynccontextmanager
        async def serve(model):
            async with httpx.AsyncClient(transport=model) as http:
                async with open_kernel(kernel_host, load_client(root, 'dev'), http_client=http,
                        products=products, _woocommerce=woo) as kernel:
                    app = create_app(kernel, await authenticator_for(kernel), products=products)
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                            base_url='http://woo.test') as api:
                        yield api, kernel

        yield type('Rig', (), {'root': root, 'woo': woo, 'service': service, 'owner': owner, 'host': kernel_host,
            'products': products, 'wid': wid, 'shop': shop, 'serve': staticmethod(serve)})


async def captures(kernel, wid=None):
    async with kernel.host.engine.connect() as conn:
        query = select(quality.source_captures)
        if wid is not None:
            query = query.where(quality.source_captures.c.workspace_id == wid)
        return (await conn.execute(query)).mappings().all()


def read_script(tool='search_products', args=None):
    return CensusTransport('anthropic', [ToolCall(tool, {'query': 'tea'} if args is None else args), Text('Read')])


@pytest.mark.postgres
def test_woo_read_in_quality_spec_captures_once_with_exact_pins(api_db, tmp_path):
    root = credential_root(tmp_path)
    async def scenario():
        async with woo_rig(api_db, tmp_path, root) as rig:
            model = read_script()
            async with rig.serve(model) as (api, kernel):
                lease = await kept_turn(api, kernel, rig.wid, 'woo-read')
                result = kept_result(model)
                assert result['products'][0]['name'] == 'Green tea'
                source = result['quality_source']
                assert source['kind'] == 'woocommerce' and len(rig.shop.requests) == 1
                [capture] = await captures(kernel, rig.wid)
                assert capture['kind'] == 'woocommerce' and capture['capture_id'] == source['source_id']
                assert capture['sha256'] == source['sha256']
                facts = capture['metadata']
                assert facts['producer'] == 'woocommerce' and facts['run_id'] == lease.run_id
                assert facts['spec_ref'] == kernel.spec_ref.model_dump(mode='json')
                assert facts['spec_ref']['version'] == SPEC_VERSION, 'the 64-hex spec version was redacted'
                assert facts['shop'] == 'https://shop.example.com'
                assert facts['workspace_id'] == rig.wid and facts['tool'] == 'search_products'
                assert capture['payload']['rows'] == [
                    {'id': 7, 'name': 'Green tea', 'price': '4.50', 'stock_status': 'instock',
                     'permalink': 'https://shop.example.com/tea', 'image': None},
                    {'id': 8, 'name': 'Black tea', 'price': '5.00', 'stock_status': 'outofstock',
                     'permalink': 'https://shop.example.com/black', 'image': None}]
                assert 'synthetic-woo-key' not in json.dumps(dict(capture), default=str)
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_woo_list_customers_owner_read_captures_its_rows(api_db, tmp_path):
    root = credential_root(tmp_path)
    async def scenario():
        async with woo_rig(api_db, tmp_path, root, staff=True) as rig:
            model = read_script('list_customers', {'page': 1, 'per_page': 20})
            async with rig.serve(model) as (api, kernel):
                await kept_turn(api, kernel, rig.wid, 'woo-customers')
                source = kept_result(model)['quality_source']
                [capture] = await captures(kernel, rig.wid)
                assert capture['capture_id'] == source['source_id']
                assert capture['payload']['rows'] == [{'id': 3, 'first_name': 'Ann', 'last_name': 'Lee',
                    'date_created': '2026-01-01', 'orders_count': 2, 'total_spent': '40.00'}]
                assert capture['metadata']['row_cap'] == 20
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_two_woo_reads_in_one_run_capture_two_distinct_samples(api_db, tmp_path):
    root = credential_root(tmp_path)
    async def scenario():
        async with woo_rig(api_db, tmp_path, root) as rig:
            model = CensusTransport('anthropic', [ToolCall('search_products', {'query': 'tea'}),
                ToolCall('search_products', {'query': 'black'}), Text('Read')])
            async with rig.serve(model) as (api, kernel):
                await kept_turn(api, kernel, rig.wid, 'woo-two')
                found = await captures(kernel, rig.wid)
                assert len(found) == 2 and len({row['capture_id'] for row in found}) == 2
                assert {row['metadata']['prepared']['args']['query'] for row in found} == {'tea', 'black'}
                assert len(rig.shop.requests) == 2
    on_the_host(root, scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('outcome', ['error', 'malformed', 'unauthorized', 'half', 'lost', 'denied'])
def test_woo_failed_denied_or_partial_read_captures_nothing(api_db, tmp_path, outcome):
    root = credential_root(tmp_path)
    async def scenario():
        async with woo_rig(api_db, tmp_path, root, staff=outcome == 'denied') as rig:
            if outcome != 'denied':
                rig.shop.mode = outcome
            if outcome == 'denied':  # the requester loses the customer-listing scope before this run
                edit_yaml(root / 'deploy/dev.yaml', lambda raw: [token['scopes'].remove('woocommerce.customers.read')
                    for token in raw['identity']['tokens'] if token['user'] == 'u1'])
            model = (read_script('list_customers', {'page': 1, 'per_page': 5}) if outcome == 'denied'
                     else read_script())
            async with rig.serve(model) as (api, kernel):
                await kept_turn(api, kernel, rig.wid, 'woo-bad')
                assert await captures(kernel, rig.wid) == []
                body = json.dumps(json.loads(model.requests[-1].body)['messages'])
                assert 'quality_source' not in body and 'Green tea' not in body
                assert outcome == 'denied' or len(rig.shop.requests) == 1
                # The honest failure the model sees is the connector's own, not a refused sample.
                assert outcome == 'denied' or 'woocommerce_request_failed' in body
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_woo_read_in_a_spec_without_quality_retains_nothing(api_db, tmp_path):
    root = credential_root(tmp_path)
    async def scenario():
        async with woo_rig(api_db, tmp_path, root, quality_enabled=False) as rig:
            model = read_script()
            async with rig.serve(model) as (api, kernel):
                assert 'quality' not in kernel.spec.capabilities
                await kept_turn(api, kernel, rig.wid, 'woo-plain')
                result = kept_result(model)
                assert result['products'][0]['name'] == 'Green tea' and 'quality_source' not in result
                assert await captures(kernel, rig.wid) == [] and len(rig.shop.requests) == 1
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_credential_probe_and_direct_host_search_capture_nothing(api_db, tmp_path):
    root = credential_root(tmp_path)
    async def scenario():
        async with woo_rig(api_db, tmp_path, root) as rig:
            async with rig.serve(read_script()) as (api, kernel):
                probed = await rig.service.probe(rig.owner, rig.woo._probe.ref.secret)
                assert probed['ok'], 'the credential probe itself must still work'
                outcome = await rig.woo.search_products('tea')  # outside any governed dispatch
                assert 'quality_source' not in json.dumps(outcome.model_result)
                assert await captures(kernel, rig.wid) == []
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_woo_customer_bound_reads_never_capture(api_db, tmp_path):
    from agentogami.contracts import RunIdentity
    root = credential_root(tmp_path)
    async def scenario():
        async with woo_rig(api_db, tmp_path, root) as rig:
            shop = rig.shop
            def orders(request):
                if request.url.path.endswith('system_status'):
                    return probe_reply()
                shop.requests.append(request)
                return httpx.Response(200, json=[{'id': 4, 'customer_id': 17, 'status': 'processing'}])
            model = read_script('my_orders', {})
            async with rig.serve(model) as (api, kernel):
                rig.service._http_client_factory = lambda **kwargs: httpx.AsyncClient(
                    transport=httpx.MockTransport(orders))
                response = await api.post('/api/sessions/brain:' + rig.wid + '/runs', headers=ALICE,
                    json={'input': 'orders', 'request_key': 'woo-customer', 'mode': 'work'})
                assert response.status_code == 202, response.text
                [lease] = await kernel.runtime._claim_for_worker('woo-customer', 1)
                async with kernel.host.units(rig.owner and __import__('agentogami.kernel.policy', fromlist=['scope_of']).scope_of(rig.owner)) as uow:
                    run = await uow.runs.get(lease.run_id)
                identity = RunIdentity(principal=run.principal, acting_as=None, session_id=run.session_id,
                    run_id=run.run_id, segment_id=lease.segment_id, root_run_id=run.root_run_id,
                    parent_run_id=run.parent_run_id, policy_revision=run.policy_revision, generation=lease.generation)
                with rig.woo._bind_verified_customer(identity, 17):
                    await kernel.runtime.execute(lease)
                result = kept_result(model)
                assert result['orders'] and 'quality_source' not in result
                assert await captures(kernel, rig.wid) == []
    on_the_host(root, scenario())


def propose_script(wid, source, draft='woo-sample', tiles=('products',)):
    return CensusTransport('anthropic', [ToolCall('propose_cases', {'workspace_id': wid, 'draft_id': draft,
        'expected_revision': None, 'sources': [source], 'tiles': list(tiles)}), Text('Drafted')])


async def drafts_of(kernel, wid):
    async with kernel.host.engine.connect() as conn:
        return (await conn.execute(select(quality.drafts).where(quality.drafts.c.workspace_id == wid))).mappings().all()


async def read_source(rig, key='woo-read', tool='search_products', args=None):
    model = read_script(tool, args)
    async with rig.serve(model) as (api, kernel):
        await kept_turn(api, kernel, rig.wid, key)
        return kept_result(model)['quality_source']


class Transactions:
    """Every FOR UPDATE a transaction takes, in order: (table, ref parameter)."""
    def __init__(self, kernel):
        from sqlalchemy import event
        import re
        self.groups, self.current = [], {}
        engine = kernel.host.engine.sync_engine
        def begin(conn):
            self.current[id(conn)] = group = []
            self.groups.append(group)
        def execute(conn, cursor, statement, parameters, context, many):
            if 'FOR UPDATE' in statement.upper() and id(conn) in self.current:
                table = re.search(r'FROM (?:\w+\.)?(\w+)', statement)
                refs = [value for value in (parameters.values() if isinstance(parameters, dict) else parameters or ())
                        if isinstance(value, str) and value.startswith('woo/')]
                self.current[id(conn)].append((table.group(1) if table else '?', refs[0] if refs else None))
        event.listen(engine, 'begin', begin)
        event.listen(engine, 'before_cursor_execute', execute)
        self._undo = lambda: (event.remove(engine, 'begin', begin), event.remove(engine, 'before_cursor_execute', execute))

    def stop(self):
        self._undo()

    def locking(self, *tables_):
        return [[table for table, _ in group] for group in self.groups
                if set(tables_) <= {table for table, _ in group}]


@pytest.mark.postgres
def test_woo_capture_generates_cases_from_the_stored_sample_without_another_read(api_db, tmp_path):
    root = credential_root(tmp_path)
    async def scenario():
        async with woo_rig(api_db, tmp_path, root) as rig:
            source = await read_source(rig)
            async with rig.serve(propose_script(rig.wid, source)) as (api, kernel):
                await kept_turn(api, kernel, rig.wid, 'woo-propose')
                [draft] = await drafts_of(kernel, rig.wid)
            real = [case for case in draft['payload']['cases'] if case['source'] == 'real_data']
            assert real and real[0]['expected'] == {'answer': '2'}
            assert json.loads(real[0]['provenance'])['source_sha256'] == source['sha256']
            assert draft['state'] == 'draft' and len(rig.shop.requests) == 1, 'generation re-read the shop'
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_woo_capture_and_generation_lock_run_then_sorted_credentials_then_quality_root(api_db, tmp_path):
    root = credential_root(tmp_path)
    def credential_refs(group):
        return [ref for table, ref in group if table == 'sealed']
    async def scenario():
        async with woo_rig(api_db, tmp_path, root) as rig:
            model = read_script()
            async with rig.serve(model) as (api, kernel):
                seen = Transactions(kernel)
                try:
                    await kept_turn(api, kernel, rig.wid, 'woo-order-read')
                finally:
                    seen.stop()
                source = kept_result(model)['quality_source']
                [group] = [g for g in seen.groups if {'sealed', 'workspaces'} <= {table for table, _ in g}]
                tables_ = [table for table, _ in group]
                assert tables_.index('runs') < tables_.index('sealed') < tables_.index('workspaces')
                assert credential_refs(group) == ['woo/key', 'woo/secret']
            async with rig.serve(propose_script(rig.wid, source)) as (api, kernel):
                seen = Transactions(kernel)
                try:
                    await kept_turn(api, kernel, rig.wid, 'woo-order-propose')
                finally:
                    seen.stop()
                assert await drafts_of(kernel, rig.wid)
                [group] = [g for g in seen.groups if {'sealed', 'workspaces'} <= {table for table, _ in g}]
                tables_ = [table for table, _ in group]
                root_at = tables_.index('workspaces')
                before = credential_refs(group[:root_at])
                assert tables_.index('runs') < tables_.index('sealed') < root_at
                assert before == ['woo/key', 'woo/secret'], 'the pair is locked sorted, before the quality root'
                # The final-use source check re-reads rows this unit already holds; it acquires nothing new.
                assert set(credential_refs(group[root_at:])) <= set(before)
    on_the_host(root, scenario())


CHANGES = ['payload', 'prepared', 'tool', 'spec_ref', 'shop', 'origin_run', 'row_cap', 'source_id', 'kind_column',
           'deleted', 'foreign_workspace', 'moved_workspace', 'foreign_subject', 'sql_kind', 'credential_rotated', 'shop_rebound',
           'owner_revoked']


REFUSALS = {'payload': ('is unavailable',), 'prepared': ('origin or declaration changed',),
    'tool': ('origin changed',), 'spec_ref': ('origin or declaration changed',), 'shop': ('origin or declaration changed',),
    'origin_run': ('origin changed',), 'row_cap': ('origin or declaration changed',),
    'source_id': ('origin or declaration changed',), 'kind_column': ('is unavailable',), 'deleted': ('is unavailable',),
    'foreign_workspace': ('is unavailable',), 'moved_workspace': ('origin or declaration changed',),
    'foreign_subject': ('is unavailable',),
    'sql_kind': ('persisted trusted read proof',), 'credential_rotated': ('credential changed',),
    'shop_rebound': ('origin or declaration changed',), 'owner_revoked': ('no credential authority',)}


@pytest.mark.postgres
@pytest.mark.parametrize('change', CHANGES)
def test_woo_generation_refuses_a_changed_foreign_or_deleted_capture(api_db, tmp_path, monkeypatch, change):
    from agentogami.capabilities.quality.models import digest
    from agentogami.hosts.credential_routes import PutCredential
    from agentogami.hosts.quality_generation import QualityGeneration
    root = credential_root(tmp_path)
    from agentogami.hosts.woo_captures import _BoundWooCaptures
    errors = []
    def watch(owner, name):
        original = getattr(owner, name)
        async def spy(self, *args, **kwargs):
            try:
                return await original(self, *args, **kwargs)
            except BaseException as error:
                errors.append((type(error).__name__, str(error)))
                raise
        monkeypatch.setattr(owner, name, spy)
    watch(QualityGeneration, 'guard_before_root')
    watch(_BoundWooCaptures, 'read_captures')
    async def scenario():
        async with woo_rig(api_db, tmp_path, root) as rig:
            source = await read_source(rig)
            wid = rig.wid
            async with rig.serve(read_script()) as (api, kernel):
                async with kernel.host.engine.begin() as conn:
                    table = quality.source_captures
                    row = dict((await conn.execute(select(table).where(
                        table.c.capture_id == source['source_id']))).mappings().one())
                    meta, payload, values = row['metadata'], row['payload'], {}
                    if change == 'payload':
                        values['payload'] = {**payload, 'rows': [{'id': 666}]}
                    elif change in {'prepared', 'tool', 'spec_ref', 'shop', 'origin_run', 'row_cap', 'moved_workspace'}:
                        if change == 'prepared':
                            meta['prepared']['args']['query'] = 'coffee'
                        elif change == 'tool':
                            meta['tool'] = meta['prepared']['tool'] = 'get_customer'
                        elif change == 'spec_ref':
                            meta['spec_ref']['version'] = 'invented-version'
                        elif change == 'shop':
                            meta['shop'] = 'https://foreign.example'
                        elif change == 'origin_run':
                            meta['run_id'] = 'run-that-never-was'
                        elif change == 'moved_workspace':  # a self-consistent copy into another workspace
                            moved = rig.products.create(rig.owner)
                            meta['workspace_id'] = values['workspace_id'] = moved
                            await conn.execute(quality.workspaces.insert().values(client_id=row['client_id'],
                                tenant_id=row['tenant_id'], workspace_id=moved, owner_subject_id=row['owner_subject_id'],
                                revision=0, state='active'))
                        else:
                            meta['row_cap'] = 200
                        # Self-hashed fabrication: the stored hash alone proves nothing.
                        values.update(metadata=meta, sha256=digest({'kind': 'woocommerce',
                            'metadata': meta, 'payload': payload}))
                        source['sha256'] = values['sha256']
                    elif change == 'source_id':
                        values['capture_id'] = 'qs_' + 'f' * 64
                    elif change == 'kind_column':
                        values['kind'] = 'http'
                    elif change == 'foreign_subject':
                        values['owner_subject_id'] = 'u2'
                    if change == 'deleted':
                        await conn.execute(table.delete().where(table.c.capture_id == source['source_id']))
                    elif values:
                        await conn.execute(update(table).where(table.c.capture_id == source['source_id']).values(**values))
                    if change == 'source_id':
                        source['source_id'] = values['capture_id']
            if change == 'foreign_workspace':
                wid = rig.products.create(rig.owner)
            if change == 'moved_workspace':
                wid = meta['workspace_id']
            if change == 'sql_kind':
                source = {**source, 'kind': 'sql'}
            if change == 'credential_rotated':
                await rig.service.put(rig.owner, 'woo/key', PutCredential(value='rotated-synthetic', kind='http',
                    expected_revision=0))
            if change == 'shop_rebound':
                from agentogami.hosts.woocommerce import WooCommerceProbe
                old = rig.woo._probe
                rig.woo._probe = WooCommerceProbe(client_id=old.client_id, tenant_id=old.tenant_id,
                    subject_id=old.subject_id, key=old.destination.auth.key, secret=old.destination.auth.secret,
                    versions=(0, 0), host=old.destination.host, shop_path='/other-shop',
                    timeout_s=old.timeout_s, max_response_bytes=old.max_response_bytes)
            raised = []
            async with rig.serve(propose_script(wid, source, 'guarded')) as (api, kernel):
                if change == 'owner_revoked':
                    current = rig.service._authority.current
                    async def revoked(*args):
                        value = await current(*args)
                        return None if value is None else replace(value, principal=value.principal.model_copy(
                            update={'scopes': value.principal.scopes - {'credentials.write'}}))
                    monkeypatch.setattr(rig.service._authority, 'current', revoked)
                try:
                    await kept_turn(api, kernel, wid, 'woo-guarded')
                except Exception as error:
                    raised.append(error)
                assert not await drafts_of(kernel, wid), 'an invalid Woo capture produced a quality draft'
            reasons = {message for _, message in errors} | {str(error) for error in raised}
            assert any(fragment in reason for reason in reasons for fragment in REFUSALS[change]), (change, reasons)
            assert len(rig.shop.requests) == 1, 'generation dispatched another shop request'
    on_the_host(root, scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('outcome', ['rollback', 'secret'])
def test_woo_completion_only_advertises_a_committed_safe_sample(api_db, tmp_path, monkeypatch, outcome):
    from agentogami.hosts.quality_source_captures import QualitySourceCaptures
    root = credential_root(tmp_path)
    record = QualitySourceCaptures.record
    async def failing_commit(service, uow, *args, **kwargs):
        pin = await record(service, uow, *args, **kwargs)
        async def fail():
            raise GuardViolation('injected capture commit refusal')
        uow.before_commit(fail)
        return pin
    if outcome == 'rollback':
        monkeypatch.setattr(QualitySourceCaptures, 'record', failing_commit)
    async def scenario():
        async with woo_rig(api_db, tmp_path, root) as rig:
            # The model's own argument can echo a credential value; metadata keeps it only if it is safe.
            model = read_script(args={'query': 'synthetic-woo-key' if outcome == 'secret' else 'tea'})
            async with rig.serve(model) as (api, kernel):
                await kept_turn(api, kernel, rig.wid, 'woo-unsafe')
                body = json.dumps(json.loads(model.requests[-1].body)['messages'])
                assert 'quality_source' not in body and 'woocommerce_request_unavailable' in body
                assert await captures(kernel, rig.wid) == []
    on_the_host(root, scenario())


def test_mixed_sources_take_sql_task_and_credential_locks_before_the_woo_pair():
    """The one order helper every generation (pre-root, final-use, preparation) shares."""
    from agentogami.hosts.quality_generation import QualityGeneration
    order = []
    class Reader:
        def __init__(self, name):
            self.name = name
        async def read_captures(self, uow, run, workspace_id, sources):
            order.append((self.name, tuple(sources)))
            return {source: self.name for source in sources}
    generation = QualityGeneration(units=None, artifacts=None, sql_tools=Reader('sql'), woo=Reader('woo'))
    captured = asyncio.run(generation._captured(None, None, 'w', ('s1',), ('w1', 'w2')))
    assert [name for name, _ in order] == ['sql', 'woo'] and captured == {'s1': 'sql', 'w1': 'woo', 'w2': 'woo'}
    assert asyncio.run(generation._captured(None, None, 'w', (), ())) is None


@pytest.mark.postgres
@pytest.mark.parametrize('change', ['credential_lock', 'late_owner'])
def test_woo_source_custody_is_held_through_publication_and_checked_at_final_use(
        api_db, tmp_path, monkeypatch, change):
    from sqlalchemy.exc import DBAPIError
    from agentogami.hosts.credential_schema import sealed
    from agentogami.hosts.quality_generation import QualityGeneration
    from agentogami.kernel.state.namespaces import _NamespaceTransaction
    root = credential_root(tmp_path)
    state, observed = {}, {}
    original_insert = _NamespaceTransaction.insert
    async def at_cas(tx, alias, value):
        if alias == 'drafts' and value.get('draft_id') == 'guarded' and change == 'credential_lock':
            with pytest.raises(DBAPIError) as denied:  # another connection cannot take the pair while publishing
                async with state['kernel'].host.engine.begin() as conn:
                    await conn.execute(select(sealed).where(sealed.c.ref == 'woo/key').with_for_update(nowait=True))
            assert denied.value.orig.sqlstate == '55P03'
            observed['locked'] = True
        return await original_insert(tx, alias, value)
    monkeypatch.setattr(_NamespaceTransaction, 'insert', at_cas)
    original_guard = QualityGeneration.guard_before_root
    async def guard(generation, *args, **kwargs):
        value = await original_guard(generation, *args, **kwargs)
        if change == 'late_owner' and not kwargs.get('observation'):
            state['revoked'] = True  # after the pre-root source check, before the final-use one
        return value
    monkeypatch.setattr(QualityGeneration, 'guard_before_root', guard)
    async def scenario():
        async with woo_rig(api_db, tmp_path, root) as rig:
            source = await read_source(rig)
            async with rig.serve(propose_script(rig.wid, source, 'guarded')) as (api, kernel):
                state['kernel'] = kernel
                current = rig.service._authority.current
                async def maybe_revoked(*args):
                    value = await current(*args)
                    if value is not None and state.get('revoked'):
                        value = replace(value, principal=value.principal.model_copy(update={
                            'scopes': value.principal.scopes - {'credentials.write'}}))
                    return value
                monkeypatch.setattr(rig.service._authority, 'current', maybe_revoked)
                await kept_turn(api, kernel, rig.wid, 'woo-custody')
                drafted = await drafts_of(kernel, rig.wid)
            assert bool(drafted) == (change == 'credential_lock') and (change != 'credential_lock' or observed)
    on_the_host(root, scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('variant', ['no_quality', 'customer_audience', 'quality_internal'])
def test_only_a_spec_that_binds_quality_gets_the_woo_sample_writer(api_db, tmp_path, monkeypatch, variant):
    """spec_routing assembles other SpecRefs in the same quality kernel (designed targets, candidates)."""
    from agentogami.hosts.woocommerce import WooCommerceHost
    root = credential_root(tmp_path)
    bound = {}
    original = WooCommerceHost.bind_capture
    def spy(host, spec_ref, registry):
        result = original(host, spec_ref, registry)
        bound[spec_ref.name] = result.capture_reader()
        return result
    monkeypatch.setattr(WooCommerceHost, 'bind_capture', spy)
    async def scenario():
        async with woo_rig(api_db, tmp_path, root) as rig:
            async with rig.serve(read_script()) as (api, kernel):
                assert 'quality' in kernel.spec.capabilities and bound[kernel.spec.name] is not None
                caps = {key: value for key, value in kernel.spec.capabilities.items() if key != 'quality'}
                changes = {'name': 'other-' + variant, 'capabilities': caps}
                if variant == 'customer_audience':
                    changes['audience'] = 'customer'
                if variant == 'quality_internal':
                    changes = {'name': 'other-' + variant}
                other = kernel.spec.model_copy(update=changes)
                ref = await kernel.composer.register(other)
                await kernel.composer.assemble(ref)
                reader = bound.get(other.name, 'not bound')
                if variant == 'quality_internal':
                    assert reader is not None and reader != 'not bound'
                else:
                    assert reader in (None, 'not bound'), 'a spec that cannot use a sample received a writer'
    on_the_host(root, scenario())
