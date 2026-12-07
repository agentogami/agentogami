"""D5 (05.39 ladder): the production host binds the deployment's WooCommerce shop, and refuses cleanly without one.

Real Postgres, the real `open_kernel`, the real credential routes. Only the shop's wire is a stand-in (a mock transport).
"""
from contextlib import asynccontextmanager
import json
from pathlib import Path

import httpx
import pytest
import yaml
from test_api import ALICE, api_db, no_network, on_the_host, token_values  # noqa: F401 (fixtures)
from test_sealed_credentials import KEY, KEY_REF, credential_root
from wiring_harness import edit_yaml, key_secrets, settings_for

from agentogami.adapters.secrets import variable_for
from agentogami.contracts import SpecRejected, ToolOutcome
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client
from agentogami.hosts.settings import SettingsError
from agentogami.hosts.wiring import open_kernel
from agentogami.hosts.woocommerce_wiring import WooCommerceRefused, load_woocommerce, woocommerce_file
from agentogami.testing.census.models import CensusTransport

FILE = {'shop': 'https://shop.example.com', 'account': 't1', 'user': 'u1', 'key': 'woo-key', 'secret': 'woo-secret'}


def woo_root(tmp_path, *, file=FILE, selects=True):
    root = credential_root(tmp_path)

    def spec(raw):
        raw.update(tools={'modules': []})
        if selects:
            raw.update(profile='act', capabilities={'woocommerce': {'idempotency_window_s': 60.0}})
            raw.setdefault('policy', {}).setdefault('approvals', {})['update_order_status'] = {'reviewers': {'role': 'supervisor', 'not_requester': True}}
    edit_yaml(root / 'agent.yaml', spec)

    def deploy(raw):
        owner, reviewer = raw['identity']['tokens'][:2]
        owner['client_staff'] = True
        owner['scopes'] = [*owner['scopes'], 'woocommerce.read', 'woocommerce.write']
        reviewer.update(roles=['supervisor'], client_staff=True)
    edit_yaml(root / 'deploy/dev.yaml', deploy)
    if file is not None:
        woocommerce_file(root, 'dev').write_text(yaml.safe_dump(file), encoding='utf-8')
    return root


def wire(seen):
    def answer(request):
        seen.append(request)
        if request.url.path.endswith('system_status'):
            return httpx.Response(200, json={'environment': {'site_url': 'https://shop.example.com', 'version': '9.1'}})
        return httpx.Response(200, json=[{'id': 9, 'name': 'Brownie'}])
    return answer


@asynccontextmanager
async def serving(api_db, tmp_path, root, factory=None, settings=None, **kernel_options):
    model = CensusTransport('anthropic', [])
    secrets = key_secrets(**{**token_values(), variable_for(KEY_REF): KEY})
    async with httpx.AsyncClient(transport=model) as http, bootstrap(settings or settings_for(api_db, tmp_path, root), secrets=secrets) as host:
        async with open_kernel(host, load_client(root, 'dev'), http_client=http, **kernel_options) as kernel:
            app = create_app(kernel, await authenticator_for(kernel), _credential_http_client_factory=factory)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://agentogami.test') as client:
                yield client, app, host, kernel


# ---- the file ---------------------------------------------------------------------------------------------------------------


def client_with(tmp_path, content):
    root = credential_root(tmp_path)
    if content is not None:
        woocommerce_file(root, 'dev').write_text(content if isinstance(content, str) else yaml.safe_dump(content), encoding='utf-8')
    return load_client(root, 'dev')


def test_the_file_is_optional_and_exact(tmp_path):
    assert load_woocommerce(client_with(tmp_path / 'none', None)) is None
    config = load_woocommerce(client_with(tmp_path / 'ok', {**FILE, 'shop': 'https://shop.example.com/store'}))
    assert (config.host, config.path, config.timeout_s, config.customer_facing) == ('shop.example.com', '/store', 15.0, True)
    assert load_woocommerce(client_with(tmp_path / 'root', FILE)).path == ''


