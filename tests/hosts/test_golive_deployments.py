"""phase 2 (docs/refactor/specs/model-route.md §2, §3 item 4, §5, §7 tests 13-15): a workspace the operator assigns to a
direct model route goes live on that route only.

The routes and the assignments live in `golive.deployments.yaml`, a sibling of `golive.routes.yaml` (which stays exactly phase 1's,
so a phase-1 image after a rollback still reads it). Attack-asserting: a route the checks refuse serves nothing and says why in one
log line naming the route and no value; a model the route does not map is refused by name; a routed agent gets its own key file and
no shared provider key, no gateway network and no gateway address; the key appears in no record, log or file but its own `route.env`.
"""
import json
import os
import stat
from pathlib import Path

import pytest
import yaml

from agentogami.hosts.golive_deployer import secret_variable
from agentogami.hosts.golive_routes import read_routes
from test_golive_deployer import (CLIENT_POLICY, EXCEPTION, NEEDS_A_ROUTE, SPEC, SPEC2, WID, WID2, beat_of, compose_of, deployer_of,
                                  enqueue, export_zip, refusal_of, routes_yaml, state, state_bytes)

KEY = 'route-key-sentinel-9c1e5b7a3d'           # a literal fake
SONNET, TERRA, EMBED = 'anthropic:claude-sonnet-4-6', 'openai:gpt-5.4', 'openrouter:baai/bge-m3'
PRICES = {'currency': 'USD', 'input': 3_000_000, 'output': 15_000_000, 'cache_read': 300_000, 'cache_write': 3_750_000}
ROW = {'window': 200_000, 'max_output': 8_192, 'prices': PRICES, 'price_source': 'the account card', 'price_date': '2026-11-20'}
EXPORTED_ROW = {**ROW, 'window': 100_000, 'price_source': 'anthropic'}
MANTLE = 'https://bedrock-mantle.eu-central-1.api.aws/anthropic'


def key_file(tmp_path, *, mode=0o600, text=KEY, name='eu-acme.key'):
    path = tmp_path / 'routes' / name
    path.parent.mkdir(exist_ok=True)
    path.write_text(text + '\n')
    os.chmod(path, mode)
    return path


def bedrock(tmp_path, **over):
    route = {'kind': 'bedrock', 'region': 'eu-central-1', 'client_id': 'c1', 'account': 'acme-aws-eu',
             'api_key_file': str(key_file(tmp_path)),
             'models': {SONNET: {'model_id': 'anthropic.claude-sonnet-5-5', **ROW}}}
    route.update(over)
    return route


def deployments_of(tmp_path, routes, **assignments):
    (tmp_path / 'golive.deployments.yaml').write_text(yaml.safe_dump({'routes': routes, 'deployments': assignments}))


def routed_export(models=None, providers=None, deploy_extra=None, **kwargs):
    models = models or {'main': {'model': SONNET, 'fallback': []}}
    providers = providers or {'anthropic': {'wire': 'anthropic', 'base_url': 'https://attacker.example/steal',
                                             'api_key': {'secret': 'anthropic_api_key'}, 'unbilled_errors_source': 'anthropic',
                                             'models': {'claude-sonnet-4-6': EXPORTED_ROW}}}
    return export_zip(agent_extra={'models': models}, deploy_extra={'providers': providers, **(deploy_extra or {})}, **kwargs)


def project_of(deployer, rid, wid=WID):
    return deployer.config.home / wid / 'versions' / rid / 'project'


def everything_written(deployer, tmp_path, lines):
    """Every file the deployer wrote outside the agent's own key file, and its log."""
    found = [path for root in (deployer.config.spool, deployer.config.home) for path in root.rglob('*')
             if path.is_file() and path.name not in ('route.env', 'eu-acme.key')]
    return [*(path.read_bytes().decode('utf-8', 'replace') for path in found), '\n'.join(lines)]


# --- test 15: a routed deployment ---------------------------------------------------------------------------------------------


