"""`policy: managed`, the default when there is no `golive.routes.yaml`: a customer agent with no direct route goes live on the server's
managed model services (the same gateway route internal agents use), and every place that shows the route says so, with no named
region. The named-region rule is opt-in (`policy: client`). A direct route assigned in `golive.deployments.yaml` stays the only way its
workspace is served.

Attack-asserting: only the operator's own file selects the policy (not a spool request, not a file in the spool, not the export); a
deployments file that is present but unusable, or an assignment whose route is refused, still refuses the serve and never falls back
to the managed route.
"""
import json

import pytest
import yaml

from agentogami.hosts import golive_routes
from agentogami.hosts.golive_routes import MANAGED_PROVIDER, REFUSAL, early_managed, early_refusal, read_routes
from tests.hosts.test_golive import Exporter, click, golive_of, owned, requests_of, run  # noqa: F401 (`owned` is a fixture)
from tests.hosts.test_golive_deployer import (CLIENT_POLICY, EXCEPTION, NEEDS_A_ROUTE, WID, WID2, beat_of, compose_of, deployer_of, enqueue,
                                              export_zip, internal_serve, refusal_of, routes_yaml, state, state_bytes)
from tests.hosts.test_golive_deployments import MANTLE, bedrock, broken_deployments, deployments_of, key_file, routed_export

MANAGED_POLICY = 'policy: managed\n'
GATEWAY_URL = 'http://gateway:9000/api/anthropic'


def record_of(deployer, wid=WID):
    return json.loads((deployer.config.spool / 'state' / f'{wid}.route.json').read_text())


def base_url_of(deployer, rid, wid=WID):
    project = deployer.config.home / wid / 'versions' / rid / 'project'
    return yaml.safe_load((project / 'deploy' / 'dev.yaml').read_text())['providers']['anthropic']['base_url']


# --- the operator's file -------------------------------------------------------------------------------------------------------


def test_no_routes_file_reads_as_managed_and_a_file_without_a_policy_reads_as_the_strict_rule(tmp_path):
    path = tmp_path / 'golive.routes.yaml'
    assert read_routes(path, 'prod').policy == 'managed' and read_routes(None, 'prod').policy == 'managed'
    path.write_text(routes_yaml('client', **{WID: EXCEPTION}).replace('policy: client\n', ''))
    reading = read_routes(path, 'prod')
    assert reading.usable and reading.policy == 'client', 'an operator who wrote a file meant something: it fails closed'
    deployer = deployer_of(tmp_path, routes=None)
    path.write_text('exceptions: {}\n')
    rid = enqueue(deployer)
    deployer.tick()
    assert NEEDS_A_ROUTE in refusal_of(deployer, rid)['reason'] and deployer.docker.calls == []


def test_managed_is_an_operator_policy_allowed_on_production_and_test_stays_forbidden_there(tmp_path):
    path = tmp_path / 'golive.routes.yaml'
    path.write_text(MANAGED_POLICY)
    reading = read_routes(path, 'prod')
    assert reading.usable and reading.policy == 'managed' and not reading.forbidden
    assert 'policy managed' in reading.line()
    path.write_text('policy: test\n')
    assert read_routes(path, 'prod').forbidden, 'test with prod is refused exactly as before'


@pytest.mark.parametrize('text', ['policy: Managed\n', 'policy: managed-ish\n', 'policy: [managed]\n', 'policy: managed\nmanaged: true\n'])
def test_a_policy_word_that_is_not_exactly_managed_makes_the_file_unusable_and_refuses(tmp_path, text):
    path = tmp_path / 'golive.routes.yaml'
    path.write_text(text)
    reading = read_routes(path, 'prod')
    assert not reading.usable and reading.policy == 'client'
    deployer = deployer_of(tmp_path, routes=text)
    rid = enqueue(deployer)
    deployer.tick()
    assert NEEDS_A_ROUTE in refusal_of(deployer, rid)['reason'] and deployer.docker.calls == []