@pytest.mark.parametrize('change,key', [
    ({'shop': 'http://shop.example.com'}, 'shop'), ({'shop': 'https://shop.example.com:8443'}, 'shop'),
    ({'shop': 'https://user:pw@shop.example.com'}, 'shop'), ({'shop': 'https://shop.example.com/a?x=1'}, 'shop'),
    ({'shop': 'https://shop.example.com/a/'}, 'shop'), ({'shop': 'https://shop.example.com/../x'}, 'shop'),
    ({'shop': 'ftp://shop.example.com'}, 'shop'), ({'account': '*'}, 'account'), ({'user': ''}, 'user'),
    ({'key': 'has space'}, 'key'), ({'key': 'woo/key'}, 'key'), ({'secret': 'woo-key'}, 'secret'), ({'timeout_s': 0}, 'timeout_s'),
    ({'timeout_s': 61}, 'timeout_s'), ({'max_response_bytes': 5}, 'max_response_bytes'), ({'customer_facing': 'yes'}, 'customer_facing'),
    ({'password': 'x'}, 'password'), ({'api_key': 'ck_live_value'}, 'api_key')])
def test_a_bad_file_is_refused_naming_the_key_and_never_the_value(tmp_path, change, key):
    with pytest.raises(WooCommerceRefused) as refused:
        load_woocommerce(client_with(tmp_path, {**FILE, **change}))
    assert isinstance(refused.value, SettingsError) and f'deploy/dev.woocommerce.yaml:{key}' in str(refused.value)
    for value in change.values():
        assert not (isinstance(value, str) and len(value) > 8 and value in str(refused.value)) or key == 'shop' and False


def test_a_file_that_is_not_a_mapping_is_refused(tmp_path):
    for content in ('- a\n- b\n', 'shop: [unclosed', ''):
        with pytest.raises(WooCommerceRefused):
            load_woocommerce(client_with(tmp_path / str(len(content)), content))


# ---- the host ---------------------------------------------------------------------------------------------------------------


@pytest.mark.postgres
def test_a_spec_that_selects_woocommerce_gets_the_deployments_shop_and_reads_through_the_guarded_custody(api_db, tmp_path, monkeypatch):
    root = woo_root(tmp_path)
    seen = []
    factory = lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(wire(seen)))
    monkeypatch.setattr('agentogami.hosts.woocommerce.create_web_client', factory)

    async def scenario():
        async with serving(api_db, tmp_path, root, factory) as (client, app, host, kernel):
            woo = kernel._woocommerce
            assert woo is not None and woo._probe.shop == 'https://shop.example.com' and woo.customer_facing is True
            assert (woo._owner.tenant_id, woo._owner.subject_id) == ('t1', 'u1')
            assert woo._probe.credential_versions[0][1] == woo._probe.credential_versions[1][1] == 0, 'absent credentials are revision 0'
            assert woo._probe in app.state.credentials._http_probes.values(), 'the card routes test against the same probe'
            assert kernel._spec_routes._woocommerce_configured is True
            # Before the pair is saved and tested, the shop is not asked.
            refused = await woo.search_products('brownie')
            assert refused.model_result == {'error': 'woocommerce_request_unavailable'} and not seen
            for ref, value in (('woo-key', 'ck_synthetic_key_0539'), ('woo-secret', 'cs_synthetic_secret_0539')):
                saved = await client.put(f'/api/credentials/{ref}', headers=ALICE, json={'value': value, 'kind': 'http', 'expected_revision': None})
                assert saved.status_code == 204
            tested = await client.post('/api/credentials/woo-key/test', headers=ALICE)
            assert tested.json() == {'ok': True, 'error': None}, tested.text
            # P66 review: the consumer secret has no probe of its own; testing it IS testing the pair (the probe pins and sends both)
            secret = await client.post('/api/credentials/woo-secret/test?expected_revision=0', headers=ALICE)
            assert secret.json() == {'ok': True, 'error': None}, secret.text
            listed = {row['ref']: row for row in (await client.get('/api/credentials', headers=ALICE)).json()['credentials']}
            assert listed['woo-key']['last_test'] == 'ok' and listed['woo-secret']['last_test'] is None, 'recorded on the key'
            found = await woo.search_products('brownie')
            assert isinstance(found, ToolOutcome) and found.kind.value == 'success', found
            assert 'Brownie' in json.dumps(found.model_result)
            auth = [request.headers['Authorization'] for request in seen if not request.url.path.endswith('system_status')]
            assert auth and all(item.startswith('Basic ') for item in auth), 'the shop gets the sealed pair, nowhere else'
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_a_spec_that_selects_woocommerce_without_the_file_is_refused_at_start_in_words(api_db, tmp_path):
    root = woo_root(tmp_path, file=None)

    async def scenario():
        async with serving(api_db, tmp_path, root):
            pytest.fail('the host started without a shop')
    with pytest.raises(SpecRejected) as refused:
        on_the_host(root, scenario())
    assert 'deploy/dev.woocommerce.yaml' in json.dumps(refused.value.report)


