"""T05.37c: typed operations on the AgentSpec, validated, three fix cycles, evidence for every setting.

The pure rules (designer_ops) and the durable destination (designer_destination) over a real workspace store. The
deployment's `compose.validate` is a fake here (its own tests cover it); the native test runs the real composer.
"""
import json
from types import SimpleNamespace

import pytest

from agentogami.contracts import AgentSpec
from brain import designer_ops as ops
from agentogami.hosts import brain_designer_ops as engine
from brain.build_destination import BrainBuildDestination
from brain.designer_destination import BrainDesignerDestination
from brain.ext.workspace import WorkspaceError
from tests.hosts.test_quality_named_risk import owned, principal  # noqa: F401

MODEL = ('m:main', 1000)
MENU, FIRST, STAFF = 'a' * 64, 'b' * 64, 'c' * 64
# The workspace's knowledge sources the host read before the batch, (index, source id, name).
SOURCES = (('menu', MENU, 'https://cafe.example/menu'), ('client-knowledge', FIRST, 'https://cafe.example/menu'),
           ('client-knowledge', STAFF, 'staff-wages.md'))
EMBED = ops.Defaults(embedding_model='m:embed', embedding_max_output_tokens=1, tool_modules=('client.tools',),
                     knowledge_sources=SOURCES)
WORDS = 'Help café staff answer questions about our menu'


def said(text=WORDS):
    return {'kind': 'client_words', 'text': text}


def batch(*items):
    return ops.OpsRequest.model_validate({'ops': list(items)})


def purpose(text='Answer menu questions for café staff.', evidence=None):
    return {'op': 'set_purpose', 'text': text, 'evidence': evidence or said()}


def base():
    return AgentSpec.model_validate(engine.new_draft('ws_000000000000', model='m:main', max_output_tokens=1000).spec)


# the pure rules ---------------------------------------------------------------------------------------------
def test_a_batch_of_typed_operations_builds_a_validated_spec_and_the_evidence_log():
    request = batch(purpose(),
        {'op': 'add_knowledge', 'index': 'menu', 'sources': ['https://cafe.example/menu'],
         'evidence': {'kind': 'page', 'text': 'https://cafe.example/menu'}},
        {'op': 'set_tool', 'module': 'client.tools', 'evidence': said('staff look up opening hours')},
        {'op': 'set_guardrail', 'setting': 'model_requests', 'value': 12, 'evidence': said('keep it quick')},
        {'op': 'set_guardrail', 'setting': 'budget_currency', 'value': 'USD', 'evidence': said('dollars')},
        {'op': 'set_guardrail', 'setting': 'budget_per_run', 'value': 0.5, 'evidence': said('fifty cents a chat')},
        {'op': 'record_setting', 'setting': 'tone', 'value': 'warm and brief', 'tile': 'purpose', 'evidence': said('friendly')})
    applied = engine.apply_ops(base(), request, defaults=EMBED)
    spec = applied.spec
    assert spec.instructions == 'Answer menu questions for café staff.'
    assert spec.capabilities['retrieval'] == {'index': 'menu', 'sources': (MENU,)} and 'knowledge' not in spec.capabilities, \
        'a delivered agent only searches; ingest (capability knowledge) is the brain\'s and  refuses it for a customer'
    assert spec.models['embedding'].model == 'm:embed' and list(spec.tools.modules) == ['client.tools']
    assert spec.limits.per_run.model_requests == 12 and spec.budget.per_run == 0.5
    assert [(e.setting, e.tile) for e in applied.entries] == [('purpose', 'purpose'), ('knowledge.menu', 'knowledge'),
        ('tools.client.tools', 'actions'), ('model_requests', 'guardrails'), ('budget_currency', 'guardrails'),
        ('budget_per_run', 'guardrails'), ('tone', 'purpose')]
    assert [e.kind for e in applied.entries][:2] == ['client_words', 'page']
    assert base().instructions != spec.instructions, 'the base draft is a value and is never mutated'


def test_t0537c_an_unknown_catalog_entry_is_refused_naming_the_catalog_and_changes_nothing():
    before = base()
    request = batch(purpose(), {'op': 'add_capability', 'capability': 'telepathy', 'config': {}, 'evidence': said()})
    with pytest.raises(ops.OpsRefused) as refused:
        engine.apply_ops(before, request, defaults=EMBED)
    [finding] = refused.value.findings
    assert finding['op'] == 1 and finding['kind'] == 'add_capability' and finding['rule'] == 'operation'
    assert "unknown capability 'telepathy'" in finding['message'] and 'knowledge' in finding['message']
    assert before.instructions.startswith('The purpose'), 'atomic: the first operation did not land either'


def test_the_owners_choices_and_unreviewed_modules_are_not_the_designers_to_make():
    for setting in ('profile', 'audience'):
        with pytest.raises(Exception):
            batch({'op': 'set_guardrail', 'setting': setting, 'value': 'internal', 'evidence': said()})
    with pytest.raises(ops.OpsRefused) as refused:       # validation imports a module: a name the designer invents never is
        engine.apply_ops(base(), batch({'op': 'set_tool', 'module': 'antigravity', 'evidence': said()}), defaults=EMBED)
    assert "not one of this deployment's reviewed modules" in refused.value.findings[0]['message']
    # removing one is always allowed
    added = engine.apply_ops(base(), batch({'op': 'set_tool', 'module': 'client.tools', 'evidence': said()}), defaults=EMBED).spec
    removed = engine.apply_ops(added, batch({'op': 'set_tool', 'module': 'client.tools', 'present': False, 'evidence': said()}))
    assert list(removed.spec.tools.modules) == []


def real_rules():
    """The brain deployment's own validation (the real compose rules, catalog and deploy file), as the host runs it."""
    from pathlib import Path
    from agentogami.capabilities.catalog import CATALOG
    from agentogami.hosts.client import load_client
    from agentogami.kernel.compose.validation import validate as compose_validate
    client = load_client(Path(__file__).resolve().parents[2] / 'clients' / 'brain', 'dev')
    embedding = client.spec.models['embedding']
    defaults = ops.Defaults(embedding_model=embedding.model, embedding_max_output_tokens=embedding.max_output_tokens,
                            knowledge_sources=SOURCES)
    start = engine.new_draft('ws_000000000000', model=client.spec.models['main'].model, max_output_tokens=4096,
        currency=client.spec.budget.currency, per_run=1.0)

    def validate(spec):
        report = compose_validate(spec, client.deploy, catalog=CATALOG)
        return [item.model_dump(mode='json') for item in report.refusals]
    return AgentSpec.model_validate(start.spec), defaults, validate


