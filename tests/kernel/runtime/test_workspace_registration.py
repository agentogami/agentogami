"""D272 host producers on supplemented isolated schema, NOT canonical 0027 proof."""
import inspect
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import text

from agentogami.contracts import GuardViolation
from agentogami.hosts.product import ProductServices
from agentogami.hosts.spec_routing import _SpecRoutes
from agentogami.kernel.state import SqlUnitOfWorkFactory
from runtime_harness import Ports, make_runtime, principal
from test_workspace_origin import origin_db


def routes_for(engine, products):
    units = SqlUnitOfWorkFactory(engine)
    units._binding_units = SqlUnitOfWorkFactory(engine)
    routes = object.__new__(_SpecRoutes)
    routes.units, routes._products = units, products
    routes.default = make_runtime(engine, Ports())
    # Exercise the actual outer owner/binding producer and actual admission.
    # Runtime selection/Composer is independently tested; no fake INSERT here.
    routes._start_bound = routes.default._start_authenticated
    return routes


@pytest.mark.postgres
def test_d272_host_first_admission_registers_durable_owner_before_native_insert(origin_db, tmp_path):
    products = ProductServices(tmp_path)
    wid = products.create(principal())
    async def scenario(engine):
        routes = routes_for(engine, products)
        run_id = await routes._start_authenticated(principal(), 'brain:' + wid,
            'synthetic first admission', uuid4().hex)
        async with engine.connect() as conn:
            assert tuple((await conn.execute(text('SELECT owner_subject_id,state FROM workspace_lifecycle '
                'WHERE workspace_id=:w'), {'w': wid})).one()) == ('u1', 'active')
            assert await conn.scalar(text('SELECT workspace_id FROM runs WHERE run_id=:r'), {'r': run_id}) == wid
    origin_db.run(scenario)


@pytest.mark.postgres
def test_d272_product_create_publishes_registration_before_201(origin_db, tmp_path):
    from agentogami.hosts.product_routes import ProductBody, product_routers
    products = ProductServices(tmp_path)
    async def scenario(engine):
        routes = routes_for(engine, products)
        kernel = SimpleNamespace(host=SimpleNamespace(units=routes.units))
        [router, *_] = product_routers(products, object(), kernel=kernel)
        endpoint = next(route.endpoint for route in router.routes if route.path == '/api/workspaces'
            and 'POST' in route.methods)
        response = endpoint(principal(), ProductBody())
        if inspect.isawaitable(response):
            response = await response
        assert response.status_code == 201
        wid = json.loads(response.body)['workspace_id']
        async with engine.connect() as conn:
            row = (await conn.execute(text('SELECT owner_subject_id,state FROM workspace_lifecycle '
                'WHERE workspace_id=:w'), {'w': wid})).first()
            assert row is not None, '201 returned before durable lifecycle registration'
            assert tuple(row) == ('u1', 'active')
        assert products.owned(principal(), wid) is not None
    origin_db.run(scenario)


@pytest.mark.postgres
@pytest.mark.parametrize('state', ['retiring', 'foreign'])
def test_d272_host_registration_never_reopens_or_reassigns_existing_root(origin_db, tmp_path, state):
    from agentogami.hosts.workspace_binding import binding_guard
    from agentogami.hosts import workspace_sessions
    register = getattr(workspace_sessions, 'register_owned_workspace', None)
    assert register is not None, 'host has no trusted registration producer'
    products = ProductServices(tmp_path)
    wid = products.create(principal())
    async def scenario(engine):
        routes = routes_for(engine, products)
        async with binding_guard(routes.units, principal(), wid) as held:
            await register(products, routes.units, principal(), wid, binding_uow=held)
        async with engine.begin() as conn:
            await conn.execute(text('UPDATE workspace_lifecycle SET state=:s,owner_subject_id=:o WHERE workspace_id=:w'),
                {'w': wid, 's': 'retiring' if state == 'retiring' else 'active',
                 'o': 'foreign-owner' if state == 'foreign' else 'u1'})
        with pytest.raises(GuardViolation, match='retiring|owner'):
            async with binding_guard(routes.units, principal(), wid) as held:
                await register(products, routes.units, principal(), wid, binding_uow=held)
        async with engine.connect() as conn:
            assert tuple((await conn.execute(text('SELECT owner_subject_id,state FROM workspace_lifecycle '
                'WHERE workspace_id=:w'), {'w': wid})).one()) == (
                    ('foreign-owner', 'active') if state == 'foreign' else ('u1', 'retiring'))
    origin_db.run(scenario)
