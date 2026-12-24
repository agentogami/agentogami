"""meets a connector read tied to the visitor, or a verified lookup, is a connector read like any other for verify
before you add. While it has no passing try on its current content the build refuses and names it with its try; the designer
tries it with an example customer (the bound argument the delivered agent's model can never pass), and then it passes."""
import asyncio

import httpx

from test_connector_visitor_reads import _declaration
from test_verify_before_add import _manifest, _states, world  # noqa: F401  (fixture)
from agentogami.adapters.http import recipe
from agentogami.contracts import Principal, PrincipalKind
from agentogami.hosts import build_checks as bc
from agentogami.hosts import trial_receipts as tr


def test_a_visitor_bound_read_and_a_verified_lookup_need_a_try_before_the_build_and_pass_after_it(world):
    products, store, wid, root = world
    declaration = _declaration()
    module = recipe.module_name(declaration)
    (root / 'src' / module).mkdir(parents=True)
    (root / 'src' / module / '__init__.py').write_text(recipe.source_of(declaration), encoding='utf-8')
    items, folded = bc.draft_checks(store, wid, _manifest(modules=[module]), root)
    states = {operation: state for _, _, operation, state in _states(items)}
    assert states['my_bookings'] == 'untried' and states['find_order'] == 'untried', states
    refusal = bc.untried_refusal(items, folded)
    for operation in ('my_bookings', 'find_order'):
        assert f'try_connector_read with connector {module} and operation {operation}' in refusal, refusal

    from agentogami.hosts.brain_trials import BrainTrials
    sent = []

    def answer(request):
        sent.append(str(request.url))
        if '/orders/' in request.url.path:
            return httpx.Response(200, json={'id': 7, 'billing': {'email': 'ana@client.example'}})
        return httpx.Response(200, json={'bookings': [], 'ok': True})
    owner = Principal(client_id='c1', tenant_id='t1', subject_id='u1', kind=PrincipalKind.USER, scopes=frozenset())
    trials = BrainTrials(None, None, owner, root, staged_connectors=lambda: (module,), environment='prod',
                         http_client_factory=lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(answer),
                                                                          trust_env=False),
                         record_receipt=lambda **receipt: tr.append_receipt(store, wid, run_id='run-1', **receipt))
    for operation, example in (('my_bookings', {'customer_id': 4101}),
                               ('find_order', {'order_id': 7, 'email': 'ana@client.example'}),
                               ('get_status', {})):
        tried = asyncio.run(trials.connector_read(module, operation, example))
        assert tried.get('ok') is True and (tried.get('receipt') or {}).get('id'), (operation, tried)
    items, _ = bc.draft_checks(store, wid, _manifest(modules=[module]), root)
    assert {state for *_, state in _states(items)} == {'tried'}, _states(items)
    assert any('customerId=4101' in url for url in sent), sent


def _for(audience, module, *, designed=None):
    """A manifest as the build writes it: `build_audience` is the person's stored choice, a record; `designed` the spec's own."""
    manifest = _manifest(modules=[module])
    if designed is not None:
        manifest = {**manifest, 'spec': {**manifest['spec'], 'audience': designed}}
    return {**manifest, **({'build_audience': {'audience': audience, 'revision': 1, 'actor': None}} if audience else {})}


def test_a_customer_agents_card_warns_of_the_reads_a_website_visitor_cannot_call_and_the_approval_digest_is_unchanged(world):
    """W4 ('s hook): on a customer agent's build card, the connector reads a website visitor cannot call (the declaration's
    staff_only reads, `connector_recipes.visitor_reads`) are named with a warning; display only: not a refusal (no item is
    untried because of it) and the manifest, whose digest the client's approval binds, is not touched. An internal agent's card
    has no warning."""
    import copy
    import json as _json
    from agentogami import connector_recipes
    products, store, wid, root = world
    declaration = _declaration()
    module = recipe.module_name(declaration)
    (root / 'src' / module).mkdir(parents=True)
    (root / 'src' / module / '__init__.py').write_text(recipe.source_of(declaration), encoding='utf-8')
    assert connector_recipes.visitor_reads(declaration)['staff_only'] == ['get_status']
    manifest = _for('customer', module)
    before = copy.deepcopy(manifest)
    view = bc.card_view(store, wid, manifest, root)
    assert manifest == before, 'the card reads the manifest only'
    [warning] = view['checks']['warnings']
    assert warning == {'code': 'visitor_cannot_call', 'connector': 'bookings', 'reads': ['get_status'],
                       'text': 'a website visitor cannot call these; tie the read to the visitor or make it a verified lookup'}
    assert _json.dumps(bc.card_checks(bc.draft_checks(store, wid, manifest, root)[0]))  # the items are as before
    assert [item['state'] for item in view['checks']['items']] == [item['state'] for item in bc.draft_checks(store, wid, manifest, root)[0]]
    for audience in ('internal', None):
        assert 'warnings' not in bc.card_view(store, wid, _for(audience, module), root)['checks'], audience
    # the audience the design holds is the one that is built (as the card's own audience line reads it)
    assert 'warnings' in bc.card_view(store, wid, _for('internal', module, designed='customer'), root)['checks']
    assert 'warnings' not in bc.card_view(store, wid, _for('customer', module, designed='internal'), root)['checks']
    # the approval binds the manifest's digest, which the card view never enters
    from agentogami.hosts.buildspec_destination import _digest
    assert _digest(manifest) == _digest(before)