@pytest.mark.postgres
@pytest.mark.parametrize('rule', [None, {'reviewers': {'role': 'supervisor'}}], ids=['no-rule', 'requester-may-approve'])
def test_a_shop_write_nobody_can_approve_is_refused_by_name_at_design_time(api_db, tmp_path, rule):
    """`update_order_status` is a capability's write that always asks. Without a reviewer rule that excludes the
    requester, the agent is refused when it is registered, naming `write-without-reviewer`; it used to start and deny at run time."""
    root = woo_root(tmp_path)

    def change(raw):
        raw['policy']['approvals'].pop('update_order_status')
        if rule is not None:
            raw['policy']['approvals']['update_order_status'] = rule
    edit_yaml(root / 'agent.yaml', change)

    async def scenario():
        async with serving(api_db, tmp_path, root):
            pytest.fail('the host started with a shop write nobody can approve')
    with pytest.raises(SpecRejected) as refused:
        on_the_host(root, scenario())
    text = json.dumps(refused.value.report)
    assert 'write-without-reviewer' in text and 'update_order_status' in text and 'not a generic' not in text


@pytest.mark.postgres
def test_a_file_for_an_identity_the_deployment_does_not_have_is_refused_at_start(api_db, tmp_path):
    root = woo_root(tmp_path, file={**FILE, 'user': 'nobody'})

    async def scenario():
        async with serving(api_db, tmp_path, root):
            pytest.fail('the host started with an owner it does not know')
    with pytest.raises(WooCommerceRefused, match=r'woocommerce.yaml:account'):
        on_the_host(root, scenario())


@pytest.mark.postgres
def test_a_spec_that_does_not_select_woocommerce_gets_no_shop_even_with_the_file(api_db, tmp_path):
    root = woo_root(tmp_path, selects=False)

    async def scenario():
        async with serving(api_db, tmp_path, root) as (client, app, host, kernel):
            assert kernel._woocommerce is None, 'never automatic'
            assert kernel._spec_routes._woocommerce_configured is False
    on_the_host(root, scenario())


# ---- a designed build the deployment cannot serve is a refusal, not an unknown outcome ---------------------------------------


@pytest.mark.postgres
def test_registering_a_spec_that_selects_woocommerce_is_refused_in_words_when_the_deployment_has_no_shop(api_db, tmp_path):
    root = woo_root(tmp_path, file=None, selects=False)

    async def scenario():
        async with serving(api_db, tmp_path, root) as (client, app, host, kernel):
            raw = kernel.spec.model_dump(mode='json')
            raw.update(capabilities={'woocommerce': {'idempotency_window_s': 60.0}})
            from agentogami.contracts import AgentSpec
            with pytest.raises(SpecRejected) as refused:
                await kernel._spec_routes.register(AgentSpec.model_validate(raw))
            text = json.dumps(refused.value.report)
            assert 'no WooCommerce shop configured' in text and 'woocommerce.yaml' in text
    on_the_host(root, scenario())


def build_destination(register):
    """A destination whose captured build is fixed and whose registration is `register`: only `execute_async`'s own handling is real."""
    from contextlib import contextmanager
    from types import SimpleNamespace
    from agentogami.hosts.buildspec_destination import _KernelBuildDestination
    ref = {'client_id': 'c', 'name': 'agent', 'version': '1', 'spec_hash': 'a' * 64}
    destination = object.__new__(_KernelBuildDestination)

    @contextmanager
    def approved(_ref):
        yield
    destination.routes = SimpleNamespace(_approved=approved, register=register, units=None)
    destination._capture = lambda action: (None, ({'spec_ref': ref}, 'compiled', 'resolved'))
    return destination, SimpleNamespace(approval_id='approval-1', grant_id=None)