@pytest.mark.parametrize('routes', [None, MANAGED_POLICY], ids=['no routes file', 'policy managed'])
def test_a_production_deployer_starts_with_the_managed_policy(tmp_path, routes):
    deployer = deployer_of(tmp_path, env='prod', routes=routes)
    deployer.run(once=True)      # `policy: test` here exits; `managed` does not
    assert beat_of(deployer)['policy'] == 'managed'


# --- the deployer's gate --------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize('routes', [None, MANAGED_POLICY], ids=['no routes file', 'policy managed'])
def test_under_managed_a_customer_agent_with_no_assignment_is_served_on_the_managed_route_and_its_record_says_so(tmp_path, routes):
    lines = []
    deployer = deployer_of(tmp_path, routes=routes, log=lines)     # `prod` reads the same policy (above); its export needs a prod file
    rid = enqueue(deployer)
    deployer.tick()
    assert state(deployer).status == 'live' and refusal_of(deployer, rid) is None, lines
    expected = {'schema': 1, 'kind': 'gateway', 'provider': MANAGED_PROVIDER, 'region': None, 'scope': 'none', 'account': None,
                'models': {}, 'exception': None, 'policy': 'managed'}
    assert record_of(deployer) == expected
    assert json.loads((deployer.config.home / WID / 'versions' / rid / 'route.json').read_text()) == expected
    assert base_url_of(deployer, rid) == GATEWAY_URL, 'the gateway route the internal agents use'
    assert 'providers.env' in (deployer.config.home / WID / 'versions' / rid / 'compose.yaml').read_text()
    assert MANAGED_PROVIDER == "this server's managed model services"


def test_under_managed_an_internal_agent_is_served_on_the_gateway_as_before(tmp_path):
    deployer = deployer_of(tmp_path, routes=MANAGED_POLICY)
    rid = internal_serve(deployer)
    deployer.tick()
    assert state(deployer).status == 'live' and refusal_of(deployer, rid) is None
    record = record_of(deployer)
    assert (record['kind'], record['region'], record['policy']) == ('gateway', None, 'managed')
    assert base_url_of(deployer, rid) == GATEWAY_URL


@pytest.mark.parametrize('routes', [None, MANAGED_POLICY], ids=['no routes file', 'policy managed'])
def test_under_managed_a_present_but_unusable_deployments_file_refuses_every_customer_serve(tmp_path, routes):
    broken_deployments(tmp_path)
    lines = []
    deployer = deployer_of(tmp_path, routes=routes, log=lines)
    rid = enqueue(deployer, data=routed_export())
    deployer.tick()
    assert NEEDS_A_ROUTE in refusal_of(deployer, rid)['reason'] and deployer.docker.calls == [] and state_bytes(deployer) is None
    assert [line for line in lines if WID in line and 'deployments file is not usable' in line and 'policy managed' in line]
    deployer.heartbeat()
    assert beat_of(deployer)['deployments_usable'] is False


@pytest.mark.parametrize('routes', [None, MANAGED_POLICY], ids=['no routes file', 'policy managed'])
def test_under_managed_an_assignment_is_served_on_its_direct_route_never_the_managed_one(tmp_path, routes):
    deployments_of(tmp_path, {'eu-acme': bedrock(tmp_path)}, **{WID: 'eu-acme'})
    deployer = deployer_of(tmp_path, routes=routes)
    rid = enqueue(deployer, data=routed_export())
    other = enqueue(deployer, wid=WID2, event='e2')
    deployer.tick()
    assert state(deployer).status == 'live' and base_url_of(deployer, rid) == MANTLE
    record = record_of(deployer)
    assert (record['kind'], record['region'], record['provider'], record['policy']) == ('direct', 'eu-central-1', 'Amazon Bedrock', 'managed')
    assert 'providers.env' not in (deployer.config.home / WID / 'versions' / rid / 'compose.yaml').read_text()
    assert compose_of(deployer, rid)['networks'].get('gateway') is None
    assert state(deployer, WID2).status == 'live' and record_of(deployer, WID2)['kind'] == 'gateway' and refusal_of(deployer, other) is None


