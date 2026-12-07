"""P66 (golden e2e G6 run 1): a WooCommerce shop was asked for as ONE generic http key, and that source waited for ever.

The brain saw `woocommerce` only as `{"id": "woocommerce", "status": "disabled"}` in the catalog (disabled = not selected in the
empty draft it was read from, which it took for "switched off for now"), and `record_connection_need` offered the kinds
postgresql, mysql, http and ssh with nothing about a shop. It opened the card `demo_shop_key` (kind http). The platform
tests and uses only the key pair of the deployment's own shop connector (the capability woocommerce, refs from
`deploy/<env>.woocommerce.yaml`), so that card answered `probe_unsupported`, its source stayed pending, Learn stayed open and
Review and Go live stayed blocked. Nothing reached the shop.

The fix: the kinds and the shop connector are named in the tools' descriptions and in the catalog rule; a card for a shop key of
another ref is refused with the two refs to use (or with the plain fact that the deployment has no shop connector); a source
whose test answered `probe_unsupported` is named as one only the client's skip can end; the shop's secret resolves with its key.
"""
import json
import re
from types import SimpleNamespace

import httpx
import pytest

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers  # noqa: F401
from test_api import no_network  # noqa: F401
from test_sealed_credentials import KEY, KEY_REF
from wiring_harness import edit_yaml, key_secrets, settings_for
from agentogami.adapters.secrets import variable_for
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.brain import host_brain_deps
from agentogami.hosts.brain_designer_facts import KernelLearnFacts
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.task_sandbox import configured_task_sandbox
from agentogami.hosts.wiring import open_kernel
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async
from brain import tool_text
from brain.build_destination import BrainBuildDestination
from brain.connection_destination import BrainConnectionDestination, CONNECTOR_KINDS, shop_refusal
from brain.ext.workspace import WorkspaceStore
from brain.phases import PhaseFacts, SourceFact, evaluate, phase_fact

PAIR = ('woo-key', 'woo-secret')
OWNER = SimpleNamespace(tenant_id='t1', subject_id='u1')      # the deploy file's account and user: whose refs the pair is
G6_NEED = {'ref': 'demo_shop_key', 'service': 'Anthropic WooCommerce shop (REST API key)', 'kind': 'http',
           'scope': 'Read-only: orders, order status, payment status and order contents for the customer who owns the order.'}


# --- what the brain is told ----------------------------------------------------------------------------------------------

def test_the_tools_name_the_connector_kinds_and_the_shops_own_connector():
    text = tool_text.P11_DESCRIPTIONS['record_connection_need']
    for word in ('postgresql or mysql', 'http', 'ssh', 'propose_named_query', 'WooCommerce shop is not an http key of your own naming',
                 'propose_agent_ops add_capability woocommerce', 'consumer key and consumer secret'):
        assert word in text, word
    assert 'probe_unsupported' in tool_text.P11_DESCRIPTIONS['test_connection'] and 'Skip' in tool_text.P11_DESCRIPTIONS['test_connection']
    assert 'marked disabled' in tool_text.P11_DESCRIPTIONS['research_what_is_built'] and 'add_capability' in tool_text.P11_DESCRIPTIONS['research_what_is_built']
    from brain.connection_tools import record_connection_need, test_connection
    # the process's own text: p12 (the default since 2026-11-19) reads its short description (TD-1, whose dropped words have homes:
    # test_prompt_p12.py:TOOL_MOVED), a p11 process (the rollback) reads the p11 text above
    # A p13 process (the default since ) reads p13's own text where it has one (tool_text.describe)
    p12 = tool_text.PROMPT in tool_text.P12_SURFACE
    import inspect
    expected = tool_text.P12_DESCRIPTIONS.get('record_connection_need', text) if p12 else text
    if tool_text.PROMPT == 'p13':
        expected = tool_text.P13_DESCRIPTIONS.get('record_connection_need', expected)
    assert inspect.cleandoc(record_connection_need.fn.__doc__) == inspect.cleandoc(expected), 'the description the model reads is this one'
    assert inspect.cleandoc(test_connection.fn.__doc__) == inspect.cleandoc(
        tool_text.P12_DESCRIPTIONS.get('test_connection', tool_text.P11_DESCRIPTIONS['test_connection']) if p12
        else tool_text.P11_DESCRIPTIONS['test_connection'])


# W7a (B1-02): a web API connector's key is tested by the connector's probe read, so the rule is about the key no
# connector names (the shop's pair keeps its own test, which the shop tests below pin).
HTTP_RULE = "An http key no connector names has no test, so its source can only be skipped by the client."


def test_the_tool_text_the_refusal_and_the_playbook_say_the_same_about_http_and_ssh():
    """One rule, three places the brain reads it: an http key no connector names (neither the shop's nor a web API connector's)
    has no test, and an ssh route is tested through its database (not "skip" and not a shop)."""
    skill = re.sub(r'\s+', ' ', (__import__('pathlib').Path(__file__).resolve().parents[2] / 'clients/brain/skills/connections/SKILL.md').read_text())
    for name, text in (('record_connection_need', tool_text.P11_DESCRIPTIONS['record_connection_need']), ('refusal', CONNECTOR_KINDS),
                       ('skill', skill)):
        assert HTTP_RULE in text, name
        assert 'never verified' not in text and 'can only be skipped by the client, never' not in text, name
    assert 'ssh (a bastion for a database, tested through that database)' in tool_text.P11_DESCRIPTIONS['record_connection_need']
    assert 'ssh (a bastion for a database, tested through that database)' in CONNECTOR_KINDS
    assert 'an ssh route is tested through its database, not on its own' in skill
    assert 'shop\'s secret is tested with its key' in skill and 'tested together with its key' in tool_text.P11_DESCRIPTIONS['test_connection']