def test_t0537d_the_first_draft_batch_passes_the_deployments_real_validation():
    """The J20 draft (set_purpose + add_knowledge) lands under the real rules, including 's knowledge-audience rule."""
    base_spec, defaults, validate = real_rules()
    request = ops.first_draft_batch('Help staff answer menu questions.', index='client-knowledge', source='https://cafe.example/menu')
    applied = engine.apply_ops(base_spec, request, defaults=defaults, validate=validate)
    assert validate(applied.spec) == []
    assert applied.spec.capabilities['retrieval'] == {'index': 'client-knowledge', 'sources': (FIRST,)}
    assert 'knowledge' not in applied.spec.capabilities
    assert applied.spec.audience == 'customer', 'the designer never set the audience'


def test_the_ingest_capability_is_not_the_designers_to_add_at_all():
    base_spec, defaults, validate = real_rules()
    for capability in ('knowledge', 'retrieval'):
        with pytest.raises(ops.OpsRefused) as refused:
            engine.apply_ops(base_spec, batch({'op': 'add_capability', 'capability': capability, 'config': {}, 'evidence': said()}),
                defaults=defaults, validate=validate)
        assert 'use add_knowledge' in refused.value.findings[0]['message']


@pytest.mark.parametrize('audience', ['customer', 'internal'])
def test_w_the_designer_can_give_an_agent_the_web_capability_and_the_real_rules_accept_it(audience):
    """Web reading and search are for every audience; the brain's own tools stay out of it (it is a catalog entry)."""
    base_spec, defaults, validate = real_rules()
    request = batch(purpose(), {'op': 'set_audience', 'audience': audience, 'evidence': said('who it serves')},
                    {'op': 'add_capability', 'capability': 'web', 'config': {}, 'evidence': said('look things up online')})
    applied = engine.apply_ops(base_spec, request, defaults=defaults, validate=validate)
    assert applied.spec.capabilities['web'] == {} and validate(applied.spec) == []
    assert ('capabilities.web', 'actions') in [(e.setting, e.tile) for e in applied.entries]


def test_knowledge_can_only_come_with_its_embedding_role():
    with pytest.raises(ops.OpsRefused) as refused:
        engine.apply_ops(base(), batch({'op': 'add_capability', 'capability': 'knowledge', 'config': {}, 'evidence': said()}), defaults=EMBED)
    assert 'use add_knowledge' in refused.value.findings[0]['message']


def test_instructions_and_model_edits_use_the_one_candidate_editor(monkeypatch):
    from agentogami.capabilities.quality import candidate
    calls = []
    real = candidate.transform
    monkeypatch.setattr(engine, 'transform', lambda spec, edits: calls.append([type(e).__name__ for e in edits]) or real(spec, edits))
    engine.apply_ops(base(), batch(purpose(), {'op': 'set_model', 'role': 'main', 'model': 'm:other', 'max_output_tokens': 500,
        'evidence': said()}, {'op': 'set_model', 'role': 'judge', 'model': 'm:judge', 'max_output_tokens': 100, 'evidence': said()}))
    assert calls == [['InstructionsEdit'], ['ModelRoleEdit']]       # a NEW role is the designer's own add, not an edit


def test_schema_and_deploy_refusals_name_where_but_never_echo_a_value():
    secret = 'sk-ant-api03-' + 'A' * 40
    with pytest.raises(ops.OpsRefused) as refused:
        engine.apply_ops(base(), batch(purpose(secret)), defaults=EMBED)
    assert secret not in json.dumps(refused.value.findings) and refused.value.findings[0]['rule'] in ('schema', 'operation')
    with pytest.raises(ops.OpsRefused) as limits:
        engine.apply_ops(base(), batch({'op': 'set_guardrail', 'setting': 'model_requests', 'value': -4, 'evidence': said()}))
    assert limits.value.findings[0]['kind'] == 'set_guardrail'
    with pytest.raises(ops.OpsRefused) as knowledge:     # a deployment with no embedding model cannot add knowledge
        engine.apply_ops(base(), batch({'op': 'add_knowledge', 'index': 'menu', 'sources': ['menu'], 'evidence': said()}))
    assert 'no embedding model' in knowledge.value.findings[0]['message']


def test_the_deployments_validation_runs_on_the_whole_result_and_its_refusals_are_the_findings():
    seen = []
    def validate(spec):
        seen.append(spec.instructions)
        return [{'rule': 'spend', 'where': 'budget', 'message': 'no per-run cap', 'hint': 'set budget_per_run'}]
    with pytest.raises(ops.OpsRefused) as refused:
        engine.apply_ops(base(), batch(purpose()), defaults=EMBED, validate=validate)
    assert seen == ['Answer menu questions for café staff.']
    assert refused.value.findings == (
        {'op': None, 'kind': 'validate', 'rule': 'spend', 'where': 'budget', 'message': 'no per-run cap', 'hint': 'set budget_per_run'},)


def test_unknown_operations_extra_fields_and_missing_evidence_are_not_operations():
    for bad in ({'op': 'deploy', 'evidence': said()}, {**purpose(), 'approved': True}, {'op': 'set_purpose', 'text': 'x'},
                {'op': 'set_tool', 'module': '../../etc/passwd', 'evidence': said()},
                {'op': 'add_connection', 'name': 'x', 'allow': {}, 'secret': 'y', 'evidence': said()}):
        with pytest.raises(Exception):
            batch(bad)
    with pytest.raises(Exception):
        batch()
    with pytest.raises(Exception):
        batch(*[purpose()] * (ops.MAX_OPS + 1))


