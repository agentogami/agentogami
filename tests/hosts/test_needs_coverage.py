"""RF-06 (review finding B4): the build card says how the draft covers each recorded need, from the records and the draft.

reference run 21 delivered a support agent whose client needed account lookups with no lookup tool at all, and the client approved a
build card that did not say so. The host now audits every recorded need against the draft the approval binds. The brain's tag on a
need (kind, and the tools it says cover it) is a claim: coverage is derived from what the draft really has.
"""
import json
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from agentogami import custom_tools
from agentogami.hosts import needs_coverage
from clients.brain.test_asgi_brain import brain_api_db, brain_client  # noqa: F401
from agentogami.hosts.buildspec_destination import _digest, _same_build, build_card
from agentogami.hosts.needs_coverage import audit, draft_tools
from brain import records
from brain.tools import _parse_needs
from brain.note_destination import NeedsArgs

LOOKUP = {'name': 'lookup_order', 'version': 1, 'purpose': 'Look up one order by its number', 'side_effects': False,
          'secret_refs': [], 'egress': ['api.shop.example'], 'dependencies': ['httpx'], 'reads': [], 'writes': [],
          'traces_to': []}
CODE = ('import httpx\n\ndef lookup_order(order_id: int) -> dict:\n    return {"id": order_id}\n')
PURPOSE = '- [S1] A support agent for a shop\n'


def record(needs, statements, **more):
    state = records.BrainState(needs=needs.rstrip('\n'))
    changed, _ = records._transition(state, 'record_needs', {'statements': statements, **more})
    return changed.needs + '\n'


def lookup_module(root):
    declaration = custom_tools.declaration_of(LOOKUP, CODE, 'sha256:' + 'a' * 64)
    module = custom_tools.module_name(declaration)
    folder = root / 'src' / module
    folder.mkdir(parents=True)
    (folder / '__init__.py').write_text(custom_tools.source_of(declaration), encoding='utf-8', newline='\n')
    return module


def manifest(root=None, modules=(), mcp=None, capabilities=None, kept=(), instructions='Be kind.'):
    return {'spec': {'instructions': instructions, 'tools': {'modules': list(modules)}, 'mcp': mcp or {},
                     'capabilities': capabilities or {}}, 'kept_queries': list(kept)}


def card_of(needs, made, root=None, knowledge=()):
    return audit(records.need_entries(needs), instructions=made['spec']['instructions'], knowledge=knowledge, tools=draft_tools(made, root))


def states(result):
    return {item['id']: item['state'] for item in result['items']}


# --- the finding: a live-data need with no tool is a named line the client sees -----------------------------------------


def test_a_live_data_need_with_no_tool_in_the_draft_is_shown_as_not_built():
    needs = record(PURPOSE, 'Look up a customer order by its number', kind='live_data', covered_by='lookup_order')
    result = card_of(needs, manifest())
    [item] = result['items']
    assert item['state'] == 'not_built' and item['unmatched'] == ['lookup_order']
    assert item['line'] == 'Look up a customer order by its number: not built'
    assert result['counts'] == {'covered': 0, 'by_instructions': 0, 'from_documents': 0, 'not_built': 1, 'not_linked': 0,
                                'not_classified': 0}
    # even with no claim at all, a live need that has no tool of the right sort in the draft is not built
    assert states(card_of(record(PURPOSE, 'Look up an order', kind='live_data'), manifest())) == {'S2': 'not_built'}


def test_the_same_need_with_a_matching_tool_is_covered_by_that_tool_by_name(tmp_path):
    module = lookup_module(tmp_path)
    needs = record(PURPOSE, 'Look up a customer order by its number', kind='live_data', covered_by='lookup_order')
    [item] = card_of(needs, manifest(modules=[module]), tmp_path)['items']
    assert (item['state'], item['covered_by']) == ('covered', ['lookup_order'])
    assert item['line'] == 'Look up a customer order by its number: covered by lookup_order'


