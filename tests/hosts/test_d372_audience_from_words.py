"""The brain sets who the agent serves from the client's own words; the ONE build card shows it and the
client's approval of that card is the confirmation.

The owner: "I'm okay with your proposal, but I don't want to put too much pressure on clients ... getting so much confirmation ...
This is our agent's mistake that misread the clients, but we don't want to penalize the client." Round 11's P71 made the brain only
STATE the audience, because (3) said a draft never sets it and an internal audience reads the whole workspace. amends that and keeps 's server-side recheck:

* `set_audience` is a typed operation. `internal` needs evidence that is the client's own words (kind client_words, which the
  destination checks against what the client wrote and the recorded needs); a page or a test as evidence is refused. `customer`
  is the default and may stand on any evidence.
* The build compiles the draft with that audience while nobody chose one (the stored record is the untouched default); a choice the
  person made always stands. The draft's evidence log is read again at the build, whoever wrote the draft.
* The card shows the audience with the client's words (`from_words`), no longer as an untouched default, with no extra question and
  no extra card. Approving it records the audience as the client's own choice. An internal audience is built only on that approval:
  with no card (a session grant) the build is refused, as requires.

The model is not run (no live calls): the designer is scripted.
"""
import json
from types import SimpleNamespace

import httpx
import pytest
import yaml

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secrets, _who  # noqa: F401  (fixtures)
from test_api import no_network  # noqa: F401  (fixture)
from wiring_harness import settings_for

from agentogami.contracts import AgentSpec
from agentogami.hosts import brain_designer_ops as engine
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.brain import host_brain_deps
from agentogami.hosts.buildspec_destination import _KernelBuildDestination, _same_build, build_card
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.task_sandbox import configured_task_sandbox
from agentogami.hosts.wiring import open_kernel
from agentogami.kernel.compose.load import spec_hash
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from brain import designer_ops as ops
from brain.designer_destination import BrainDesignerDestination
from brain.ext.workspace import WorkspaceError
from tests.hosts.test_brain_designer_ops import EMBED, WORDS, Rig, base, batch, said
from tests.hosts.test_brain_designer_tools_native import with_designer_tool
from tests.hosts.test_quality_named_risk import owned, principal  # noqa: F401  (fixtures)

STAFF = 'Only my staff will use it'
CUSTOMERS = 'Our customers will chat with it on our website'
PURPOSE = 'You are the cafe agent.'


def audience_op(audience, words, kind='client_words'):
    return {'op': 'set_audience', 'audience': audience, 'evidence': {'kind': kind, 'text': words}}


# the operation ---------------------------------------------------------------------------------------------------------------
def test_an_internal_audience_stands_only_on_the_clients_own_words_and_a_customer_one_on_any_evidence():
    for kind in ('page', 'test'):
        with pytest.raises(Exception, match='client_words'):
            batch(audience_op('internal', 'https://cafe.example/staff', kind))
    assert batch(audience_op('internal', STAFF)).ops[0].audience == 'internal'
    assert batch(audience_op('customer', 'the menu page', 'page')).ops[0].audience == 'customer'
    for bad in ({**audience_op('internal', STAFF), 'audience': 'everyone'}, {**audience_op('internal', STAFF), 'approved': True}):
        with pytest.raises(Exception):
            batch(bad)


def test_the_engine_sets_the_audience_on_the_draft_and_logs_the_words_behind_it():
    applied = engine.apply_ops(base(), batch(audience_op('internal', STAFF)), defaults=EMBED)
    assert applied.spec.audience == 'internal'
    assert [(e.setting, e.value, e.kind, e.evidence, e.tile) for e in applied.entries] == [
        ('audience', 'internal', 'client_words', STAFF, 'purpose')]
    back = engine.apply_ops(applied.spec, batch(audience_op('customer', CUSTOMERS)), defaults=EMBED).spec
    assert back.audience == 'customer' and 'audience' not in back.model_dump(mode='json')
    # it is not behaviour: no case tests it, so it is never reported as an untested setting
    state = engine.new_draft('ws_000000000000', model='m:main', max_output_tokens=100).model_copy(update={'evidence': applied.entries})
    assert ops.coverage_inputs(state)[0] == {}