def test_the_evidence_log_keeps_the_latest_entry_per_setting_in_derivation_order():
    first = engine.apply_ops(base(), batch(purpose(), {'op': 'record_setting', 'setting': 'tone', 'value': 'formal', 'evidence': said('formal')}))
    second = engine.apply_ops(first.spec, batch({'op': 'record_setting', 'setting': 'tone', 'value': 'warm', 'evidence': said('warm')},
        {'op': 'record_setting', 'setting': 'hours', 'value': '9-5', 'tile': 'actions', 'evidence': {'kind': 'test', 'text': 'eval-1'}}))
    log = ops.merge_evidence(first.entries, second.entries)
    assert [(e.setting, e.value) for e in log] == [('purpose', 'Answer menu questions for café staff.'), ('tone', 'warm'), ('hours', '9-5')]
    assert ops.tile_of('purpose') == 'purpose' and ops.tile_of('models.main') == 'model' and ops.tile_of('mcp.shop') == 'connections'
    assert ops.tile_of('tools.x') == 'actions' and ops.tile_of('capabilities.web') == 'actions' and ops.tile_of('capabilities.retrieval') == 'knowledge'
    assert ops.tile_of('budget_per_run') == 'guardrails'


def test_only_words_the_client_really_wrote_can_be_quoted_as_theirs():
    assert ops.said_by_client('help  CAFÉ staff', 'We want to Help café staff answer things') is True
    assert ops.said_by_client('sell more coffee', 'We want to help café staff', 'hello') is False
    assert ops.said_by_client('  ', 'anything') is False


def test_after_three_refused_cycles_the_designer_is_told_the_reasons_side_by_side_and_nothing_blocks_it():
    """The three-cycle block became a fact. Below three nothing is added; from the third on the result
    carries the count and each refused batch's reasons, oldest first, and no rule asks the designer to stop."""
    state = engine.new_draft('ws_000000000000', model='m:main', max_output_tokens=1000)
    first = [{'rule': 'evidence', 'message': 'The quote is not in what the client wrote.'}]
    second = [{'rule': 'capabilities', 'message': 'code_sandbox requires an explicitly internal audience'}]
    third = [{'rule': 'operation', 'message': 'telepathy is not a capability'}]
    for count, (key, found) in enumerate((('k1', first), ('k2', second)), start=1):
        state = ops.after_failure(state, 'needs-1')
        assert state.failed_cycles == count and ops.refused_in_a_row(state, found) == {}
        state = ops.remember(state, key, 'd' * 64, json.dumps({'ok': False, 'refusals': found}))
    state = ops.after_failure(state, 'needs-1')
    fact = ops.refused_in_a_row(state, third)['refused_in_a_row']
    assert fact['fact'] == ('3 batches in a row were refused; nothing was changed. Their reasons side by side, oldest first, '
                            'are in reasons.')
    assert fact['reasons'] == [['evidence: The quote is not in what the client wrote.'],
                               ['capabilities: code_sandbox requires an explicitly internal audience'],
                               ['operation: telepathy is not a capability']]
    assert not hasattr(ops, 'blocked') and not hasattr(ops, 'ASK_CLIENT'), 'no block and no scripted "stop and ask" remain'


def test_t0537d_the_first_draft_batch_is_a_tryable_validated_spec_with_real_evidence():
    purpose_text = 'Help café staff answer questions about our menu.\nKeep the client\'s own words.'
    request = ops.first_draft_batch(purpose_text, index='client-knowledge', source='https://cafe.example/menu')
    applied = engine.apply_ops(base(), request, defaults=EMBED)
    assert applied.spec.instructions == purpose_text
    assert applied.spec.capabilities['retrieval'] == {'index': 'client-knowledge', 'sources': (FIRST,)}
    assert applied.spec.models['embedding'].model == 'm:embed'
    assert [(e.setting, e.kind, e.evidence) for e in applied.entries] == [
        ('purpose', 'client_words', 'Help café staff answer questions about our menu.'),
        ('knowledge.client-knowledge', 'page', 'https://cafe.example/menu')]
    # a deployment with no embedding model cannot make the draft: said plainly, nothing claimed
    with pytest.raises(ops.OpsRefused) as refused:
        engine.apply_ops(base(), request)
    assert 'no embedding model' in refused.value.findings[0]['message']


ECONOMICAL = 'Keep it economical. A normal answer should come within a few seconds and cost very little.'
G6_LIMITS = ({'op': 'set_guardrail', 'setting': 'active_time_s', 'value': 30, 'evidence': said(ECONOMICAL)},
             {'op': 'set_guardrail', 'setting': 'model_requests', 'value': 4, 'evidence': said(ECONOMICAL)},
             {'op': 'set_guardrail', 'setting': 'tool_calls', 'value': 3, 'evidence': said(ECONOMICAL)})
KNOWLEDGE = {'op': 'add_knowledge', 'index': 'menu', 'sources': ['https://cafe.example/menu'],
             'evidence': {'kind': 'page', 'text': 'https://cafe.example/menu'}}


def test_p67_g6_per_answer_limits_that_starve_a_knowledge_agent_are_refused_naming_the_floors():
    """P67 (G6 run 1, shop.example.com): "keep it economical" became 30 s, 4 model requests and 3 tool calls per answer; 8 of the
    19 self-test cases then stopped at limit_reached. The platform refuses limits an agent that searches knowledge or calls
    tools cannot answer one question in, naming each floor, and points at the cost cap as the way to be economical."""
    with pytest.raises(ops.OpsRefused) as refused:
        engine.apply_ops(base(), batch(purpose(), KNOWLEDGE, *G6_LIMITS), defaults=EMBED)
    found = {item['where']: item for item in refused.value.findings}
    floors = engine.ANSWER_FLOORS
    assert set(found) == {'limits.per_run.model_requests', 'limits.per_run.tool_calls', 'limits.per_run.active_time_s'}
    assert floors == {'model_requests': 10, 'tool_calls': 8, 'active_time_s': 60}, 'the G6 numbers worked at 8/6/60 but one open question needed more'
    for name, value in (('model_requests', '4'), ('tool_calls', '3'), ('active_time_s', '30')):
        item = found['limits.per_run.' + name]
        assert item['rule'] == 'limit-floor' and f'{name} {value} is below {floors[name]}' in item['message']
        assert 'budget_per_run' in item['hint'], 'economy is the cost cap\'s job'
        assert 'unset' not in item['hint'], 'a batch cannot unset a limit: the hint says to raise it'
    # the order inside a batch does not matter, and the floors themselves (and anything above) land
    with pytest.raises(ops.OpsRefused):
        engine.apply_ops(base(), batch(*G6_LIMITS, purpose(), KNOWLEDGE), defaults=EMBED)
    atfloor = [dict(item, value=engine.ANSWER_FLOORS[item['setting']]) for item in G6_LIMITS]
    applied = engine.apply_ops(base(), batch(purpose(), KNOWLEDGE, *atfloor), defaults=EMBED)
    per_run = applied.spec.limits.per_run
    assert (per_run.model_requests, per_run.tool_calls, per_run.active_time_s) == (10, 8, 60)