def test_the_catalog_rule_says_disabled_is_not_switched_off():
    """The G6 brain: "the platform's list of parts shows a ready-made WooCommerce part as switched off"."""
    from brain.kernel_facts import current_build
    rule = current_build()['rule']
    assert 'status disabled only means' in rule and 'not selected in the empty draft' in rule
    assert 'add_capability' in rule and 'woocommerce' in rule and 'check_spec' in rule
    skill = (re.sub(r'\s+', ' ', (__import__('pathlib').Path(__file__).resolve().parents[2] / 'clients/brain/skills/connections/SKILL.md').read_text()))
    assert 'capability woocommerce' in skill and 'exactly the refs a refused record_connection_need names' in skill
    assert 'probe_unsupported' in skill and 'Skip next to it on the "Sources you named" card in Talk' in skill


# --- a card for a shop key of the brain's own naming is refused, with the refs to use ------------------------------------

def _record(tmp_path, args, shop):
    store = WorkspaceStore(tmp_path)
    wid = store.create('t1')
    destination = BrainConnectionDestination(BrainBuildDestination(store, None, tenant_id='t1', workspace_id=wid), shop=shop)
    action = SimpleNamespace(idempotency_key='k-' + args['ref'], prepared=SimpleNamespace(
        tool='record_connection_need', tool_version='1', resource_key=destination.resource(), args=dict(args),
        preconditions=destination.preconditions(), model_dump=lambda mode='json': {'args': dict(args)}))
    outcome = destination.execute(action)
    try:
        written = store.read_file(wid, 'connections.md')
    except Exception:
        written = None
    return outcome, written


def test_the_g6_card_is_refused_naming_the_deployments_pair_and_nothing_is_written(tmp_path):
    outcome, written = _record(tmp_path, G6_NEED, PAIR)
    assert outcome.kind.value == 'no_effect_failure' and written in (None, '')
    refusal = json.loads(outcome.model_result)
    assert refusal['ok'] is False
    for word in ('woo-key', 'woo-secret', 'propose_agent_ops add_capability woocommerce', 'consumer key', 'consumer secret',
                 'postgresql or mysql', 'ssh'):
        assert word in refusal['error'], word
    assert 'demo_shop_key' not in refusal['error'], 'the refusal names the refs to use, not the one asked'


def test_the_deployments_own_pair_is_recorded_as_asked(tmp_path):
    for ref in PAIR:
        outcome, written = _record(tmp_path / ref, {**G6_NEED, 'ref': ref, 'service': 'WooCommerce shop consumer key'}, PAIR)
        assert outcome.kind.value == 'success' and ref in written


def test_a_deployment_with_no_shop_connector_says_so_and_points_at_the_database_route(tmp_path):
    outcome, written = _record(tmp_path, G6_NEED, None)
    refusal = json.loads(outcome.model_result)['error']
    assert outcome.kind.value == 'no_effect_failure' and written in (None, '')
    assert 'no WooCommerce shop connector' in refusal and 'propose_named_query' in refusal and 'cannot be looked up' in refusal
    assert 'woo-key' not in refusal


@pytest.mark.parametrize('service,ref,scope', [
    ('Shop', 'my_woo_commerce_key', 'Read orders'), ('Woo Commerce store key', 'shop_key', 'Read orders'),
    ('Shop key', 'shop_key', 'The WOOCOMMERCE REST API, read-only'), ('woo-commerce', 'k', 'Read orders'),
    ('Shop', 'wc_key', 'Read orders'), ('Shop', 'my_wc-key', 'Read orders'), ('Shop key', 'k', 'Persian store: ووکامرس, read-only'),
    ('کلید ووکامرس فروشگاه', 'k', 'Read orders'), ('REST API key for WooCommerce', 'k', 'Read orders'),
    ('Key for WooCommerce', 'k', 'Read orders')])
def test_a_shop_key_is_recognised_by_its_own_words_in_the_service_the_ref_or_the_scope(tmp_path, service, ref, scope):
    outcome, written = _record(tmp_path, {'ref': ref, 'service': service, 'kind': 'http', 'scope': scope}, PAIR)
    assert outcome.kind.value == 'no_effect_failure' and written in (None, '')


@pytest.mark.parametrize('need', [
    {'ref': 'crm_key', 'service': 'Klaviyo for WooCommerce API key', 'kind': 'http', 'scope': 'Read contacts'},     # a vendor's own key
    {'ref': 'mail_key', 'service': 'Mailchimp for WooCommerce', 'kind': 'http', 'scope': 'Read lists'},
    {'ref': 'swc_key', 'service': 'Newsletter API key', 'kind': 'http', 'scope': 'Read lists'},                     # "swc_" is not a wc_ ref
    {'ref': 'crm_key', 'service': 'CRM API key', 'kind': 'http', 'scope': 'Read contacts'},                      # an http key that is not a shop
    {'ref': 'shop_db', 'service': 'WooCommerce shop database', 'kind': 'mysql', 'scope': 'Read orders',            # the shop's DATABASE is a database
     'destination': {'host': 'db.example.com', 'port': 3306, 'database': 'wordpress', 'schema': 'wordpress', 'driver': 'mysql'}}])
def test_nothing_else_is_refused(tmp_path, need):
    for shop in (PAIR, None):
        outcome, written = _record(tmp_path / str(shop is None), need, shop)
        assert outcome.kind.value == 'success' and need['ref'] in written


# --- P109 (S1 run 2): with the connector in the draft, a generic http card for the shop itself is the same refused card ---------

HOST = 'shop.acme-demo.test'
S1_NEED = {'ref': 'shop_key', 'service': f'Shop at {HOST} (live orders, payments and stock)', 'kind': 'http',
           'scope': 'Read orders, payments and stock for the signed-in customer.'}