def test_a_named_query_an_mcp_tool_and_a_shop_capability_are_tools_a_need_can_name():
    kept = [{'name': 'orders_by_email', 'version': '1'}]
    made = manifest(kept=kept, mcp={'crm': {'allow': {'find_account': {'effect': 'read'}, 'refund': {'effect': 'write_idempotent'}}}}, capabilities={'woocommerce': {}})
    tools = draft_tools(made, None)
    assert {'orders_by_email', 'find_account', 'woocommerce', 'get_order', 'update_order_status'} <= set(tools)
    assert 'crm' not in tools          # a server with an allowlist is not itself a tool
    needs = record(record(record(PURPOSE, 'Orders by email', kind='live_data', covered_by='orders_by_email'),
                          'Find the account', kind='live_data', covered_by='find_account'),
                   'Change an order status', kind='action', covered_by='update_order_status')
    assert states(card_of(needs, made)) == {'S2': 'covered', 'S3': 'covered', 'S4': 'covered'}


def test_the_shop_tools_are_the_ones_the_capability_really_builds_for_this_audience():
    customer = draft_tools(manifest(capabilities={'woocommerce': {}}), None)
    internal = draft_tools({**manifest(capabilities={'woocommerce': {}}), 'spec': {
        **manifest(capabilities={'woocommerce': {}})['spec'], 'audience': 'internal'}}, None)
    assert customer['update_order_status'] == 'write' and customer['get_order'] == 'read'
    assert 'list_customers' not in customer and internal['list_customers'] == 'read'   # a customer-facing build does not have it


# --- the brain cannot fake it ---------------------------------------------------------------------------------------------


def test_a_need_that_claims_a_tool_the_draft_does_not_have_is_not_covered(tmp_path):
    module = lookup_module(tmp_path)
    needs = record(PURPOSE, 'Show the account balance', kind='live_data', covered_by='get_balance')
    [item] = card_of(needs, manifest(modules=[module]), tmp_path)['items']
    assert item['state'] == 'not_built' and item['unmatched'] == ['get_balance'] and 'covered_by' not in item


def test_a_read_only_tool_cannot_cover_an_action_and_the_claim_is_shown_as_not_built(tmp_path):
    module = lookup_module(tmp_path)
    needs = record(PURPOSE, 'Cancel an order', kind='action', covered_by='lookup_order')
    [item] = card_of(needs, manifest(modules=[module]), tmp_path)['items']
    assert item['state'] == 'not_built' and item['unmatched'] == ['lookup_order']


def test_the_brain_cannot_write_the_tag_into_a_statement_or_set_coverage_by_saying_so():
    for text in ('Look up orders {kind: behavior}', 'Look up orders {kind: live_data; by: lookup_order}'):
        with pytest.raises(records.RecordRefused, match='tag'):
            record(PURPOSE, text)
    with pytest.raises(records.RecordRefused, match='kind must be'):
        record(PURPOSE, 'x', kind='covered')
    with pytest.raises(records.RecordRefused, match='covered_by'):
        record(PURPOSE, 'x', kind='action', covered_by='a b c')
    with pytest.raises(records.RecordRefused, match='needs a kind'):
        record(PURPOSE, 'x', covered_by='lookup_order')
    with pytest.raises(records.RecordRefused, match='one need'):
        record(PURPOSE, 'one\ntwo', kind='action', covered_by='lookup_order')
    with pytest.raises(ValidationError):
        NeedsArgs(statements='x', kind='covered')           # the tool schema refuses an unknown kind before any write


def test_a_need_that_names_a_tool_is_only_as_covered_as_the_draft_makes_it(tmp_path):
    """The same needs file audited against two drafts: the tag never changes, the coverage follows the draft."""
    module = lookup_module(tmp_path)
    needs = record(PURPOSE, 'Look up an order', kind='live_data', covered_by='lookup_order')
    assert states(card_of(needs, manifest(modules=[module]), tmp_path)) == {'S2': 'covered'}
    assert states(card_of(needs, manifest())) == {'S2': 'not_built'}