def test_p67_the_floors_bind_a_tool_agent_and_a_later_batch_but_not_an_agent_that_cannot_search_or_call():
    # an agent with no knowledge, tool, connection or capability answers in one request: nothing to starve
    lean = engine.apply_ops(base(), batch(purpose(), *G6_LIMITS), defaults=EMBED)
    assert lean.spec.limits.per_run.model_requests == 4
    # a tool agent is bound too, and so is a batch that only adds the knowledge to a draft that already holds the low numbers
    tool = {'op': 'set_tool', 'module': 'client.tools', 'evidence': said('staff look up opening hours')}
    with pytest.raises(ops.OpsRefused) as refused:
        engine.apply_ops(base(), batch(purpose(), tool, *G6_LIMITS), defaults=EMBED)
    assert len(refused.value.findings) == 3
    with pytest.raises(ops.OpsRefused) as later:
        engine.apply_ops(lean.spec, batch(KNOWLEDGE), defaults=EMBED)
    assert {item['rule'] for item in later.value.findings} == {'limit-floor'}
    # a limit left unset takes the profile's default (50 requests, 80 calls, 900 s) and is never refused
    assert engine.apply_ops(base(), batch(purpose(), KNOWLEDGE), defaults=EMBED).spec.limits.per_run.tool_calls is None


def test_d338_add_knowledge_lists_only_this_workspaces_sources_by_name_or_id():
    """The agent's own list: names or ids of the workspace's sources in that index; anything else is refused by name."""
    applied = engine.apply_ops(base(), batch(purpose(), {'op': 'add_knowledge', 'index': 'client-knowledge',
        'sources': [STAFF, 'https://cafe.example/menu'], 'evidence': said()}), defaults=EMBED)
    assert applied.spec.capabilities['retrieval'] == {'index': 'client-knowledge', 'sources': (FIRST, STAFF)}
    assert dict(applied.knowledge_names) == {FIRST: 'https://cafe.example/menu', STAFF: 'staff-wages.md'}
    assert applied.entries[-1].value == 'reads: https://cafe.example/menu, staff-wages.md'
    for unknown in ('d' * 64, 'secret-plans.md', MENU):    # MENU is a source of ANOTHER index of this workspace
        with pytest.raises(ops.OpsRefused) as refused:
            engine.apply_ops(base(), batch({'op': 'add_knowledge', 'index': 'client-knowledge', 'sources': [unknown],
                'evidence': said()}), defaults=EMBED)
        message = refused.value.findings[0]['message']
        assert 'is not a knowledge source of this workspace' in message and 'staff-wages.md' in message
    from pydantic import ValidationError
    with pytest.raises(ValidationError, match='sources'):   # an empty list is a schema refusal of the tool call itself
        batch({'op': 'add_knowledge', 'index': 'client-knowledge', 'sources': [], 'evidence': said()})
    with pytest.raises(ops.OpsRefused) as none_yet:
        engine.apply_ops(base(), batch({'op': 'add_knowledge', 'index': 'client-knowledge', 'sources': ['menu.md'],
            'evidence': said()}), defaults=ops.Defaults(embedding_model='m:embed'))
    assert 'none yet' in none_yet.value.findings[0]['message']


def test_d338_an_agent_lists_at_most_100_sources():
    """L1: the 04.97 world pins at most 100 knowledge refs, so the list is capped there, also when one name names several."""
    from pydantic import ValidationError
    with pytest.raises(ValidationError, match='sources'):
        batch({'op': 'add_knowledge', 'index': 'client-knowledge', 'sources': ['x'] * 101, 'evidence': said()})
    shared = ops.Defaults(embedding_model='m:embed', knowledge_sources=tuple(
        ('client-knowledge', f'{n:064x}', 'faq.md') for n in range(101)))
    with pytest.raises(ops.OpsRefused) as refused:
        engine.apply_ops(base(), batch({'op': 'add_knowledge', 'index': 'client-knowledge', 'sources': ['faq.md'],
            'evidence': said()}), defaults=shared)
    assert 'at most 100' in refused.value.findings[0]['message']


OLD_DOC, NEW_DOC = 'e' * 64, 'f' * 64
# One workspace after the switch. Its old document is in the index every agent built before names, pinned to
# text-embedding-3-small; its new one in the bge-m3 index the brain now reads into. The brain's own role is bge-m3.
SWITCHED = ops.Defaults(embedding_model='router:baai/bge-m3', knowledge_sources=(
    ('client-knowledge', OLD_DOC, 'rules-2025.pdf'), ('client-knowledge-m3', NEW_DOC, 'rules-2026.pdf')),
    index_models={'client-knowledge': 'openai/text-embedding-3-small', 'client-knowledge-m3': 'baai/bge-m3'},
    embedding_roles={'openai/text-embedding-3-small': 'router:openai/text-embedding-3-small', 'baai/bge-m3': 'router:baai/bge-m3'})


@pytest.mark.parametrize('index, source, role', [
    ('client-knowledge', 'rules-2025.pdf', 'router:openai/text-embedding-3-small'),
    ('client-knowledge-m3', 'rules-2026.pdf', 'router:baai/bge-m3')])
