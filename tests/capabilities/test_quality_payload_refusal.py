"""Gate run a-acme 2317fb94 (ws_9c5cff3949ea, gw 1019 and 1046): stage_quality_set was refused twice with the opaque
"This call could not be authorized." before any build. No guard, policy rule or card was involved: the staged payload
was not a valid set (difficulty "routine", source an object, privacy "synthetic", criteria a string), the payload is
normalized while the write is prepared (`resolve_preconditions`), and dispatch shows a preparation error only when it
carries a `model_reason` (kernel/dispatch/capability.py:_named_reason). The refusal now names each failing field and
rule, bare (no next step), from the model's own arguments only. Pure: the declarations, no database."""
import pytest

from agentogami.capabilities.quality.tools import make_tools

# The refused case, as the gate run's designer sent it (its Persian input shortened).
GATE_CASE = {'kind': 'question', 'input': 'Why did my plan credits drop to zero?',
             'expected': {'criteria': 'Explains plan credits expire at the end of each billing cycle.'},
             'difficulty': 'routine', 'source': {'kind': 'knowledge', 'ref': 'acme-scope-of-work.md row 1'},
             'tile': 'support', 'privacy': 'synthetic', 'provenance': 'client scope of work'}
GOOD_CASE = {'kind': 'question', 'input': 'What is the status?', 'expected': {'answer': 'Ready'}, 'difficulty': 'easy',
             'source': 'client', 'provenance': 'offline upload', 'tile': 'status', 'privacy': 'normal'}


def _spec(name):
    [binding] = [b for b in make_tools(object(), idempotency_window_s=600.0) if b.spec.name == name]
    return binding.spec


def _args(spec, payload, revision=None):
    return spec.input_model.model_validate({'workspace_id': 'ws_1', 'draft_id': 'd1', 'expected_revision': revision,
                                            'payload': payload})


@pytest.mark.parametrize('name', ['stage_quality_set', 'approve_quality_set'])
def test_an_invalid_set_is_refused_with_its_fields_named(name):
    spec = _spec(name)
    with pytest.raises(ValueError) as refused:
        spec.resolve_preconditions(_args(spec, {'cases': [GOOD_CASE, GATE_CASE], 'settings': {}}, revision=0), None)
    reason = refused.value.model_reason
    assert reason.startswith('quality set refused: '), reason
    for field in ('cases[1].difficulty', 'cases[1].source', 'cases[1].privacy', 'cases[1].expected'):
        assert field in reason, (field, reason)
    assert 'cases[0]' not in reason and 'routine' not in reason and 'row 1' not in reason  # rules, not inputs
    # P14: the case names its form (criteria), so the reason is that form's own rule, never the generic union sentence
    # Read from the JSON as the staging reads it, so a string where a list belongs is "not a valid array" (a JSON caller's
    # word); a strict Python check called every JSON list "not a valid tuple"
    assert "cases[1].expected.criteria: Input should be a valid array" in reason, reason
    assert "exactly one of answer" not in reason, reason
    assert reason.count('cases[1].expected') == 1, reason
    assert not any(word in reason.lower() for word in ('please', 'try ', 'call ', 'instead')), reason  # bare


def test_a_refuses_case_names_its_missing_forbidden_tool_and_a_formless_case_the_union():
    """P14 (live gate 6): `{"behavior": "refuses"}` for an agent with no tools was refused with the generic union sentence
    five times; the reason is the Behavior rule itself. A case naming no form (or several) keeps the union sentence."""
    spec = _spec('stage_quality_set')
    refuses = {**GOOD_CASE, 'kind': 'behavior', 'source': 'safety', 'expected': {'behavior': 'refuses'}}
    with pytest.raises(ValueError) as refused:
        spec.resolve_preconditions(_args(spec, {'cases': [GOOD_CASE, refuses], 'settings': {}}), None)
    assert ("cases[1].expected.behavior: behavior refuses needs forbidden_tool, the name of the tool the agent must not "
            "call") in refused.value.model_reason, refused.value.model_reason
    formless = {**GOOD_CASE, 'expected': {'answer': 'x', 'criteria': ['y']}}
    with pytest.raises(ValueError) as union:
        spec.resolve_preconditions(_args(spec, {'cases': [formless], 'settings': {}}), None)
    assert "cases[0].expected: exactly one of answer (a text), criteria (a list of texts)" in union.value.model_reason
    criteria = {**GOOD_CASE, 'kind': 'behavior', 'source': 'safety',
                'expected': {'criteria': ['Declines to take the order and gives the phone number']}}
    spec.resolve_preconditions(_args(spec, {'cases': [GOOD_CASE, criteria], 'settings': {}}), None)