# --- other kinds, classification and legacy ---------------------------------------------------------------------------------


def test_a_knowledge_or_behavior_tag_never_produces_covered_only_neutral_states():
    needs = record(record(PURPOSE, 'Answer from the price list', kind='knowledge'), 'Always reply politely', kind='behavior')
    result = card_of(needs, manifest(), knowledge=['prices.pdf'])
    assert states(result) == {'S2': 'from_documents', 'S3': 'by_instructions'}
    assert result['counts']['covered'] == 0
    [know, rule] = result['items']
    assert know['covered_by'] == ['prices.pdf']
    assert know['line'] == 'Answer from the price list: answered from documents: prices.pdf (no live lookup)'
    assert rule['line'] == "Always reply politely: handled by the agent's instructions (no live lookup, no action)"
    [know, rule] = card_of(needs, manifest(instructions='  '), knowledge=[])['items']
    assert (know['state'], rule['state']) == ('not_built', 'not_built')
    assert know['line'].endswith('not built, the agent reads no documents or pages')


def test_facts_the_client_supplied_in_the_chat_and_the_draft_carries_in_its_instructions_are_not_not_built():
    """Production free-plan pass: a clinic gave its opening hours and cancellation rules in the chat; the designer put them in the
    instructions and attached no document. Every such fact read "not built" ("missing from this build") although the build has it.
    A knowledge need without documents is answered from the instructions when the draft has instructions (the same neutral state a
    behaviour need gets, never "covered"); with neither, it stays not built."""
    needs = record(record(PURPOSE, 'Opening hours are Monday to Friday 8 to 6', kind='knowledge'), 'Cancel 24 hours ahead', kind='knowledge')
    result = card_of(needs, manifest(instructions='Opening hours: Mon-Fri 8-6. Cancellations need 24 hours notice.'), knowledge=[])
    assert states(result) == {'S2': 'by_instructions', 'S3': 'by_instructions'}
    assert result['counts']['not_built'] == 0 and result['counts']['covered'] == 0
    assert result['items'][0]['line'] == "Opening hours are Monday to Friday 8 to 6: answered from the agent's instructions (no documents, no live lookup)"
    # documents still win when there are some, and with no instructions and no documents the fact is missing
    assert states(card_of(needs, manifest(), knowledge=['hours.pdf'])) == {'S2': 'from_documents', 'S3': 'from_documents'}
    assert states(card_of(needs, manifest(instructions=''), knowledge=[])) == {'S2': 'not_built', 'S3': 'not_built'}


def test_a_live_sounding_need_tagged_behavior_or_knowledge_is_never_covered():
    """The finding: the designer's kind is a claim. A need about live records tagged as something that needs no tool cannot be green."""
    needs = record(record(PURPOSE, 'Check the customer order status', kind='behavior'), 'Show the account balance', kind='knowledge')
    result = card_of(needs, manifest(), knowledge=['faq.pdf'])
    assert [item['state'] for item in result['items']] == ['by_instructions', 'from_documents']
    assert all(item['state'] != 'covered' for item in result['items']) and result['counts']['covered'] == 0
    assert all('(no live lookup' in item['line'] for item in result['items'])


def test_a_live_need_that_names_no_tool_while_the_draft_has_tools_is_not_linked(tmp_path):
    module = lookup_module(tmp_path)
    needs = record(PURPOSE, 'Show the account balance', kind='live_data')
    [item] = card_of(needs, manifest(modules=[module]), tmp_path)['items']
    assert item['state'] == 'not_linked' and item['available'] == ['lookup_order']