def test_d525_the_embedding_role_is_the_model_the_index_is_pinned_to_never_the_brains_own(index, source, role):
    """The agent's queries are embedded with its `embedding` role, so the role is the model of the index it reads; an agent on the
    old index keeps text-embedding-3-small after the brain moved to bge-m3 (the store refuses any other model's query vector)."""
    applied = engine.apply_ops(base(), batch(purpose(), {'op': 'add_knowledge', 'index': index, 'sources': [source],
                                                         'evidence': said()}), defaults=SWITCHED)
    assert applied.spec.capabilities['retrieval']['index'] == index and applied.spec.models['embedding'].model == role


def test_d525_moving_an_agent_to_the_new_index_moves_its_role_with_it_and_a_spec_never_mixes_indexes():
    old = engine.apply_ops(base(), batch(purpose(), {'op': 'add_knowledge', 'index': 'client-knowledge',
                                                     'sources': ['rules-2025.pdf'], 'evidence': said()}), defaults=SWITCHED).spec
    assert old.models['embedding'].model == 'router:openai/text-embedding-3-small'
    # Re-index (R7b redesign after a re-upload): the same agent pointed at the new index gets bge-m3 with it, never the old role.
    # Rules-2026.pdf is another upload than rules-2025.pdf, so the old one leaves on the client's own words naming it
    moved = engine.apply_ops(old, batch({'op': 'add_knowledge', 'index': 'client-knowledge-m3', 'sources': ['rules-2026.pdf'],
                                         'evidence': said('use the new upload instead of rules 2025')}), defaults=SWITCHED,
                             client_texts=('Please use the new upload instead of rules 2025.',)).spec
    assert moved.capabilities['retrieval'] == {'index': 'client-knowledge-m3', 'sources': (NEW_DOC,)}
    assert moved.models['embedding'].model == 'router:baai/bge-m3'
    # One spec, one index: a source of the other index is refused by name, and the last add_knowledge of a batch replaces the list.
    with pytest.raises(ops.OpsRefused) as refused:
        engine.apply_ops(base(), batch({'op': 'add_knowledge', 'index': 'client-knowledge-m3',
                                        'sources': ['rules-2026.pdf', 'rules-2025.pdf'], 'evidence': said()}), defaults=SWITCHED)
    assert "'rules-2025.pdf' is not a knowledge source of this workspace in index 'client-knowledge-m3'" in \
        refused.value.findings[0]['message']
    # review: the refusal also lists the documents read into the other index, labelled with it, so the brain can tell the client
    # to upload them again.
    assert 'rules-2025.pdf (in client-knowledge)' in refused.value.findings[0]['message']
    both = engine.apply_ops(base(), batch(
        {'op': 'add_knowledge', 'index': 'client-knowledge', 'sources': ['rules-2025.pdf'], 'evidence': said()},
        {'op': 'add_knowledge', 'index': 'client-knowledge-m3', 'sources': ['rules-2026.pdf'], 'evidence': said()}),
        defaults=SWITCHED).spec
    assert both.capabilities['retrieval']['sources'] == (NEW_DOC,) and both.models['embedding'].model == 'router:baai/bge-m3'


def test_d525_an_index_whose_model_this_deployment_no_longer_serves_is_refused_by_name():
    gone = ops.Defaults(embedding_model='router:baai/bge-m3', knowledge_sources=(('legacy', OLD_DOC, 'rules-2025.pdf'),),
                        index_models={'legacy': 'openai/text-embedding-ada-002'}, embedding_roles={'baai/bge-m3': 'router:baai/bge-m3'})
    with pytest.raises(ops.OpsRefused) as refused:
        engine.apply_ops(base(), batch({'op': 'add_knowledge', 'index': 'legacy', 'sources': ['rules-2025.pdf'],
                                        'evidence': said()}), defaults=gone)
    message = refused.value.findings[0]['message']
    assert "'legacy'" in message and 'openai/text-embedding-ada-002' in message and 'read' in message


def test_d525_review_set_model_cannot_set_the_embedding_role_so_an_index_never_meets_another_models_role():
    """Review finding 4: `set_model` with role `embedding` could pair an index pinned to text-embedding-3-small with bge-m3 (every search of
    the agent then refused by the store). Only add_knowledge sets that role, together with the index; the refusal points to it."""
    old = engine.apply_ops(base(), batch(purpose(), {'op': 'add_knowledge', 'index': 'client-knowledge', 'sources': ['rules-2025.pdf'],
                                                     'evidence': said()}), defaults=SWITCHED).spec
    for spec in (old, base()):
        with pytest.raises(ops.OpsRefused) as refused:
            engine.apply_ops(spec, batch({'op': 'set_model', 'role': 'embedding', 'model': 'router:baai/bge-m3',
                                          'max_output_tokens': 1, 'evidence': said()}), defaults=SWITCHED)
        assert 'add_knowledge' in refused.value.findings[0]['message']
    assert old.models['embedding'].model == 'router:openai/text-embedding-3-small', 'the spec the batch started from is unchanged'
    # Other roles still change as before.
    engine.apply_ops(base(), batch(purpose(), {'op': 'set_model', 'role': 'judge', 'model': 'm:judge', 'max_output_tokens': 100,
                                               'evidence': said()}))


def test_d338_the_draft_keeps_the_names_of_exactly_the_listed_sources():
    state = engine.new_draft('ws_000000000000', model='m:main', max_output_tokens=1000)
    both = batch(purpose(), {'op': 'add_knowledge', 'index': 'client-knowledge',
        'sources': ['https://cafe.example/menu', 'staff-wages.md'], 'evidence': said()})
    state = engine.after_success(state, engine.apply_ops(base(), both, defaults=EMBED), both, purpose_ref='p')
    assert state.knowledge_names == {FIRST: 'https://cafe.example/menu', STAFF: 'staff-wages.md'}
    # Staff-wages.md is the client's upload, so it leaves only on their own words naming it
    one = batch({'op': 'add_knowledge', 'index': 'client-knowledge', 'sources': ['https://cafe.example/menu'],
                 'evidence': said('take staff wages out')})
    state = engine.after_success(state, engine.apply_ops(engine.parse_spec(state.spec), one, defaults=EMBED,
                                                         client_texts=('Please take staff wages out of it.',)), one, purpose_ref=None)
    assert state.knowledge_names == {FIRST: 'https://cafe.example/menu'}, 'a source taken off the list loses its name'
    assert ops.loads(ops.dumps(state)) == state
    plain = engine.new_draft('ws_000000000000', model='m:main', max_output_tokens=1000)
    assert 'knowledge_names' not in ops.dumps(plain), 'a draft without a list is written exactly as before'