def _record_with_draft(tmp_path, args, *, capabilities=('woocommerce',), host=HOST, shop=PAIR, draft=True):
    """`args` recorded by a destination that knows the shop's host, in a workspace whose designer draft selects `capabilities`."""
    from brain import designer_ops as ops
    store = WorkspaceStore(tmp_path)
    wid = store.create('t1')
    if draft:
        path = store._proposal_path(wid, ops.DRAFT_PATH)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(ops.dumps(ops.DraftState(spec={'capabilities': {name: {} for name in capabilities}}, spec_hash='h' * 64)))
    destination = BrainConnectionDestination(BrainBuildDestination(store, None, tenant_id='t1', workspace_id=wid), shop=shop, shop_host=host)
    action = SimpleNamespace(idempotency_key='k-' + args['ref'], prepared=SimpleNamespace(
        tool='record_connection_need', tool_version='1', resource_key=destination.resource(), args=dict(args),
        preconditions=destination.preconditions(), model_dump=lambda mode='json': {'args': dict(args)}))
    outcome = destination.execute(action)
    try:
        written = store.read_file(wid, 'connections.md')
    except Exception:
        written = None
    return outcome, written


def test_the_s1_card_is_refused_with_the_pair_when_the_draft_holds_the_shop_connector(tmp_path):
    outcome, written = _record_with_draft(tmp_path, S1_NEED)
    assert outcome.kind.value == 'no_effect_failure' and written in (None, '')
    refusal = json.loads(outcome.model_result)['error']
    assert refusal == shop_refusal(PAIR) and 'woo-key' in refusal and 'woo-secret' in refusal and 'shop_key' not in refusal


@pytest.mark.parametrize('service,ref,scope', [
    (f'Orders at {HOST}', 'k1', 'Read'), ('Key', 'k2', f'Read the live shop at {HOST.upper()}'),         # the host, in any of the three
    ('Key', f'{HOST}', 'Read'), (f'Shop key https://www.{HOST}/wc/v3', 'k4', 'Read'),
    ('Shop', 'shop_key', 'Live orders'), ('Our online store', 'k6', 'Read stock levels'),              # a shop or store and its data
    ('Shop API key', 'k7', 'payments of customers'), ('Shop inventory key', 'k8', 'Read'),
    ('کلید فروشگاه', 'k9', 'خواندن سفارش ها'), ('Key', 'k10', 'موجودی فروشگاه'),
    ('Key', 'my_shop_key', 'Read orders')])
def test_a_generic_http_card_for_the_shop_is_refused_by_its_host_or_by_calling_itself_the_shops(tmp_path, service, ref, scope):
    outcome, written = _record_with_draft(tmp_path, {'ref': ref, 'service': service, 'kind': 'http', 'scope': scope})
    assert outcome.kind.value == 'no_effect_failure' and written in (None, ''), (service, ref, scope)


def test_a_shop_file_that_says_www_is_named_without_it_too(tmp_path):
    outcome, written = _record_with_draft(tmp_path, {'ref': 'k', 'service': 'Key', 'kind': 'http', 'scope': f'Read {HOST}'},
                                          host='www.' + HOST)
    assert outcome.kind.value == 'no_effect_failure' and written in (None, '')


def test_the_same_card_is_accepted_when_the_draft_does_not_hold_the_shop_connector(tmp_path):
    """The rule is for a draft that has the connector: without it a generic http card is the client's own key."""
    for kwargs in (dict(draft=False), dict(capabilities=()), dict(capabilities=('retrieval',))):
        outcome, written = _record_with_draft(tmp_path / str(sorted(kwargs.items())), S1_NEED, **kwargs)
        assert outcome.kind.value == 'success' and 'shop_key' in written, kwargs


def test_without_the_shops_host_or_the_pair_the_card_is_not_refused_by_this_rule(tmp_path):
    for kwargs in (dict(host=None), dict(shop=None)):
        outcome, written = _record_with_draft(tmp_path / str(sorted(kwargs, key=str)), S1_NEED, **kwargs)
        assert outcome.kind.value == 'success' and 'shop_key' in written, kwargs


@pytest.mark.parametrize('need', [
    {'ref': 'crm_key', 'service': 'CRM API key', 'kind': 'http', 'scope': 'Read contacts'},
    {'ref': 'mail_key', 'service': 'Newsletter API key', 'kind': 'http', 'scope': 'Read lists'},
    {'ref': 'pay_key', 'service': 'Stripe API key', 'kind': 'http', 'scope': 'Read payouts and payments'},     # payments, not the shop's
    {'ref': 'dhl_key', 'service': 'DHL tracking key', 'kind': 'http', 'scope': 'Read parcel orders'},
    {'ref': 'seo_key', 'service': 'Shop analytics key (Plausible)', 'kind': 'http', 'scope': 'Read page views'},  # a shop word, no data
    {'ref': 'maps_key', 'service': 'Store locator maps key', 'kind': 'http', 'scope': 'Geocode addresses'},
    {'ref': 'other_host', 'service': 'Support desk at help.example.org (tickets)', 'kind': 'http', 'scope': 'Read tickets'},
    {'ref': 'shop_db', 'service': f'Shop database at {HOST}', 'kind': 'mysql', 'scope': 'Read orders',            # a database is a database
     'destination': {'host': 'db.example.com', 'port': 3306, 'database': 'wordpress', 'schema': 'wordpress', 'driver': 'mysql'}}])
def test_a_key_that_is_not_the_shops_is_still_accepted_beside_the_connector(tmp_path, need):
    outcome, written = _record_with_draft(tmp_path, need)
    assert outcome.kind.value == 'success' and need['ref'] in written


@pytest.mark.parametrize('need', [
    {'ref': 'stripe_key', 'service': "Stripe key for the store's payments", 'kind': 'http', 'scope': 'Read the store payments'},
    {'ref': 'zp_key', 'service': 'Zarinpal API key', 'kind': 'http', 'scope': 'Verify payments of the shop orders'},
    {'ref': 'dhl_key', 'service': 'DHL API key for the shop', 'kind': 'http', 'scope': 'Track the store orders'},
    {'ref': 'crm_key', 'service': 'HubSpot secret', 'kind': 'http', 'scope': 'Contacts who ordered from the shop'}])