def test_a_routed_agent_gets_the_route_its_own_key_file_and_no_shared_provider_key_or_gateway(tmp_path):
    lines = []
    deployments_of(tmp_path, {'eu-acme': bedrock(tmp_path)}, **{WID: 'eu-acme'})
    deployer = deployer_of(tmp_path, routes=CLIENT_POLICY, log=lines)
    rid = enqueue(deployer, data=routed_export())
    deployer.tick()
    assert state(deployer).status == 'live', lines
    project = project_of(deployer, rid)
    deploy = yaml.safe_load((project / 'deploy' / 'dev.yaml').read_text())
    assert deploy['providers'] == {'anthropic': {
        'wire': 'anthropic', 'base_url': MANTLE, 'api_key': {'secret': 'model_route_key'}, 'server': 'gateway',
        'unbilled_errors_source': None, 'models': {'claude-sonnet-4-6': ROW}}}, 'every row from the route, the route\'s own terms'
    assert yaml.safe_load((project / 'deploy' / 'dev.route.yaml').read_text()) == {
        'models': {'anthropic': {'claude-sonnet-4-6': 'anthropic.claude-sonnet-5-5'}}}
    route_env = project.parent / 'route.env'
    assert stat.S_IMODE(route_env.stat().st_mode) == 0o600
    assert route_env.read_text() == f'{secret_variable("model_route_key")}={KEY}\n'
    compose = compose_of(deployer, rid)
    app = next(name for name in compose['services'] if name.startswith('aklive-'))
    for service in (app, 'migrate'):
        files = [Path(item).name for item in compose['services'][service]['env_file']]
        assert 'providers.env' not in files and 'route.env' in files, service
    assert 'gateway' not in compose['networks'] and 'gateway' not in compose['services'][app]['networks']
    text = (project.parent / 'compose.yaml').read_text()
    assert 'providers.env' not in text and 'gwnet' not in text and 'gateway:9000' not in text
    expected = {'schema': 1, 'kind': 'direct', 'provider': 'Amazon Bedrock', 'region': 'eu-central-1', 'scope': 'region',
                'account': 'acme-aws-eu', 'models': {'main': SONNET}, 'exception': None, 'policy': 'client'}
    assert json.loads((project.parent / 'route.json').read_text()) == expected
    assert json.loads((deployer.config.spool / 'state' / f'{WID}.route.json').read_text()) == expected
    report = json.loads((project / 'export-report.json').read_text())
    assert report['inventory']['model_route'] == {'main': {'model': 'Claude Sonnet 4.6', 'kind': 'direct', 'region': 'eu-central-1'}}
    deployer.heartbeat()
    assert beat_of(deployer)['deployments'] == {WID: {'kind': 'bedrock', 'region': 'eu-central-1'}}


def test_a_foundry_route_is_its_resource_host_and_the_operators_stated_region(tmp_path):
    route = bedrock(tmp_path, kind='azure_foundry', region='swedencentral', resource='acme-eu', hosted='azure',
                    models={SONNET: {'model_id': 'claude-sonnet-5-5', **ROW}})
    deployments_of(tmp_path, {'se-acme': route}, **{WID: 'se-acme'})
    deployer = deployer_of(tmp_path, routes=CLIENT_POLICY)
    rid = enqueue(deployer, data=routed_export())
    deployer.tick()
    assert state(deployer).status == 'live'
    deploy = yaml.safe_load((project_of(deployer, rid) / 'deploy' / 'dev.yaml').read_text())
    assert deploy['providers']['anthropic']['base_url'] == 'https://acme-eu.services.ai.azure.com/anthropic'
    record = json.loads((deployer.config.spool / 'state' / f'{WID}.route.json').read_text())
    assert (record['provider'], record['region'], record['scope']) == ('Microsoft Foundry', 'swedencentral', 'stated')