# the durable destination ------------------------------------------------------------------------------------
class Rig:
    def __init__(self, owned_, validate=lambda spec: [], defaults=EMBED):
        self.products, self.store, self.wid, self.alice = owned_
        bound = BrainBuildDestination(self.store, None, tenant_id='t1', workspace_id=self.wid, principal=self.alice,
            budget_ceiling=1.0)
        self.destination = BrainDesignerDestination(bound, defaults=defaults, validate=validate, base_model=MODEL, engine=engine)

    def action(self, key, request, preconditions=None):
        prepared = SimpleNamespace(tool='propose_agent_ops', tool_version='1', resource_key=self.destination.resource(),
            preconditions=self.destination.preconditions() if preconditions is None else preconditions,
            model_dump=lambda mode='json': {'args': request.model_dump(mode='json')})
        return SimpleNamespace(prepared=prepared, idempotency_key=key)

    def run(self, key, *items, **kwargs):
        request = batch(*items)
        outcome = self.destination.execute(self.action(key, request), **kwargs)
        return outcome, json.loads(outcome.model_result)

    def record(self, text):
        self.store.write_file(self.wid, 'needs/user-needs.md', text, authority='brain')


def test_an_accepted_batch_writes_the_draft_once_and_a_lost_response_replays_the_same_result(owned):
    rig = Rig(owned)
    rig.record(f'- [S1] {WORDS}\n')
    outcome, first = rig.run('k1', purpose())
    assert first['ok'] and first['validated'] and first['purpose_set'] and outcome.receipt['failed_cycles'] == 0
    state = rig.destination.read()
    assert state.spec_hash == first['spec_hash'] and state.purpose_at.startswith('sha256:')
    assert state.spec['instructions'] == 'Answer menu questions for café staff.' and state.failed_cycles == 0
    assert [e['type'] for e in rig.store._events(rig.wid) if e['type'] == 'designer_draft_written'] == ['designer_draft_written']
    before = rig.destination._read_text()
    again, replay = rig.run('k1', purpose())            # the reply was lost: the dispatch resends the same key
    assert replay == first and rig.destination._read_text() == before
    assert len([e for e in rig.store._events(rig.wid) if e['type'] == 'designer_draft_written']) == 1
    with pytest.raises(WorkspaceError, match='different operations'):
        rig.run('k1', purpose('Something else entirely.'))
    # stale preparation: the draft moved since the action was prepared
    stale = rig.action('k3', batch(purpose('Third.')), preconditions={'draft_hash': 'sha256:' + '0' * 64})
    with pytest.raises(WorkspaceError, match='changed since preparation'):
        rig.destination.execute(stale)


# D-894: the quote an ordinary change carries no longer refuses it; the staff audience is one of the changes that still need it
INVENTED_STAFF = {'op': 'set_audience', 'audience': 'internal', 'evidence': said('You told me it is for the staff')}


def test_t0537c_after_three_refused_batches_the_designer_sees_the_reasons_and_its_next_good_batch_lands(owned):
    """The third refused batch carries the reasons side by side; a good batch after it lands (no block). The evidence check
    still holds after three: an audience of the client's own staff on words the client never wrote is refused, so the designer
    cannot approve itself (an ordinary change on such words lands marked, D-894: test_d894_inexact_quotes.py)."""
    rig = Rig(owned)
    rig.record(f'- [S1] {WORDS}\n')
    unknown = {'op': 'add_capability', 'capability': 'telepathy', 'config': {}, 'evidence': said()}
    seen = []
    for number in (1, 2, 3):
        _, got = rig.run(f'bad-{number}', unknown)
        seen.append((got['ok'], got['failed_cycles'], got['cycles_left'], 'refused_in_a_row' in got))
        assert got['refusals'][0]['rule'] == 'operation' and 'telepathy' in got['refusals'][0]['message']
        assert 'ask_the_client' not in got and 'blocked' not in got
    assert seen == [(False, 1, 2, False), (False, 2, 1, False), (False, 3, 0, True)]
    reasons = got['refused_in_a_row']['reasons']
    assert len(reasons) == 3 and all(len(batch) == 1 and batch[0].startswith('operation: ') and 'telepathy' in batch[0]
                                     for batch in reasons)
    _, invented = rig.run('invented', INVENTED_STAFF)
    assert invented['ok'] is False and invented['refusals'][0]['rule'] == 'evidence', 'the evidence check still refuses'
    assert invented['failed_cycles'] == 4 and len(invented['refused_in_a_row']['reasons']) == 3
    assert invented['refused_in_a_row']['reasons'][-1][0].startswith('evidence: ')
    assert rig.destination.read().spec['instructions'].startswith('The purpose'), 'nothing was changed so far'
    # a replay of a counted refusal does not count again
    _, replay = rig.run('bad-1', unknown)
    assert replay['failed_cycles'] == 1 and rig.destination.read().failed_cycles == 4
    _, landed = rig.run('good-after-three', purpose())
    assert landed['ok'] is True and rig.destination.read().failed_cycles == 0, 'nothing blocks the next good batch'


def test_a_good_batch_resets_the_count_and_quoted_client_words_are_checked_against_what_they_wrote(owned):
    rig = Rig(owned)
    rig.record(f'- [S1] {WORDS}\n')
    unknown = {'op': 'add_capability', 'capability': 'telepathy', 'config': {}, 'evidence': said()}
    rig.run('b1', unknown)
    rig.run('b2', unknown)
    _, ok = rig.run('good', purpose())
    assert ok['ok'] and rig.destination.read().failed_cycles == 0
    _, invented = rig.run('invented', INVENTED_STAFF)
    assert invented['ok'] is False and invented['refusals'][0]['rule'] == 'evidence' and invented['failed_cycles'] == 1
    _, from_chat = rig.run('chat', purpose('From chat.', evidence=said('please mention gluten free')),
        user_texts=('Hello, please mention gluten free options',))
    assert from_chat['ok'] is True
    _, page = rig.run('page', {'op': 'record_setting', 'setting': 'menu', 'value': 'seasonal', 'evidence': {'kind': 'page', 'text': 'https://cafe.example/menu'}})
    assert page['ok'] is True, 'a page or a test is not checked against the client\'s words'