def test_round14_11_another_vendors_key_for_the_shops_data_is_not_refused_as_the_shops_own(tmp_path, need):
    """Round-14 review (11): "Stripe key for the store's payments" names a store and its payments and was refused with the
    WooCommerce message. A service that opens with another company's name is that company's key."""
    outcome, written = _record_with_draft(tmp_path, need)
    assert outcome.kind.value == 'success' and need['ref'] in written, outcome.model_result


@pytest.mark.parametrize('service,ref,scope', [
    (f'Stripe key for {HOST}', 'k1', 'Read'),                                    # it names the shop's own address: the shop's
    ('Key', 'k2', f'Stripe payments of {HOST}'),
    ('Acme key', 'k3', 'Read store orders'),                               # the vendor is the shop's own name (in its address)
    ('Acme store orders key', 'k4', 'Read'), ('Shop API key', 'k5', 'Read store orders'),
    ('REST key', 'k6', 'Read the shop orders'), ('Our store key', 'k7', 'Read orders')])
def test_round14_11_the_vendor_exclusion_does_not_let_the_shops_own_key_through(tmp_path, service, ref, scope):
    outcome, written = _record_with_draft(tmp_path, {'ref': ref, 'service': service, 'kind': 'http', 'scope': scope})
    assert outcome.kind.value == 'no_effect_failure' and written in (None, ''), (service, ref, scope)


def test_the_deployments_own_pair_is_recorded_even_when_its_words_name_the_shop(tmp_path):
    for ref in PAIR:
        outcome, written = _record_with_draft(tmp_path / ref, {**S1_NEED, 'ref': ref})
        assert outcome.kind.value == 'success' and ref in written


def test_the_shops_host_comes_from_its_file_for_the_person_the_file_names(tmp_path):
    from agentogami.hosts.woocommerce_wiring import shop_host
    (tmp_path / 'deploy').mkdir()
    (tmp_path / 'deploy' / 'dev.woocommerce.yaml').write_text(
        'shop: https://shop.example.com/store\naccount: t1\nuser: u1\nkey: woo-key\nsecret: woo-secret\n')
    client = SimpleNamespace(root=tmp_path, env='dev')
    assert shop_host(client, OWNER) == 'shop.example.com'
    for other in (SimpleNamespace(tenant_id='t1', subject_id='u2'), SimpleNamespace(), None):
        assert shop_host(client, other) is None
    assert shop_host(None, OWNER) is None and shop_host(SimpleNamespace(root=None, env='dev'), OWNER) is None


def test_the_refusal_names_every_kind_and_both_refs_in_one_place():
    assert shop_refusal(PAIR).endswith(CONNECTOR_KINDS) and shop_refusal(None).endswith(CONNECTOR_KINDS)
    assert 'woo-key (the shop\'s consumer key) and woo-secret (its consumer secret)' in shop_refusal(PAIR)


# --- the sources: one only the client's skip can end is named as that; the shop's secret resolves with its key -----------

def test_a_pending_source_with_no_test_to_wait_for_is_named_and_only_the_clients_skip_ends_it():
    untested = SourceFact('demo_shop_key', 'connection', 'pending')
    unprobeable = SourceFact('demo_shop_key', 'connection', 'pending', untestable=True)
    ordinary = evaluate(PhaseFacts(purpose='p', sources=(untested,))).state('learn')
    named = evaluate(PhaseFacts(purpose='p', sources=(unprobeable,))).state('learn')
    assert ordinary.reasons == ('Add or skip the source: demo_shop_key',)
    assert named.reasons == ('Skip the source, it cannot be tested here: demo_shop_key',) and named.status == 'open'
    waived = evaluate(PhaseFacts(purpose='p', sources=(SourceFact('demo_shop_key', 'connection', 'waived', untestable=True),)))
    assert waived.state('learn').passed, 'the client\'s skip ends it'
    fact = phase_fact(named.reasons[0])
    assert fact == 'source the platform cannot test, so it waits for the client to skip it: demo_shop_key'
    assert not re.match(r'(?i)^(skip|add|tell|ask)', fact)


def _facts_for(tmp_path, monkeypatch, rows, *, shop=True, extra_needs=None):
    """KernelLearnFacts._connections over stored credential rows; the transcript and the credential service are the only stubs."""
    needs = {'demo_shop_key': G6_NEED, 'woo-key': {'ref': 'woo-key', 'service': 'WooCommerce key', 'kind': 'http', 'scope': 'r'},
             'woo-secret': {'ref': 'woo-secret', 'service': 'WooCommerce secret', 'kind': 'http', 'scope': 'r'}, **(extra_needs or {})}
    asked = []

    async def current_tests(actor, refs):
        asked.append(set(refs))
        return [{'ref': ref, 'kind': 'http', 'destination': None, 'revision': 0, 'verified_read_only_at': None,
                 'current_success': False, 'last_test': None, **rows[ref]} for ref in sorted(set(refs)) if ref in rows]
    if shop:
        (tmp_path / 'deploy').mkdir(exist_ok=True)
        (tmp_path / 'deploy' / 'dev.woocommerce.yaml').write_text(
            'shop: https://shop.example.com\naccount: t1\nuser: u1\nkey: woo-key\nsecret: woo-secret\n')
    kernel = SimpleNamespace(_brain_services=SimpleNamespace(credentials=SimpleNamespace(current_tests=current_tests)),
                             host=SimpleNamespace(units=None), client=SimpleNamespace(root=tmp_path, env='dev'))
    import agentogami.hosts.workspace_transcripts as transcripts
    import agentogami.kernel.runtime.workspace_reads as reads

    async def transcript(*args, **kwargs):
        return None, None, []

    async def requests(*args, **kwargs):
        return {}
    monkeypatch.setattr(reads, 'read_workspace_transcript', transcript)
    monkeypatch.setattr(transcripts, '_credential_requests', requests)
    monkeypatch.setattr(transcripts, '_wire_transcript', lambda rows_, requests_: [
        {'parts': [{'kind': 'credential_request', 'need': needs[ref]} for ref in rows['_asked']]}])
    facts = KernelLearnFacts(kernel, None, None)
    return facts, asked