def test_a_composition_refusal_ends_the_build_as_a_clean_failure_with_the_reason():
    async def refuse(_spec):
        raise SpecRejected({'refusals': ['capability woocommerce: this deployment has no WooCommerce shop configured']})
    destination, action = build_destination(refuse)
    outcome = run_sync(destination.execute_async(action))
    assert outcome.kind.value == 'no_effect_failure', outcome
    assert 'build refused' in outcome.model_result and 'no WooCommerce shop configured' in outcome.model_result


def test_an_unexpected_registration_error_still_ends_the_build_as_unknown():
    async def broke(_spec):
        raise RuntimeError('the database went away')
    destination, action = build_destination(broke)
    outcome = run_sync(destination.execute_async(action))
    assert outcome.kind.value == 'uncertain' and outcome.model_result == 'build outcome requires lookup'


def run_sync(coroutine):
    import asyncio
    return asyncio.run(coroutine)


# ---- `agentogami check` ---------------------------------------------------------------------------------------------------------


def test_check_reports_a_missing_or_bad_woocommerce_file_and_is_clean_with_a_good_one(tmp_path):
    from agentogami.hosts.check import check_client
    from agentogami.adapters.secrets import EnvSecretResolver

    def findings(root):
        report = check_client(root, 'dev', EnvSecretResolver({}))
        return [item for item in report.file_refusals if item.rule == 'woocommerce']
    missing = woo_root(tmp_path / 'missing', file=None)
    [problem] = findings(missing)
    assert 'woocommerce.yaml' in problem.where and 'is missing' in problem.message
    bad = woo_root(tmp_path / 'bad', file={**FILE, 'shop': 'http://shop.example.com'})
    [problem] = findings(bad)
    assert 'woocommerce.yaml:shop' in problem.message and 'http://shop.example.com' not in problem.message
    assert findings(woo_root(tmp_path / 'good')) == []
    assert findings(woo_root(tmp_path / 'plain', file=None, selects=False)) == [], 'a spec that does not select it needs no file'


def _put(client):
    async def put(ref, value, revision):
        return await client.put(f'/api/credentials/{ref}', headers=ALICE,
            json={'value': value, 'kind': 'http', 'expected_revision': revision})
    return put


def _basic(request):
    import base64
    return base64.b64decode(request.headers['Authorization'].removeprefix('Basic ')).decode()