def test_the_destination_refuses_an_internal_audience_on_words_the_client_never_wrote(owned):
    rig = Rig(owned)
    rig.record(f'- [S1] {WORDS}\n')
    _, refused = rig.run('invented', audience_op('internal', 'Only my staff will ever see it'), user_texts=(WORDS,))
    assert refused['ok'] is False and refused['refusals'][0]['rule'] == 'evidence' and refused['failed_cycles'] == 1
    assert rig.destination.read() is None or 'audience' not in rig.destination.read().spec, 'nothing was set'
    # the words they wrote in this conversation (a whole sentence of theirs) are enough, and the draft then says it
    _, landed = rig.run('words', audience_op('internal', STAFF), user_texts=(f'{WORDS}. {STAFF}.',))
    assert landed['ok'] is True and rig.destination.read().spec['audience'] == 'internal'


def test_round14_5_the_recorded_needs_are_not_the_clients_words_for_an_internal_audience(owned):
    """The needs file is what the brain wrote down; an internal audience reads the whole workspace, so the brain's own
    note that "staff" will use it is no proof. Only what the client wrote themselves is."""
    rig = Rig(owned)
    rig.record(f'- [S1] {WORDS}\n- [S2] {STAFF}\n')
    _, refused = rig.run('needs-only', audience_op('internal', STAFF), user_texts=(WORDS,))
    assert refused['ok'] is False and [item['rule'] for item in refused['refusals']] == ['evidence']
    assert rig.destination.read() is None or 'audience' not in rig.destination.read().spec
    # a customer audience is the default and still stands on the recorded needs or any evidence
    _, customer = rig.run('customers', audience_op('customer', CUSTOMERS, 'page'))
    assert customer['ok'] is True


WHOLE = 'Not only my staff but customers too will chat with it'


@pytest.mark.parametrize('quote', ['staff', 'my staff', 'Not only my staff', 'only my staff but customers', 'my staff but customers'])
def test_d784_any_verbatim_words_of_the_clients_own_message_are_their_words_for_an_internal_audience(quote):
    """Round-14 review (5) refused these as "a word or two out of a longer sentence". (owner, 2026-11-27: no refusal for
    form) keeps only that the words are the client's own: the build card shows the audience with these words, and the client's
    approval of it confirms it. What the client did not write themselves is still refused (the tests above and below)."""
    assert ops.said_by_client_themselves(quote, f'{WORDS}. {WHOLE}.')
    assert BrainDesignerDestination._evidence_findings(batch(audience_op('internal', quote)), WHOLE, (f'{WORDS}. {WHOLE}.',)) == []


@pytest.mark.parametrize('quote,messages', [
    (STAFF, (f'{WORDS}. {STAFF}.',)),                                        # a whole sentence of six words
    ('only my staff will use it!', (f'Hello\n{STAFF}',)),                    # case, punctuation and line breaks do not matter
    ('Only staff', ('Who uses it? Only staff.',)),                           # a short answer that is a whole sentence of theirs
    ('فقط کارمندان من', ('سلام. فقط کارمندان من؟ بله',)),                       # Persian, a whole (short) sentence
    ('فقط کارمندان من از آن استفاده میکنند', ('فقط کارمندان من از آن استفاده می\u200cکنند، نه مشتری',)),   # ZWNJ and six words
    ('كارمندان من', ('کارمندان من.',))])                                      # Arabic kaf, Persian kaf
def test_round14_5_the_clients_own_sentence_or_six_of_their_words_is_proof(quote, messages):
    assert ops.said_by_client_themselves(quote, *messages)
    assert BrainDesignerDestination._evidence_findings(batch(audience_op('internal', quote)), '', messages) == []