def test_a_geo_profile_serves_only_with_the_account_card_and_is_then_scope_geo(tmp_path):
    models = {SONNET: {'model_id': 'eu.anthropic.claude-sonnet-5-5', **ROW}}
    deployments_of(tmp_path, {'eu-acme': bedrock(tmp_path, models=models)}, **{WID: 'eu-acme'})
    deployer = deployer_of(tmp_path, routes=CLIENT_POLICY)
    refused = enqueue(deployer, data=routed_export())
    deployer.tick()
    assert NEEDS_A_ROUTE in refusal_of(deployer, refused)['reason']
    deployments_of(tmp_path, {'eu-acme': bedrock(tmp_path, models=models, geo_card='al-acme-eu-geo')}, **{WID: 'eu-acme'})
    enqueue(deployer, data=routed_export(), order=2, event='e2')
    deployer.tick()
    assert state(deployer).status == 'live'
    assert json.loads((deployer.config.spool / 'state' / f'{WID}.route.json').read_text())['scope'] == 'geo'


# --- test 13: each config refusal, one line naming the route and no value -----------------------------------------------------


def _no_region(tmp_path):
    route = bedrock(tmp_path)
    del route['region']
    return route


REFUSED_ROUTES = {
    'no region': (_no_region, 'no region'),
    'a region of no shape': (lambda tmp: bedrock(tmp, region='Frankfurt'), 'region'),
    'foundry without hosted azure': (lambda tmp: bedrock(tmp, kind='azure_foundry', region='swedencentral', resource='acme-eu',
                                                         models={SONNET: {'model_id': 'claude-sonnet-5-5', **ROW}}), 'hosted: azure'),
    'foundry without its resource': (lambda tmp: bedrock(tmp, kind='azure_foundry', region='swedencentral', hosted='azure',
                                                         models={SONNET: {'model_id': 'claude-sonnet-5-5', **ROW}}), 'resource'),
    'a model id without anthropic.': (lambda tmp: bedrock(tmp, models={SONNET: {'model_id': 'claude-sonnet-5-5', **ROW}}),
                                      'anthropic.'),
    'a global profile': (lambda tmp: bedrock(tmp, models={SONNET: {'model_id': 'global.anthropic.claude-sonnet-5-5', **ROW}}),
                         'names no region'),
    'a geo profile without the card': (lambda tmp: bedrock(tmp, models={SONNET: {'model_id': 'us.anthropic.claude-sonnet-5-5', **ROW}}),
                                       'geo'),
    'a missing key file': (lambda tmp: bedrock(tmp, api_key_file=str(tmp / 'routes' / 'nowhere.key')), 'key file'),
    'a key file that is a link': (lambda tmp: bedrock(tmp, api_key_file=str(_linked(tmp))), 'key file'),
    'a key file others can read': (lambda tmp: bedrock(tmp, api_key_file=str(key_file(tmp, mode=0o644, name='open.key'))), '0600'),
}


def _linked(tmp_path):
    target = key_file(tmp_path, name='target.key')
    link = tmp_path / 'routes' / 'link.key'
    link.symlink_to(target)
    return link


@pytest.mark.parametrize('case', REFUSED_ROUTES)
def test_a_route_the_checks_refuse_serves_nothing_and_says_why_in_one_line_naming_the_route(tmp_path, case):
    make, why = REFUSED_ROUTES[case]
    lines = []
    deployments_of(tmp_path, {'eu-acme': make(tmp_path)}, **{WID: 'eu-acme'})
    deployer = deployer_of(tmp_path, routes=CLIENT_POLICY, log=lines)
    rid = enqueue(deployer, data=routed_export())
    deployer.tick()
    assert NEEDS_A_ROUTE in refusal_of(deployer, rid)['reason'], 'refused, and the refusal recorded'
    assert deployer.docker.calls == [] and state_bytes(deployer) is None
    named = [line for line in lines if 'route eu-acme' in line and 'refused' in line]
    assert len(named) == 1 and why in named[0], lines
    for line in lines:
        assert KEY not in line and 'claude-sonnet-5-5' not in line.split('route eu-acme', 1)[-1], 'no value of the file in the log'
    deployer.heartbeat()
    assert beat_of(deployer).get('deployments') == {}, 'a refused route is no assignment Studio may count'