def test_a_stored_key_whose_test_answered_probe_unsupported_is_pending_and_untestable(tmp_path, monkeypatch):
    rows = {'_asked': ['demo_shop_key'], 'demo_shop_key': {'last_test': 'probe_unsupported'}}
    facts, _ = _facts_for(tmp_path, monkeypatch, rows)
    [source] = run_async(facts._connections(OWNER, 'ws'))
    assert (source.key, source.state, source.untestable) == ('demo_shop_key', 'pending', True)
    # before any test, and for a key that has not been stored, there is nothing to call untestable
    for held in ({'last_test': None}, {'last_test': 'http_probe_failed'}):
        facts, _ = _facts_for(tmp_path, monkeypatch, {'_asked': ['demo_shop_key'], 'demo_shop_key': held})
        [source] = run_async(facts._connections(OWNER, 'ws'))
        assert (source.state, source.untestable) == ('pending', False)
    facts, _ = _facts_for(tmp_path, monkeypatch, {'_asked': ['demo_shop_key']})
    [source] = run_async(facts._connections(OWNER, 'ws'))
    assert (source.state, source.untestable) == ('pending', False)


def test_a_failed_test_is_worded_as_failed_and_only_probe_unsupported_is_called_untestable():
    """Round 13 (after the golden shop G6 run 2): a mistyped shop key whose test failed was told "cannot be tested here", which
    reads as the platform's limit. A test that ENDED BADLY has its own words (check the key on its card and test again, or skip
    the source); "cannot be tested here" stays for `probe_unsupported`, where no new test can ever pass. The word is the stored
    test's own answer (`last_test`), so it holds whether or not the same source is also offered the skip (`untestable`)."""
    failed_text = 'The test of woo-key failed: check the key on its card and test again, or skip the source.'
    for answer in ('credential_changed', 'http_probe_failed', 'http_probe_timeout', 'probe_superseded'):
        for offered_skip in (False, True):
            fact = SourceFact('woo-key', 'connection', 'pending', untestable=offered_skip, last_test=answer)
            learn = evaluate(PhaseFacts(purpose='p', sources=(fact,))).state('learn')
            assert learn.reasons == (failed_text,) and learn.status == 'open', (answer, offered_skip)
    assert phase_fact(failed_text) == 'source whose test failed, so it waits for a new test or for the client to skip it: woo-key'
    assert not re.match(r'(?i)^(skip|add|tell|ask|check|test)', phase_fact(failed_text))
    # the untestable wording stays for probe_unsupported, and an untested or running source is still "add or skip"
    unsupported = SourceFact('crm_key', 'connection', 'pending', untestable=True, last_test='probe_unsupported')
    assert evaluate(PhaseFacts(purpose='p', sources=(unsupported,))).state('learn').reasons == (
        'Skip the source, it cannot be tested here: crm_key',)
    for answer in (None, 'testing', 'ok'):
        fact = SourceFact('woo-key', 'connection', 'pending', last_test=answer)
        assert evaluate(PhaseFacts(purpose='p', sources=(fact,))).state('learn').reasons == ('Add or skip the source: woo-key',)
    # a source the client skipped, or that passed, is not worded at all
    for state in ('waived', 'resolved'):
        fact = SourceFact('woo-key', 'connection', state, last_test='http_probe_failed')
        assert evaluate(PhaseFacts(purpose='p', sources=(fact,))).state('learn').passed


def test_the_stored_tests_own_answer_reaches_the_source_fact_for_a_key_and_for_the_shops_secret(tmp_path, monkeypatch):
    """The reason code `KernelLearnFacts` passes on is the stored test's `last_test`: the key's own, and, for the shop's secret
    (one probe tests the pair, recorded on the key), the key's. Nothing for a source that passed or was never stored."""
    both = ['woo-key', 'woo-secret']
    facts, _ = _facts_for(tmp_path, monkeypatch, {'_asked': both, 'woo-key': {'last_test': 'credential_changed'}, 'woo-secret': {}})
    assert [(s.key, s.state, s.last_test) for s in run_async(facts._connections(OWNER, 'ws'))] == [
        ('woo-key', 'pending', 'credential_changed'), ('woo-secret', 'pending', 'credential_changed')]
    facts, _ = _facts_for(tmp_path, monkeypatch, {'_asked': both, 'woo-key': {'last_test': 'http_probe_failed'}})
    assert [(s.key, s.last_test) for s in run_async(facts._connections(OWNER, 'ws'))] == [
        ('woo-key', 'http_probe_failed'), ('woo-secret', None)]      # the secret was never stored: nothing to test
    facts, _ = _facts_for(tmp_path, monkeypatch, {'_asked': both, 'woo-key': {'current_success': True, 'last_test': 'ok'}, 'woo-secret': {}})
    assert [(s.key, s.state, s.last_test) for s in run_async(facts._connections(OWNER, 'ws'))] == [
        ('woo-key', 'resolved', None), ('woo-secret', 'resolved', None)]
    facts, _ = _facts_for(tmp_path, monkeypatch, {'_asked': ['demo_shop_key'], 'demo_shop_key': {'last_test': 'http_probe_failed'}})
    [source] = run_async(facts._connections(OWNER, 'ws'))
    assert (source.untestable, source.last_test) == (False, 'http_probe_failed')
    facts, _ = _facts_for(tmp_path, monkeypatch, {'_asked': ['demo_shop_key'], 'demo_shop_key': {'last_test': 'probe_unsupported'}})
    [source] = run_async(facts._connections(OWNER, 'ws'))
    assert (source.untestable, source.last_test) == (True, 'probe_unsupported')
    # and through the phase machine: the mistyped key says failed, the key the platform cannot test says cannot be tested
    reasons = evaluate(PhaseFacts(purpose='p', sources=tuple(run_async(_facts_for(tmp_path, monkeypatch, {
        '_asked': ['woo-key', 'demo_shop_key'], 'woo-key': {'last_test': 'http_probe_failed'},
        'demo_shop_key': {'last_test': 'probe_unsupported'}})[0]._connections(OWNER, 'ws'))))).state('learn').reasons
    assert reasons == ('Skip the source, it cannot be tested here: demo_shop_key',
                       'The test of woo-key failed: check the key on its card and test again, or skip the source.')