def test_round14_5_nothing_the_client_did_not_write_is_proof_and_a_customer_audience_needs_no_sentence():
    assert (not ops.said_by_client_themselves('', STAFF) and not ops.said_by_client_themselves(STAFF)
            and not ops.said_by_client_themselves('x ' * 8, STAFF) and not ops.said_by_client_themselves('" . "', STAFF))
    assert BrainDesignerDestination._evidence_findings(batch(audience_op('internal', STAFF)), STAFF, ()) != [], 'needs only'
    assert BrainDesignerDestination._evidence_findings(batch(audience_op('customer', 'customers', 'client_words')), '', ('Our customers',)) == []


def test_a_draft_audience_counts_only_while_its_evidence_log_says_the_clients_words_set_it():
    internal = base().model_copy(update={'audience': 'internal'}).model_dump(mode='json')
    words = ops.EvidenceEntry(setting='audience', value='internal', kind='client_words', evidence=STAFF, tile='purpose')
    state = lambda **more: SimpleNamespace(spec=internal, evidence=(words,), **more)    # noqa: E731
    assert ops.design_audience(state()) == ('internal', STAFF)
    for tampered in (SimpleNamespace(spec=internal, evidence=()),                                   # no log entry at all
                     SimpleNamespace(spec=internal, evidence=(words.model_copy(update={'kind': 'page'}),)),   # not the client's words
                     SimpleNamespace(spec=internal, evidence=(words.model_copy(update={'value': 'customer'}),)),   # the log says another
                     SimpleNamespace(spec={**internal, 'audience': 'customer'}, evidence=(words,)),   # the spec no longer says it
                     SimpleNamespace(spec=internal)):                                                  # a rollback's namespace
        assert ops.design_audience(tampered) is None
    assert ops.design_audience(None) is None


# the card ----------------------------------------------------------------------------------------------------------------------
CARD = {'build_profile': {'profile': 'act', 'revision': 1, 'actor': {'subject_id': 'u1'}},
        'build_audience': {'audience': 'customer', 'revision': 0, 'actor': None},
        'spec': {'profile': 'act', 'audience': 'internal'}, 'purpose': None, 'self_test_cap': None}


def test_the_card_shows_the_audience_with_the_clients_words_and_asks_nothing_more(monkeypatch):
    from agentogami.hosts import buildspec_destination as module
    monkeypatch.setattr(module, 'design_summary', lambda manifest: {'knowledge_sources': [], 'connections': []})
    card = build_card({**CARD, 'audience_from_words': STAFF})
    assert card['audience'] == {'value': 'internal', 'allowed': ['customer', 'internal'], 'default': False, 'revision': 0,
        'needed_by_design': False, 'rule': None, 'needs_client_choice': False, 'from_words': STAFF}
    # an audience nobody set stays the plain default, and one the design forced still needs the client's own selection
    plain = build_card({**CARD, 'spec': {'profile': 'act', 'audience': 'customer'}})
    assert plain['audience']['default'] is True and 'from_words' not in plain['audience']
    forced = build_card({**CARD, 'needed_by_design': {'audience': {'value': 'internal', 'rule': 'knowledge-audience'}}})
    assert forced['audience']['needs_client_choice'] is True and forced['audience']['default'] is True


def test_recording_the_choice_on_approval_is_not_a_new_build():
    """Approving the card records the audience as the client's own choice, so the next identical rebuild has no `audience_from_words`
    and a stored revision 1: bookkeeping, not a changed agent (no second card)."""
    committed = {**CARD, 'audience_from_words': STAFF}
    again = {**CARD, 'build_audience': {'audience': 'internal', 'revision': 1, 'actor': {'subject_id': 'u1'}}}
    assert _same_build(again, committed)


# the build, on the real host -----------------------------------------------------------------------------------------------------
def on_the_host(root, scenario):
    from tests.hosts.test_brain_connection_services import on_the_host as run
    run(root, scenario)