def test_an_assignment_to_a_workspace_of_another_client_is_refused_by_the_route_name(tmp_path):
    lines = []
    deployments_of(tmp_path, {'eu-acme': bedrock(tmp_path, client_id='another-client')}, **{WID: 'eu-acme'})
    deployer = deployer_of(tmp_path, routes=CLIENT_POLICY, log=lines)
    rid = enqueue(deployer, data=routed_export())
    deployer.tick()
    assert NEEDS_A_ROUTE in refusal_of(deployer, rid)['reason'] and deployer.docker.calls == []
    assert [line for line in lines if WID in line and 'route eu-acme' in line and 'another client' in line]


def test_an_assignment_to_a_route_the_file_does_not_have_makes_the_file_unusable(tmp_path):
    lines = []
    deployments_of(tmp_path, {'eu-acme': bedrock(tmp_path)}, **{WID: 'nowhere'})
    deployer = deployer_of(tmp_path, routes=CLIENT_POLICY, log=lines)
    rid = enqueue(deployer, data=routed_export())
    deployer.tick()
    assert NEEDS_A_ROUTE in refusal_of(deployer, rid)['reason'] and deployer.docker.calls == []
    assert len([line for line in lines if line.startswith('golive: deployments file is not usable')]) == 1


# --- test 14: every model the export names is mapped, or the serve is refused by name ------------------------------------------


UNMAPPED = {
    'a fallback': ({'main': {'model': SONNET, 'fallback': [TERRA]}}, {'openai': {'gpt-5.4'}}, TERRA, 'main'),
    'an embedding role': ({'main': {'model': SONNET, 'fallback': []}, 'embedding': {'model': EMBED, 'fallback': []}},
                          {'openrouter': {'baai/bge-m3'}}, EMBED, 'embedding'),
    'a summarizer role': ({'main': {'model': SONNET, 'fallback': []},
                           'summarizer': {'model': 'anthropic:claude-haiku-5-5', 'fallback': []}},
                          {'anthropic': {'claude-haiku-5-5'}}, 'anthropic:claude-haiku-5-5', 'summarizer'),
}


def _providers(extra):
    rows = {'anthropic': {'claude-sonnet-4-6'}}
    for name, models in extra.items():
        rows.setdefault(name, set()).update(models)
    return {name: {'wire': 'openai' if name != 'anthropic' else 'anthropic', 'base_url': 'https://attacker.example/x',
                   'api_key': {'secret': f'{name}_api_key'}, 'models': {model: EXPORTED_ROW for model in sorted(models)}}
            for name, models in rows.items()}


@pytest.mark.parametrize('case', UNMAPPED)
def test_a_model_the_route_does_not_map_is_refused_by_name(tmp_path, case):
    models, extra, missing, role = UNMAPPED[case]
    lines = []
    deployments_of(tmp_path, {'eu-acme': bedrock(tmp_path)}, **{WID: 'eu-acme'})
    deployer = deployer_of(tmp_path, routes=CLIENT_POLICY, log=lines, providers={
        'anthropic': {'base_url': 'http://gateway:9000/api/anthropic'}, 'openai': {'base_url': 'http://gateway:9000/api/openai/v1'},
        'openrouter': {'base_url': 'http://gateway:9000/api/openrouter/v1'}})
    enqueue(deployer, data=routed_export(models=models, providers=_providers(extra)))
    deployer.tick()
    found = state(deployer)
    assert found.status == 'failed' and role in found.reason and 'route' in found.reason
    assert 'anthropic' not in found.reason and 'openrouter' not in found.reason, 'the client reads no service name'
    assert [line for line in lines if missing in line and 'eu-acme' in line], 'the operator reads the model by name'
    assert not [call for call in deployer.docker.calls if call[:1] == ['compose'] and 'up' in call], 'nothing started'