def test_the_shops_secret_resolves_with_its_key_because_one_probe_tests_both(tmp_path, monkeypatch):
    both = ['woo-key', 'woo-secret']
    rows = {'_asked': both, 'woo-key': {'current_success': True, 'last_test': 'ok'}, 'woo-secret': {}}
    facts, _ = _facts_for(tmp_path, monkeypatch, rows)
    assert [(s.key, s.state) for s in run_async(facts._connections(OWNER, 'ws'))] == [('woo-key', 'resolved'), ('woo-secret', 'resolved')]
    # the key is not tested yet: neither is resolved, and the secret is never called untestable (it waits for its key, not a skip)
    rows = {'_asked': both, 'woo-key': {'last_test': None}, 'woo-secret': {'last_test': 'probe_unsupported'}}
    facts, _ = _facts_for(tmp_path, monkeypatch, rows)
    assert [(s.key, s.state, s.untestable) for s in run_async(facts._connections(OWNER, 'ws'))] == [
        ('woo-key', 'pending', False), ('woo-secret', 'pending', False)]
    # the secret was never stored: it stays pending even though the key passed
    rows = {'_asked': both, 'woo-key': {'current_success': True, 'last_test': 'ok'}}
    facts, _ = _facts_for(tmp_path, monkeypatch, rows)
    assert [(s.key, s.state) for s in run_async(facts._connections(OWNER, 'ws'))] == [('woo-key', 'resolved'), ('woo-secret', 'pending')]
    # only the secret was asked for: the key's result is read too
    rows = {'_asked': ['woo-secret'], 'woo-key': {'current_success': True, 'last_test': 'ok'}, 'woo-secret': {}}
    facts, asked = _facts_for(tmp_path, monkeypatch, rows)
    assert [(s.key, s.state) for s in run_async(facts._connections(OWNER, 'ws'))] == [('woo-secret', 'resolved')]
    assert asked == [{'woo-key', 'woo-secret'}]


@pytest.mark.parametrize('answer', ['credential_changed', 'http_probe_failed', 'http_probe_timeout', 'probe_superseded', 'probe_unsupported'])
def test_a_failed_or_refused_shop_test_is_offered_the_clients_skip_for_both_refs(tmp_path, monkeypatch, answer):
    """P82 (golden shop G6 run 2): a pair test that answered credential_changed left Learn open for good, because only an untestable
    key was offered the skip. The shop's pair has ONE test, recorded on the key: whatever ended it badly offers the skip to the key
    and to the stored secret (a secret that was never stored has nothing to skip, it is still to be added)."""
    both = ['woo-key', 'woo-secret']
    rows = {'_asked': both, 'woo-key': {'last_test': answer}, 'woo-secret': {}}
    facts, _ = _facts_for(tmp_path, monkeypatch, rows)
    assert [(s.key, s.state, s.untestable) for s in run_async(facts._connections(OWNER, 'ws'))] == [
        ('woo-key', 'pending', True), ('woo-secret', 'pending', True)]
    facts, _ = _facts_for(tmp_path, monkeypatch, {'_asked': both, 'woo-key': {'last_test': answer}})
    assert [(s.key, s.state, s.untestable) for s in run_async(facts._connections(OWNER, 'ws'))] == [
        ('woo-key', 'pending', True), ('woo-secret', 'pending', False)]
    # only the secret was asked for: the key's answer is read too
    facts, _ = _facts_for(tmp_path, monkeypatch, {'_asked': ['woo-secret'], 'woo-key': {'last_test': answer}, 'woo-secret': {}})
    assert [(s.key, s.state, s.untestable) for s in run_async(facts._connections(OWNER, 'ws'))] == [('woo-secret', 'pending', True)]


@pytest.mark.parametrize('held', [None, 'testing', 'ok'])
def test_a_shop_test_that_is_not_over_or_has_not_failed_offers_no_skip(tmp_path, monkeypatch, held):
    """Not tested yet, still testing, or an earlier pass that is no longer current (the pair changed since): the client is
    asked to add or test it, not to skip it."""
    rows = {'_asked': ['woo-key', 'woo-secret'], 'woo-key': {'last_test': held, 'current_success': False}, 'woo-secret': {}}
    facts, _ = _facts_for(tmp_path, monkeypatch, rows)
    assert [(s.key, s.state, s.untestable) for s in run_async(facts._connections(OWNER, 'ws'))] == [
        ('woo-key', 'pending', False), ('woo-secret', 'pending', False)]


def test_a_passed_shop_test_is_never_offered_a_skip_and_another_key_keeps_its_own_rule(tmp_path, monkeypatch):
    rows = {'_asked': ['woo-key', 'woo-secret', 'demo_shop_key'], 'woo-key': {'current_success': True, 'last_test': 'ok'},
            'woo-secret': {}, 'demo_shop_key': {'last_test': 'http_probe_failed'}}
    facts, _ = _facts_for(tmp_path, monkeypatch, rows)
    assert [(s.key, s.state, s.untestable) for s in run_async(facts._connections(OWNER, 'ws'))] == [
        ('demo_shop_key', 'pending', False), ('woo-key', 'resolved', False), ('woo-secret', 'resolved', False)]