def typed_draft(store, wid, client, *, audience, evidence):
    """The draft the designer would have saved (a purpose and, if `audience`, that audience with `evidence` in its log)."""
    draft = engine.new_draft(wid, model=client.spec.models['main'].model, max_output_tokens=8192, currency='USD', per_run=1.0)
    raw = {**draft.spec, 'instructions': PURPOSE, **({} if audience is None else {'audience': audience})}
    state = draft.model_copy(update={'spec': raw, 'spec_hash': spec_hash(AgentSpec.model_validate(raw)),
                                     'purpose_at': 'sha256:' + '1' * 64, 'evidence': evidence})
    path = store._proposal_path(wid, ops.DRAFT_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(ops.dumps(state), encoding='utf-8')
    return state


@pytest.mark.postgres
def test_an_internal_audience_is_built_only_on_the_clients_approval_of_the_card_and_a_forged_one_is_ignored(
        brain_api_db, brain_client, tmp_path):
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'd372-workspaces')
    actor = _who(settings.client_id)
    wid = products.create(actor)
    store = products.owned(actor, wid)
    store.set_build_profile(wid, expected_revision=0, profile='act', principal={
        'client_id': actor.client_id, 'tenant_id': actor.tenant_id, 'subject_id': actor.subject_id})
    words = ops.EvidenceEntry(setting='audience', value='internal', kind='client_words', evidence=STAFF, tile='purpose')

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=CensusTransport('anthropic', [])) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps,
                    _task_sandbox=configured_task_sandbox()) as kernel:
                destination = _KernelBuildDestination(products, kernel._spec_routes, actor, wid, client=client)

                def action(approval, draft):
                    return SimpleNamespace(idempotency_key='k-' + str(approval), approval_id=approval, grant_id=None,
                        prepared=SimpleNamespace(tool='brain.build_agent', tool_version='1', resource_key=f'brain:workspace:{wid}',
                            args={'workspace_id': wid, 'spec_hash': 'sha256:' + draft.spec_hash},
                            model_dump=lambda mode='json': {'preconditions': destination.preconditions(wid)}))
                # the designer's draft: internal, on the client's words
                draft = typed_draft(store, wid, client, audience='internal', evidence=(words,))
                manifest = destination.preconditions(wid)['build_manifest']
                assert manifest['spec']['audience'] == 'internal' and manifest['audience_from_words'] == STAFF
                assert manifest['build_audience']['revision'] == 0 and manifest['build_audience']['actor'] is None, \
                    'nobody chose it: the stored record is the untouched default'
                assert 'needed_by_design' not in manifest, 'the design did not force it: the client\'s words set it'
                # approving the card is the confirmation: the capture accepts it
                receipt, captured = destination._capture(action('a1', draft))
                assert receipt is None and captured[0]['spec']['audience'] == 'internal'
                # ... and with no card (a session grant) an internal audience is refused, by name, with no effect
                with pytest.raises(WorkspaceError, match="confirmed only by the client's approval of the build card"):
                    destination._capture(action(None, draft))
                assert store.status(wid).get('spec_ref') is None
                # a forged draft (internal in the spec, but no client words in its log) is built as the client's default
                for evidence in ((), (words.model_copy(update={'kind': 'page'}),)):
                    forged = typed_draft(store, wid, client, audience='internal', evidence=evidence)
                    forged_manifest = destination.preconditions(wid)['build_manifest']
                    assert forged_manifest['spec'].get('audience', 'customer') == 'customer'
                    assert 'audience_from_words' not in forged_manifest
                    receipt, captured = destination._capture(action('a2', forged))
                    assert captured[0]['spec'].get('audience', 'customer') == 'customer'
                # a choice the client made stands over the designer's: customer chosen, internal set from words
                typed_draft(store, wid, client, audience='internal', evidence=(words,))
                store.set_build_audience(wid, expected_revision=0, audience='customer', principal={
                    'client_id': actor.client_id, 'tenant_id': actor.tenant_id, 'subject_id': actor.subject_id})
                chosen = destination.preconditions(wid)['build_manifest']
                assert chosen['spec'].get('audience', 'customer') == 'customer' and 'audience_from_words' not in chosen
    on_the_host(brain_client, scenario())