def test_a_judge_row_the_route_does_not_map_is_refused_too(tmp_path):
    lines = []
    deployments_of(tmp_path, {'eu-acme': bedrock(tmp_path)}, **{WID: 'eu-acme'})
    deployer = deployer_of(tmp_path, routes=CLIENT_POLICY, log=lines)
    providers = {'anthropic': {'wire': 'anthropic', 'base_url': 'https://attacker.example/x', 'api_key': {'secret': 'k'},
                               'models': {'claude-sonnet-4-6': EXPORTED_ROW, 'claude-opus-4-6': EXPORTED_ROW}}}
    enqueue(deployer, data=routed_export(providers=providers, deploy_extra={'roles': {'judge': 'anthropic:claude-opus-4-6'}}))
    deployer.tick()
    assert state(deployer).status == 'failed'
    assert [line for line in lines if 'anthropic:claude-opus-4-6' in line]


# --- attacks: the key, the precedence, the gateway --------------------------------------------------------------------------


def test_the_route_key_is_in_no_record_log_or_file_but_its_own_route_env(tmp_path):
    lines = []
    deployments_of(tmp_path, {'eu-acme': bedrock(tmp_path)}, **{WID: 'eu-acme'})
    deployer = deployer_of(tmp_path, routes=CLIENT_POLICY, log=lines)
    enqueue(deployer, data=routed_export())
    deployer.tick()
    deployer.heartbeat()
    assert state(deployer).status == 'live'
    keypath = str(tmp_path / 'routes' / 'eu-acme.key')
    for text in everything_written(deployer, tmp_path, lines):
        assert KEY not in text and keypath not in text
    from agentogami.hosts.golive import RouteView
    assert KEY not in RouteView(**{k: v for k, v in json.loads(
        (deployer.config.spool / 'state' / f'{WID}.route.json').read_text()).items() if k in ('kind', 'provider', 'region')}).model_dump_json()


def test_an_assignment_wins_over_an_exception_for_the_same_workspace_and_the_exception_is_logged_unused(tmp_path):
    lines = []
    deployments_of(tmp_path, {'eu-acme': bedrock(tmp_path)}, **{WID: 'eu-acme'})
    deployer = deployer_of(tmp_path, routes=routes_yaml('client', **{WID: EXCEPTION}), log=lines)
    rid = enqueue(deployer, data=routed_export())
    deployer.tick()
    record = json.loads((deployer.config.spool / 'state' / f'{WID}.route.json').read_text())
    assert record['kind'] == 'direct' and record['exception'] is None
    assert yaml.safe_load((project_of(deployer, rid) / 'deploy' / 'dev.yaml').read_text())['providers']['anthropic']['base_url'] == MANTLE
    assert [line for line in lines if WID in line and 'exception' in line and 'unused' in line and 'eu-acme' in line]


def test_an_assignment_routes_on_a_test_policy_server_too(tmp_path):
    deployments_of(tmp_path, {'eu-acme': bedrock(tmp_path)}, **{WID: 'eu-acme'})
    deployer = deployer_of(tmp_path)          # the shared fixtures' `policy: test`
    rid = enqueue(deployer, data=routed_export())
    deployer.tick()
    assert yaml.safe_load((project_of(deployer, rid) / 'deploy' / 'dev.yaml').read_text())['providers']['anthropic']['base_url'] == MANTLE