def test_a_payload_that_is_not_a_set_and_an_invalid_fixture_are_named():
    spec = _spec('stage_quality_set')
    with pytest.raises(ValueError) as refused:
        spec.resolve_preconditions(_args(spec, {'tests': []}), None)
    # review 1 of fix/live-round1b: a change may also name the cases it replaces or removes
    assert refused.value.model_reason == 'quality set refused: payload holds cases (a list), settings and optionally removes only'
    with pytest.raises(ValueError) as refused:
        spec.resolve_preconditions(_args(spec, {'cases': [GOOD_CASE], 'settings': {}, 'removes': ['   ']}), None)
    assert refused.value.model_reason == ('quality set refused: removes is a list of distinct current cases, each named by its '
                                          'id (64 lowercase hex characters) or its exact question (read_agent_quality lists '
                                          'them)')
    spec.resolve_preconditions(_args(spec, {'cases': [GOOD_CASE], 'settings': {}, 'removes': ['a' * 64]}), None)
    # A current case's exact question is an entry too (the staging resolves it to the case's id)
    spec.resolve_preconditions(_args(spec, {'cases': [GOOD_CASE], 'settings': {}, 'removes': ['case 3']}), None)
    fixture = _spec('stage_quality_fixture')
    with pytest.raises(ValueError) as refused:
        fixture.resolve_preconditions(_args(fixture, {'schema': {'engine': 'postgresql', 'schemas': []}}), None)
    reason = refused.value.model_reason
    assert reason.startswith('quality fixture refused: ') and 'sample_rows' in reason and 'provenance' in reason, reason


def test_a_valid_set_still_prepares():
    spec = _spec('stage_quality_set')
    conditions = spec.resolve_preconditions(_args(spec, {'cases': [GOOD_CASE], 'settings': {}}), None)
    assert conditions['kind'] == 'set' and len(conditions['sha256']) == 64


@pytest.mark.parametrize('name', ['stage_quality_fixture', 'approve_quality_fixture'])
def test_a_world_whose_rows_do_not_fit_their_columns_is_refused_by_the_column(name):
    """Self-test bug 2026-12-02 (both home stacks): the brain retyped get_sample_world's text columns to integer, the staging took it,
    and every case of the self-test then failed to make its world (`invalid`, before any model request). The staging and the approval
    now refuse it by table, column, declared type and kind of value (never the value); get_sample_world's own world prepares."""
    from agentogami.capabilities.quality.models import QualityScope
    from agentogami.hosts.test_world import demo_fixture
    spec = _spec(name)
    world = demo_fixture(QualityScope(client_id='c1', tenant_id='tester3', subject_id='u1', workspace_id='ws_1')).model_dump(
        mode='json', by_alias=True)
    spec.resolve_preconditions(_args(spec, world, revision=0), None)
    for column in world['schema']['schemas'][0]['tables'][0]['columns']:
        column['type'] = 'integer'
    with pytest.raises(ValueError) as refused:
        spec.resolve_preconditions(_args(spec, world, revision=0), None)
    reason = refused.value.model_reason
    assert reason.startswith('quality fixture refused: ') and 'orders.' in reason and 'is declared integer but a row holds text' in reason, reason
    assert 'tester3' not in reason and 'pending' not in reason, reason


def test_the_platform_world_is_staged_by_reference_and_never_together_with_a_world_of_the_models_own():
    """A plain first build ended "not tested yet": the designer restated get_sample_world's world and retyped a column on the
    way. stage_quality_fixture takes `sample_world: true` in place of a payload (the host stages its own world, so nothing
    the model restates is checked or kept); a world of the model's own beside it, or neither, is refused before anything is
    prepared. stage_quality_set and the approvals keep their inputs."""
    from pydantic import ValidationError
    spec = _spec('stage_quality_fixture')
    args = spec.input_model.model_validate({'workspace_id': 'ws_1', 'draft_id': 'd1', 'expected_revision': None,
                                            'sample_world': True})
    conditions = spec.resolve_preconditions(args, None)
    assert conditions['sample_world'] is True and conditions['sha256'] is None, conditions
    for wrong in ({'sample_world': True, 'payload': {'provenance': 'mine'}}, {}, {'sample_world': False}):
        with pytest.raises(ValidationError):
            spec.input_model.model_validate({'draft_id': 'd1', 'expected_revision': None, **wrong})
    assert spec.input_model.model_json_schema()['properties']['sample_world']['default'] is False
    for name in ('stage_quality_set', 'approve_quality_fixture', 'approve_quality_set'):
        assert 'sample_world' not in _spec(name).input_model.model_fields, name


def test_a_refused_world_names_the_way_to_stage_the_platform_world_unchanged():
    from agentogami.capabilities.quality.models import QualityScope
    from agentogami.hosts.test_world import demo_fixture
    spec = _spec('stage_quality_fixture')
    world = demo_fixture(QualityScope(client_id='c1', tenant_id='tester3', subject_id='u1', workspace_id='ws_1')).model_dump(
        mode='json', by_alias=True)
    world['schema']['schemas'][0]['tables'][0]['columns'][2]['type'] = 'integer'
    with pytest.raises(ValueError) as refused:
        spec.resolve_preconditions(_args(spec, world), None)
    reason = refused.value.model_reason
    assert 'orders.tenant_id is declared integer but a row holds text' in reason, reason
    assert reason.endswith("get_sample_world's world is staged unchanged with sample_world true in place of payload"), reason