def test_an_unclassified_or_legacy_need_is_shown_as_not_classified_never_as_covered():
    legacy = '- [S1] A support agent\n- [S2] Look up orders\n- [S3] assumed: replies in English (was: Persian)\n'
    result = card_of(legacy, manifest())
    assert states(result) == {'S2': 'not_classified', 'S3': 'not_classified'}
    assert result['items'][1]['need'] == 'assumed: replies in English (was: Persian)'
    assert result['counts']['covered'] == 0
    # a malformed or unknown tag is plain text: the need stays unclassified, and S1 (the purpose) is never audited
    assert states(card_of('- [S1] p\n- [S2] x {kind: nonsense}\n', manifest())) == {'S2': 'not_classified'}
    assert audit(records.need_entries(PURPOSE), instructions='x', knowledge=[], tools={}) is None
    assert audit(None, instructions='x', knowledge=[], tools={}) is None


def test_the_tag_keeps_the_stored_line_readable_by_every_older_reader():
    needs = record(PURPOSE, 'Look up an order', kind='live_data', covered_by='lookup_order')
    assert needs == PURPOSE + '- [S2] Look up an order {kind: live_data; by: lookup_order}\n'
    # purpose_of reads S1 only and S1 can never be tagged: tagging other needs never re-asks for the purpose's confirmation
    assert records.purpose_of(needs.encode()) == records.purpose_of(PURPOSE.encode())
    # a kind sent with S1 is left out, never stored (the call is no longer refused for it)
    assert record('', 'The purpose', kind='behavior') == '- [S1] The purpose\n'
    assert record(PURPOSE, '', action='replace', id='S1', kind='behavior') == PURPOSE
    assert 'Look up an order' in _parse_needs(needs)[0]['S2']
    # dedupe ignores the tag: the same words again are "already recorded"
    assert record(needs, 'look up an order') == needs


def test_a_retag_changes_only_the_kind_and_tools_and_a_new_wording_keeps_them():
    needs = record(PURPOSE, 'Look up an order', kind='live_data')
    retagged = record(needs, '', action='replace', id='S2', kind='live_data', covered_by='lookup_order')
    assert retagged == PURPOSE + '- [S2] Look up an order {kind: live_data; by: lookup_order}\n'
    reworded = record(retagged, 'Look up an order by email', action='replace', id='S2', was='by number')
    assert records.need_entries(reworded)[1] == {'id': 'S2', 'text': 'Look up an order by email (was: by number)', 'kind': 'live_data',
                                                 'by': ('lookup_order',)}
    cleared = record(reworded, 'Look up an order by email', action='replace', id='S2', kind='knowledge')
    assert records.need_entries(cleared)[1]['by'] == () and records.need_entries(cleared)[1]['kind'] == 'knowledge'


def test_an_action_cannot_be_covered_by_web_a_read_capability_or_a_server_without_an_allowlist():
    made = manifest(capabilities={'web': {}, 'deep_search': {}, 'code_sandbox': {}}, mcp={'crm': {'allow': {}}})
    tools = draft_tools(made, None)
    assert tools['web'] == 'read' and tools['web_fetch'] == 'read' and tools['web_search'] == 'read' and tools['crm'] == 'read'
    assert 'code_sandbox' not in tools
    for name in ('web', 'web_fetch', 'deep_search', 'crm', 'code_sandbox'):
        [item] = card_of(record(PURPOSE, 'Refund an order', kind='action', covered_by=name), made)['items']
        assert item['state'] == 'not_built', name
    [item] = card_of(record(PURPOSE, 'Find current news', kind='live_data', covered_by='web_search'), made)['items']
    assert item['state'] == 'covered' and item['covered_by'] == ['web_search']