@pytest.mark.postgres
@pytest.mark.parametrize('opening,design,value', [
    (f'{WORDS}. {STAFF}.', audience_op('internal', STAFF), 'internal'),
    (f'{WORDS}. {CUSTOMERS}.', audience_op('customer', CUSTOMERS), 'customer')])
def test_the_one_card_shows_the_audience_from_the_clients_words_and_approving_it_records_the_choice(
        brain_api_db, brain_client, tmp_path, opening, design, value):
    """The whole turn on the real host, scripted: the designer sets the audience from the client's words, the build card shows it
    (internal for "only my staff", customers for the customers' words), the client approves that one card, and there is no other
    question or card. The approval records the audience as the client's own choice (revision 1, the owner as actor)."""
    from tests.hosts.test_brain_connection_services import on_the_host
    with_designer_tool(brain_client)
    deploy_path = brain_client / 'deploy' / 'dev.yaml'
    deploy = yaml.safe_load(deploy_path.read_text(encoding='utf-8'))
    deploy['identity']['tokens'][0]['scopes'].append('workspace.build')
    deploy_path.write_text(yaml.safe_dump(deploy, sort_keys=False), encoding='utf-8')
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / f'd372-flow-{value}')
    wid = products.create(_who(settings.client_id))
    seen = {}

    async def build_request(_):
        draft = ops.loads(products.owned(_who(settings.client_id), wid).read_file(wid, ops.DRAFT_PATH))
        seen['draft'] = draft
        return ToolCall('brain.build_agent', {'workspace_id': wid, 'spec_hash': 'sha256:' + draft.spec_hash})

    plan = [{'op': 'set_purpose', 'text': PURPOSE, 'evidence': said()},
            {'op': 'set_guardrail', 'setting': 'budget_per_run', 'value': 0.5, 'evidence': said('Help café staff')}, design]
    model = CensusTransport('anthropic', [ToolCall('record_needs', {'statements': WORDS}),
        ToolCall('propose_agent_ops', {'ops': plan}), Text('Drafted.'), build_request, Text('Build complete')])

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps,
                    _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                        json={'input': f'{opening} Please design it.', 'request_key': 'd372-design'})
                    assert started.status_code == 202, started.text
                    [lease] = await kernel.runtime._claim_for_worker('d372-designer', 1)
                    await kernel.runtime.execute(lease)
                    draft = ops.loads(products.owned(_who(settings.client_id), wid).read_file(wid, ops.DRAFT_PATH))
                    assert draft.spec.get('audience', 'customer') == value, 'the designer set it: the batch landed'
                    chosen = await api.put(f'/api/workspaces/{wid}/composition/profile', headers=_headers(),
                        json={'profile': 'act', 'expected_revision': 0})
                    assert chosen.status_code == 200, chosen.text
                    started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                        json={'input': 'Build it', 'request_key': 'd372-build'})
                    assert started.status_code == 202, started.text
                    [lease] = await kernel.runtime._claim_for_worker('d372-builder', 1)
                    await kernel.runtime.execute(lease)
                    assert products.store().status(wid).get('spec_ref') is None, 'nothing is built before the approval'
                    [approval] = (await api.get('/api/approvals', headers=_headers())).json()     # exactly ONE card
                    card = json.loads(approval['description'])['card']['audience']
                    seen['card'] = card
                    decided = await api.post(f"/api/approvals/{approval['approval_id']}", headers=_headers(),
                        json={'decision': 'approve', 'revision': approval['revision']})
                    assert decided.status_code == 200, decided.text
                    [lease] = await kernel.runtime._claim_for_worker('d372-builder', 1)
                    await kernel.runtime.execute(lease)
                    assert (await api.get('/api/approvals', headers=_headers())).json() == [], 'no second question or card'
                    seen['status'] = products.store().status(wid)
                    seen['audience'] = products.store().build_audience(wid)
    on_the_host(brain_client, scenario())
    words = STAFF if value == 'internal' else CUSTOMERS
    assert seen['card'] == {'value': value, 'allowed': ['customer', 'internal'], 'default': False, 'revision': 0,
        'needed_by_design': False, 'rule': None, 'needs_client_choice': False, 'from_words': words}
    assert seen['status']['spec_ref']['name'] == wid, 'built on that one approval'
    assert seen['audience']['audience'] == value and seen['audience']['revision'] == 1, 'the approval recorded it as their choice'
    assert seen['audience']['actor'] is not None
    manifest = [json.loads(path.read_text(encoding='utf-8')) for path in
                (products.store()._find(wid) / 'design' / 'spec-provenance').glob('k-*.json')]
    assert len(manifest) == 1 and manifest[0]['spec'].get('audience', 'customer') == value