def test_only_set_purpose_binds_the_draft_to_the_current_purpose(owned):
    rig = Rig(owned)
    rig.record(f'- [S1] {WORDS}\n')
    rig.run('p1', purpose())
    first = rig.destination.read().purpose_at
    rig.record(f'- [S1] {WORDS}\n- [S2] Also bookings\n')
    rig.run('t1', {'op': 'set_tool', 'module': 'client.tools', 'evidence': said('Also bookings')})
    assert rig.destination.read().purpose_at == first, 'an unrelated edit does not re-make the design for the new purpose'
    rig.run('p1b', purpose('Answer menu questions for café staff, briefly.', said('Also bookings')))
    assert rig.destination.read().purpose_at == first, 'a need other than S1 is not the purpose, so restating the design leaves the binding'
    # S1 is the purpose; record_needs action replace edits it in place (write_file refuses to rewrite an [Sn]), so do the same here
    rig.store._proposal_replace(rig.store._proposal_path(rig.wid, 'needs/user-needs.md'),
        f'- [S1] {WORDS} and take bookings\n- [S2] Also bookings\n')
    rig.run('p2', purpose('Answer menu and booking questions.', said('Also bookings')))
    assert rig.destination.read().purpose_at != first


def test_a_host_that_cannot_validate_changes_nothing_and_a_corrupt_draft_is_an_error(owned):
    rig = Rig(owned)
    rig.destination.validate = None
    outcome = rig.destination.execute(rig.action('k', batch(purpose())))
    assert 'unavailable' in outcome.model_result and rig.destination.read() is None
    rig.destination.validate = lambda spec: []
    rig.destination._path().parent.mkdir(parents=True, exist_ok=True)
    rig.destination._path().write_text('{not json', encoding='utf-8')
    with pytest.raises(WorkspaceError, match='unreadable'):
        rig.destination.read()


def test_the_rendered_agent_yaml_round_trips_to_the_same_spec(owned):
    import yaml
    rig = Rig(owned)
    rig.record(f'- [S1] {WORDS}\n')
    rig.run('k', purpose())
    state = rig.destination.read()
    assert AgentSpec.model_validate(yaml.safe_load(ops.render_agent_yaml(state))).model_dump(mode='json') == state.spec


def with_limits(spec, **limits):
    raw = spec.model_dump(mode='json')
    raw['limits']['per_run'].update(limits)
    return AgentSpec.model_validate(raw)


def test_p67_only_a_limit_the_batch_sets_or_lowers_below_a_floor_is_refused_not_one_the_draft_already_held():
    """Round-10 review: the floor refused every starved limit of the draft, so an unrelated batch (a purpose, a note) on a
    draft that already held one could never land. Compared with the draft before the batch, it refuses a limit the batch sets
    or lowers below the floor, and a new capability that starves a limit already there; a limit left as it was passes."""
    held = engine.apply_ops(base(), batch(purpose(), KNOWLEDGE), defaults=EMBED).spec
    starved = with_limits(held, model_requests=4)      # a draft that already holds a starved limit
    note = {'op': 'record_setting', 'setting': 'tone', 'value': 'warm and brief', 'tile': 'purpose', 'evidence': said('friendly')}
    landed = engine.apply_ops(starved, batch(purpose('Help café staff answer menu questions.'), note), defaults=EMBED)
    assert landed.spec.limits.per_run.model_requests == 4, 'an unrelated batch lands on a draft holding a starved limit'
    # the limit set again to its own value is no change; lowered, it is refused
    same = {'op': 'set_guardrail', 'setting': 'model_requests', 'value': 4, 'evidence': said(ECONOMICAL)}
    assert engine.apply_ops(starved, batch(same), defaults=EMBED).spec.limits.per_run.model_requests == 4
    with pytest.raises(ops.OpsRefused) as refused:
        engine.apply_ops(starved, batch(dict(same, value=3)), defaults=EMBED)
    assert [item['where'] for item in refused.value.findings] == ['limits.per_run.model_requests']
    assert 'model_requests 3 is below 10' in refused.value.findings[0]['message']
    # a limit the batch newly sets below its floor is refused, and only that one
    with pytest.raises(ops.OpsRefused) as refused:
        engine.apply_ops(starved, batch(G6_LIMITS[2]), defaults=EMBED)
    assert [item['where'] for item in refused.value.findings] == ['limits.per_run.tool_calls']
    # raising one to its floor lands, with another starved limit of the draft left as it was
    twice = with_limits(held, model_requests=4, tool_calls=3)
    landed = engine.apply_ops(twice, batch(dict(same, value=10)), defaults=EMBED)
    assert (landed.spec.limits.per_run.model_requests, landed.spec.limits.per_run.tool_calls) == (10, 3)


def test_p98_a_3800_character_purpose_reaches_the_review_card_whole_and_is_kept_whole_in_the_log(owned):
    """P98 (owner's browser pass, R7 and S4): the review card cut the purpose at 500 characters, so its Show more could not
    reveal the end. The purpose row of the evidence log keeps the whole purpose (its cap is the purpose's own, 16000), and the
    review's projection (KernelLearnFacts.evidence, which the card reads) returns that row unchanged."""
    from agentogami.hosts.brain_designer_facts import KernelLearnFacts
    from agentogami.testing.db import run_async
    products, _, wid, alice = owned
    rig = Rig(owned)
    rig.record(f'- [S1] {WORDS}\n')
    head = 'Answer menu questions for café staff, and say when a question is outside the menu. '
    tail = 'The last words: send any complaint to the owner.'
    text = (head * 60)[:3800 - len(tail)] + tail
    assert len(text) == 3800
    _, result = rig.run('long-purpose', purpose(text))
    assert result['ok'] is True, result
    [logged] = [entry for entry in rig.destination.read().evidence if entry.setting == 'purpose']
    assert logged.value == text
    rows = run_async(KernelLearnFacts(None, products, None).evidence(alice, wid))
    [shown] = [row for row in rows if row.setting == 'purpose']
    assert shown.value == text and shown.value.endswith(tail), 'the card gets the purpose in full, its end included'