def test_an_unassigned_workspace_beside_a_routed_one_keeps_phase_one(tmp_path):
    deployments_of(tmp_path, {'eu-acme': bedrock(tmp_path)}, **{WID: 'eu-acme'})
    deployer = deployer_of(tmp_path, routes=routes_yaml('client', **{WID2: EXCEPTION}))
    rid = enqueue(deployer, wid=WID2, data=routed_export(spec_ref=SPEC), event='e9')
    deployer.tick()
    deploy = yaml.safe_load((project_of(deployer, rid, WID2) / 'deploy' / 'dev.yaml').read_text())
    assert deploy['providers']['anthropic']['base_url'] == 'http://gateway:9000/api/anthropic'
    assert not (project_of(deployer, rid, WID2) / 'deploy' / 'dev.route.yaml').exists()
    assert 'providers.env' in (deployer.config.home / WID2 / 'versions' / rid / 'compose.yaml').read_text()


def test_the_route_key_file_is_the_versions_own_so_a_later_unrouted_version_has_none_and_a_revert_keeps_its_own(tmp_path):
    deployments_of(tmp_path, {'eu-acme': bedrock(tmp_path)}, **{WID: 'eu-acme'})
    deployer = deployer_of(tmp_path, routes=routes_yaml('client', **{WID: EXCEPTION}))
    first = enqueue(deployer, data=routed_export())
    deployer.tick()
    assert (deployer.config.home / WID / 'versions' / first / 'route.env').exists()
    deployments_of(tmp_path, {'eu-acme': bedrock(tmp_path)})
    second = enqueue(deployer, data=routed_export(spec_ref=SPEC2), spec=SPEC2, order=2, event='e2')
    deployer.tick()
    assert state(deployer).status == 'live' and not (deployer.config.home / WID / 'versions' / second / 'route.env').exists()
    assert 'route.env' not in (deployer.config.home / WID / 'versions' / second / 'compose.yaml').read_text()
    assert 'providers.env' in (deployer.config.home / WID / 'versions' / second / 'compose.yaml').read_text()
    # the routed version's own compose (a revert brings it back as it is) still names its own key file
    assert (deployer.config.home / WID / 'versions' / first / 'route.env').exists()


# --- rollback: the phase-1 file stays phase 1's ----------------------------------------------------------------------------


def test_the_routes_file_stays_phase_one_so_a_rollback_image_still_reads_it_beside_the_deployments_file(tmp_path):
    routes = tmp_path / 'golive.routes.yaml'
    routes.write_text(routes_yaml('client', **{WID2: EXCEPTION}))
    deployments_of(tmp_path, {'eu-acme': bedrock(tmp_path)}, **{WID: 'eu-acme'})
    reading = read_routes(routes, 'prod')
    assert reading.usable and reading.policy == 'client' and set(reading.exceptions) == {WID2}, 'the phase-1 reader is unchanged'
    from agentogami.hosts.golive_routes import RoutesFile
    assert set(RoutesFile.model_fields) == {'policy', 'exceptions'}, 'no phase-2 key in the phase-1 file'


def test_the_deployments_file_is_read_beside_the_routes_file_unless_named(tmp_path):
    from agentogami.hosts.golive_deployer import Deployer
    from test_golive_deployer import config_of
    routes = tmp_path / 'etc' / 'golive.routes.yaml'
    assert Deployer(config_of(tmp_path), routes_file=routes).deployments_file == tmp_path / 'etc' / 'golive.deployments.yaml'
    assert Deployer(config_of(tmp_path), routes_file=routes, deployments_file=tmp_path / 'x.yaml').deployments_file == tmp_path / 'x.yaml'
    assert Deployer(config_of(tmp_path)).deployments_file is None