@pytest.mark.parametrize('broken', ['key file readable by others', 'another client'])
@pytest.mark.parametrize('routes', [None, MANAGED_POLICY], ids=['no routes file', 'policy managed'])
def test_under_managed_an_assignment_whose_route_is_refused_is_refused_not_served_managed(tmp_path, broken, routes):
    route = bedrock(tmp_path, client_id='c2') if broken == 'another client' else bedrock(tmp_path)
    if broken == 'key file readable by others':
        key_file(tmp_path, mode=0o644)
    deployments_of(tmp_path, {'eu-acme': route}, **{WID: 'eu-acme'})
    deployer = deployer_of(tmp_path, routes=routes)
    rid = enqueue(deployer, data=routed_export())
    deployer.tick()
    assert NEEDS_A_ROUTE in refusal_of(deployer, rid)['reason'] and deployer.docker.calls == [] and state_bytes(deployer) is None
    deployer.heartbeat()
    if broken == 'key file readable by others':
        assert beat_of(deployer)['assigned_refused'] == [WID]


def test_only_the_operators_file_selects_managed_not_the_spool_a_request_or_the_export(tmp_path):
    deployer = deployer_of(tmp_path, routes=CLIENT_POLICY)
    requests = deployer.config.spool / 'requests'
    for number, extra in enumerate(({'policy': 'managed'}, {'route': {'policy': 'managed'}}), 1):
        rid = enqueue(deployer, event=f'x{number}', order=number)
        raw = json.loads((requests / f'{rid}.json').read_text())
        (requests / f'{rid}.json').write_text(json.dumps({**raw, **extra}))
        assert deployer.pending() == [], 'a request with such a field is unreadable'
        assert (requests / 'refused' / f'{rid}.json').exists() and refusal_of(deployer, rid) is None
    for folder in (requests, deployer.config.spool / 'state', deployer.config.spool):
        (folder / 'golive.routes.yaml').write_text(MANAGED_POLICY)       # the app's side of the spool is no operator
    smuggled = export_zip(extra={'golive.routes.yaml': MANAGED_POLICY, 'deploy/golive.routes.yaml': MANAGED_POLICY},
                          agent_extra={'route_policy': 'managed'})
    rid = enqueue(deployer, data=smuggled, event='x9', order=9)
    deployer.tick()
    assert NEEDS_A_ROUTE in refusal_of(deployer, rid)['reason'] and deployer.docker.calls == []
    deployer.heartbeat()
    assert beat_of(deployer)['policy'] == 'client'


def test_an_exception_under_managed_still_serves_and_keeps_its_note(tmp_path):
    deployer = deployer_of(tmp_path, routes=routes_yaml('managed', **{WID: EXCEPTION}))
    enqueue(deployer)
    deployer.tick()
    record = record_of(deployer)
    assert state(deployer).status == 'live' and record['policy'] == 'managed' and record['provider'] == MANAGED_PROVIDER
    assert record['exception'] == {'label': EXCEPTION['label'], 'reason': EXCEPTION['reason'], 'card': EXCEPTION['card']}


# --- Studio's early check (from the deployer's heartbeat) --------------------------------------------------------------------


def beat(**over):
    return {'policy': 'managed', 'exceptions': [], 'deployments': {}, 'deployments_usable': True, 'assigned_refused': [], **over}