def test_d618_the_words_that_remove_a_clients_document_are_from_what_the_client_wrote_never_the_needs_file(owned):
    """through the destination: a batch that drops the client's upload is refused even when its client_words are in the needs
    file (which the brain writes); the same words in the client's own message remove it."""
    rig = Rig(owned)
    rig.record(f'- [S1] {WORDS}\n- [S2] take staff wages out\n')
    knowledge = {'op': 'add_knowledge', 'index': 'client-knowledge', 'evidence': said()}
    _, first = rig.run('k1', purpose(), {**knowledge, 'sources': ['https://cafe.example/menu', 'staff-wages.md']})
    assert first['ok'] is True
    drop = {**knowledge, 'sources': ['https://cafe.example/menu'], 'evidence': said('take staff wages out')}
    _, refused = rig.run('k2', drop)
    assert refused['ok'] is False and [item['rule'] for item in refused['refusals']] == ['client-document']
    assert refused['refusals'][0]['documents'] == ['staff-wages.md']
    assert rig.destination.read().spec['capabilities']['retrieval']['sources'] == sorted([FIRST, STAFF]), 'nothing changed'
    _, removed = rig.run('k3', drop, user_texts=('Please take staff wages out of it.',))
    assert removed['ok'] is True and rig.destination.read().spec['capabilities']['retrieval']['sources'] == [FIRST]


def test_d714_a_new_draft_asks_for_the_answer_signal_and_an_edit_never_adds_it_to_an_older_design():
    """The release after 9.3.0 sets the default on, so a newly designed agent
    asks for the hidden answer signal. A design made before keeps its own choice: an edit never adds the field, so an
    agent built without signals is asked nothing and its spec hash does not move."""
    assert engine.NEW_DRAFT_ANSWER_SIGNALS is True
    draft = engine.new_draft('ws_000000000000', model='m:main', max_output_tokens=1000)
    assert draft.spec['answer_signals'] is True
    older = AgentSpec.model_validate({key: value for key, value in base().model_dump(mode='json').items()
                                      if key != 'answer_signals'})   # a design made before the switch carries no field
    assert older.answer_signals is False
    applied = engine.apply_ops(older, batch(purpose()), defaults=EMBED)
    assert 'answer_signals' not in applied.spec.model_dump(mode='json'), 'an edit adds no field to a design that has none'


def test_d677_an_edit_keeps_the_agents_own_answer_signal_choice():
    """An edit never changes a design's own answer_signals, on or off."""
    for value in (True, False):
        own = AgentSpec.model_validate({**base().model_dump(mode='json'), 'answer_signals': value})
        assert engine.apply_ops(own, batch(purpose()), defaults=EMBED).spec.answer_signals is value


def test_a_document_no_longer_in_the_index_is_named_by_its_draft_name_so_the_clients_words_naming_it_let_it_go(owned):
    """Final end-to-end test (2026-12-11): the client's document was deleted from the index, so the host's sources no longer named it,
    and the guard compared the client's words "Remove staff-wages.md ..." with the source id: refused four times, whatever the
    client wrote. The draft keeps the name of every source it lists; the guard names a source by it."""
    rig = Rig(owned)
    rig.record(f'- [S1] {WORDS}\n')
    both = {'op': 'add_knowledge', 'index': 'client-knowledge', 'sources': ['https://cafe.example/menu', 'staff-wages.md'],
            'evidence': said()}
    assert rig.run('k1', purpose(), both, knowledge=SOURCES)[1]['ok']
    gone = tuple(row for row in SOURCES if row[1] != STAFF)            # its text was deleted: the index lists it no more
    menu_only = {'op': 'add_knowledge', 'index': 'client-knowledge', 'sources': ['https://cafe.example/menu']}
    # The attack still fails: a batch that leaves it out with words the client never wrote naming it
    _, refused = rig.run('k2', {**menu_only, 'evidence': said(WORDS)}, knowledge=gone, user_texts=(f'{WORDS}.',))
    assert refused['ok'] is False and refused['refusals'][0]['rule'] == 'client-document', refused
    assert 'staff-wages.md' in refused['refusals'][0]['message'], 'the refusal names the document, never its id'
    words = "Remove staff-wages.md from the agent's knowledge."
    _, landed = rig.run('k3', {**menu_only, 'evidence': said(words)}, knowledge=gone, user_texts=(words,))
    assert landed['ok'] is True, landed
    assert rig.destination.read().spec['capabilities']['retrieval']['sources'] == [FIRST]


def test_the_last_document_the_client_removes_leaves_an_agent_that_reads_no_knowledge(owned):
    """The platform's own change after removals in Studio (`drop_removed_sources`): one document leaves the sources and the rest
    stay; when the last one goes, the agent reads no knowledge at all (an empty source list would mean the whole index), and the
    draft validates. A removal the draft never read changes nothing."""
    from brain.designer_destination import drop_removed_sources
    rig = Rig(owned)
    rig.record(f'- [S1] {WORDS}\n')
    both = {'op': 'add_knowledge', 'index': 'client-knowledge', 'sources': ['https://cafe.example/menu', 'staff-wages.md'],
            'evidence': said()}
    assert rig.run('k1', purpose(), both, knowledge=SOURCES)[1]['ok']
    first = drop_removed_sources(rig.store, rig.wid, {STAFF: 'staff-wages.md'}, engine)
    draft = rig.destination.read()
    assert draft.spec['capabilities']['retrieval']['sources'] == [FIRST] and draft.spec_hash == first
    assert drop_removed_sources(rig.store, rig.wid, {STAFF: 'staff-wages.md'}, engine) is None, 'nothing left to drop'
    last = drop_removed_sources(rig.store, rig.wid, {FIRST: 'menu'}, engine)
    draft = rig.destination.read()
    assert 'retrieval' not in draft.spec['capabilities'] and draft.spec_hash == last
    AgentSpec.model_validate(draft.spec)