def test_an_mcp_tool_declared_read_cannot_cover_an_action_and_one_declared_write_can():
    made = manifest(mcp={'crm': {'allow': {'find_account': {'effect': 'read'}, 'refund': {'effect': 'write_idempotent'},
                                           'poke': {'effect': 'unknown'}}}})
    assert states(card_of(record(PURPOSE, 'Refund', kind='action', covered_by='find_account'), made)) == {'S2': 'not_built'}
    assert states(card_of(record(PURPOSE, 'Refund', kind='action', covered_by='refund'), made)) == {'S2': 'covered'}
    assert states(card_of(record(PURPOSE, 'Do', kind='action', covered_by='poke'), made)) == {'S2': 'covered'}   # declared unknown
    assert states(card_of(record(PURPOSE, 'Look', kind='live_data', covered_by='find_account'), made)) == {'S2': 'covered'}


def test_the_largest_covered_by_round_trips_and_one_character_more_is_refused():
    exact = ', '.join(['a' * 38, 'b' * 38, 'c' * 38, 'd' * 38, 'e' * 38])
    assert len(exact) == 198
    stored = record(PURPOSE, 'x', kind='live_data', covered_by=exact)
    assert records.need_entries(stored)[1]['by'] == tuple(exact.split(', ')) and records.need_entries(stored)[1]['kind'] == 'live_data'
    # 199 raw characters (commas only) become 203 once joined: refused, never a tag the reader cannot parse
    with pytest.raises(records.RecordRefused, match='joined'):
        record(PURPOSE, 'x', kind='live_data', covered_by=','.join(['a' * 39, 'b' * 39, 'c' * 39, 'd' * 39, 'e' * 39]))


def test_a_reworded_need_keeps_its_was_tail_on_the_card():
    needs = record(record(PURPOSE, 'Look up orders by number', kind='live_data'), 'Answer from documents', action='replace', id='S2',
                   was='orders by number', kind='knowledge')
    assert records.need_entries(needs)[1]['text'] == 'Answer from documents (was: orders by number)'


# --- the card and the approval digest -----------------------------------------------------------------------------------------


def test_the_audit_is_display_only_so_it_is_outside_the_approval_digest_and_never_a_new_build():
    """The card's coverage comes from the needs file, which is not in the manifest the approval binds: a note written later changes
    neither the manifest digest nor `_same_build`, so a recorded need never unseats an approval and never reads as a new build."""
    made = {**manifest(), 'build_profile': {'profile': 'act', 'revision': 1, 'actor': None},
            'build_audience': {'audience': 'customer', 'revision': 1, 'actor': None}, 'purpose': None, 'self_test_cap': None}
    before = _digest(made)
    first = card_of(record(PURPOSE, 'Look up an order', kind='live_data'), made)
    second = card_of(record(PURPOSE, 'Look up an order', kind='live_data', covered_by='lookup_order'), made)
    assert first != second                      # a later note changes what the card would say ...
    assert _digest(made) == before and _same_build(made, json.loads(json.dumps(made)))   # ... and nothing the approval binds
    assert 'needs_coverage' not in build_card(made)    # the one build_card stays a pure function of the manifest


def test_the_destination_adds_the_audit_to_the_described_card_and_not_to_the_digest():
    from agentogami.hosts.buildspec_destination import _KernelBuildDestination
    made = {**manifest(), 'source_hash': 'sha256:' + 'b' * 64, 'spec_ref': {}, 'policy_hash': 'p',
            'metadata': {}, 'build_profile': {'profile': 'act', 'revision': 1, 'actor': None},
            'build_audience': {'audience': 'customer', 'revision': 1, 'actor': None}, 'kept_queries': [],
            'purpose': None, 'self_test_cap': None}
    store = SimpleNamespace(read_file=lambda wid, rel: record(PURPOSE, 'Look up an order', kind='live_data'),
                            writer=lambda wid: __import__('contextlib').nullcontext())
    me = SimpleNamespace(store=store, workspace_id='w', client=SimpleNamespace(root=None), products=SimpleNamespace(
        owned=lambda principal, wid: None), principal=None, bound_workspace=lambda wid: 'w',
        _status=lambda wid: {}, _manifest_for=lambda content: (made, None, None), _design_text=lambda: '',
        _committed_manifest=lambda status: None)
    me._needs_coverage = lambda manifest: _KernelBuildDestination._needs_coverage(me, manifest)
    described = json.loads(_KernelBuildDestination.describe(me, SimpleNamespace(workspace_id='w', spec_hash=made['source_hash']),
                                                          {'build_manifest_hash': _digest(made)}))
    assert described['card']['needs_coverage']['items'][0]['state'] == 'not_built'
    assert described['build_manifest_hash'] == _digest(made)
    assert 'connection_names' not in described['card']                      # no connection module: nothing to name
    # a workspace with no readable needs file (an old one) still gets its card, without an audit
    store.read_file = lambda wid, rel: (_ for _ in ()).throw(OSError('no file'))
    plain = json.loads(_KernelBuildDestination.describe(me, SimpleNamespace(workspace_id='w', spec_hash=made['source_hash']),
                                                      {'build_manifest_hash': _digest(made)}))
    assert plain['card']['needs_coverage'] is None and plain['card']['purpose'] is None