def test_the_early_check_follows_the_policy():
    assert early_refusal(beat(policy='client'), WID, 'customer') == REFUSAL
    assert early_refusal(beat(), WID, 'customer') is None and early_managed(beat(), WID, 'customer')
    assert early_refusal(beat(deployments_usable=False), WID, 'customer') == REFUSAL and not early_managed(beat(deployments_usable=False), WID, 'customer')
    assert early_refusal(beat(assigned_refused=[WID]), WID, 'customer') == REFUSAL
    assert early_refusal(beat(assigned_refused=[WID2]), WID, 'customer') is None
    routed = beat(deployments={WID: {'kind': 'bedrock', 'region': 'eu-central-1'}})
    assert early_refusal(routed, WID, 'customer') is None and not early_managed(routed, WID, 'customer'), 'a direct route is no managed one'
    assert early_refusal(beat(), WID, 'internal') is None and not early_managed(beat(), WID, 'internal')
    assert early_refusal(beat(policy='test'), WID, 'customer') is None and not early_managed(beat(policy='test'), WID, 'customer')
    # a heartbeat of an older deployer names no deployments problem: nothing more is refused than before
    old = {'policy': 'managed', 'exceptions': [], 'deployments': {}}
    assert early_refusal(old, WID, 'customer') is None and early_managed(old, WID, 'customer')
    # under `client` an unusable deployments file refuses even a workspace with an exception, as the deployer does
    assert early_refusal(beat(policy='client', exceptions=[WID], deployments_usable=False), WID, 'customer') == REFUSAL
    assert early_refusal(beat(policy='client', exceptions=[WID]), WID, 'customer') is None


@pytest.mark.parametrize('routes', [None, MANAGED_POLICY], ids=['no routes file', 'policy managed'])
def test_studio_offers_go_live_under_managed_and_says_where_the_model_calls_go(tmp_path, owned, routes):
    products, store, wid, alice = owned
    golive = golive_of(tmp_path, products, alice)
    deployer = deployer_of(tmp_path, routes=routes)
    deployer.heartbeat()
    before = run(golive.view(alice, wid))
    assert before.status == 'not_live'
    assert (before.route.kind, before.route.managed, before.route.refused, before.route.region) == ('gateway', True, False, None)
    click(store, wid, alice)
    run(golive.after_deliver(alice, wid))
    assert len(golive.exporter.calls) == 1 and len(requests_of(tmp_path)) == 1, 'not refused early'
    deployer.tick()
    live = run(golive.view(alice, wid))
    assert live.status == 'live'
    assert (live.route.kind, live.route.managed, live.route.refused, live.route.region, live.route.provider) == ('gateway', True, False, None, None)


def test_studio_refuses_early_under_managed_when_the_deployments_file_is_unusable(tmp_path, owned):
    products, store, wid, alice = owned
    broken_deployments(tmp_path)
    golive = golive_of(tmp_path, products, alice)
    deployer_of(tmp_path, routes=None).heartbeat()
    view = run(golive.view(alice, wid))
    assert view.route.refused is True and view.route.managed is False
    click(store, wid, alice)
    run(golive.after_deliver(alice, wid))
    assert golive.exporter.calls == [] and requests_of(tmp_path) == []


def test_under_client_studio_shows_no_managed_route(tmp_path, owned):
    products, store, wid, alice = owned
    golive = golive_of(tmp_path, products, alice)
    deployer_of(tmp_path, routes=CLIENT_POLICY).heartbeat()
    view = run(golive.view(alice, wid))
    assert view.route.refused is True and view.route.managed is False
    internal = golive_of(tmp_path, products, alice, audience='internal', exporter=Exporter(export_zip(audience='internal', knowledge=False)))
    deployer_of(tmp_path, routes=MANAGED_POLICY).heartbeat()
    assert run(internal.view(alice, wid)).route is None, 'before Go live an internal agent is shown no route, as before'


def test_the_route_record_model_reads_the_managed_policy():
    record = golive_routes.RouteRecord.model_validate({'schema': 1, 'kind': 'gateway', 'provider': MANAGED_PROVIDER, 'policy': 'managed'})
    assert record.policy == 'managed' and record.region is None