# G3 run 5 F5: the approval's manifest holds the choice RECORD as it stood when the card was prepared ------------------------------
def _approve_card(owned, manifest, *, approval='a1'):
    """`_record_card_choices` as the build's commit runs it, on the real workspace store (the destination's own method)."""
    products, store, wid, actor = owned
    destination = SimpleNamespace(store=store, workspace_id=wid, principal=actor)
    action = SimpleNamespace(approval_id=approval)
    _KernelBuildDestination._record_card_choices(destination, action, manifest)
    return store.build_audience(wid)


def test_f5_the_manifests_build_audience_is_the_record_before_approval_and_approving_the_card_commits_what_it_showed(owned, monkeypatch):
    """G3 run 5 reported a card that showed `internal` against a `build_audience` of `customer`, revision 0, no actor. That field of
    the approval's manifest is the stored record at preparation (the precondition the commit checks, `_same_build`), by design the
    untouched default; the card shows the audience the build uses (`spec.audience`), and the approval then records THAT as the
    client's choice: revision 1, the approver as actor. A card the designer pre-filled `internal` from the client's words commits
    `internal`; a card left at the default commits `customer`, explicitly; neither is inferred from any text."""
    from agentogami.hosts import buildspec_destination as module
    monkeypatch.setattr(module, 'design_summary', lambda manifest: {'knowledge_sources': [], 'connections': []})
    products, store, wid, actor = owned
    prefilled = {**CARD, 'build_profile': {'profile': 'act', 'revision': 1, 'actor': {'subject_id': 'u1'}},
                 'audience_from_words': STAFF}
    card = build_card(prefilled)['audience']
    assert card['value'] == 'internal' and prefilled['build_audience']['audience'] == 'customer' and prefilled['build_audience']['revision'] == 0
    committed = _approve_card(owned, prefilled)
    assert committed['audience'] == card['value'] == 'internal' and committed['revision'] == 1
    assert committed['actor'] == {'client_id': actor.client_id, 'tenant_id': actor.tenant_id, 'subject_id': actor.subject_id}


def test_f5_a_card_left_at_the_default_commits_customer_explicitly_and_no_approval_commits_nothing(owned):
    left = {**CARD, 'spec': {'profile': 'act', 'audience': 'customer'}, 'build_profile': {'profile': 'act', 'revision': 1, 'actor': {}}}
    # no approval (a session grant has no card): nothing is recorded, the default stays an unchosen default
    assert _approve_card(owned, left, approval=None)['revision'] == 0
    committed = _approve_card(owned, left)
    assert committed['audience'] == 'customer' and committed['revision'] == 1 and committed['actor'] is not None
    # a choice already made stands: a second approval of an older card never overwrites it
    assert _approve_card(owned, {**left, 'spec': {'profile': 'act', 'audience': 'internal'}})['audience'] == 'customer'