def test_the_pair_is_offered_only_to_the_person_the_shop_file_names(tmp_path):
    """The refs are the sealed credentials of the file's account and user; for anyone else the same names are refs of their own
    that no probe reads."""
    from agentogami.hosts.woocommerce_wiring import shop_credential_refs
    (tmp_path / 'deploy').mkdir()
    (tmp_path / 'deploy' / 'dev.woocommerce.yaml').write_text(
        'shop: https://shop.example.com\naccount: t1\nuser: u1\nkey: woo-key\nsecret: woo-secret\n')
    client = SimpleNamespace(root=tmp_path, env='dev')
    assert shop_credential_refs(client, OWNER) == PAIR
    for other in (SimpleNamespace(tenant_id='t1', subject_id='u2'), SimpleNamespace(tenant_id='t2', subject_id='u1'), SimpleNamespace(), None):
        assert shop_credential_refs(client, other) is None
    assert shop_credential_refs(None, OWNER) is None and shop_credential_refs(SimpleNamespace(root=None, env='dev'), OWNER) is None


def test_another_person_is_told_there_is_no_connector_for_their_account_and_resolves_nothing_by_company(tmp_path, monkeypatch):
    rows = {'_asked': ['woo-key', 'woo-secret'], 'woo-key': {'current_success': True, 'last_test': 'ok'}, 'woo-secret': {}}
    facts, _ = _facts_for(tmp_path, monkeypatch, rows)
    other = SimpleNamespace(tenant_id='t1', subject_id='u2')
    assert [(s.key, s.state) for s in run_async(facts._connections(other, 'ws'))] == [('woo-key', 'resolved'), ('woo-secret', 'pending')]
    assert 'for this account' in shop_refusal(None)


def test_an_ssh_key_is_never_called_untestable(tmp_path, monkeypatch):
    """It is tested through the database that uses it, so a skip is not what it waits for."""
    needs_ssh = {'ref': 'bastion', 'service': 'Bastion', 'kind': 'ssh', 'scope': 'tunnel'}
    facts, _ = _facts_for(tmp_path, monkeypatch, {'_asked': ['bastion'], 'bastion': {'kind': 'ssh', 'last_test': 'probe_unsupported'}},
                          extra_needs={'bastion': needs_ssh})
    [source] = run_async(facts._connections(OWNER, 'ws'))
    assert (source.key, source.state, source.untestable) == ('bastion', 'pending', False)


def test_without_a_shop_connector_no_ref_resolves_by_company(tmp_path, monkeypatch):
    rows = {'_asked': ['woo-key', 'woo-secret'], 'woo-key': {'current_success': True, 'last_test': 'ok'}, 'woo-secret': {'last_test': 'probe_unsupported'}}
    facts, _ = _facts_for(tmp_path, monkeypatch, rows, shop=False)
    assert [(s.key, s.state, s.untestable) for s in run_async(facts._connections(OWNER, 'ws'))] == [
        ('woo-key', 'resolved', False), ('woo-secret', 'pending', True)]


# --- the real stack: the card, its test, the review card and the client's skip ----------------------------------------------

def _tool_results(model, name):
    messages = json.loads(model.requests[-1].body)['messages']
    ids = {call['id'] for message in messages for call in message.get('content', [])
           if isinstance(call, dict) and call.get('type') == 'tool_use' and call.get('name') == name}
    return [block['content'] if isinstance(block['content'], str) else block['content'][0]['text']
            for message in messages for block in message.get('content', [])
            if isinstance(block, dict) and block.get('type') == 'tool_result' and block['tool_use_id'] in ids]