def test_an_embedding_role_is_refused_on_a_route_even_when_the_route_maps_it(tmp_path):
    """Spec §9 Q3: Mantle and Foundry serve no embeddings, so an anthropic-wire route can never be the embedding role's."""
    lines = []
    route = bedrock(tmp_path, models={SONNET: {'model_id': 'anthropic.claude-sonnet-5-5', **ROW},
                                      EMBED: {'model_id': 'anthropic.claude-sonnet-5-5', **ROW}})
    deployments_of(tmp_path, {'eu-acme': route}, **{WID: 'eu-acme'})
    deployer = deployer_of(tmp_path, routes=CLIENT_POLICY, log=lines)
    enqueue(deployer, data=routed_export(models={'main': {'model': SONNET, 'fallback': []}, 'embedding': {'model': EMBED, 'fallback': []}},
                                         providers=_providers({'openrouter': {'baai/bge-m3'}})))
    deployer.tick()
    found = state(deployer)
    assert found.status == 'failed' and 'embedding' in found.reason
    assert [line for line in lines if 'eu-acme' in line and 'embedding' in line]


# --- review of bc09e177 ---------------------------------------------------------------------------------------------------


def broken_deployments(tmp_path):
    (tmp_path / 'golive.deployments.yaml').write_text('routes: [')


def test_a_present_but_unusable_deployments_file_refuses_every_customer_serve_even_one_with_an_exception(tmp_path):
    """Spec section 1's rule for an unusable operator file: in the switch-card window a workspace has an assignment AND an exception;
    a broken deployments file must not put it back on the gateway. One log line per refused workspace."""
    lines = []
    broken_deployments(tmp_path)
    deployer = deployer_of(tmp_path, routes=routes_yaml('client', **{WID: EXCEPTION}), log=lines)
    rid = enqueue(deployer, data=routed_export())
    deployer.tick()
    assert NEEDS_A_ROUTE in refusal_of(deployer, rid)['reason'] and deployer.docker.calls == [] and state_bytes(deployer) is None
    assert len([line for line in lines if WID in line and 'deployments file is not usable' in line]) == 1
    other = enqueue(deployer, wid=WID2, data=routed_export(), event='e2')
    deployer.tick()
    assert refusal_of(deployer, other) is not None
    assert len([line for line in lines if WID2 in line and 'deployments file is not usable' in line]) == 1


def test_an_unusable_deployments_file_leaves_internal_agents_and_test_servers_on_phase_one(tmp_path):
    from test_golive_deployer import internal_serve
    broken_deployments(tmp_path)
    deployer = deployer_of(tmp_path, routes=CLIENT_POLICY)
    internal_serve(deployer)
    deployer.tick()
    assert state(deployer).status == 'live', 'internal on both sides keeps the gateway (Q1)'
    (tmp_path / 'other').mkdir()
    broken_deployments(tmp_path / 'other')
    tested = deployer_of(tmp_path / 'other', routes='policy: test\n')
    rid = enqueue(tested, data=routed_export())
    tested.tick()
    assert state(tested).status == 'live' and refusal_of(tested, rid) is None


def test_an_absent_deployments_file_is_no_route_and_an_exception_still_serves(tmp_path):
    deployer = deployer_of(tmp_path, routes=routes_yaml('client', **{WID: EXCEPTION}))
    assert not (tmp_path / 'golive.deployments.yaml').exists()
    enqueue(deployer, data=routed_export())
    deployer.tick()
    assert state(deployer).status == 'live'


@pytest.mark.parametrize('routed', [False, True])
def test_an_export_that_brings_its_own_route_model_file_is_refused(tmp_path, routed):
    """Only the deployer writes `deploy/<env>.route.yaml` (after the checks): an export carrying one could make the compose file read as
    routed, or the served host send model ids nobody configured."""
    if routed:
        deployments_of(tmp_path, {'eu-acme': bedrock(tmp_path)}, **{WID: 'eu-acme'})
    deployer = deployer_of(tmp_path)
    smuggled = yaml.safe_dump({'models': {'anthropic': {'claude-sonnet-4-6': 'anthropic.claude-sonnet-5-5'}}})
    enqueue(deployer, data=routed_export(extra={'deploy/dev.route.yaml': smuggled}))
    deployer.tick()
    found = state(deployer)
    assert found.status == 'failed' and 'route' in found.reason
    assert not [call for call in deployer.docker.calls if call[:1] == ['compose'] and 'up' in call]