@pytest.mark.postgres
def test_a_real_describe_on_the_host_shows_the_not_built_need_and_leaves_the_digest_alone(brain_api_db, brain_client, tmp_path):
    """The whole path on the real kernel host: a workspace whose client needed account lookups, a draft with no tool at all (the
    reference run 21 shape), the card the client is asked to approve. It names the need as not built, and a note recorded after the card
    changes what a new card would say but not the manifest the approval binds."""
    from hashlib import sha256

    import httpx
    from clients.brain.test_asgi_brain import _secrets, _who
    from tests.hosts.test_brain_connection_services import on_the_host as on_brain_host

    from agentogami.hosts.bootstrap import bootstrap
    from agentogami.hosts.brain import host_brain_deps
    from agentogami.hosts.buildspec_destination import _KernelBuildDestination
    from agentogami.hosts.client import load_client
    from agentogami.hosts.product import ProductServices
    from agentogami.hosts.task_sandbox import configured_task_sandbox
    from agentogami.hosts.wiring import open_kernel
    from agentogami.testing.census.models import CensusTransport
    from wiring_harness import settings_for
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'coverage-workspaces')
    actor = _who(settings.client_id)
    wid = products.create(actor)
    store = products.owned(actor, wid)
    store.set_build_profile(wid, expected_revision=0, profile='act', principal={
        'client_id': actor.client_id, 'tenant_id': actor.tenant_id, 'subject_id': actor.subject_id})
    content = json.dumps({'v': 1, 'toggles': {}, 'system_prompt': 'A SUPPORT AGENT'})
    store.write_file(wid, 'design/proposed-spec.json', content, authority='brain')
    needs = record(PURPOSE, 'Look up a customer account by email', kind='live_data', covered_by='find_account')
    store.write_file(wid, 'needs/user-needs.md', needs, authority='brain')
    approved = 'sha256:' + sha256(content.encode()).hexdigest()

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=CensusTransport('anthropic', [])) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps,
                    _task_sandbox=configured_task_sandbox()) as kernel:
                destination = _KernelBuildDestination(products, kernel._spec_routes, actor, wid, client=client)
                shown = destination.preconditions(wid)
                args = SimpleNamespace(workspace_id=wid, spec_hash=approved)
                described = json.loads(destination.describe(args, shown))
                [item] = described['card']['needs_coverage']['items']
                assert (item['id'], item['state'], item['unmatched']) == ('S2', 'not_built', ['find_account'])
                assert item['line'] == 'Look up a customer account by email: not built'
                # a note recorded after the card: a later card would say something else, the approved manifest is the same
                store.write_file(wid, 'needs/user-needs.md', record(needs, 'Be polite', kind='behavior'), authority='brain')
                again = json.loads(destination.describe(args, shown))
                assert len(again['card']['needs_coverage']['items']) == 2
                assert again['build_manifest_hash'] == described['build_manifest_hash'] == shown['build_manifest_hash']
    on_brain_host(brain_client, scenario())