@pytest.mark.postgres
def test_g6_in_the_real_stack_the_shop_key_is_refused_and_an_unprobeable_key_is_skipped_by_the_client(brain_api_db, brain_client, tmp_path):
    from tests.hosts.test_brain_connection_services import on_the_host
    reasons = {}

    def configure(raw):
        raw['credentials'] = {'active_key_id': 'v1', 'keys': {'v1': {'secret': KEY_REF.secret}}}
        raw['identity']['tokens'][0].update(client_staff=True, scopes=[
            'tools.read', 'tools.execute', 'tasks.read', 'tasks.write',
            'workspace.notes', 'workspace.propose', 'workspace.build', 'credentials.write'])
    edit_yaml(brain_client / 'deploy/dev.yaml', configure)
    (brain_client / 'deploy' / 'dev.woocommerce.yaml').write_text(
        'shop: https://shop.example.com\naccount: t1\nuser: u1\nkey: woo-key\nsecret: woo-secret\n')
    crm = {'ref': 'crm_key', 'service': 'CRM API key', 'kind': 'http', 'scope': 'Read contacts'}
    model = CensusTransport('anthropic', [
        ToolCall('record_connection_need', G6_NEED), Text('refused'),
        ToolCall('record_connection_need', {**G6_NEED, 'ref': 'woo-key', 'service': 'WooCommerce shop consumer key'}), Text('opened'),
        ToolCall('record_connection_need', crm), Text('crm card'),
        ToolCall('test_connection', {'ref': 'crm_key'}), Text('tested'),
        ToolCall('test_connection', {'ref': 'woo-secret'}), Text('secret tested'),
        ToolCall('test_connection', {'ref': 'bastion'}), Text('ssh tested'),
        ToolCall('record_connection_need', {**S1_NEED, 'service': 'Shop at shop.example.com (live orders, payments and stock)'}),
        Text('s1 card refused')])
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'workspaces')
    secrets = key_secrets(**{**_secrets_values(), variable_for(KEY_REF): KEY})

    async def scenario():
        deps = await host_brain_deps(settings, client, secrets, products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=secrets) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps, _task_sandbox=configured_task_sandbox()) as kernel:
                authority = await authenticator_for(kernel)
                shop_down = lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(500)))
                app = create_app(kernel, authority, products=products, _credential_http_client_factory=shop_down)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://p66.test') as api:
                    created = await api.post('/api/workspaces', headers=_headers(), json={})
                    wid = created.json()['workspace_id']
                    assert (await api.put(f'/api/workspaces/{wid}/sessions/brain:{wid}/mode', headers=_headers(),
                                          json={'selected_mode': 'work'})).status_code == 200

                    async def turn(key):
                        response = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                                                  json={'input': 'Connect our WooCommerce shop', 'request_key': key})
                        assert response.status_code == 202, response.text
                        [lease] = await kernel.runtime.claim('p66', 1)
                        await kernel.runtime.execute(lease)

                    async def review():
                        response = await api.get(f'/api/workspaces/{wid}/designer/review', headers=_headers())
                        assert response.status_code == 200, response.text
                        return response.json()
                    connections = products.store()._find(wid) / 'connections.md'
                    await turn('g6')                                                       # the G6 card: refused
                    refusal = json.loads(_tool_results(model, 'record_connection_need')[-1])
                    assert refusal['ok'] is False and 'woo-key' in refusal['error'] and 'woo-secret' in refusal['error']
                    assert not connections.exists() or 'demo_shop_key' not in connections.read_text()
                    assert (await review())['sources'] == []
                    await turn('pair')                                                     # the deployment's own ref: a card
                    assert 'credential_required' in _tool_results(model, 'record_connection_need')[-1]
                    assert 'woo-key' in connections.read_text()
                    assert [item['key'] for item in (await review())['sources']] == ['woo-key']
                    await turn('crm')                                                      # an ordinary http key: a card too
                    assert 'crm_key' in connections.read_text()
                    assert (await api.put('/api/credentials/crm_key', headers=_headers(),
                                          json={'value': 'synthetic-crm-key-p66', 'kind': 'http', 'expected_revision': None})).status_code == 204
                    await turn('test')
                    tested = json.loads(_tool_results(model, 'test_connection')[-1])
                    assert tested['error'] == 'probe_unsupported' and 'press Skip' in tested['hint'] and '"Sources you named" card in Talk' in tested['hint']
                    # the shop's secret is tested WITH its key (one probe reads both), never told to skip, and an ssh key is told
                    # it is tested through its database, with no shop in the words
                    for ref, value, kind in (('woo-key', 'ck_synthetic_p66', 'http'), ('woo-secret', 'cs_synthetic_p66', 'http'),
                                             ('bastion', 'synthetic-ssh-key-p66', 'ssh')):
                        assert (await api.put(f'/api/credentials/{ref}', headers=_headers(),
                                              json={'value': value, 'kind': kind, 'expected_revision': None})).status_code == 204
                    await turn('secret')
                    secret = json.loads(_tool_results(model, 'test_connection')[-1])
                    assert secret['error'] == 'http_probe_failed' and 'tested together with its key woo-key' in secret['note']
                    assert 'hint' not in secret, 'the shop secret is never told to skip'
                    stored = {row['ref']: row for row in (await api.get('/api/credentials', headers=_headers())).json()['credentials']}
                    assert stored['woo-key']['last_test'] == 'http_probe_failed', 'the key is what was tested'
                    await turn('ssh')
                    ssh = json.loads(_tool_results(model, 'test_connection')[-1])
                    assert ssh['error'] == 'probe_unsupported' and 'through the database' in ssh['hint']
                    assert 'WooCommerce' not in ssh['hint'] and 'Skip' not in ssh['hint']
                    # P109: once the draft holds the shop connector, the S1 card (no WooCommerce word, the shop's own address and
                    # its data) is refused through the host's own wiring, with the pair to use, and no source is added
                    from brain import designer_ops as ops
                    draft = products.store()._proposal_path(wid, ops.DRAFT_PATH)
                    draft.parent.mkdir(parents=True, exist_ok=True)
                    # With a module whose keys this host cannot read (a deployment's own), no card is proven unused, so the
                    # cards keep holding Learn and their own words are what is checked here
                    draft.write_text(ops.dumps(ops.DraftState(spec={'capabilities': {'woocommerce': {}},
                                                                    'tools': {'modules': ['company_crm_tools']}}, spec_hash='h' * 64)))
                    await turn('s1')
                    refused = json.loads(_tool_results(model, 'record_connection_need')[-1])
                    assert refused['ok'] is False and 'woo-key' in refused['error'] and 'woo-secret' in refused['error']
                    assert 'shop_key' not in connections.read_text()
                    card = await review()
                    reasons.update({item['key']: item['state'] for item in card['sources']})
                    learn = next(item for item in card['phases'] if item['phase'] == 'learn')
                    assert 'Skip the source, it cannot be tested here: crm_key' in learn['reasons']
                    assert ('The test of woo-key failed: check the key on its card and test again, or skip the source.'
                            in learn['reasons']), 'P82 / round 13: the shop key whose test failed is told so, and is not called untestable'
                    assert 'Skip the source, it cannot be tested here: woo-key' not in learn['reasons']
                    assert 'Skip the source, it cannot be tested here: crm_key' in card['blockers']
                    # the client skips both: Learn is no longer what blocks
                    for key in ('crm_key', 'woo-key'):
                        waived = await api.post(f'/api/workspaces/{wid}/designer/sources/waive', headers=_headers(),
                                                json={'key': key, 'request_id': 'w-' + key})
                        assert waived.status_code == 200, waived.text
                    done = waived.json()
                    assert {item['key']: item['state'] for item in done['sources']} == {'crm_key': 'waived', 'woo-key': 'waived'}
                    assert 'the source' not in json.dumps(done['phases']) + json.dumps(done['blockers']), 'nothing waits for a source'
    on_the_host(brain_client, scenario())
    assert reasons == {'crm_key': 'pending', 'woo-key': 'pending'}


def _secrets_values():
    from clients.brain.test_asgi_brain import _secret_values
    return _secret_values()