@pytest.mark.postgres
def test_a_card_entered_again_after_the_app_started_is_tested_and_used_with_no_restart(api_db, tmp_path, monkeypatch):
    """P82 (golden shop G6 run 2): the pair's revisions were pinned once at start, so any later card entry made the test answer
    credential_changed until the app restarted (and Learn stayed open). Each test and each shop call now pins the pair as stored
    when IT begins."""
    root = woo_root(tmp_path)
    seen = []
    factory = lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(wire(seen)))
    monkeypatch.setattr('agentogami.hosts.woocommerce.create_web_client', factory)

    async def scenario():
        async with serving(api_db, tmp_path, root, factory) as (client, app, host, kernel):
            woo, put = kernel._woocommerce, _put(client)
            for ref in ('woo-key', 'woo-secret'):
                assert (await put(ref, 'first-' + ref, None)).status_code == 204
            assert (await client.post('/api/credentials/woo-key/test', headers=ALICE)).json() == {'ok': True, 'error': None}
            # the client types the key again (a rotation, or a first entry that was wrong): revision 1, which the start never saw
            assert (await put('woo-key', 'second-key', 0)).status_code == 204
            before = len(seen)
            untested = await woo.search_products('brownie')
            assert untested.model_result == {'error': 'woocommerce_request_unavailable'} and len(seen) == before, 'an untested pair is not read'
            tested = await client.post('/api/credentials/woo-key/test', headers=ALICE)
            assert tested.json() == {'ok': True, 'error': None}, tested.text
            assert _basic(seen[-1]) == 'second-key:first-woo-secret', 'the test sent the pair as stored now'
            found = await woo.search_products('brownie')
            assert found.kind.value == 'success' and _basic(seen[-1]) == 'second-key:first-woo-secret'
            # the secret entered alone leaves the key's last test "ok", but that test was of another pair: no read until it is tested
            assert (await put('woo-secret', 'second-secret', 0)).status_code == 204
            before = len(seen)
            stale = await woo.search_products('brownie')
            assert stale.model_result == {'error': 'woocommerce_request_unavailable'} and len(seen) == before, 'a test of another pair proves nothing'
            tested = await client.post('/api/credentials/woo-secret/test', headers=ALICE)
            assert tested.json() == {'ok': True, 'error': None}, tested.text
            found = await woo.search_products('brownie')
            assert found.kind.value == 'success' and _basic(seen[-1]) == 'second-key:second-secret'
            listed = {row['ref']: row for row in (await client.get('/api/credentials', headers=ALICE)).json()['credentials']}
            assert (listed['woo-key']['revision'], listed['woo-secret']['revision']) == (1, 1) and listed['woo-key']['last_test'] == 'ok'
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_a_card_changed_during_a_test_or_a_shop_read_is_still_refused(api_db, tmp_path, monkeypatch):
    """P82: a pin per use keeps the guard the process-wide pin gave: an entry that lands between a test's (or a call's) pin and
    its locked check ends that use, and nothing is sent to the shop."""
    import agentogami.hosts.credentials as credentials
    import agentogami.hosts.woocommerce as woocommerce
    root = woo_root(tmp_path)
    seen = []
    factory = lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(wire(seen)))
    monkeypatch.setattr('agentogami.hosts.woocommerce.create_web_client', factory)

    async def scenario():
        async with serving(api_db, tmp_path, root, factory) as (client, app, host, kernel):
            woo, put = kernel._woocommerce, _put(client)
            for ref in ('woo-key', 'woo-secret'):
                assert (await put(ref, 'first-' + ref, None)).status_code == 204
            # 1. the secret is entered again while a test is between its start and its locked check
            original, revisions = credentials.probe_http, iter([0, 1])

            async def raced(*args):
                assert (await put('woo-secret', 'raced-secret', next(revisions))).status_code == 204
                return await original(*args)
            monkeypatch.setattr(credentials, 'probe_http', raced)
            lost = await client.post('/api/credentials/woo-key/test', headers=ALICE)
            assert lost.json() == {'ok': False, 'error': 'credential_changed'} and seen == []
            listed = {row['ref']: row for row in (await client.get('/api/credentials', headers=ALICE)).json()['credentials']}
            assert listed['woo-key']['last_test'] == 'credential_changed' and listed['woo-secret']['revision'] == 1
            monkeypatch.setattr(credentials, 'probe_http', original)
            # the same pair, untouched during the test, passes (the failed run left nothing stuck)
            assert (await client.post('/api/credentials/woo-key/test', headers=ALICE)).json() == {'ok': True, 'error': None}
            assert woo is not None and (await woo.search_products('brownie')).kind.value == 'success'
            # 2. the key is entered again between a shop call's pin and its custody
            real, rotated = woocommerce.pin_current, []

            async def pin_then_rotate(uow, actor, probe):
                pinned = await real(uow, actor, probe)
                if not rotated:
                    rotated.append(True)
                    assert (await put('woo-key', 'late-key', 0)).status_code == 204
                return pinned
            monkeypatch.setattr(woocommerce, 'pin_current', pin_then_rotate)
            before = len(seen)
            refused = await woo.search_products('brownie')
            assert refused.model_result == {'error': 'woocommerce_request_unavailable'} and len(seen) == before
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_a_host_a_conformance_run_passes_in_never_consults_the_deployments_shop_file(api_db, tmp_path):
    """`agentogami test` certifies the capability with its reviewed fixture shop, handed through the sanctioned `_woocommerce` seam: a
    delivered project's own file (whose owner is the operator's identity, not the test's) is not read then, so a not-yet-configured
    project still passes its conformance."""
    from agentogami.testing.woocommerce_lost_response import fixture_host
    root = woo_root(tmp_path, file={**FILE, 'user': 'nobody'})
    fixture = fixture_host(load_client(root, 'dev'))

    async def scenario():
        async with serving(api_db, tmp_path, root, _woocommerce=fixture) as (client, app, host, kernel):
            assert kernel._woocommerce is None, 'the kernel exposes only a host it built from the file'
            assert kernel._spec_routes._woocommerce_configured is True
    on_the_host(root, scenario())
